"""Demo-store dataset for non-production tenants.

``manage.py seed_demo_store --schema <schema>`` applies this: the data
every feature the platform ships needs in order to be *visible*. It
exists because ``scripts/staging-refresh.sh`` DROPS the staging
database and restores prod over it — anything created by hand in the
admin is gone on the next refresh, so demo data has to be code.

Scope and non-scope
-------------------
Everything here is content and configuration a merchant could enter
themselves. Nothing here supplies a third-party credential (ACS,
BoxNow, Meta, chat, OAuth): those are per-environment secrets and stay
out of version control.

Idempotent throughout — ``get_or_create``/``update_or_create`` keyed on
a natural key, so a second run is a no-op and a partial run resumes.
Rows this module owns are marked with the ``DEMO_MARKER`` prefix on
their natural key wherever the model has a free-text key, so a human
reading the admin can tell seeded demo rows from prod-cloned ones.

Deliberately NOT importing ``factory_boy``: it is a dev-only
dependency and is absent from the deployed image (verified — the
staging backend cannot ``import factory``). The Greek content is
hand-authored for the same reason the storefront only enables ``el``:
faker's English strings would make the demo store unreadable.
"""

from __future__ import annotations

import logging
import re
import secrets
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from django.utils import timezone
from djmoney.money import Money
from measurement.measures import Weight

from devtools.demo_blog import seed_blog as _seed_blog
from devtools.demo_catalogue import (
    CATEGORIES,
    PRODUCTS,
    VARIANT_GROUP_NAMES,
    arrival_days_ago,
    arrival_hour,
    specs_for,
    view_count,
)
from devtools.demo_media import (
    asset_bytes,
    ensure_asset,
    ensure_assets,
    media_path,
    storage_name,
)
from devtools.demo_price_history import (
    seed_price_history as _seed_price_history,
)
from devtools.demo_promotions import seed_promotions as _seed_promotions
from devtools.demo_reviews import seed_reviews as _seed_reviews

logger = logging.getLogger(__name__)

DEMO_MARKER = "demo"

# The opening of every body ``page_config.content_pages.DEFAULT_CONTENT_PAGES``
# seeds ("Προσθέστε εδώ …" — "add … here"). Used to tell an untouched
# placeholder from a body a merchant has actually written, so publishing
# never overwrites real content.
PLACEHOLDER_BODY_PREFIX = "<p>Προσθέστε εδώ"

# ── media ────────────────────────────────────────────────────────────
# The demo tenant's images come from ``devtools/demo_assets``, which is
# committed and built by ``manage.py build_demo_assets``. Until
# 2026-09-18 this was ten powerbank photographs mapped round-robin over
# the whole catalogue, so a USB-C cable's card showed a powerbank, and
# the files had to be copied onto the volume by hand. ``ensure_asset``
# writes them through ``default_storage``, which is tenant-scoped, so a
# seed in any environment produces its own media.


#: The local part of the demo store's own published mailbox. Paired
#: with the tenant's primary domain at seed time, never hardcoded whole
#: — the demo store is `demo.grooveshop.space` in production and
#: `demo-staging.grooveshop.space` on staging, and a store must not
#: publish another environment's address.
DEMO_MAILBOX = "hello"


def _demo_contact_email() -> str:
    """The demo store's OWN contact address.

    This used to resolve to ``settings.INFO_EMAIL`` — the platform
    operator's mailbox — on the reasoning that a demo's enquiries should
    reach a human. What it actually did was publish that mailbox, in
    plain text, in the footer and on the contact page of a store whose
    whole purpose is to be shown to strangers. On 2026-09-19 that was a
    personal address.

    A store's published identity should be the STORE's. So the demo
    publishes an address on its own domain, and
    ``core.mail.DemoRecipientSuppressingBackend`` drops mail addressed
    to it rather than letting it bounce against the platform's sending
    domain — which is the same thing it already does for the shared
    demo logins, and for the same reason.

    Nothing is lost: a prospect who wants to reach the operator does so
    through the platform site, not through the showcase's contact form.
    """
    from django.conf import settings

    from page_config.content_pages import tenant_document_context

    site_host, _store_name = tenant_document_context()
    host = site_host or getattr(settings, "APP_MAIN_HOST_NAME", "")
    return f"{DEMO_MAILBOX}@{host}" if host else ""


#: The sign-in pages' panel, from the design's login board: the audio
#: hero photograph and its line. The photo is the same committed asset
#: the audio hero slide uses, so no second file ships for it.
AUTH_PANEL_IMAGE = "hero-audio"
AUTH_PANEL_TAGLINE = {
    "el": "Ακουστικά που κάθονται σωστά.",
    "en": "Earbuds that actually fit.",
}


def _demo_auth_panel() -> dict[str, Any]:
    """The ``AUTH_PANEL`` value, with the photo copied into THIS schema.

    A callable like ``_demo_contact_email``: the stored path is
    ``media/<schema>/uploads/...``, which only exists once the asset is
    in this tenant's storage, so it cannot be a literal.
    """
    from django.conf import settings

    ensure_asset(AUTH_PANEL_IMAGE)
    default = settings.PARLER_DEFAULT_LANGUAGE_CODE
    return {
        "imageUrl": media_path(AUTH_PANEL_IMAGE),
        "tagline": AUTH_PANEL_TAGLINE[default],
        "i18n": {
            code: {"tagline": text}
            for code, text in AUTH_PANEL_TAGLINE.items()
            if code != default
        },
    }


# ── settings (extra_settings rows) ───────────────────────────────────
# Only rows whose CURRENT staging value leaves a shipped feature
# invisible or inert. Everything absent from this map is deliberately
# left alone — see the module docstring in the command for the three
# settings that must STAY off (MYDATA_ENABLED, ACS_DYNAMIC_PRICING_
# ENABLED, and the live-mode payment flags).
DEMO_SETTINGS: dict[str, Any] = {
    # A homepage section for this already exists in the layout; with the
    # flag off the slot renders an empty grid cell.
    "RECENTLY_VIEWED_ENABLED": True,
    # The B2B×promotions and B2B×loyalty interactions are the subtlest
    # pricing paths in the system and are untestable while these are
    # off (the coupon input is deliberately HIDDEN on a wholesale cart
    # when B2B_ALLOW_PROMOTIONS is false).
    "B2B_ALLOW_PROMOTIONS": True,
    "B2B_LOYALTY_ENABLED": True,
    # The store's OWN mailbox, on its own domain, resolved at seed time
    # — not the platform operator's, which this published in the footer
    # and on the contact page of a public showcase. Mail to it is
    # suppressed rather than delivered; see `_demo_contact_email`.
    "CONTACT_EMAIL": _demo_contact_email,
    # The sign-in pages' photo and line (the Volt design's ink panel).
    # Validated by tenant.validators.validate_auth_panel_setting.
    "AUTH_PANEL": _demo_auth_panel,
    # Feeds the business_hours section, the footer open/closed badge and
    # the LocalBusiness schema.org block. Shape is validated by
    # tenant.validators.validate_business_hours_setting — exactly
    # {timezone, schedule}, all seven day keys, null = closed.
    "BUSINESS_HOURS": {
        "timezone": "Europe/Athens",
        "schedule": {
            "mon": {"opens": "09:00", "closes": "17:00"},
            "tue": {"opens": "09:00", "closes": "17:00"},
            "wed": {"opens": "09:00", "closes": "17:00"},
            "thu": {"opens": "09:00", "closes": "20:00"},
            "fri": {"opens": "09:00", "closes": "20:00"},
            "sat": {"opens": "10:00", "closes": "15:00"},
            "sun": None,
        },
    },
    # Thessaloniki city centre: the store's location, which the
    # location_map section pins and the LocalBusiness geo block reports.
    "STORE_GEO_LAT": "40.6403",
    "STORE_GEO_LNG": "22.9439",
    # Every B2B invoice is structurally incomplete without these; the
    # myDATA readiness check reads the same block, and the storefront
    # publishes it in the footer (N. 4919/2022 art. 22 §3-4).
    #
    # The ΑΦΜ and the ΓΕΜΗ stay RESERVED placeholders — all nines, all
    # zeros — on purpose, and are not dressed up into plausible-looking
    # numbers. A well-formed twelve-digit ΓΕΜΗ belongs to somebody:
    # putting one on a public showcase would publish a real company's
    # registry entry under a fictional store's name. A number that
    # obviously reads as "unset" cannot.
    "INVOICE_SELLER_NAME": "GrooveShop Demo",
    "INVOICE_SELLER_LEGAL_FORM": "ΙΚΕ",
    "INVOICE_SELLER_VAT_ID": "999999999",
    "INVOICE_SELLER_TAX_OFFICE": "ΔΟΥ Θεσσαλονίκης",
    "INVOICE_SELLER_REGISTRATION_NUMBER": "000000000000",
    "INVOICE_SELLER_BUSINESS_ACTIVITY": "Λιανικό εμπόριο αξεσουάρ κινητής τηλεφωνίας",
    "INVOICE_SELLER_ADDRESS_LINE_1": "Τσιμισκή 100",
    "INVOICE_SELLER_ADDRESS_LINE_2": "3ος όροφος",
    "INVOICE_SELLER_CITY": "Θεσσαλονίκη",
    "INVOICE_SELLER_POSTAL_CODE": "54622",
    "INVOICE_SELLER_COUNTRY": "GR",
    "INVOICE_SELLER_EMAIL": _demo_contact_email,
    # As a shopper reads it: the footer and the legal pages print the
    # value as stored.
    "INVOICE_SELLER_PHONE": "+30 2310 000000",
}

# ── brands ───────────────────────────────────────────────────────────
# Invented names on purpose: a demo catalogue that carries real
# trademarks reads as a real listing of someone else's goods.
BRANDS: tuple[str, ...] = ("Groove", "Voltra", "Kabelo", "Nexis")

