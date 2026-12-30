"""The platform's legal boilerplate, as SEED data rather than markup.

Until 2026-09-17 these three documents lived as ~780 lines of Greek
legal text compiled into ``terms-of-use.vue``, ``privacy-policy.vue``
and ``cookies-policy.vue``, rendered as a FALLBACK whenever the tenant
had not published a ContentPage at the matching slug. That shape had
three problems, each of which had already shipped:

- The storefront carried one tenant's legal wording for every tenant,
  so a merchant could not correct a word of the document that binds
  THEM without a code change and a release.
- The fallback meant two rendering paths, and only the boilerplate one
  was ever exercised. The merchant path shipped with a duplicate ``h1``
  and a table of contents whose anchors pointed at ids that exist only
  in the boilerplate — live on tenant #2's ``/privacy-policy``.
- ``Tenant.available_locales`` makes the document per-tenant anyway, and
  a Vue ``<template>`` cannot be translated by the merchant.

So the text is seeded INTO each tenant's own ``ContentPage`` rows at
provisioning, and the routes render that one path. This module is the
source the seed reads — it is a starting document, never a runtime
fallback: once seeded, the row is the merchant's to edit, and nothing
here is consulted again.

``{site_host}`` and ``{store_name}`` are the only substitutions, mirroring
the ``siteHost`` / ``storeName`` bindings the Vue templates used. They are
resolved ONCE, at seed time, against the tenant being seeded. A tenant
that later changes its primary domain keeps the text it was given —
correct, because a domain change is a change to the document, and the
merchant edits it like any other content.
"""

from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field

from page_config.legal_texts import (
    COOKIES,
    PRIVACY,
    PRIVACY_BACKUPS_RETENTION,
    PRIVACY_CHECKOUT_REMINDERS,
    PRIVACY_COMPLAINTS,
    PRIVACY_CUSTOMER_MESSAGES,
    PRIVACY_EMAIL_LOG,
    PRIVACY_EMAIL_LOG_PURPOSE,
    PRIVACY_NEWSLETTER_CHOICE,
    PRIVACY_ORDER_ATTRIBUTION,
    PRIVACY_PAGE_FORMS,
    PRIVACY_QUIZ_REWARDS,
    PRIVACY_READING_STREAK,
    PRIVACY_SERVER_LOGS_SECTION,
    TERMS,
    TERMS_LEGAL_GUARANTEE,
    TERMS_YOUTUBE_VIDEOS,
    TITLES,
)

RETURN_POLICY_SLUG = "return-policy"
"""The return policy page. Its window and fees are also store settings
(``RETURN_WINDOW_DAYS``, ``RETURN_FEES``), which is what the storefront
gives Google, so the admin reminds whoever saves this page to keep the
two in step."""

TERMS_SLUG = "terms"
"""The terms of use: the one document an order is a contract under, which
the order confirmation sends with it (``order.confirmation_documents``)."""

LEGAL_ROUTE_BY_SLUG: dict[str, str] = {
    TERMS_SLUG: "/terms-of-use",
    "privacy": "/privacy-policy",
    "cookies": "/cookies-policy",
    RETURN_POLICY_SLUG: "/return-policy",
}
"""The canonical path a ContentPage slug is served at, when it has one.

Mirrors the storefront's ``LEGAL_ROUTE_BY_SLUG``. Every other slug is
served at ``/info/<slug>``, and ``/info/<one of these>`` permanently
redirects to the path here — so a navigation link built from a
ContentPage must resolve through this map or it would point the whole
footer at a 301.
"""

LEGAL_DOCUMENT_SLUGS: tuple[str, ...] = (TERMS_SLUG, "privacy", "cookies")
"""Slugs whose seeded body is a real document rather than a placeholder.

Kept in step with the storefront's ``LEGAL_ROUTE_SLUGS``, which maps the
same slugs to their dedicated routes.
"""

CHECKOUT_CONSENT_SLUGS: tuple[str, ...] = (TERMS_SLUG, "privacy")
"""The documents in force when an order is placed, whose version each
order records (``order.OrderLegalAcceptance``).

The storefront's checkout notice, above the order button, links both:
placing the order accepts the terms of use, and the privacy policy is the
information GDPR art. 13 requires at collection, recorded so the order
shows what its buyer was told. The agent checkouts link both. A page with
no published text in the order's language refuses the order.
"""


LEGAL_DOCUMENTS: dict[str, dict[str, str]] = {
    slug: {"title": TITLES[slug]["el"], "body": text["el"]}
    for slug, text in (
        (TERMS_SLUG, TERMS),
        ("privacy", PRIVACY),
        ("cookies", COOKIES),
    )
}
"""The documents the seed writes: the Greek text of ``legal_texts``, the
store's default language. The English text reaches a merchant through
the update review (``LEGAL_TEXT_UPDATES``)."""


