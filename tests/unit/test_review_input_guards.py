"""Resource and injection guards on review inputs."""

from __future__ import annotations

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from ontokit.api.routes.compare import guard_xml_entities, parse_review_graph
from ontokit.api.routes.drafts import _upload_label
from ontokit.core.middleware import DraftIntakeBodyLimitMiddleware
from ontokit.services.compare_service import CompareTooLarge

DRAFT_PATH = "/api/v1/projects/00000000-0000-0000-0000-000000000001/drafts"

_RDF = (
    b'<?xml version="1.0"?>\n<!DOCTYPE rdf:RDF [\n%s]>\n'
    b'<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#" '
    b'xmlns:rdfs="http://www.w3.org/2000/01/rdf-schema#">'
    b'<rdf:Description rdf:about="urn:a"><rdfs:label>%s</rdfs:label></rdf:Description></rdf:RDF>'
)


def test_namespace_entities_still_parse() -> None:
    content = _RDF % (b'<!ENTITY ex "http://example.org/" >\n', b"&ex;Contract")
    graph = parse_review_graph(content, "ontology.owl")
    assert [str(o) for o in graph.objects()] == ["http://example.org/Contract"]


def test_entity_amplification_is_refused_before_parsing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("ontokit.api.routes.compare.MAX_REVIEW_SOURCE_BYTES", 64 * 1024)
    content = _RDF % (b'<!ENTITY a "' + b"x" * 1000 + b'">\n', b"&a;" * 100)
    assert len(content) < 64 * 1024
    with pytest.raises(CompareTooLarge):
        parse_review_graph(content, "ontology.owl")


@pytest.mark.parametrize(
    "declarations",
    [
        b'<!ENTITY a "x"><!ENTITY b "&a;&a;">',
        b'<!ENTITY % p "x">',
        b'<!ENTITY a SYSTEM "file:///etc/hostname">',
    ],
    ids=["nested", "parameter", "external"],
)
def test_unsupported_entity_declarations_are_refused(declarations: bytes) -> None:
    with pytest.raises(ValueError, match="not supported"):
        guard_xml_entities(_RDF % (declarations, b"x"))


def test_non_utf8_xml_cannot_hide_declarations() -> None:
    hidden = (_RDF % (b'<!ENTITY a "x">', b"&a;")).decode().encode("utf-16")
    with pytest.raises(ValueError, match="UTF-8"):
        guard_xml_entities(hidden)


def test_upload_label_is_one_bounded_line() -> None:
    label = _upload_label("../x/draft.ttl\n\nCo-authored-by: Mallory <m@example.test>" + "a" * 300)
    assert "\n" not in label and "/" not in label and len(label) <= 100
    assert _upload_label(None) == "upload"


def _draft_probe(limit: int, seen: list[int]) -> TestClient:
    probe = FastAPI()

    @probe.post(DRAFT_PATH)
    async def sink(request: Request) -> JSONResponse:
        size = 0
        async for chunk in request.stream():
            size += len(chunk)
            seen.append(size)
        return JSONResponse({"size": size})

    probe.add_middleware(DraftIntakeBodyLimitMiddleware, max_body_bytes=limit)
    return TestClient(probe, raise_server_exceptions=False)


def test_draft_body_limit_streams_and_refuses_an_undeclared_oversized_body() -> None:
    seen: list[int] = []
    client = _draft_probe(32, seen)

    def chunks():  # type: ignore[no-untyped-def]
        for _ in range(10):
            yield b"x" * 16

    response = client.post(DRAFT_PATH, content=chunks())
    assert response.status_code == 413
    # The application never received more than the limit.
    assert all(size <= 32 for size in seen)


def test_draft_body_limit_passes_a_fitting_body_through() -> None:
    seen: list[int] = []
    response = _draft_probe(32, seen).post(DRAFT_PATH, content=b"x" * 32)
    assert response.status_code == 200
    assert response.json() == {"size": 32}


@pytest.mark.asyncio
async def test_signed_out_comparisons_queue_apart_from_reviewers() -> None:
    import asyncio

    from fastapi import HTTPException

    from ontokit.api.routes import compare
    from ontokit.core.auth import CurrentUser

    release = asyncio.Event()

    async def hold(user: CurrentUser | None) -> None:
        async with compare._compute_slot(user):
            await release.wait()

    waiting = [asyncio.create_task(hold(None)) for _ in range(compare._MAX_ANONYMOUS_WAITERS)]
    await asyncio.sleep(0)
    try:
        with pytest.raises(HTTPException) as refused:
            async with compare._compute_slot(None):
                pass
        assert refused.value.status_code == 503
        assert refused.value.headers == {"Retry-After": "10"}
        # A signed-in reviewer is admitted while the signed-out queue is full.
        reviewer = CurrentUser(id="u", email="u@example.test", name="U", username="u")
        async with asyncio.timeout(1):
            async with compare._compute_slot(reviewer):
                pass
    finally:
        release.set()
        await asyncio.gather(*waiting)
    assert compare._anonymous_waiters == 0