#: The English name of every attribute axis the catalogue uses. Here
#: rather than on each row: an axis is named once and used by forty
#: products.
ATTRIBUTE_NAMES_EN: dict[str, str] = {
    "Χρώμα": "Colour",
    "Μήκος": "Length",
    "Χωρητικότητα": "Capacity",
    "Ισχύς": "Power",
    "Υλικό": "Material",
    "Σκληρότητα": "Hardness",
    "Τεμάχια": "Pieces",
    "Αυτονομία": "Battery life",
    "Τοποθέτηση": "Mounting",
    "Ύψος": "Height",
    "Εγγύηση": "Warranty",
    "Βύσμα": "Connector",
    "Μέγιστη ισχύς": "Max power",
    "Ταχύτητα δεδομένων": "Data speed",
    "Θύρες": "Ports",
    "Τεχνολογία": "Technology",
    "Πρωτόκολλο": "Protocol",
    "Ένδειξη μπαταρίας": "Charge indicator",
    "Πρότυπο": "Standard",
    "Είσοδος": "Input",
    "Συμβατότητα": "Compatibility",
    "Μαγνήτης": "Magnet",
    "Προστασία πτώσης": "Drop protection",
    "Πάχος": "Thickness",
    "Επίστρωση": "Coating",
    "Bluetooth": "Bluetooth",
    "Ακύρωση θορύβου": "Noise cancelling",
    "Αντοχή στο νερό": "Water resistance",
    "Ισχύς ήχου": "Sound power",
    "Περιστροφή": "Rotation",
    "Ρύθμιση γωνίας": "Angle adjustment",
    "Αντιολισθητική βάση": "Non-slip base",
}


PRODUCT_BLURB = (
    "<p>{blurb}</p>"
    "<ul><li>Συμβατό με όλες τις σύγχρονες συσκευές</li>"
    "<li>Ανθεκτικά υλικά</li>"
    "<li>Εγγύηση 2 ετών</li></ul>"
)

PRODUCT_BLURB_EN = (
    "<p>{blurb}</p>"
    "<ul><li>Works with every current device</li>"
    "<li>Materials that last</li>"
    "<li>Two-year warranty</li></ul>"
)


# ── tags ─────────────────────────────────────────────────────────────
# Labels double as the natural key (Tag has no slug field). Order here
# is the display order; sort_order itself is assigned by SortableModel.
TAGS: tuple[str, ...] = (
    "Νέο",
    "Προσφορά",
    "Δώρο",
    "Ταξίδι",
    "Γραφείο",
    "Gaming",
    "USB-C",
    "Ασύρματο",
)

# tag label -> product slug fragments it applies to
TAG_PRODUCT_RULES: dict[str, tuple[str, ...]] = {
    "USB-C": ("demo-cable-usbc",),
    "Ασύρματο": (
        "demo-charger-wireless",
        "demo-charger-magsafe",
        "demo-earbuds",
        "demo-speaker",
        "demo-headphones",
    ),
    "Gaming": ("demo-cable-usbc-90deg",),
    "Ταξίδι": (
        "demo-cable-usbc-20cm",
        "demo-charger-car",
        "demo-case-waterproof",
        "demo-speaker-party",
    ),
    "Γραφείο": (
        "demo-wireless-stand",
        "demo-charger-gan-65w",
        "demo-speaker-wood",
    ),
    "Προσφορά": (
        "demo-cable-usbc-braided-black",
        "demo-charger-gan-45w",
        "demo-case-clear-magnetic",
    ),
    "Νέο": (
        "demo-earbuds-black",
        "demo-charger-gan-65w",
        "demo-charger-gan-100w",
        "demo-powerbank-26k",
        "demo-glass-privacy",
    ),
}

# ── feedback ─────────────────────────────────────────────────────────
# rating is 1..5 here (MinValueValidator(1)/MaxValueValidator(5)) —
# a different scale from ProductReview.rate above.
FEEDBACK: tuple[tuple[str, str, str, int, str], ...] = (
    (
        "Γιώργος Π.",
        "demo-shopper-1@staging.invalid",
        "general",
        5,
        "Πολύ καλή εμπειρία, θα ξαναπαραγγείλω.",
    ),
    (
        "Μαρία Κ.",
        "demo-shopper-2@staging.invalid",
        "website",
        4,
        "Το site είναι γρήγορο, αλλά θα ήθελα περισσότερα φίλτρα στην αναζήτηση.",
    ),
    (
        "",
        "",
        "products",
        5,
        "Μεγάλη ποικιλία σε καλώδια, βρήκα αυτό που έψαχνα.",
    ),
    (
        "Νίκος Α.",
        "demo-shopper-3@staging.invalid",
        "delivery",
        3,
        "Η παράδοση άργησε μία μέρα από την εκτίμηση.",
    ),
    (
        "Ελένη Δ.",
        "demo-shopper-4@staging.invalid",
        "support",
        5,
        "Απάντησαν στο email μου μέσα σε δύο ώρες.",
    ),
    ("", "", "other", 2, "Θα ήθελα να δέχεστε και πληρωμή με δόσεις."),
    (
        "Δημήτρης Σ.",
        "demo-shopper-5@staging.invalid",
        "website",
        5,
        "Το checkout είναι από τα πιο απλά που έχω δει.",
    ),
    (
        "Σοφία Μ.",
        "demo-shopper-6@staging.invalid",
        "delivery",
        4,
        "Καλή συσκευασία, έφτασε χωρίς φθορές.",
    ),
)

# ── B2B ──────────────────────────────────────────────────────────────
# A second group so group-level fallback pricing and item-level
# override are both exercised, plus the two missing profile statuses
# (REJECTED / SUSPENDED) so the approval workflow has every state.
CUSTOMER_GROUPS: tuple[tuple[str, str, str], ...] = (
    ("Staging Retail Partners", "10.00", "150.00"),
)

# (email, company, vat_id, status, group_name | None)
BUSINESS_PROFILES: tuple[tuple[str, str, str, str, str | None], ...] = (
    (
        "demo-b2b-rejected@staging.invalid",
        "Demo Rejected AE",
        "094014201",
        "REJECTED",
        None,
    ),
    (
        "demo-b2b-suspended@staging.invalid",
        "Demo Suspended OE",
        "997671770",
        "SUSPENDED",
        "Staging Retail Partners",
    ),
    (
        "demo-b2b-partner@staging.invalid",
        "Demo Retail Partner IKE",
        "998027677",
        "APPROVED",
        "Staging Retail Partners",
    ),
)

# Net wholesale prices: enough rows that a wholesale cart is priced
# from the price list rather than the group discount for most lines,
# while a few products deliberately fall through to the group %.
PRICE_LIST_NET: dict[str, str] = {
    "demo-cable-usbc-1m-black": "3.20",
    "demo-cable-usbc-2m-black": "4.40",
    "demo-cable-usbc-1m-white": "3.20",
    "demo-cable-usbc-braided-black": "5.50",
    "demo-cable-usbc-20cm": "2.10",
    "demo-charger-20w-white": "8.10",
    "demo-charger-gan-45w": "18.90",
    "demo-charger-gan-65w": "25.40",
    "demo-case-clear": "4.60",
    "demo-glass-2pack": "3.10",
    "demo-earbuds-white": "21.00",
    "demo-speaker-mini-grey": "13.50",
}


def acp_token() -> str:
    """A fresh ACP bearer token.

    Empty ``Tenant.acp_bearer_token`` means "ACP disabled for this
    tenant" in the gateway, so the five-endpoint checkout-session
    lifecycle 401s until one exists.
    """
    return f"acp_{DEMO_MARKER}_{secrets.token_urlsafe(32)}"


