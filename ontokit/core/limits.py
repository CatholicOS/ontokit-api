"""Shared resource ceilings for ontology payloads and anonymous sessions."""

# Imported ontologies are capped at 50 MiB. Editor saves carry the same full
# Turtle document, so they use the same ceiling rather than inventing a second
# incompatible document-size contract.
MAX_TURTLE_PAYLOAD_BYTES = 50 * 1024 * 1024

# Anonymous saves wrap the full Turtle document in JSON. Leave bounded room for
# the JSON syntax and route metadata while retaining the decoded-content limit
# above as the authoritative ontology ceiling.
MAX_ANONYMOUS_REQUEST_BYTES = MAX_TURTLE_PAYLOAD_BYTES + 64 * 1024

# Allow multipart framing and form metadata around a full-size draft file.
MAX_DRAFT_REQUEST_BYTES = MAX_TURTLE_PAYLOAD_BYTES + 64 * 1024

# Anonymous sessions are intentionally finite even when individual documents
# are small. These caps bound Git history growth and cumulative request work.
MAX_ANONYMOUS_SESSION_COMMITS = 100
MAX_ANONYMOUS_SESSION_BYTES = 250 * 1024 * 1024
