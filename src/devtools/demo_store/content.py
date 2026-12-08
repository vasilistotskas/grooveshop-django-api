"""The demo store's dataset: what the seeders write, as data.

Settings, brands, attribute names, tags, feedback, the wholesale
programme, the content pages, the branding constants and the
cash-on-delivery cost. No function here writes a row; the seeders in
``catalogue``, ``pages`` and ``store`` read these, and
``devtools.demo_account`` reads ``CUSTOMER_GROUPS``. The two callables
(``_demo_contact_email``, ``_demo_auth_panel``) exist because a
``DEMO_SETTINGS`` value depends on the tenant being seeded.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from django.conf import settings
from djmoney.money import Money

from devtools.demo_media import (
    ensure_asset,
    media_path,
)
from page_config.content_pages import tenant_document_context

DEMO_MARKER = "demo"


# The opening of every body ``page_config.content_pages.DEFAULT_CONTENT_PAGES``
# seeds ("Προσθέστε εδώ …" — "add … here"). Used to tell an untouched
# placeholder from a body a merchant has actually written, so publishing
# never overwrites real content.
PLACEHOLDER_BODY_PREFIX = "<p>Προσθέστε εδώ"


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


#: What the demo's cash-on-delivery option charges. The storefront
#: always renders the real ``PayWay.cost``, so the board's "+2,00 €" is
#: only true while this row says so.
DEMO_COD_COST = Money(Decimal("2.00"), "EUR")