# ── content pages ────────────────────────────────────────────────────
# ``about`` stays unpublished: `/about` is a page-builder page that
# already carries real content, so publishing the ContentPage of the
# same name puts two indexable copies of it on the site, and the
# footer's LEGAL_PAGE_SLUGS dedup does not cover that slug.
#
# ``terms``, ``privacy`` and ``cookies`` are published at provisioning
# with the platform's own text, so they are not listed here; their
# English bodies come from ``demo_legal``.
#
# ``return-policy`` IS listed, and that is a correction rather than an
# addition: provisioning seeds it as an unpublished prompt for the
# merchant, and on a store with no merchant that left `/return-policy`
# answering 404 with the footer and the FAQ both linking to it.
CONTENT_PAGES: dict[str, dict[str, Any]] = {
    # Provisioning seeds this one as an unpublished PROMPT ("add your
    # returns policy here"), because only a merchant can write it. On a
    # showcase that left a hole nobody would accept in a real shop: the
    # `/return-policy` route 404'd, the footer column that promises four
    # links rendered three (a navigation target that resolves to
    # nothing is dropped), and the FAQ's own link to it was broken — in
    # both locales. A demo store has no merchant, so the seed writes it.
    "return-policy": {
        "title": "Πολιτική Επιστροφών",
        "seo_title": "Πολιτική Επιστροφών",
        "seo_description": "Δικαίωμα υπαναχώρησης 14 ημερών, διαδικασία επιστροφής και επιστροφή χρημάτων.",
        "body": (
            "<h2>Δικαίωμα υπαναχώρησης</h2>"
            "<p>Έχεις 14 ημερολογιακές ημέρες από την παραλαβή για να "
            "επιστρέψεις ένα προϊόν χωρίς να μας πεις τον λόγο. Η προθεσμία "
            "μετριέται από την ημέρα που το παρέλαβες εσύ ή κάποιος που "
            "όρισες.</p>"
            "<h2>Σε τι κατάσταση</h2>"
            "<p>Στην αρχική του συσκευασία, με όλα τα παρελκόμενα και χωρίς "
            "φθορές από χρήση πέρα από όση χρειάστηκε για να το δοκιμάσεις.</p>"
            "<h2>Πώς γίνεται</h2>"
            '<p>Στείλε μας μήνυμα από τη <a href="/contact">σελίδα '
            "επικοινωνίας</a> με τον αριθμό της παραγγελίας. Σου στέλνουμε "
            "voucher επιστροφής και οδηγίες — δεν χρειάζεται να πληρώσεις "
            "εσύ τα μεταφορικά της επιστροφής.</p>"
            "<h2>Επιστροφή χρημάτων</h2>"
            "<p>Μόλις παραλάβουμε και ελέγξουμε το προϊόν, σου επιστρέφουμε "
            "το ποσό με τον ίδιο τρόπο πληρωμής, το αργότερο σε 14 ημέρες.</p>"
            "<h2>Ελαττωματικό προϊόν</h2>"
            "<p>Η νόμιμη εγγύηση συμμόρφωσης ισχύει για δύο χρόνια και είναι "
            "ανεξάρτητη από το παραπάνω δικαίωμα υπαναχώρησης.</p>"
        ),
        "title_en": "Return Policy",
        "seo_title_en": "Return Policy",
        "seo_description_en": (
            "14-day right of withdrawal, how to return an item and how "
            "the refund is made."
        ),
        "body_en": (
            "<h2>Right of withdrawal</h2>"
            "<p>You have 14 calendar days from delivery to return an item "
            "without giving us a reason. The clock starts the day you, or "
            "someone you nominated, took delivery.</p>"
            "<h2>In what condition</h2>"
            "<p>In its original packaging, with every accessory, and no wear "
            "beyond what it took to try it out.</p>"
            "<h2>How it works</h2>"
            '<p>Message us from the <a href="/contact">contact page</a> with '
            "your order number. We send you a return voucher and "
            "instructions &mdash; the return shipping is not yours to "
            "pay.</p>"
            "<h2>Refunds</h2>"
            "<p>Once the item reaches us and has been checked, we refund you "
            "by the same payment method, within 14 days at the latest.</p>"
            "<h2>Faulty goods</h2>"
            "<p>The statutory two-year guarantee of conformity applies and is "
            "independent of the right of withdrawal above.</p>"
        ),
    },
    "faq": {
        "title": "Συχνές Ερωτήσεις",
        "seo_title": "Συχνές Ερωτήσεις",
        "seo_description": "Απαντήσεις για αποστολές, επιστροφές, πληρωμές και τιμολόγηση.",
        "body": (
            "<h2>Παραγγελίες</h2>"
            "<p><strong>Πόσο γρήγορα φεύγει η παραγγελία μου;</strong><br>"
            "Ό,τι μπαίνει μέχρι τις 14:00 εργάσιμη μέρα φεύγει την ίδια μέρα.</p>"
            "<p><strong>Μπορώ να αλλάξω την παραγγελία μου;</strong><br>"
            "Όσο η κατάσταση είναι «Σε επεξεργασία», στείλε μας email και την τροποποιούμε.</p>"
            "<h2>Αποστολή</h2>"
            "<p><strong>Πόσο κοστίζει;</strong><br>"
            "2,99€ με ACS (κατ' οίκον ή Smartpoint) και 1,99€ με BoxNow locker. "
            "Δωρεάν για παραγγελίες πάνω από 50€.</p>"
            "<p><strong>Πληρώνω με αντικαταβολή;</strong><br>"
            "Ναι, με επιπλέον χρέωση 1,99€. Δωρεάν πάνω από 50€.</p>"
            "<h2>Επιστροφές</h2>"
            "<p><strong>Πόσο χρόνο έχω;</strong><br>"
            "14 ημέρες από την παραλαβή, στην αρχική συσκευασία. "
            'Δες την <a href="/return-policy">πολιτική επιστροφών</a>.</p>'
            "<h2>Τιμολόγηση</h2>"
            "<p><strong>Εκδίδετε τιμολόγιο;</strong><br>"
            "Ναι. Συμπλήρωσε ΑΦΜ και στοιχεία εταιρείας στο checkout.</p>"
            "<p><strong>Έχετε τιμές χονδρικής;</strong><br>"
            "Ναι, μέσα από το πρόγραμμα χονδρικής. Κάνε αίτηση από τον λογαριασμό σου.</p>"
        ),
        "title_en": "Frequently Asked Questions",
        "seo_title_en": "Frequently Asked Questions",
        "seo_description_en": (
            "Answers on shipping, returns, payments and invoicing."
        ),
        "body_en": (
            "<h2>Orders</h2>"
            "<p><strong>How quickly does my order leave?</strong><br>"
            "Anything placed before 14:00 on a working day ships the same day.</p>"
            "<p><strong>Can I change my order?</strong><br>"
            "While it still reads &laquo;Processing&raquo;, email us and we will amend it.</p>"
            "<h2>Shipping</h2>"
            "<p><strong>What does it cost?</strong><br>"
            "&euro;2.99 with ACS (to your door or to a Smartpoint) and &euro;1.99 to a "
            "BoxNow locker. Free on orders over &euro;50.</p>"
            "<p><strong>Can I pay cash on delivery?</strong><br>"
            "Yes, for an extra &euro;1.99. Free over &euro;50.</p>"
            "<h2>Returns</h2>"
            "<p><strong>How long do I have?</strong><br>"
            "14 days from delivery, in the original packaging. See the "
            '<a href="/return-policy">return policy</a>.</p>'
            "<h2>Invoicing</h2>"
            "<p><strong>Do you issue invoices?</strong><br>"
            "Yes. Enter your VAT number and company details at checkout.</p>"
            "<p><strong>Do you have wholesale prices?</strong><br>"
            "Yes, through the wholesale programme. Apply from your account.</p>"
        ),
    },
    "shipping-info": {
        "title": "Πληροφορίες Αποστολής",
        "seo_title": "Πληροφορίες Αποστολής",
        "seo_description": "Τρόποι αποστολής, κόστος, χρόνοι παράδοσης και παρακολούθηση παραγγελίας.",
        "body": (
            "<h2>Τρόποι αποστολής</h2>"
            "<ul>"
            "<li><strong>ACS κατ' οίκον</strong> — 2,99€, παράδοση σε 1-3 εργάσιμες.</li>"
            "<li><strong>ACS Smartpoint</strong> — 2,99€, παραλαβή από σημείο της επιλογής σου.</li>"
            "<li><strong>BoxNow locker</strong> — 1,99€, παραλαβή 24/7.</li>"
            "</ul>"
            "<p>Δωρεάν αποστολή για παραγγελίες πάνω από 50€, με κάθε τρόπο.</p>"
            "<h2>Χρόνοι παράδοσης</h2>"
            "<p>Θεσσαλονίκη και Αθήνα: 1 εργάσιμη. Υπόλοιπη ηπειρωτική Ελλάδα: 1-2 εργάσιμες. "
            "Νησιά και δυσπρόσιτες περιοχές: 2-4 εργάσιμες.</p>"
            "<h2>Παρακολούθηση</h2>"
            "<p>Μόλις φύγει η παραγγελία λαμβάνεις email με τον κωδικό αποστολής. "
            "Μπορείς να τον δεις και στις "
            '<a href="/account/orders">παραγγελίες σου</a>.</p>'
            "<h2>Αντικαταβολή</h2>"
            "<p>Διαθέσιμη με ACS, με επιπλέον χρέωση 1,99€ (δωρεάν πάνω από 50€). "
            "Δεν συνδυάζεται με παραλαβή από BoxNow locker.</p>"
        ),
        "title_en": "Shipping Information",
        "seo_title_en": "Shipping Information",
        "seo_description_en": (
            "Shipping methods, costs, delivery times and order tracking."
        ),
        "body_en": (
            "<h2>Shipping methods</h2>"
            "<ul>"
            "<li><strong>ACS to your door</strong> &mdash; &euro;2.99, delivered in 1-3 working days.</li>"
            "<li><strong>ACS Smartpoint</strong> &mdash; &euro;2.99, collect from a point you choose.</li>"
            "<li><strong>BoxNow locker</strong> &mdash; &euro;1.99, collect 24/7.</li>"
            "</ul>"
            "<p>Free shipping on orders over &euro;50, by any method.</p>"
            "<h2>Delivery times</h2>"
            "<p>Thessaloniki and Athens: 1 working day. The rest of mainland Greece: "
            "1-2 working days. Islands and remote areas: 2-4 working days.</p>"
            "<h2>Tracking</h2>"
            "<p>As soon as your order leaves you get an email with the tracking code. "
            "You can also find it in "
            '<a href="/account/orders">your orders</a>.</p>'
            "<h2>Cash on delivery</h2>"
            "<p>Available with ACS, for an extra &euro;1.99 (free over &euro;50). "
            "Not available with BoxNow locker collection.</p>"
        ),
    },
    # The agent-commerce story, and the demo store's sharpest
    # differentiator: this platform is addressable by an AI agent, not
    # just by a browser. The footer's "AI-ready" trust badge points
    # here when the tenant has agent commerce on.
    "ai-ready": {
        # Not provisioned with the store — this seeder is its only
        # author, so it is created rather than reported missing.
        "create_if_missing": True,
        "title": "Έτοιμο για AI agents",
        "seo_title": "Έτοιμο για AI agents",
        "seo_description": (
            "Πώς ένας AI agent μπορεί να βρει, να ρωτήσει και να "
            "παραγγείλει από αυτό το κατάστημα."
        ),
        "body": (
            "<p>Αυτό το κατάστημα δεν απαντά μόνο σε ανθρώπους με "
            "browser. Απαντά και σε AI agents, με ανοιχτά πρωτόκολλα "
            "και χωρίς κλειστό API.</p>"
            "<h2>Τι σημαίνει πρακτικά</h2>"
            "<ul>"
            "<li><strong>MCP</strong> — ένας agent συνδέεται στο "
            "κατάστημα και χρησιμοποιεί εργαλεία: αναζήτηση "
            "προϊόντων, διαθεσιμότητα, καλάθι.</li>"
            "<li><strong>UCP &amp; ACP</strong> — ο agent ολοκληρώνει "
            "παραγγελία με εξουσιοδότηση του χρήστη, χωρίς να "
            "χειρίζεται ο ίδιος τα στοιχεία πληρωμής.</li>"
            "<li><strong>llms.txt</strong> — κάθε σελίδα διατίθεται "
            "και σε καθαρό κείμενο, ώστε ο agent να διαβάζει το "
            "περιεχόμενο και όχι τη διάταξη.</li>"
            "<li><strong>Feeds καταλόγου</strong> — το κατάστημα "
            "εκθέτει τον κατάλογό του σε μορφή που διαβάζεται "
            "μηχανικά.</li>"
            "</ul>"
            "<h2>Γιατί έχει σημασία</h2>"
            "<p>Όταν κάποιος ζητήσει από έναν agent «βρες μου ένα "
            "καλώδιο USB-C δύο μέτρων», το κατάστημα που μπορεί να "
            "απαντήσει είναι αυτό που θα προταθεί.</p>"
        ),
        "title_en": "AI-agent ready",
        "seo_title_en": "AI-agent ready",
        "seo_description_en": (
            "How an AI agent can find, ask about and order from this store."
        ),
        "body_en": (
            "<p>This store does not only answer people with a browser. "
            "It answers AI agents too, over open protocols and without "
            "a closed API.</p>"
            "<h2>What that means in practice</h2>"
            "<ul>"
            "<li><strong>MCP</strong> — an agent connects to the store "
            "and uses tools: product search, availability, cart.</li>"
            "<li><strong>UCP &amp; ACP</strong> — the agent completes "
            "an order on the customer's authorisation, without "
            "handling their payment details itself.</li>"
            "<li><strong>llms.txt</strong> — every page is available "
            "as plain text, so an agent reads the content rather than "
            "the layout.</li>"
            "<li><strong>Catalogue feeds</strong> — the store exposes "
            "its catalogue in a machine-readable form.</li>"
            "</ul>"
            "<h2>Why it matters</h2>"
            '<p>When someone asks an agent for "a two-metre USB-C '
            'cable", the store that can answer is the store that gets '
            "recommended.</p>"
        ),
    },
}


