"""A freshly provisioned tenant ends up on the current legal texts.

A new schema is migrated from scratch: 0021 seeds the legal documents
with the text of its day, 0022 corrects their identity, 0032 brings the
privacy policy forward by its server-log section, 0042 replaces each
document with the 2026-12-18 rewrite and 0043, 0045 and 0048 add to the
privacy policy, each recognising the output of the one before it. The main suite
runs every migration on ``public`` only, where they all return early, so
this chain can only be observed here.
If any link stops matching the one before it, new stores are provisioned
with an outdated document, flagged as behind from their first day.
"""

from __future__ import annotations

import re

import pytest
from django.conf import settings
from django_tenants.utils import schema_context

from page_config.content_pages import pending_legal_reviews
from page_config.legal_documents import (
    LEGAL_DOCUMENT_SLUGS,
    current_legal_revision,
)
from page_config.legal_texts import COOKIES, PRIVACY, TERMS
from page_config.models import ContentPage

_SECTION = re.compile(r'<section id="([a-z-]+)"')
_CURRENT = {"terms": TERMS, "privacy": PRIVACY, "cookies": COOKIES}


@pytest.mark.django_db
def test_fresh_tenant_legal_documents_are_current(mt_tenant):
    language = settings.PARLER_DEFAULT_LANGUAGE_CODE
    with schema_context(mt_tenant.schema_name):
        pages = ContentPage.objects.filter(slug__in=LEGAL_DOCUMENT_SLUGS)

        assert {
            page.slug: _SECTION.findall(
                page.translations.get(language_code=language).body
            )
            for page in pages
        } == {
            slug: _SECTION.findall(_CURRENT[slug][language])
            for slug in LEGAL_DOCUMENT_SLUGS
        }
        assert {page.slug: page.legal_text_revision for page in pages} == {
            slug: current_legal_revision(slug) for slug in LEGAL_DOCUMENT_SLUGS
        }
        assert pending_legal_reviews() == []