@dataclass(frozen=True)
class LegalTextUpdate:
    """One change the platform made to a seeded legal document.

    A seeded document is the merchant's to edit, so a change to the
    platform text cannot simply be written over every tenant. Each change
    is recorded here with a revision number, and
    ``ContentPage.legal_text_revision`` says which revision a page is
    known to incorporate:

    - a page whose text is still the platform's is brought forward by a
      data migration and stamped with the new revision;
    - any other page (merchant-edited, or with a translation the
      platform never wrote) keeps its text and stays behind, and the
      admin shows its merchant ``sections`` to add, until they mark the
      update reviewed.

    ``sections`` maps a language code to the HTML the update adds, with
    the same ``{site_host}`` / ``{store_name}`` tokens the documents take.
    An update that ``replaces_document`` carries the whole new document
    instead: the merchant replaces their text with it, or brings theirs in
    line with it, and every earlier update to the slug is part of it.

    ``outdated`` maps a language code to the words a correction puts right:
    a page that still says them has not taken the update, whatever stands
    beside them.
    """

    revision: int
    slug: str
    sections: Mapping[str, str]
    replaces_document: bool = False
    outdated: Mapping[str, str] = field(default_factory=dict)


LEGAL_TEXT_UPDATES: tuple[LegalTextUpdate, ...] = (
    LegalTextUpdate(
        revision=1,
        slug="privacy",
        sections=PRIVACY_SERVER_LOGS_SECTION,
    ),
    # The 2026-12-18 compliance review (grooveshop-django-api#1131): each
    # document rewritten, with the store's facts as generated blocks
    # (``legal_disclosures``).
    LegalTextUpdate(
        revision=2, slug=TERMS_SLUG, sections=TERMS, replaces_document=True
    ),
    LegalTextUpdate(
        revision=3, slug="privacy", sections=PRIVACY, replaces_document=True
    ),
    LegalTextUpdate(
        revision=4, slug="cookies", sections=COOKIES, replaces_document=True
    ),
    # What deleted data leave in the off-site backups, and for how long
    # (grooveshop-django-api#1163).
    LegalTextUpdate(
        revision=5, slug="privacy", sections=PRIVACY_BACKUPS_RETENTION
    ),
    # The reminders to a shopper who left the checkout
    # (grooveshop-django-api#1092), the Authority's new address, the whole
    # condition for messages to customers without prior consent, how long the
    # log of the store's emails is kept and why, and what an order keeps of the
    # visit it came from. One place of the document each, as the admin tells
    # a merchant which of them a page already has.
    LegalTextUpdate(
        revision=6, slug="privacy", sections=PRIVACY_CHECKOUT_REMINDERS
    ),
    LegalTextUpdate(
        revision=7,
        slug="privacy",
        sections=PRIVACY_COMPLAINTS,
        outdated={
            "el": "Κηφισίας 1-3, 115 23",
            "en": "Kifisias 1-3, 115 23",
        },
    ),
    LegalTextUpdate(
        revision=8,
        slug="privacy",
        sections=PRIVACY_CUSTOMER_MESSAGES,
        outdated={
            "el": "της διεύθυνσής σας, και αυτό σε κάθε μήνυμα",
            "en": "use of your address, and this in every message",
        },
    ),
    LegalTextUpdate(revision=9, slug="privacy", sections=PRIVACY_EMAIL_LOG),
    LegalTextUpdate(
        revision=10, slug="privacy", sections=PRIVACY_EMAIL_LOG_PURPOSE
    ),
    LegalTextUpdate(
        revision=11, slug="privacy", sections=PRIVACY_ORDER_ATTRIBUTION
    ),
    # What YouTube asks of a site that shows its videos
    # (grooveshop-django-api#1265).
    LegalTextUpdate(
        revision=12, slug=TERMS_SLUG, sections=TERMS_YOUTUBE_VIDEOS
    ),
    # How long the legal guarantee lasts (grooveshop-django-api#1302).
    LegalTextUpdate(
        revision=13,
        slug=TERMS_SLUG,
        sections=TERMS_LEGAL_GUARANTEE,
        outdated={
            "el": "ισχύει η ευθύνη του πωλητή για έλλειψη συμμόρφωσης που "
            "προβλέπει ο νόμος",
            "en": "The seller's liability for a lack of conformity that the "
            "law provides applies to every product",
        },
    ),
    # What is kept of a Blog quiz that earned points
    # (grooveshop-django-api#1087).
    LegalTextUpdate(revision=14, slug="privacy", sections=PRIVACY_QUIZ_REWARDS),
    # That a newsletter may go to some of its subscribers, chosen by their
    # purchases (grooveshop-django-api#1247).
    LegalTextUpdate(
        revision=15, slug="privacy", sections=PRIVACY_NEWSLETTER_CHOICE
    ),
    # What is kept of an answer to a form of a page
    # (grooveshop-storefront-ui-node-nuxt#897).
    LegalTextUpdate(revision=16, slug="privacy", sections=PRIVACY_PAGE_FORMS),
    # Daily reading and the public comment badge (grooveshop-django-api#1091).
    # Revision 18 took 17's place: the same box, whose note says the section
    # also stays while reading records are kept (grooveshop-django-api#1538).
    LegalTextUpdate(
        revision=18, slug="privacy", sections=PRIVACY_READING_STREAK
    ),
)
"""Every platform change to a legal document, oldest first.

Adding one: change the document in ``legal_texts``, append an entry
with the next revision, and ship a data migration that rewrites and
stamps the pages still carrying the previous platform text (see
``src/page_config/migrations/0032_privacy_server_logs_section.py`` for
an added section, ``0042_legal_texts_compliance_review.py`` for a
rewrite and ``0045_privacy_checkout_reminders.py`` for changes inside the
document, in both languages). The migration locks the page's row
(``select_for_update``) before it reads the text, as a save in the admin
does: the two then wait for each other, and a form that shows the previous
text is refused (``page_config.forms.ContentPageForm``). A text that marks a
new generated block (``legal_disclosures.GENERATED_BLOCKS``) ships one
release after the block: the release still serving while the migration runs
shows a marker it does not know as it stands, note and all, and gives the
page another version than the new release's checkout asks for, which refuses
the order.
"""