# ═════════════════════════════════════════════════════════════════════
# Seeding
# ═════════════════════════════════════════════════════════════════════
#
# Every function below is idempotent and must be called inside the
# target tenant's schema (``django_tenants.utils.schema_context``) —
# except ``ensure_acp_token``, which writes a ``Tenant`` row in the
# public schema.
#
# Each returns a ``{action: count}`` dict so the command can report
# what it actually changed rather than claiming success.


def _bump(report: dict[str, int], key: str, amount: int = 1) -> None:
    report[key] = report.get(key, 0) + amount


def _translate(instance, language_code: str = "el", **fields) -> None:
    """Set translated fields for ``language_code``.

    Works for both parler shapes in this codebase — inline
    ``TranslatedFields`` (ProductCategory, Tag, ProductReview) and an
    explicit ``TranslatedFieldsModel`` (Product) — because the public
    parler API is the same for both.
    """
    instance.set_current_language(language_code)
    for name, value in fields.items():
        setattr(instance, name, value)


def _write_seo(
    instance,
    seo: dict[str, tuple[str, str]],
    report: dict[str, int],
) -> None:
    """Write a translated SEO title and description per language.

    ``seo`` maps a language code to ``(title, description)``. A language
    whose translation already carries either value is left alone — an
    operator's own SEO is never overwritten, and a re-run is a no-op.
    The translation row is created when the language has none yet.
    """
    from django.conf import settings

    for language, (title, description) in seo.items():
        existing = instance.translations.filter(language_code=language).first()
        if existing is not None and (
            existing.seo_title or existing.seo_description
        ):
            _bump(report, "seo_kept")
            continue
        instance.set_current_language(language)
        instance.seo_title = title[:70]
        instance.seo_description = description[:300]
        instance.save()
        _bump(report, "seo_written")
    instance.set_current_language(settings.PARLER_DEFAULT_LANGUAGE_CODE)


def seed_settings() -> dict[str, int]:
    """Apply ``DEMO_SETTINGS`` to the tenant's extra_settings rows.

    Writes through ``Setting.validate()`` (the configured per-row
    validator) before saving: ``save()`` never calls ``clean()``, so a
    bare ORM write would happily store a BUSINESS_HOURS payload the
    storefront's ``isBusinessHours`` then rejects at render time,
    leaving the section silently blank.

    Rows are never CREATED here. All 92 defaults are provisioned by
    ``Setting.set_defaults_from_settings()`` during tenant creation, so
    a missing row means the schema is under-provisioned — reported, not
    papered over with a guessed ``value_type``.
    """
    from extra_settings.models import Setting

    report: dict[str, int] = {}
    for name, value in DEMO_SETTINGS.items():
        if callable(value):
            value = value()
        try:
            setting = Setting.objects.get(name=name)
        except Setting.DoesNotExist:
            logger.warning("Setting row %s is missing from this schema", name)
            _bump(report, "missing")
            continue
        if setting.value == value:
            _bump(report, "unchanged")
            continue
        setting.value = value
        setting.validate()
        setting.save()
        _bump(report, "updated")
    return report


def seed_brands() -> dict[str, int]:
    """Create the brand registry and assign a brand to every product.

    ``Brand``'s only consumer is the catalog feeds' ``g:brand``, which
    falls back to the store name when a product has none — so with zero
    rows the brand path is never exercised.
    """
    from product.models import Brand, Product

    report: dict[str, int] = {}
    brands: dict[str, Brand] = {}
    for name in BRANDS:
        brand, created = Brand.objects.get_or_create(name=name)
        brands[name] = brand
        _bump(report, "created" if created else "unchanged")

    # Prod-cloned products carry no brand; give them the house brand so
    # the feed's non-fallback branch is covered for them too.
    house = brands["Groove"]
    for product in Product.objects.filter(brand__isnull=True):
        product.brand = house
        product.save(update_fields=["brand"])
        _bump(report, "assigned_existing")
    return report


def seed_categories() -> dict[str, int]:
    """Create the demo category tree, in both languages.

    NEW roots, deliberately — the board's four, side by side: the
    prod-cloned roots stay flat rather than being reparented, because
    mutating cloned production rows to manufacture tree depth is not
    worth the cosmetic gain.

    An existing demo row is UPDATED rather than skipped. The names and
    the copy are what a re-run is for, and a seed that skipped what it
    found could never fix a translation.
    """
    from product.models import ProductCategory

    report: dict[str, int] = {}
    by_slug: dict[str, ProductCategory] = {}
    # CATEGORIES is ordered parents-first so MPTT never sees an unsaved
    # parent.
    for row in CATEGORIES:
        category = ProductCategory.objects.filter(slug=row.slug).first()
        created = category is None
        if created:
            category = ProductCategory(slug=row.slug)

        category.active = True
        category.parent = by_slug.get(row.parent) if row.parent else None
        _translate(
            category,
            "el",
            name=row.name_el,
            description=f"<p>{row.description_el}</p>",
        )
        _translate(
            category,
            "en",
            name=row.name_en,
            description=f"<p>{row.description_en}</p>",
        )
        category.save()
        by_slug[row.slug] = category
        _bump(report, "created" if created else "updated")

    # A ``demo-`` category the tree no longer lists goes, for the same
    # reason its products are retired: without this the previous tree's
    # categories stayed live beside the new one, so the storefront's
    # categories band offered "Chargers & Cables" next to the "Charging"
    # that replaced it, each with its own image, and the one-umbrella
    # tree's "Phone Accessories" root stayed above the four roots that
    # replaced it.
    #
    # DELETED when nothing points at it, DEACTIVATED when products do:
    # a retired product keeps its category, and a demo store that loses
    # its order history is a worse demo. Deepest first, so a parent is
    # childless by the time it is looked at; each row is re-read because
    # every delete shifts the MPTT bounds of the rest.
    stale_ids = list(
        ProductCategory.objects.filter(slug__startswith=f"{DEMO_MARKER}-")
        .exclude(slug__in=[row.slug for row in CATEGORIES])
        .order_by("-level", "-id")
        .values_list("id", flat=True)
    )
    for category_id in stale_ids:
        category = ProductCategory.objects.get(id=category_id)
        if category.products.exists() or category.get_children().exists():
            if category.active:
                ProductCategory.objects.filter(id=category_id).update(
                    active=False
                )
                _bump(report, "retired")
        else:
            category.delete()
            _bump(report, "removed")

    return report


def seed_category_images() -> dict[str, int]:
    """Give every demo category its own MAIN image, and a BANNER where
    the dataset names one.

    The categories band and the category cards render
    ``mainImagePath`` through ``ImgWithFallback``, so a category with
    no image shows the placeholder.
    """
    from product.enum.category import CategoryImageTypeEnum
    from product.models import ProductCategory, ProductCategoryImage

    report: dict[str, int] = {}
    for row in CATEGORIES:
        category = ProductCategory.objects.filter(slug=row.slug).first()
        if category is None:
            continue
        wanted = {CategoryImageTypeEnum.MAIN: row.image}
        if row.banner:
            wanted[CategoryImageTypeEnum.BANNER] = row.banner
        for image_type, key in wanted.items():
            name = ensure_asset(key)
            image, created = ProductCategoryImage.objects.get_or_create(
                category=category,
                image_type=image_type,
                defaults={"image": name, "active": True},
            )
            if created:
                _bump(report, "created")
            elif image.image != name:
                image.image = name
                image.active = True
                image.save(update_fields=["image", "active", "updated_at"])
                _bump(report, "updated")
            else:
                _bump(report, "unchanged")
    return report


