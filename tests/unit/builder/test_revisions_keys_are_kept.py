"""``revisions`` is keyed by document key: the builder's parser keeps the
keys as written, where camel-casing would put an underscore before a digit
(``page:sale2026`` read as ``page:sale_2026``)."""

from __future__ import annotations

import io
import json

from builder.rendering import BuilderJSONParser


def test_a_document_key_with_a_digit_reaches_the_view_as_written():
    body = {"documents": ["page:sale2026"], "revisions": {"page:sale2026": 3}}

    parsed = BuilderJSONParser().parse(
        io.BytesIO(json.dumps(body).encode()), "application/json"
    )

    assert parsed["revisions"] == {"page:sale2026": 3}
