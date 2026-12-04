"""Generate and validate a single replacement literal for compare review."""

import logging
from dataclasses import replace
from uuid import UUID

from fastapi import HTTPException, status
from rdflib import Graph, URIRef
from sqlalchemy.ext.asyncio import AsyncSession

from ontokit.api.routes.generation import _get_llm_config, _get_redis
from ontokit.api.routes.llm import _LOCAL_PROVIDERS
from ontokit.core.auth import CurrentUser
from ontokit.git import serialize_deterministic
from ontokit.services.compare_service import ChangeValue, CompareItem, rdf_literal
from ontokit.services.llm import (
    BudgetLimits,
    LLMBudgetExceeded,
    MeteredLLMProvider,
    PricingUnavailableError,
    check_budget,
    check_llm_access,
    check_rate_limit,
    decrypt_secret,
    get_model_pricing,
    get_provider,
)
from ontokit.services.llm.prompts.compare_revise import build_revise_messages, parse_revise_response
from ontokit.services.llm.rate_limiter import FAIL_OPEN_EVENT

logger = logging.getLogger(__name__)


def _budget_error(reason: str | None) -> HTTPException:
    detail = (
        "Daily spending cap reached for this project."
        if reason == "daily_cap_reached"
        else "Monthly LLM budget exhausted for this project."
    )
    return HTTPException(status.HTTP_402_PAYMENT_REQUIRED, detail)


def model_failed() -> HTTPException:
    return HTTPException(
        status.HTTP_502_BAD_GATEWAY,
        {"code": "model_failed", "message": "The model did not return a usable replacement value."},
    )


async def generate_replacement(
    db: AsyncSession,
    project_id: UUID,
    user: CurrentUser,
    role: str,
    item: CompareItem,
    byo_key: str | None,
) -> tuple[ChangeValue, str]:
    """Run the generation gates and reserve budget before calling the provider."""
    if not check_llm_access(role, is_anonymous=getattr(user, "is_anonymous", False)):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, f"LLM features are not available for your role ({role})"
        )

    config = await _get_llm_config(db, project_id)
    if config is None:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "No LLM configuration found for this project. Configure one in project settings.",
        )
    if not config.model:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "No model selected for this project's LLM configuration. Choose one in project settings.",
        )
    limits = BudgetLimits(
        monthly_budget_usd=config.monthly_budget_usd, daily_cap_usd=config.daily_cap_usd
    )
    try:
        prices = (
            (0.0, 0.0)
            if config.provider in _LOCAL_PROVIDERS
            else await get_model_pricing(config.model)
        )
    except PricingUnavailableError as exc:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "Pricing data is unavailable for the selected model; generation is paused.",
        ) from exc

    redis = _get_redis()
    if redis is None:
        logger.warning(
            "ALERT %s: rate limiter failed open during route_rate_limit_bypass "
            "(Redis pool absent, call allowed; budget cap still enforced) — project=%s user=%s",
            FAIL_OPEN_EVENT,
            project_id,
            user.id,
            extra={
                "event": FAIL_OPEN_EVENT,
                "operation": "route_rate_limit_bypass",
                "project_id": str(project_id),
                "user_id": user.id,
            },
        )
    elif not await check_rate_limit(redis, str(project_id), user.id, role):
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            f"Daily LLM call limit reached for your role ({role}). Try again tomorrow.",
        )

    within_budget, reason = await check_budget(db, project_id, limits)
    if not within_budget:
        raise _budget_error(reason)

    try:
        key = byo_key or (
            decrypt_secret(config.api_key_encrypted) if config.api_key_encrypted else None
        )
        provider = get_provider(
            provider_type=config.provider, api_key=key, base_url=config.base_url, model=config.model
        )
    except ValueError as exc:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, "Invalid LLM provider configuration"
        ) from exc

    metered = MeteredLLMProvider(
        provider,
        project_id=project_id,
        config=limits,
        user_id=user.id,
        model=config.model,
        provider_name=str(config.provider),
        endpoint="compare/revise",
        input_cost_per_token=prices[0],
        output_cost_per_token=prices[1],
        is_byo_key=bool(byo_key),
    )
    after = item.after
    assert after is not None and after.kind == "literal"
    messages = build_revise_messages(
        current_value=after.value,
        entity_label=item.entity.label,
        property_iri=item.property,
        language=after.language,
    )
    try:
        text, _, _ = await metered.chat(messages, max_tokens=2048)
        value = replace(after, value=parse_revise_response(text))
        if rdf_literal(value).ill_typed:
            raise ValueError("Invalid lexical form for the proposal's datatype")
    except LLMBudgetExceeded as exc:
        raise _budget_error(exc.reason) from exc
    except Exception as exc:
        logger.warning(
            "Compare revise model failed for project %s (%s)", project_id, type(exc).__name__
        )
        raise model_failed() from exc
    return value, config.model


def revise_graph(
    base: Graph, head: Graph, item: CompareItem, replacement: ChangeValue, rdf_format: str
) -> bytes:
    """Replace exactly one statement without collapsing an existing sibling or base value."""
    assert item.after is not None
    subject, predicate = URIRef(item.entity.iri), URIRef(item.property)
    old = subject, predicate, rdf_literal(item.after)
    new = subject, predicate, rdf_literal(replacement)
    if old not in head or new in head or new in base:
        raise model_failed()
    head.remove(old)
    head.add(new)
    if rdf_format == "turtle":
        return serialize_deterministic(head).encode("utf-8")
    return head.serialize(format=rdf_format, encoding="utf-8")