def current_legal_revision(slug: str) -> int | None:
    """The revision a page of ``slug`` holding the platform's current text
    is at: the newest update to that slug, None for a slug the platform
    never updated.

    Revisions are numbered across every document, so the newest of all
    is no page's revision: a privacy policy is current at the privacy
    policy's newest update, whatever came to the cookie policy after it.
    Every writer of ``ContentPage.legal_text_revision`` stamps this value
    (the seed, the rollout migrations, the review action, the demo).
    """
    return max(
        (
            update.revision
            for update in LEGAL_TEXT_UPDATES
            if update.slug == slug
        ),
        default=None,
    )


def _is_part_of(update: LegalTextUpdate, document: LegalTextUpdate) -> bool:
    """Whether ``document``'s text already holds every section of
    ``update``, in every language ``update`` writes."""
    return all(
        html in document.sections.get(language, "")
        for language, html in update.sections.items()
    )


def pending_legal_updates(
    slug: str, revision: int | None
) -> list[LegalTextUpdate]:
    """The updates to ``slug`` a page at ``revision`` does not have yet.

    ``None`` is a page no rollout has stamped: seeded before revisions
    existed, or written by the merchant. It has every update to its slug
    pending, which is what makes an edited page surface rather than stay
    silently behind. An update that replaces the document holds the ones
    before it, so a page that lacks it is shown it, and what came after
    it that its text does not already hold: a replacement carries the
    document as it is now, so an update made to the document after the
    replacement was written is inside it, and offering that update too
    would show the merchant the same text twice.
    """
    reached = revision or 0
    pending = [
        update
        for update in LEGAL_TEXT_UPDATES
        if update.slug == slug and update.revision > reached
    ]
    replaced = [
        index
        for index, update in enumerate(pending)
        if update.replaces_document
    ]
    if not replaced:
        return pending
    replacement = pending[replaced[-1]]
    return [
        replacement,
        *(
            update
            for update in pending[replaced[-1] + 1 :]
            if not _is_part_of(update, replacement)
        ),
    ]


def render_legal_fragment(html: str, *, site_host: str, store_name: str) -> str:
    """Apply the tenant's two values to any document or section."""
    return html.replace("{site_host}", site_host).replace(
        "{store_name}", store_name
    )


def render_legal_document(slug: str, *, site_host: str, store_name: str) -> str:
    """Return the seeded body for ``slug`` with the tenant's values applied.

    ``str.replace`` rather than ``str.format``: the documents are HTML
    authored by hand and a stray brace in future wording would make
    ``format`` raise, which is a silly way to fail a tenant's
    provisioning.
    """
    return render_legal_fragment(
        LEGAL_DOCUMENTS[slug]["body"],
        site_host=site_host,
        store_name=store_name,
    )


def missing_legal_translations(
    coverage: Mapping[str, Collection[str]],
    locales: Iterable[str],
) -> list[tuple[str, str]]:
    """Which ``(slug, locale)`` pairs a store would serve without a text
    of their own, in another language's.

    ``coverage`` maps a slug to the locales whose translation carries a
    usable body; ``locales`` is the set the store intends to serve.

    Pure, so the rule is testable without a tenant schema. The reader
    that builds ``coverage`` lives in ``page_config.content_pages``.

    A legal route renders the tenant's ContentPage for the ACTIVE
    locale and, where it has no text, shows another language's (the
    store's default first; ``useLegalPage`` on the storefront). So
    enabling a locale without translating these documents publishes a
    store whose terms, privacy policy and cookie policy its visitors
    cannot read in their language and, without the terms or the privacy
    policy (``CHECKOUT_CONSENT_SLUGS``), whose checkout refuses every
    order in it (``OrderLegalAcceptanceService``). The cookie policy
    refuses no order.
    """
    return [
        (slug, locale)
        for slug in LEGAL_DOCUMENT_SLUGS
        for locale in locales
        if locale not in coverage.get(slug, frozenset())
    ]
