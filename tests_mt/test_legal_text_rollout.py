"""A freshly provisioned tenant ends up on the current legal texts.

A new schema is migrated from scratch: 0021 seeds the legal documents
with the text of its day, 0022 corrects their identity, and 0032 must
then recognise that output and bring the privacy policy forward. The
main suite runs every migration on ``public`` only, where all three
return early, so this chain can only be observed here. If any link
stops matching the one before it, new stores are provisioned with a
privacy policy that omits the server logs, and flagged as behind from
their first day.
"""

from __future__ import annotations

import pytest
from django.conf import settings
from django_tenants.utils import schema_context

from page_config.content_pages import pending_legal_reviews
from page_config.legal_documents import (
    LEGAL_DOCUMENT_SLUGS,
    current_legal_revision,
)
from page_config.models import ContentPage


@pytest.mark.django_db
def test_fresh_tenant_legal_documents_are_current(mt_tenant):
    with schema_context(mt_tenant.schema_name):
        pages = ContentPage.objects.filter(slug__in=LEGAL_DOCUMENT_SLUGS)
        privacy = pages.get(slug="privacy").translations.get(
            language_code=settings.PARLER_DEFAULT_LANGUAGE_CODE
        )

        assert '<section id="server-logs">' in privacy.body
        assert {page.slug: page.legal_text_revision for page in pages} == {
            slug: current_legal_revision(slug) for slug in LEGAL_DOCUMENT_SLUGS
        }
        assert pending_legal_reviews() == []
