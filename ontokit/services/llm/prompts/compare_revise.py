"""Prompt and response parsing for a single compare proposal revision."""

import json

from ontokit.services.llm.prompts import harden_messages

# The model sees at most this much of the literal; a longer one is refused,
# because a revision of a truncated value would silently drop the rest.
MAX_REVISE_VALUE_CHARS = 8_000


def fits_revise_prompt(value: str) -> bool:
    """Return True when the whole literal reaches the model, escapes included."""
    return len(json.dumps(value, ensure_ascii=False)) <= MAX_REVISE_VALUE_CHARS


def build_revise_messages(
    *, current_value: str, entity_label: str, property_iri: str, language: str | None
) -> list[dict[str, str]]:
    return harden_messages(
        [
            {
                "role": "system",
                "content": (
                    "Revise this ontology literal for clarity and precision while preserving "
                    "its meaning. Keep the specified language, or the current value's language "
                    'if unspecified. Return exactly one JSON object of the form {"value":"..."} '
                    "containing just the replacement literal."
                ),
            },
            {
                "role": "user",
                "content": json.dumps(
                    {
                        "entity_label": entity_label[:1_000],
                        "property": property_iri[:2_000],
                        "language": language,
                        "current_value": current_value[:MAX_REVISE_VALUE_CHARS],
                    },
                    ensure_ascii=False,
                ),
            },
        ]
    )


def parse_revise_response(text: str) -> str:
    payload = json.loads(text)
    if not isinstance(payload, dict) or payload.keys() != {"value"}:
        raise ValueError("The model must return exactly one replacement literal")
    value = payload["value"]
    if not isinstance(value, str) or not value.strip() or len(value) > 10_000 or "\x00" in value:
        raise ValueError("The replacement must be a nonempty literal of at most 10,000 characters")
    value.encode("utf-8")
    return value.strip()
