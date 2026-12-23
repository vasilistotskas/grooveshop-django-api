"""English legal documents for the demo store.

`Tenant` refuses to serve a locale whose legal documents have no body in
it, because the storefront 404s them — which is the one thing terms, a
privacy policy and a cookie policy exist to prevent. So a demo store
that serves `en` needs these before `available_locales` can include it.

They are the platform's own English documents (`page_config.legal_texts`),
the text the admin offers a merchant for an English translation, with a
section saying the store is a demonstration in front of the terms and the
privacy policy. Their generated blocks are filled in when the page is read
(`page_config.legal_disclosures`), as on every store.

Two substitutions, the same two the platform module takes, resolved
once at seed time against the tenant being seeded.
"""

from __future__ import annotations

import logging

from django.conf import settings

from page_config.content_pages import tenant_document_context
from page_config.legal_documents import (
    current_legal_revision,
    render_legal_document,
)
from page_config.legal_texts import COOKIES, PRIVACY, TERMS, TITLES
from page_config.models import ContentPage

logger = logging.getLogger(__name__)

#: What the demo store adds before the platform's English document: it is
#: a showcase, so nothing is sold and its shared account is public.
DEMO_NOTICES: dict[str, str] = {
    "terms": """<section id="demonstration"><h2>A demonstration store</h2>
<p>{store_name} is a DEMONSTRATION store. Nothing here is offered for
sale, no order placed on it will ever be dispatched, and no payment is
taken. It exists so that people evaluating the platform can see how a
real shop behaves.</p>
<p>The sign-in details of its demo account are published on the login
page and shared by everybody who visits, so please do not put anything
into it that you would not want a stranger to read.</p></section>
""",
    "privacy": """<section id="demonstration"><h2>A demonstration store</h2>
<p>{store_name} is a demonstration store. The accounts and orders on it
are fixtures, and the shared demo account is reset every night, so
anything entered into it is deleted rather than kept.</p></section>
""",
    "cookies": "",
}

DOCUMENTS: dict[str, dict[str, str]] = {
    slug: {
        "title": TITLES[slug]["en"],
        "body": DEMO_NOTICES[slug] + text["en"].lstrip("\n"),
    }
    for slug, text in (
        ("terms", TERMS),
        ("privacy", PRIVACY),
        ("cookies", COOKIES),
    )
}


def render(slug: str, *, site_host: str, store_name: str) -> str:
    """Substitute the tenant into the document.

    ``str.replace`` rather than ``str.format``, for the same reason the
    platform module gives: these are hand-authored HTML and a stray
    brace in future wording would make ``format`` raise.
    """
    body = DOCUMENTS[slug]["body"]
    return body.replace("{site_host}", site_host).replace(
        "{store_name}", store_name
    )


def seed_english_legal_documents() -> dict[str, int]:
    """Give the three legal documents this module's English body.

    The demo store is the platform's, so its English is restored to the
    current text on every run rather than kept once written: keeping it left
    the demo's English privacy policy without the server-log section added
    after it was first seeded. A run is
    ``manage.py seed_demo_store --schema demo``, by hand: the nightly reset
    (``devtools.tasks.reset_demo_store_task``) restores the demo's accounts
    alone, so after a change to the platform's legal texts the demo needs one. A re-run with the text already current
    is a no-op.

    Then the page is stamped with ``current_legal_revision`` when its other
    languages are the platform's current document too, the same test
    the legal-text rollout applies (``page_config`` 0032). Otherwise the
    admin keeps listing it for review.

    Call inside the tenant's ``schema_context``.
    """
    report: dict[str, int] = {}

    def bump(key: str) -> None:
        report[key] = report.get(key, 0) + 1

    site_host, store_name = tenant_document_context()

    for slug, document in DOCUMENTS.items():
        page = ContentPage.objects.filter(slug=slug).first()
        if page is None:
            logger.warning(
                "Legal document %s is missing from this schema", slug
            )
            bump("missing")
            continue

        body = render(slug, site_host=site_host, store_name=store_name)
        translation = page.translations.filter(language_code="en").first()
        if (
            translation is not None
            and (translation.body or "").strip() == body.strip()
            and translation.title == document["title"]
        ):
            bump("kept")
        else:
            page.set_current_language("en")
            page.title = document["title"]
            page.body = body
            page.save()
            bump("written")

        platform_body = render_legal_document(
            slug, site_host=site_host, store_name=store_name
        ).strip()
        others_current = all(
            (other.body or "").strip() == platform_body
            for other in page.translations.exclude(language_code="en")
        )
        if (
            others_current
            and page.translations.filter(
                language_code=settings.PARLER_DEFAULT_LANGUAGE_CODE
            ).exists()
            and page.legal_text_revision != current_legal_revision(slug)
        ):
            ContentPage.objects.filter(pk=page.pk).update(
                legal_text_revision=current_legal_revision(slug)
            )
            bump("stamped")

    return report