def _attribute_value(
    attribute_name_el: str,
    attribute_name_en: str,
    value_el: str,
    value_en: str,
    cache: dict[tuple[str, str], Any] | None = None,
):
    """The AttributeValue for one (attribute, value) pair, both languages.

    Matched on the GREEK label, which is the store's authoring
    language. Parler has no unique constraint across translations, so
    looking a row up in "whatever language happens to be active" would
    create a second Colour attribute the first time the seed ran with
    English active.
    """
    from product.models import Attribute, AttributeValue

    key = (attribute_name_el, value_el)
    if cache is not None and key in cache:
        return cache[key]

    attribute = None
    for candidate in Attribute.objects.all():
        name = candidate.safe_translation_getter("name", language_code="el")
        if name == attribute_name_el:
            attribute = candidate
            break
    if attribute is None:
        attribute = Attribute(
            active=True,
            # Colour, Length, Capacity and Power are what a shopper
            # chooses BETWEEN; every other axis describes one product.
            is_variant=attribute_name_el
            in ("Χρώμα", "Μήκος", "Χωρητικότητα", "Ισχύς"),
        )
        _translate(attribute, "el", name=attribute_name_el)
        attribute.save()
    _ensure_english(attribute, name=attribute_name_en)

    for candidate in attribute.values.all():
        current = candidate.safe_translation_getter("value", language_code="el")
        if current == value_el:
            _ensure_english(candidate, value=value_en)
            if cache is not None:
                cache[key] = candidate
            return candidate

    value = AttributeValue(attribute=attribute, active=True)
    _translate(value, "el", value=value_el)
    value.save()
    _ensure_english(value, value=value_en)
    if cache is not None:
        cache[key] = value
    return value


def _ensure_english(instance, **fields) -> bool:
    """Write the English translation when it is absent or empty.

    English used to be written only on the path that CREATED the row,
    so an attribute or value that already existed — from a run before
    these English labels were in the dataset — kept only Greek forever.
    The PDP's variant selector on `/en` offered "Χρώμα: Μαύρο / Λευκό /
    Μέντα" to an English reader; measured on demo-staging 2026-09-21.

    Absent-or-empty rather than unconditional: a merchant who has
    written their own English keeps it, and a re-run is a no-op.
    """
    from django.conf import settings

    existing = instance.translations.filter(language_code="en").first()
    if existing is not None and all(
        (getattr(existing, name, "") or "").strip() for name in fields
    ):
        return False
    _translate(instance, "en", **fields)
    instance.save()
    # Back to the authoring language: the caller goes on reading Greek
    # off this instance, and parler keeps the active language on the
    # object rather than per call.
    instance.set_current_language(settings.PARLER_DEFAULT_LANGUAGE_CODE)
    return True


def _stamp_arrival(product, slug: str, today) -> bool:
    """Date the product's arrival and give it the views that age earns.

    A queryset ``update()``: ``created_at`` is ``auto_now_add`` and the
    model's history signal would otherwise record a save. The day is
    anchored to local midnight, so a second run on the same day writes
    the same values and reports nothing.
    """
    from product.models import Product

    created_at = today - timedelta(days=arrival_days_ago(slug))
    created_at += timedelta(hours=arrival_hour(slug))
    changed = (
        Product.objects.filter(pk=product.pk)
        .exclude(created_at=created_at, view_count=view_count(slug))
        .update(created_at=created_at, view_count=view_count(slug))
    )
    return bool(changed)


def seed_products() -> dict[str, int]:
    """Create the demo catalogue: rows, copy, photographs, attributes.

    Slugs and SKUs are explicit rather than generated, so a re-run
    matches the existing rows instead of appending a second copy with a
    numeric suffix.
    """
    from product.models import (
        Brand,
        Product,
        ProductAttribute,
        ProductCategory,
        ProductImage,
        ProductVariantGroup,
    )
    from vat.constants import STANDARD_VAT_RATE
    from vat.models import Vat

    report: dict[str, int] = {}
    # ``Vat.value`` is unique and the store's migrations seed the standard
    # row; a store without it fails here rather than seeding unrated products.
    vat = Vat.objects.get(value=STANDARD_VAT_RATE)

    categories = {c.slug: c for c in ProductCategory.objects.all()}
    brands = {b.name: b for b in Brand.objects.all()}
    prefix = f"{DEMO_MARKER}-"

    groups: dict[str, ProductVariantGroup] = {}
    value_cache: dict[tuple[str, str], Any] = {}
    today = timezone.localtime().replace(
        hour=0, minute=0, second=0, microsecond=0
    )

    def group_for(key: str) -> ProductVariantGroup:
        # Found by its public Greek name, so a re-seed reuses the group
        # instead of minting a new one per run; both languages are
        # rewritten every time so an edited name lands in place.
        if key not in groups:
            name_el, name_en = VARIANT_GROUP_NAMES[key]
            group = ProductVariantGroup.objects.filter(
                translations__language_code="el", translations__name=name_el
            ).first()
            if group is None:
                group = ProductVariantGroup(active=True)
            _translate(group, "el", name=name_el)
            group.save()
            _translate(group, "en", name=name_en)
            group.save()
            groups[key] = group
        return groups[key]

    # Written once per seed rather than once per product: several rows
    # share a photograph on purpose — a 1m and a 2m black cable ARE the
    # same object — and copying it four times would be four writes of
    # one file.
    ensure_assets(key for row in PRODUCTS for key in row.images)

    for index, row in enumerate(PRODUCTS):
        product = Product.objects.filter(slug=row.slug).first()
        created = product is None
        if created:
            product = Product(slug=row.slug)

        product.sku = f"{DEMO_MARKER.upper()}-{row.slug[len(prefix) :]}"[:100]
        product.category = categories.get(row.category)
        product.brand = brands.get(row.brand)
        product.price = Decimal(row.price)
        product.discount_percent = Decimal(row.discount)
        product.stock = row.stock
        product.active = True
        # The dataset is code: a demo product staff deleted comes back with
        # the rest, or the offers that target it stop the seed.
        product.is_deleted = False
        product.deleted_at = None
        product.vat = vat
        # A `Weight`, not a dict: the field is a MeasurementField and
        # hands the raw value to a FloatField. Never zero, either — a
        # zero weight is FALSY on the storefront and 422s the whole
        # checkout payload rather than the one field.
        product.weight = Weight(g=row.weight_g)
        # Exercises the price-drop alert opt-in on a subset rather than
        # everywhere, so both branches have rows.
        product.price_drop_alerts_enabled = index % 4 == 0
        # Cleared, not left alone, when a row has no group: a product taken
        # out of one would otherwise keep offering a selector of itself.
        product.variant_group = (
            group_for(row.variant_group) if row.variant_group else None
        )

        _translate(
            product,
            "el",
            name=row.name_el,
            description=PRODUCT_BLURB.format(blurb=row.blurb_el),
        )
        _translate(
            product,
            "en",
            name=row.name_en,
            description=PRODUCT_BLURB_EN.format(blurb=row.blurb_en),
        )
        product.save()

        # The photographs this product actually is. The first is main.
        wanted = [storage_name(key) for key in row.images]
        current = [image.image.name for image in product.images.order_by("id")]
        if current != wanted:
            product.images.all().delete()
            for position, name in enumerate(wanted):
                ProductImage.objects.create(
                    product=product, image=name, is_main=position == 0
                )

        wanted_values = []
        for attribute_el, (value_el, value_en) in specs_for(row).items():
            attribute_en = ATTRIBUTE_NAMES_EN.get(attribute_el, attribute_el)
            value = _attribute_value(
                attribute_el, attribute_en, value_el, value_en, value_cache
            )
            wanted_values.append(value)
            ProductAttribute.objects.get_or_create(
                product=product, attribute_value=value
            )
        # A spec this product no longer carries goes, or a corrected
        # value (a 20 W charger fixed to 30 W) would show both.
        product.product_attributes.exclude(
            attribute_value__in=wanted_values
        ).delete()

        _bump(report, "created" if created else "updated")
        if _stamp_arrival(product, row.slug, today):
            _bump(report, "arrivals_dated")

    # A ``demo-`` product the catalogue no longer lists is DEACTIVATED,
    # not deleted: order lines and reviews point at it, and a demo store
    # that loses its order history is a worse demo. Deactivating takes
    # it off the storefront, which is the whole ask — the previous
    # catalogue's rows stayed live beside the new one, still carrying
    # the powerbank photograph that started all this.
    stale = Product.objects.filter(
        slug__startswith=prefix, active=True
    ).exclude(slug__in=[row.slug for row in PRODUCTS])
    retired = stale.update(active=False, variant_group=None)
    if retired:
        _bump(report, "retired", retired)

    # Groups nothing points at any more: the ones earlier runs minted per
    # seed before `group_for` reused them, and any a catalogue change
    # emptied.
    _, deleted = ProductVariantGroup.objects.filter(
        variants__isnull=True
    ).delete()
    emptied = deleted.get(ProductVariantGroup._meta.label, 0)
    if emptied:
        _bump(report, "variant_groups_removed", emptied)

    return report


def seed_tags() -> dict[str, int]:
    """Create the tag vocabulary and attach it to products.

    Only products: ``TaggedItem`` serves its object as a product
    (``CONTENT_OBJECT_SERIALIZERS``), and a blog post has tags of its own
    (``BlogPost.tags``).

    ``ContentType`` is looked up by ``app_label``/``model`` rather than
    through ``get_for_model``: contenttypes is in BOTH SHARED_APPS and
    TENANT_APPS, so each schema has its own table, and the manager's
    process-wide cache can hand back another schema's row id.
    """
    from django.contrib.contenttypes.models import ContentType

    from product.models import Product
    from tag.models import Tag, TaggedItem

    report: dict[str, int] = {}
    tags: dict[str, Tag] = {}
    for label in TAGS:
        tag = Tag.objects.filter(translations__label=label).first()
        if tag is None:
            tag = Tag(active=True)
            _translate(tag, label=label)
            tag.save()
            _bump(report, "tags_created")
        else:
            _bump(report, "tags_unchanged")
        tags[label] = tag

    product_ct = ContentType.objects.get(app_label="product", model="product")
    for label, fragments in TAG_PRODUCT_RULES.items():
        tag = tags[label]
        for fragment in fragments:
            product_ids = Product.objects.filter(
                slug__startswith=fragment
            ).values_list("id", flat=True)
            for product_id in product_ids:
                _, created = TaggedItem.objects.get_or_create(
                    tag=tag, content_type=product_ct, object_id=product_id
                )
                _bump(report, "product_links" if created else "links_unchanged")
    return report


def seed_reviews() -> dict[str, int]:
    """The demo store's reviews — see ``src/devtools/demo_reviews.py``.

    Dozens of dedicated reviewer accounts with COMPLETED orders for what
    they review, so the reviews count as verified purchases.
    """
    return _seed_reviews()


def seed_feedback() -> dict[str, int]:
    """Create feedback submissions across every category and rating.

    ``FEEDBACK_ENABLED`` is on but the table is empty, so the admin
    review surface and the rating aggregate have nothing to show.
    """
    from contact.models import Feedback

    report: dict[str, int] = {}
    for name, email, category, rating, message in FEEDBACK:
        _, created = Feedback.objects.get_or_create(
            message=message,
            defaults={
                "name": name,
                "email": email,
                "category": category,
                "rating": rating,
            },
        )
        _bump(report, "created" if created else "unchanged")
    return report


def seed_b2b() -> dict[str, int]:
    """Populate the wholesale programme.

    Adds the second customer group (so group-level fallback pricing and
    item-level override are both reachable), price-list rows over most
    of the demo catalogue, and the two profile statuses the tenant was
    missing — REJECTED and SUSPENDED — so the approval workflow has
    every state represented.
    """
    from django.contrib.auth import get_user_model

    from b2b.models import BusinessProfile, CustomerGroup, PriceListItem
    from product.models import Product

    report: dict[str, int] = {}
    for name, discount, min_order in CUSTOMER_GROUPS:
        _, created = CustomerGroup.objects.get_or_create(
            name=name,
            defaults={
                "discount_percent": Decimal(discount),
                "min_order_value": Decimal(min_order),
                "is_active": True,
            },
        )
        _bump(report, "groups_created" if created else "groups_unchanged")

    groups = {g.name: g for g in CustomerGroup.objects.all()}
    user_model = get_user_model()
    for email, company, vat_id, status, group_name in BUSINESS_PROFILES:
        user, _ = user_model.objects.get_or_create(
            email=email, defaults={"is_active": True}
        )
        _, created = BusinessProfile.objects.get_or_create(
            user=user,
            defaults={
                "company_name": company,
                "vat_id": vat_id,
                "status": status,
                "customer_group": (
                    groups.get(group_name) if group_name else None
                ),
                "tax_office": "ΔΟΥ Θεσσαλονίκης",
                "activity": "Λιανικό εμπόριο",
                "billing_street": "Τσιμισκή",
                "billing_street_number": "100",
                "billing_city": "Θεσσαλονίκη",
                "billing_zipcode": "54622",
            },
        )
        _bump(report, "profiles_created" if created else "profiles_unchanged")

    # Price-list rows go on EVERY group: a wholesale cart resolves the
    # buyer's group first, so rows on one group only would leave the
    # other falling through to its flat discount for every line.
    products = {p.slug: p for p in Product.objects.all()}
    for group in groups.values():
        for slug, net_price in PRICE_LIST_NET.items():
            product = products.get(slug)
            if product is None:
                continue
            _, created = PriceListItem.objects.get_or_create(
                group=group,
                product=product,
                defaults={"net_price": Decimal(net_price)},
            )
            _bump(report, "items_created" if created else "items_unchanged")
    return report


_IMAGE_RE = re.compile(r"^\{\{image:([a-z0-9-]+)\}\}$")
_PRODUCT_RE = re.compile(r"^\{\{product:([a-z0-9-]+)\}\}$")

#: The demo store's pages: builder documents (``{key, document, i18n}``,
#: the shape of ``builder/seeds``), exported from production's demo store.
DEMO_PAGES = Path(__file__).resolve().parent / "demo_pages"
DEMO_PAGES_NOTE = "Demo content"

#: The alt text of each demo photograph the pages show, per language. In the
#: builder an image's alt belongs to the image in the media library, not to
#: the page that shows it, so it describes the photograph.
PAGE_IMAGE_ALT: dict[str, dict[str, str]] = {
    "hero-charging": {
        "el": "Χέρι κρατά κινητό συνδεδεμένο σε μαύρο power bank, πάνω σε "
        "γραφείο με γυαλιά",
        "en": "A hand holding a phone plugged into a black power bank on a "
        "desk beside a pair of glasses",
    },
    "hero-audio": {
        "el": "Λευκά ασύρματα ακουστικά στην ανοιχτή θήκη τους, πάνω σε "
        "ξύλινο δίσκο",
        "en": "White wireless earbuds in their open case on a wooden tray",
    },
    "hero-protection": {
        "el": "Θήκες κινητού σε ροζ, μέντα, ανοιχτό ροζ και γκρι πάνω σε "
        "λευκή επιφάνεια, δίπλα σε ένα ηλιοτρόπιο",
        "en": "Phone cases in pink, mint, pale pink and grey on a white "
        "surface beside a sunflower",
    },
    "organiser-cable": {
        "el": "Λευκό καλώδιο τυλιγμένο σε μαύρη θήκη οργάνωσης κάτω από "
        "γραφείο",
        "en": "A white cable coiled in a black organiser under a desk",
    },
    "blog-screen-protector": {
        "el": "Δύο χέρια κρατούν κινητό με κενή οθόνη",
        "en": "Two hands holding a phone with a blank screen",
    },
    "charger-travel": {
        "el": "Βρετανικό και ευρωπαϊκό βύσμα πρίζας, το ένα απέναντι στο άλλο",
        "en": "A British and a European plug facing each other",
    },
    "category-accessories": {
        "el": "Στοίβα από τυλιγμένα λευκά καλώδια USB-C, USB-A και Lightning",
        "en": "A stack of coiled white USB-C, USB-A and Lightning cables",
    },
}


def _resolve_placeholders(
    value, product_ids: dict[str, int], image_ids: dict[str, int]
):
    """Swap the placeholders of a demo page for this store's values.

    A setting that is exactly ``{{image:<key>}}`` becomes the id of that
    demo photograph in this store's media library, and one that is exactly
    ``{{product:<slug>}}`` that product's id here. Both differ per schema,
    and a literal id would bake one store's into another's data.
    """
    if isinstance(value, str):
        if match := _PRODUCT_RE.match(value):
            return product_ids[match.group(1)]
        if match := _IMAGE_RE.match(value):
            return image_ids[match.group(1)]
        return value
    if isinstance(value, list):
        return [
            _resolve_placeholders(item, product_ids, image_ids)
            for item in value
        ]
    if isinstance(value, dict):
        return {
            key: _resolve_placeholders(item, product_ids, image_ids)
            for key, item in value.items()
        }
    return value


def _placeholders(value, pattern: re.Pattern[str]) -> set[str]:
    """The names of every setting of *value* that is exactly one
    placeholder of *pattern*."""
    if isinstance(value, str):
        match = pattern.match(value)
        return {match.group(1)} if match else set()
    if isinstance(value, list):
        return set().union(*(_placeholders(item, pattern) for item in value))
    if isinstance(value, dict):
        return set().union(
            *(_placeholders(item, pattern) for item in value.values())
        )
    return set()


def _product_slugs(value) -> set[str]:
    return _placeholders(value, _PRODUCT_RE)


def _image_keys(value) -> set[str]:
    return _placeholders(value, _IMAGE_RE)


def _library_image(
    key: str,
    *,
    data: bytes | None = None,
    alt: dict[str, str] | None = None,
) -> int:
    """The id of demo photograph *key* in this store's media library, put
    there with its alt text (``PAGE_IMAGE_ALT``) the first time: the
    library knows a file it holds by its content."""
    from django.core.files.uploadedfile import SimpleUploadedFile

    from builder import media_services

    upload = SimpleUploadedFile(
        f"{key}.avif",
        asset_bytes(key) if data is None else data,
        content_type="image/avif",
    )
    return media_services.store_file(
        upload, alt=PAGE_IMAGE_ALT[key] if alt is None else alt
    ).asset.pk


def seed_pages() -> dict[str, int]:
    """Release the demo store's pages and menus through the page builder.

    ``builder.seeding.seed_with_content`` does the writing: one release,
    every document validated against the store's catalogue with its
    references, and NOTHING written on a store an editor has touched, so a
    re-run, or a run on a store restored from production, leaves its pages
    alone; such a store gets no library image either. The products a page
    names must exist (products seed first), and a missing one raises naming
    its slug. Every needed photograph and its alt text are read before any
    image is stored, so a missing asset or alt entry writes nothing.
    """
    from builder import seeding
    from product.models import Product

    seeds = seeding.load_seeds(DEMO_PAGES)
    if not seeding.accepts_content():
        return {"pages_left_alone": len(seeds)}
    slugs = set().union(
        *(
            _product_slugs(seed.data) | _product_slugs(seed.i18n)
            for seed in seeds
        )
    )
    product_ids = dict(
        Product.objects.filter(slug__in=slugs).values_list("slug", "pk")
    )
    if missing := slugs - product_ids.keys():
        raise KeyError(f"Demo pages name missing products: {sorted(missing)}")
    image_keys = sorted(set().union(*(_image_keys(s.data) for s in seeds)))
    uploads = [
        (key, asset_bytes(key), PAGE_IMAGE_ALT[key]) for key in image_keys
    ]
    image_ids = {
        key: _library_image(key, data=data, alt=alt)
        for key, data, alt in uploads
    }
    resolved = [
        seeding.Seed(
            key=seed.key,
            data=_resolve_placeholders(seed.data, product_ids, image_ids),
            i18n=_resolve_placeholders(seed.i18n, product_ids, image_ids),
        )
        for seed in seeds
    ]
    if seeding.seed_with_content(resolved, note=DEMO_PAGES_NOTE) is None:
        return {"pages_left_alone": len(resolved)}
    return {"pages_seeded": len(resolved)}


def _current_tenant_is_demo() -> bool:
    """Is the schema being seeded flagged ``is_demo``?

    Resolved from the schema name rather than ``connection.tenant``:
    ``schema_context`` installs a FakeTenant that carries the schema and
    nothing else, so the flag is not on it.
    """
    from django.db import connection
    from django_tenants.utils import get_public_schema_name, schema_context

    from tenant.models import Tenant

    schema = connection.schema_name
    if schema == get_public_schema_name():
        return False
    with schema_context(get_public_schema_name()):
        return Tenant.objects.filter(schema_name=schema, is_demo=True).exists()


def seed_legal_english() -> dict[str, int]:
    """English bodies for the three legal documents.

    Must run BEFORE ``locales``: ``Tenant`` refuses to serve a locale
    whose legal documents have no body in it, so without this the
    locale step is blocked and every English translation the seeder
    writes stays unreachable.
    """
    from devtools.demo_legal import seed_english_legal_documents

    if not _current_tenant_is_demo():
        return {"skipped_not_a_demo_tenant": 1}
    return seed_english_legal_documents()


def seed_locales() -> dict[str, int]:
    """Make the demo store serve English as well as Greek.

    Everything this seeder writes is bilingual — 15 section overrides,
    8 blog posts, every category and product — and NONE of it is
    reachable while ``available_locales`` is empty. Empty means
    single-language on the default locale, so the storefront 404s
    ``/en`` and hides it from the switcher, the hreflang set and the
    sitemap. Verified on staging before this step existed: ``/en``
    answered 404 on a store whose every string had an English
    translation waiting.

    ``full_clean`` then ``save(update_fields=...)``: the validator is a
    field validator, which ``save()`` does not run, and the narrow
    update still goes through ``Tenant.save``, which bumps the
    ``cache_generation`` the cached ``tenant_resolve`` payload (where
    the storefront reads the locale list) is keyed by.
    """
    from django.core.exceptions import (
        ValidationError as DjangoValidationError,
    )
    from django.db import connection
    from django_tenants.utils import get_public_schema_name, schema_context

    from tenant.models import Tenant

    schema = connection.schema_name
    report: dict[str, int] = {}
    with schema_context(get_public_schema_name()):
        tenant = Tenant.objects.filter(schema_name=schema, is_demo=True).first()
        if tenant is None:
            return {"skipped_not_a_demo_tenant": 1}

        wanted = [tenant.default_locale or "el", "en"]
        # Deduplicate while keeping order: a store whose default IS `en`
        # would otherwise be given it twice, which the validator
        # rejects.
        locales = list(dict.fromkeys(wanted))
        if tenant.available_locales == locales:
            return {"unchanged": 1}

        tenant.available_locales = locales
        try:
            tenant.full_clean(exclude=["schema_name"])
        except DjangoValidationError as error:
            # The Tenant model refuses a locale whose legal documents
            # have no body in it, because the storefront 404s them —
            # which is the one thing those pages exist to prevent. That
            # is a CONTENT decision (somebody has to write or approve
            # the translation), so it is reported rather than raised:
            # a seeder that dies here takes every later step with it.
            _bump(report, "blocked")
            logger.warning(
                "Not serving %s on %s yet: %s",
                ", ".join(locales),
                schema,
                "; ".join(
                    str(message)
                    for messages in error.message_dict.values()
                    for message in messages
                ),
            )
            return report
        tenant.save(update_fields=["available_locales"])
        _bump(report, "updated")
    return report


def seed_newsletter() -> dict[str, int]:
    """Give the demo store the default newsletter topic its newsletter
    band subscribes to — the same one a new store gets at provisioning.

    The demo predates that provisioning step, so its band rendered
    nothing. Never touches a topic that already exists.
    """
    from user.services.subscription import ensure_default_newsletter_topic

    if ensure_default_newsletter_topic() is None:
        return {"unchanged": 1}
    return {"created": 1}


#: Where the storefront image serves the demo store's own mark (an ink
#: tile with a volt-lime G, the Groove Volt palette). It ships inside the
#: storefront image under ``img/tenants/demo/``, like every tenant's brand
#: files, so no upload is involved. Never ``/platform-favicon``: that set
#: is the platform storefront's icon, i.e. webside's, and pointing the demo
#: at it put another store's brand in its tabs and PWA icon.
DEMO_FAVICON_PATH = "/img/tenants/demo/favicon-512x512.png"

#: The demo store's logo, beside the favicon: the same mark next to
#: "GrooveShop" over "Demo" in its display face, one for light grounds
#: and one for dark. It is also the store's share image (`og:image`) and
#: its schema.org logo; without it the header printed the name as text
#: and every shared page had no picture.
DEMO_LOGO_LIGHT_PATH = "/img/tenants/demo/logo-light.png"
DEMO_LOGO_DARK_PATH = "/img/tenants/demo/logo-dark.png"

#: The store line the footer prints under the logo. `store_description`
#: holds the default locale's wording (Greek); the other locales live in
#: `store_description_i18n`.
DEMO_STORE_DESCRIPTION = (
    "Αξεσουάρ κινητού, δοκιμασμένα στο γραφείο μας και παραδομένα γρήγορα."
)
DEMO_STORE_DESCRIPTION_I18N = {
    "en": "Phone accessories, tested at our desk and delivered fast.",
}


def seed_branding() -> dict[str, int]:
    """Give the demo store its favicon, its logo and its store line.

    Without one the storefront answers ``/favicon.ico`` with a 404 by
    design (an unbranded store shows the browser's default icon rather
    than another store's), which every browser logs as a console error
    and Lighthouse reports under best practices — measured on
    demo.grooveshop.space, 2026-09-22.

    The URL is built from the demo tenant's OWN primary domain, so the
    staging and production demo stores each point at their own host.
    ``core.utils.tenant_urls.get_tenant_base_url`` is not used: under
    this command ``connection.tenant`` is a schema-only stand-in with no
    domains, and that helper would fall back to the platform URL.
    """
    from django.db import connection
    from django_tenants.utils import get_public_schema_name, schema_context

    from tenant.models import Tenant

    schema = connection.schema_name
    with schema_context(get_public_schema_name()):
        tenant = Tenant.objects.filter(schema_name=schema, is_demo=True).first()
        if tenant is None:
            return {"skipped_not_a_demo_tenant": 1}
        domain = (
            tenant.domains.filter(is_primary=True)
            .values_list("domain", flat=True)
            .first()
        )
        if not domain:
            return {"skipped_no_primary_domain": 1}

        changed = []
        for field, path in (
            ("favicon_url", DEMO_FAVICON_PATH),
            ("logo_light_url", DEMO_LOGO_LIGHT_PATH),
            ("logo_dark_url", DEMO_LOGO_DARK_PATH),
        ):
            url = f"https://{domain}{path}"
            if getattr(tenant, field) != url:
                setattr(tenant, field, url)
                changed.append(field)
        if tenant.store_description != DEMO_STORE_DESCRIPTION:
            tenant.store_description = DEMO_STORE_DESCRIPTION
            changed.append("store_description")
        if tenant.store_description_i18n != DEMO_STORE_DESCRIPTION_I18N:
            tenant.store_description_i18n = DEMO_STORE_DESCRIPTION_I18N
            changed.append("store_description_i18n")
        if not changed:
            return {"unchanged": 1}
        # The narrow update still goes through `Tenant.save`, which bumps
        # the generation the cached `tenant_resolve` payload is keyed by.
        tenant.save(update_fields=changed)
    return {"updated": len(changed)}


def seed_demo_account() -> dict[str, int]:
    """The two shared demo logins, and the settings that publish them.

    Gated on ``is_demo``, not merely on the command's guard: staging
    clones a real store, and a clone that passed the hostname check
    would otherwise start advertising a password on its login page.

    Runs the nightly RESET rather than a bare seed. The accounts'
    history is rebuilt from the dataset every night, so a seed that only
    added what was missing would leave whatever an older dataset wrote
    (four orders with no carrier rows, a gift card at full balance)
    until the next reset — and the two paths must end in the same state.
    """
    from extra_settings.models import Setting

    from devtools.demo_account import reset_demo_account, showcase_settings

    if not _current_tenant_is_demo():
        return {"skipped_not_a_demo_tenant": 1}

    report = reset_demo_account()
    for name, value in showcase_settings().items():
        try:
            setting = Setting.objects.get(name=name)
        except Setting.DoesNotExist:
            logger.warning("Setting row %s is missing from this schema", name)
            _bump(report, "settings_missing")
            continue
        if setting.value == value:
            _bump(report, "settings_unchanged")
            continue
        setting.value = value
        setting.validate()
        setting.save()
        _bump(report, "settings_updated")
    return report


def seed_blog() -> dict[str, int]:
    """The demo blog — see ``src/devtools/demo_blog.py`` for the dataset.

    ``_translate`` and ``ensure_asset`` are handed over rather than
    imported there, so that module stays a dataset plus one function
    and this one keeps owning how a translation is written and how an
    asset reaches tenant storage.
    """
    return _seed_blog(_translate, ensure_asset)


def activate_default_carrier() -> dict[str, int]:
    """Switch on the flat-rate carrier for the showcase store.

    The migration seeds every provider row inactive — right for a live
    store, whose checkout is not a deploy's to change — and new tenants
    get this one activated at provisioning. The demo store predates
    both, and without it the delivery step rendered an empty panel: the
    heading "choose how you want to receive your order" over nothing,
    because ACS and BoxNow both gate on credentials this tenant has
    none of. Verified on demo-staging 2026-09-21.

    Only ever the flat-rate row: activating a courier the store has no
    credentials for would put an option in checkout that cannot quote.
    """
    from shipping.models.provider import ShippingProvider

    report: dict[str, int] = {}
    activated = ShippingProvider.objects.filter(
        code="flat_rate", is_active=False
    ).update(is_active=True)
    _bump(report, "activated" if activated else "unchanged")
    return report


#: What the demo's cash-on-delivery option charges. The storefront
#: always renders the real ``PayWay.cost``, so the board's "+2,00 €" is
#: only true while this row says so.
DEMO_COD_COST = Money(Decimal("2.00"), "EUR")


def seed_pay_ways() -> dict[str, int]:
    """Price the demo store's cash-on-delivery option.

    Only the ``PAY_ON_DELIVERY`` row, only on a demo store: provisioning
    seeds it free, and every other pay way (BoxNow's pay-on-the-go, the
    online ones) keeps whatever it carries. The cost is the one field
    written, so a merchant-style edit to the rest of the row survives.
    """
    from pay_way.enum.pay_way import PayWayEnum
    from pay_way.models import PayWay

    if not _current_tenant_is_demo():
        return {"skipped_not_a_demo_tenant": 1}

    ids = list(
        PayWay.objects.filter(key=PayWayEnum.PAY_ON_DELIVERY).values_list(
            "id", flat=True
        )
    )
    # Amount AND currency, spelled out: ``PayWay.objects`` is not
    # djmoney-patched, so a ``Money`` here would reach the amount column
    # alone and leave ``cost_currency`` as it was.
    amount, currency = DEMO_COD_COST.amount, str(DEMO_COD_COST.currency)
    changed = (
        PayWay.objects.filter(id__in=ids)
        .exclude(cost=amount, cost_currency=currency)
        .update(cost=amount, cost_currency=currency)
    )
    return {"updated": changed} if changed else {"unchanged": 1}


def seed_price_history() -> dict[str, int]:
    """Back-date the marked-down products' prices — see ``demo_price_history``."""
    return _seed_price_history()


def seed_promotions() -> dict[str, int]:
    """The demo store's offers — see ``src/devtools/demo_promotions.py``.

    ``_translate`` is handed over rather than imported there for the
    same reason as the blog: that module stays a dataset plus one
    function, and this one keeps owning how a translation is written.

    The demo flag decides whether offers this dataset does not own are
    retired: on a showcase store the seed is the whole list, anywhere
    else an operator's own promotions are none of its business.
    """
    return _seed_promotions(_translate, _current_tenant_is_demo())


def publish_content_pages() -> dict[str, int]:
    """Publish and fill the content pages a showcase has to carry.

    ``faq``, ``shipping-info`` and ``return-policy`` — see the note
    above ``CONTENT_PAGES`` for why those three and not the others.

    The seeded placeholder body is REPLACED only while it is still the
    placeholder: a merchant who has written real content keeps it, and
    a re-run after that is a no-op.

    The English copy is written where English is absent or empty, the
    same rule ``demo_legal`` applies. It is not decoration: a navigation
    link that points at a content page takes its label from the PAGE's
    translated title rather than from the menu (``build_navigation_menu``
    — storing a copy in the menu would freeze it at seed time), so
    without an English title these two pages put "Συχνές Ερωτήσεις" and
    "Πληροφορίες Αποστολής" in the middle of an otherwise English
    footer.
    """
    from django.conf import settings
    from django.utils import timezone

    from page_config.models import ContentPage

    report: dict[str, int] = {}
    for slug, content in CONTENT_PAGES.items():
        page = ContentPage.objects.filter(slug=slug).first()
        if page is None:
            # A row this seeder OWNS is created; a row provisioning owns
            # is reported. `faq`, `shipping-info` and `return-policy`
            # come from `page_config.content_pages` at tenant creation, so
            # their absence means the schema is under-provisioned and
            # should be said out loud rather than papered over. The
            # AI-ready page has no such origin — it is showcase content,
            # and this is the only thing that writes it.
            if not content.get("create_if_missing"):
                logger.warning(
                    "Content page %s is missing from this schema", slug
                )
                _bump(report, "missing")
                continue
            page = ContentPage(slug=slug)
            page.set_current_language(settings.PARLER_DEFAULT_LANGUAGE_CODE)
            page.title = content["title"]
            page.body = content["body"]
            page.save()
            _bump(report, "created")

        _write_seo(
            page,
            {
                "el": (content["seo_title"], content["seo_description"]),
                "en": (content["seo_title_en"], content["seo_description_en"]),
            },
            report,
        )

        english = page.translations.filter(language_code="en").first()
        if english is None or not (english.body or "").strip():
            page.set_current_language("en")
            page.title = content["title_en"]
            page.body = content["body_en"]
            page.save()
            _bump(report, "english_written")
            page.set_current_language(settings.PARLER_DEFAULT_LANGUAGE_CODE)
        else:
            _bump(report, "english_kept")

        translation = page.translations.filter(language_code="el").first()
        if translation is not None:
            body = (translation.body or "").strip()
            if body.startswith(PLACEHOLDER_BODY_PREFIX):
                translation.title = content["title"]
                translation.body = content["body"]
                translation.save()
                _bump(report, "body_written")
            else:
                _bump(report, "body_kept")

        changed: list[str] = []
        if not page.is_published:
            page.is_published = True
            page.published_at = page.published_at or timezone.now()
            changed += ["is_published", "published_at"]
        if changed:
            page.save(update_fields=changed)
            _bump(report, "published")
        else:
            _bump(report, "unchanged")
    return report


def purge_caches() -> dict[str, int]:
    """Evict everything this run just rewrote, in both caches.

    This step is not housekeeping — without it the seeder's own output
    is invisible. Every writer here goes through the ORM, and several
    deliberately go around it (``bulk_create`` + ``update()`` for the
    backdated orders, so no signal fires, no email is sent and no stock
    moves), so the invalidation that normally follows a merchant's save
    never happens. Nothing tells Django's Redis or the storefront's
    Nitro cache that the store changed.

    What that looked like on 2026-09-19: ``seed_blog`` created eight
    posts and the demo store's ``/blog`` kept answering "no articles
    yet" — ``BlogPostViewSet``'s handler cache (10-minute ``maxAge``,
    24-hour ``staleMaxAge``) still held the empty payload it recorded
    before the seed, and the rendered ``/blog`` document was cached on
    top of it. Django itself returned all eight posts to a direct call
    throughout.

    ``purge_all`` rather than a list of surfaces: a seed run touches
    settings, catalogue, blog, promotions, layouts, navigation, content
    pages, locales and loyalty, which is very nearly the whole registry,
    and a named list is one more place to forget a new surface.

    Runs under ``tenant_context``, not the command's ``schema_context``:
    the Nitro cache is shared by every tenant, and
    ``core.cache.nuxt`` scopes the eviction to the purging store by
    reading ``connection.tenant.domains``. A ``FakeTenant`` — which is
    all ``schema_context`` installs — has no domains, and the purge
    silently widens to every store on the deployment.
    """
    from django.db import connection
    from django_tenants.utils import (
        get_public_schema_name,
        schema_context,
        tenant_context,
    )

    from core.cache.service import CacheService
    from tenant.models import Tenant

    schema = connection.schema_name
    with schema_context(get_public_schema_name()):
        tenant = Tenant.objects.filter(schema_name=schema).first()
    if tenant is None:  # pragma: no cover — the command resolved it
        return {"skipped_no_tenant_row": 1}

    with tenant_context(tenant):
        report = CacheService.purge_all()

    purged = {
        "django_keys": report.total_django,
        "nuxt_keys": report.total_nuxt,
    }
    errors = [
        surface.nuxt_error or surface.django_error
        for surface in report.surfaces
        if surface.nuxt_error or surface.django_error
    ]
    if errors:
        # Reported, never raised: an unreachable storefront must not
        # cost the operator the seed run that already succeeded. The
        # fallback is the admin cache panel.
        purged["surfaces_with_errors"] = len(errors)
        logger.warning(
            "Cache purge finished with errors on %s: %s",
            schema,
            "; ".join(sorted(set(errors))),
        )
    return purged


def ensure_acp_token(tenant) -> dict[str, int]:
    """Mint an ACP bearer token when the tenant has none.

    Runs against the ``Tenant`` row in the PUBLIC schema, not inside the
    tenant schema. An existing token is never rotated — that would
    silently break whichever agent platform is already enrolled.
    """
    report: dict[str, int] = {}
    if tenant.acp_bearer_token:
        _bump(report, "unchanged")
        return report
    tenant.acp_bearer_token = acp_token()
    tenant.save(update_fields=["acp_bearer_token"])
    _bump(report, "minted")
    return report
