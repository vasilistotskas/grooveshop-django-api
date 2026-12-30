"""The parts of a store's legal pages that follow its configuration.

A seeded legal document is the merchant's text (``legal_documents``), but
some of what it must say is a fact of the store's setup, which changes
after the text is written: which analytics, advertising and AI services it
has switched on, which payment providers and carriers it uses, who the
seller is, whether its texts show YouTube videos, whether it reminds a
shopper who left the checkout. A sentence
typed once goes stale the day a store switches TikTok on, so those parts
are a marker in the text,
``<div id="cookie-services">`` and its siblings in ``GENERATED_BLOCKS``,
which :func:`expand_generated_blocks` replaces with the store's current
facts in the one reading of a page's text (``page_config.models.served_text``)
that serves the page (``ContentPageDetailSerializer``) and that an order
records the text it was placed under by
(``LegalDocumentVersion.objects.in_force``). The marker's own content is
a note for the merchant, shown in the admin's editor and never served.

What the store's configuration says is the platform's to keep true: a
change to it purges the pages (``page_config.signals`` and the page
surface's ``invalidated_by``, ``page_config.cache_surfaces``), and a
service added to the platform is added to the tables here
(``tests/unit/page_config/test_legal_disclosures.py`` fails for a payment
provider, carrier or AI provider with no entry).

The cookie facts (names, durations) are each provider's own documentation,
read on 2026-12-18: Google's "advertising and measurement cookies" list
(business.safety.google/adscookies), Meta's ClickID guide and its Quest
cookie page, TikTok's "Use cookies with TikTok Pixel", Microsoft's
"Clarity cookies" and OpenAI's "Measurement Pixel". Where a provider
publishes no duration, the table says so rather than guess one.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import timedelta
from html.parser import HTMLParser

from django.conf import settings
from django.template.loader import render_to_string
from django.utils import translation
from django.utils.translation import gettext_lazy as _
from django_stubs_ext import StrOrPromise

from core.store_settings import store_settings
from core.utils.sanitize import (
    VOID_ELEMENTS,
    has_visible_content,
    hides_content,
)
from pay_way.enum.settlement import PaySettlement
from pay_way.models import PayWay
from shipping.carriers.flat_rate import FlatRateCarrier
from shipping.models import ShippingProvider
from tenant import features, legal_identity
from tenant.enum import AIProvider
from tenant.membership import bound_tenant
from tenant.permissions import (
    IsAgentCommerceEnabled,
    IsAgentCommerceRuntimeEnabled,
    IsBlogEnabled,
    IsLoyaltyEnabled,
)
from videos.models import EmbeddedVideo

# Lazy: the payment providers and the cart import the order models, which
# import this app's models, which import this module.
lazy from cart import reminder_switch
lazy from loyalty import reading
lazy from loyalty.models import ReadingStreak
lazy from order.payments import payment

#: The setting that names the store's data protection officer.
DPO_SETTING = "DATA_PROTECTION_OFFICER_CONTACT"
#: The setting that says how many days the store's email log is kept.
EMAIL_LOG_SETTING = "EMAIL_LOG_RETENTION_DAYS"
#: The setting that says how many days an answer to a page's form is kept.
FORM_ANSWERS_SETTING = "FORM_ANSWERS_RETENTION_DAYS"

YES_USA = _("Yes (USA)")
YES = _("Yes")
NO = _("No")
NOT_PUBLISHED = _("not published by the provider")
#: Whether a provider the platform has no entry for transfers data outside
#: the EU: only the store, which chose it, can say.
ASK_THE_STORE = _("Ask the store")


@dataclass(frozen=True, slots=True)
class Cookie:
    name: str
    duration: StrOrPromise


@dataclass(frozen=True, slots=True)
class BrowserService:
    """A third party whose code runs in the visitor's browser, only with
    consent, and stores or reads cookies there."""

    provider: str
    purpose: StrOrPromise
    cookies: tuple[Cookie, ...]
    outside_eu: StrOrPromise
    policy_url: str


@dataclass(frozen=True, slots=True)
class PolicyLink:
    """A recipient's own privacy policy, where its terms ask for the link."""

    label: StrOrPromise
    url: str


@dataclass(frozen=True, slots=True)
class Recipient:
    """Someone the store's personal data is disclosed to (GDPR art.
    13(1)(e)), and whether that takes it outside the EU (art. 13(1)(f))."""

    name: StrOrPromise
    receives: StrOrPromise
    outside_eu: StrOrPromise
    policy: PolicyLink | None = None


GOOGLE_ANALYTICS = BrowserService(
    provider="Google (Google Analytics)",
    purpose=_(
        "Visit statistics: which pages are viewed and how the store is "
        "used, measured with an identifier of your device."
    ),
    cookies=(
        Cookie("_ga", _("2 years")),
        Cookie("_ga_<id>", _("2 years")),
    ),
    outside_eu=YES_USA,
    policy_url="https://policies.google.com/privacy",
)
GOOGLE_ADS = BrowserService(
    provider="Google (Google Ads)",
    purpose=_(
        "Measuring which Google ads lead to a visit or a purchase, and "
        "showing you ads."
    ),
    cookies=(Cookie("_gcl_au", _("90 days")), Cookie("_gcl_aw", _("90 days"))),
    outside_eu=YES_USA,
    policy_url="https://policies.google.com/privacy",
)
META_PIXEL = BrowserService(
    provider="Meta (Facebook, Instagram)",
    purpose=_(
        "Measuring which Meta ads lead to a visit or a purchase, and "
        "showing you ads."
    ),
    cookies=(Cookie("_fbp", _("90 days")), Cookie("_fbc", _("90 days"))),
    outside_eu=YES_USA,
    policy_url="https://www.facebook.com/privacy/policy/",
)
TIKTOK_PIXEL = BrowserService(
    provider="TikTok",
    purpose=_(
        "Measuring which TikTok ads lead to a visit or a purchase, and "
        "showing you ads."
    ),
    cookies=(
        Cookie("_ttp", _("13 months")),
        Cookie("ttcsid", _("13 months")),
        Cookie("ttcsid_<id>", _("13 months")),
    ),
    outside_eu=YES,
    policy_url="https://www.tiktok.com/legal/page/eea/privacy-policy/en",
)
MICROSOFT_CLARITY = BrowserService(
    provider="Microsoft (Clarity)",
    purpose=_(
        "Recordings of how visitors use the pages (clicks, scrolling, "
        "movements) and maps of where they click, to improve the pages."
    ),
    cookies=(
        Cookie("_clck", NOT_PUBLISHED),
        Cookie("_clsk", NOT_PUBLISHED),
        Cookie("CLID", NOT_PUBLISHED),
        Cookie("MUID", NOT_PUBLISHED),
    ),
    outside_eu=YES_USA,
    policy_url="https://www.microsoft.com/privacy/privacystatement",
)
OPENAI_PIXEL = BrowserService(
    provider="OpenAI (ChatGPT ads)",
    purpose=_("Measuring which ChatGPT ads lead to a visit or a purchase."),
    cookies=(
        Cookie("__oppref", _("30 days")),
        Cookie("__obref", _("365 days")),
    ),
    outside_eu=YES_USA,
    policy_url="https://openai.com/policies/privacy-policy/",
)

#: Each browser service, by the ``Tenant`` fields that switch it on: any
#: one of them filled in means its tag runs (after consent).
BROWSER_SERVICES: tuple[tuple[tuple[str, ...], BrowserService], ...] = (
    (("ga_tracking_id",), GOOGLE_ANALYTICS),
    (("google_ads_conversion_id",), GOOGLE_ADS),
    (("meta_pixel_id",), META_PIXEL),
    (("tiktok_pixel_id",), TIKTOK_PIXEL),
    (("clarity_project_id",), MICROSOFT_CLARITY),
    (("openai_pixel_id",), OPENAI_PIXEL),
)

#: Who receives what when an analytics or advertising service is on. The
#: server-side sends (Meta's Conversions API, Google Analytics' Measurement
#: Protocol, Google Ads' Data Manager) carry a purchase only for a shopper
#: who consented, as the browser tag does, so they are the same recipient.
ADVERTISING_RECIPIENTS: tuple[tuple[tuple[str, ...], Recipient], ...] = (
    (
        ("ga_tracking_id", "ga4_api_secret"),
        Recipient(
            "Google (Google Analytics)",
            _(
                "With your consent: the pages you view, an identifier of "
                "your device and, for a purchase, the order's value and "
                "products."
            ),
            YES_USA,
        ),
    ),
    (
        ("google_ads_conversion_id", "google_ads_customer_id"),
        Recipient(
            "Google (Google Ads)",
            _(
                "With your consent: the ad you came from, an identifier of "
                "your device and, for a purchase, the order's value and "
                "your email address and phone in a hashed form."
            ),
            YES_USA,
        ),
    ),
    (
        ("meta_pixel_id", "meta_capi_access_token"),
        Recipient(
            "Meta (Facebook, Instagram)",
            _(
                "With your consent: the pages you view, an identifier of "
                "your device and, for a purchase, the order's value, your "
                "contact and address details in a hashed form, your IP "
                "address and your browser's identification."
            ),
            YES_USA,
        ),
    ),
    (
        ("tiktok_pixel_id",),
        Recipient(
            "TikTok",
            _(
                "With your consent: the pages you view, an identifier of "
                "your device and, for a purchase, the order's value."
            ),
            YES,
        ),
    ),
    (
        ("clarity_project_id",),
        Recipient(
            "Microsoft (Clarity)",
            _(
                "With your consent: how you use the pages (clicks, "
                "scrolling, movements) and an identifier of your device."
            ),
            YES_USA,
        ),
    ),
    (
        ("openai_pixel_id",),
        Recipient(
            "OpenAI (ChatGPT ads)",
            _(
                "With your consent: the ChatGPT ad you came from, an "
                "identifier of your browser and, for a purchase, the "
                "order's value."
            ),
            YES_USA,
        ),
    ),
)

#: Each payment provider a pay way can name (``PayWay.provider_code``).
PAYMENT_RECIPIENTS: dict[str, Recipient] = {
    "stripe": Recipient(
        "Stripe",
        _(
            "Takes your card payment: receives the card details you enter "
            "in its form (the store never sees them), the amount and the "
            "order's details."
        ),
        YES_USA,
    ),
    "viva_wallet": Recipient(
        "Viva Wallet",
        _(
            "Takes your card payment: receives the card details you enter "
            "in its form (the store never sees them), the amount and the "
            "order's details."
        ),
        NO,
    ),
}

#: Each carrier a store can switch on (``ShippingProvider.code``). None
#: is the merchant's own delivery: the parcel goes to no third party.
CARRIER_TRANSFERS: dict[str, StrOrPromise | None] = {
    "acs": NO,
    "boxnow": NO,
    FlatRateCarrier.code: None,
}

#: Each AI provider a store can choose for its shopping assistant.
AI_PROVIDER_TRANSFERS: dict[AIProvider, StrOrPromise] = {
    AIProvider.GEMINI: YES_USA,
    AIProvider.OPENAI: YES_USA,
    AIProvider.ANTHROPIC: YES_USA,
    AIProvider.MISTRAL: NO,
    AIProvider.GROQ: YES_USA,
    AIProvider.OPENROUTER: YES_USA,
}

PLATFORM_RECIPIENTS: tuple[Recipient, ...] = (
    Recipient(
        _("The provider of the GrooveShop platform the store runs on"),
        _(
            "Processes all the data above on the store's behalf and only on "
            "its instructions, as its processor: it runs the store's "
            "website, its database and its emails."
        ),
        NO,
    ),
    Recipient(
        "Hetzner Online GmbH",
        _("Hosts the platform's servers, in Germany."),
        NO,
    ),
    Recipient(
        "Cloudflare, Inc.",
        _(
            "Delivers the site and protects it from attacks: every request "
            "passes through its network. It also stores the platform's "
            "encrypted backups, in the EU."
        ),
        YES_USA,
    ),
)

WEB_PUSH = Recipient(
    "Google, Mozilla, Apple, Microsoft",
    _(
        "If you turn on device notifications, your browser’s push service receives a subscription address and an encrypted message about your order or a favourite back in stock."
    ),
    ASK_THE_STORE,
)

RESEND = Recipient(
    "Resend",
    _("Delivers the store's emails: your email address and the message."),
    YES_USA,
)
#: YouTube's developer policies (III.A.2,
#: https://developers.google.com/youtube/terms/developer-policies) ask a
#: privacy policy to "notify users that the API Client uses YouTube API
#: Services" and to "reference and link to the Google Privacy Policy".
#: Nothing is loaded from Google before the visitor acts: the storefront
#: draws a button, and its picture comes from the platform.
YOUTUBE = Recipient(
    "Google (YouTube)",
    _(
        "Some of the store's pages show YouTube videos, through YouTube API "
        "Services. Only when you play a video, or open it on YouTube, does "
        "Google receive your IP address, your browser's identification, the "
        "site you came from and which video you watch, and it may store "
        "data on your device."
    ),
    YES_USA,
    PolicyLink(
        _("Google Privacy Policy"), "https://policies.google.com/privacy"
    ),
)
TAX_AUTHORITY = Recipient(
    _("Independent Authority for Public Revenue (ΑΑΔΕ)"),
    _("Receives the receipts the store issues (myDATA), as tax law requires."),
    NO,
)


#: The ``Tenant`` fields the generated blocks read.
TENANT_FIELDS: tuple[str, ...] = tuple(
    dict.fromkeys(
        field
        for table in (BROWSER_SERVICES, ADVERTISING_RECIPIENTS)
        for fields, _entry in table
        for field in fields
    )
) + (
    "ai_provider",
    IsAgentCommerceEnabled.feature_flag,
    IsBlogEnabled.feature_flag,
    IsLoyaltyEnabled.feature_flag,
)

#: The store settings the generated blocks read.
SETTING_KEYS: tuple[str, ...] = (
    *legal_identity.SELLER_SETTING_KEYS.values(),
    legal_identity.IN_LIQUIDATION_KEY,
    DPO_SETTING,
    "MYDATA_ENABLED",
    IsAgentCommerceRuntimeEnabled.setting_key,
    # What decides whether the store reminds a shopper who left the
    # checkout, whom, and how long it keeps what it needs for it. The
    # reminder email's own switch is ``emails.EmailSwitch``
    # (``page_config.cache_surfaces``).
    "CHECKOUT_ABANDONMENT_REMINDER_HOURS",
    "OLD_GUEST_CART_CLEANUP_DAYS",
    EMAIL_LOG_SETTING,
    FORM_ANSWERS_SETTING,
    "LOYALTY_STREAK_POINTS",
    *(
        gate.setting_key
        for feature in ("cart", "customer_accounts", "loyalty", "web_push")
        for gate in features.STORE_FEATURES[feature].settings
    ),
)


def _filled(tenant: object, fields: tuple[str, ...]) -> bool:
    return any(getattr(tenant, field) for field in fields)


def browser_services(tenant: object) -> list[BrowserService]:
    """The browser services *tenant* has switched on."""
    return [
        service
        for fields, service in BROWSER_SERVICES
        if _filled(tenant, fields)
    ]


def _payment_recipient(code: str) -> tuple[str, Recipient]:
    """The provider a pay way's *code* names, read the way the payment
    registry reads it (``order.payments.payment``), with the key it is
    listed under; a code no provider registers is named as it is."""
    provider = payment.get_payment_provider_class(code)
    if provider is None:
        return code, Recipient(
            code,
            _(
                "Takes your payment: receives the amount and the order's details."
            ),
            ASK_THE_STORE,
        )
    return provider.code, PAYMENT_RECIPIENTS[provider.code]


def recipients(tenant: object) -> list[Recipient]:
    """Everyone *tenant*'s personal data is disclosed to, read now: the
    platform's own processors, then the providers the store chose."""
    found = list(PLATFORM_RECIPIENTS)
    if features.feature_on("web_push"):
        found.append(WEB_PUSH)
    if settings.EMAIL_TRANSPORT == "resend":
        found.append(RESEND)
    # A payment provider takes the money online; a transfer, cash or a
    # carrier's terminal discloses nothing to one. ``order_by()`` drops
    # the model's ordering, which DISTINCT would otherwise select too, so
    # two pay ways of one provider would name it twice.
    codes = (
        PayWay.objects.filter(active=True, settlement=PaySettlement.ONLINE)
        .order_by()
        .values_list("provider_code", flat=True)
        .distinct()
    )
    by_provider = dict(_payment_recipient(code) for code in codes)
    found += [by_provider[key] for key in sorted(by_provider)]
    for carrier in ShippingProvider.objects.filter(is_active=True).order_by(
        "code"
    ):
        # A carrier code the platform does not know (the slug is editable)
        # is still named, never dropped and never an error.
        outside_eu = CARRIER_TRANSFERS.get(carrier.code, ASK_THE_STORE)
        if outside_eu is not None:
            found.append(
                Recipient(
                    carrier.name,
                    _(
                        "Delivers your order: receives your name, address, "
                        "phone and email."
                    ),
                    outside_eu,
                )
            )
    found += [
        recipient
        for fields, recipient in ADVERTISING_RECIPIENTS
        if _filled(tenant, fields)
    ]
    # The shopping chat (``/chat``) answers while agent commerce is on,
    # whether or not the store shows its widget.
    ai_provider = getattr(tenant, "ai_provider", "")
    if ai_provider and features.agent_commerce_on(tenant):
        provider = AIProvider(ai_provider)
        found.append(
            Recipient(
                provider.label,
                _(
                    "Answers the questions you type in the store's shopping "
                    "assistant: receives the messages you write in it."
                ),
                AI_PROVIDER_TRANSFERS[provider],
            )
        )
    if EmbeddedVideo.objects.exists():
        found.append(YOUTUBE)
    if store_settings(("MYDATA_ENABLED",))["MYDATA_ENABLED"]:
        found.append(TAX_AUTHORITY)
    return found


def _store_identity(tenant: object) -> str:
    lines = legal_identity.identity_lines(
        legal_identity.merchant_legal_identity()
    )
    return render_to_string("legal/store_identity.html", {"lines": lines})


def _data_protection_officer(tenant: object) -> str:
    contact = str(store_settings((DPO_SETTING,))[DPO_SETTING]).strip()
    return render_to_string(
        "legal/data_protection_officer.html", {"contact": contact}
    )


def _cookie_services(tenant: object) -> str:
    return render_to_string(
        "legal/cookie_services.html", {"services": browser_services(tenant)}
    )


def _data_recipients(tenant: object) -> str:
    return render_to_string(
        "legal/data_recipients.html", {"recipients": recipients(tenant)}
    )


def _checkout_reminders(tenant: object) -> str:
    """The section on the reminders to a shopper who left the checkout,
    only while the store sends them: nothing is recorded for them until
    then. Who gets one, what is kept and for how long are
    ``cart.checkout_reminder``'s rules, and their sources
    ``docs/order/emails-and-notifications.md`` (section 6.8)."""
    if not reminder_switch.reminders_are_sent():
        return ""
    return render_to_string(
        "legal/checkout_reminders.html",
        {
            "accounts": features.feature_on("customer_accounts"),
            "kept_days": math.ceil(
                reminder_switch.reminded_for(reminder_switch.reminder_hours())
                / timedelta(days=1)
            ),
            "notice_days": settings.CHECKOUT_REMINDER_NOTICE_COUNTS_DAYS,
            "proof_days": reminder_switch.GUEST_SEQUENCE_REST.days,
            "guest_cart_days": store_settings(("OLD_GUEST_CART_CLEANUP_DAYS",))[
                "OLD_GUEST_CART_CLEANUP_DAYS"
            ],
        },
    )


def _email_log(tenant: object) -> str:
    """What the log of the store's emails (``emails.EmailLog``) holds about
    their recipient, and for how long; 0 days keeps it."""
    return render_to_string(
        "legal/email_log.html",
        {"days": store_settings((EMAIL_LOG_SETTING,))[EMAIL_LOG_SETTING]},
    )


def _form_answers(tenant: object) -> str:
    """How long an answer to a form of a page is kept
    (``forms.tasks.purge_expired_form_answers``); 0 days keeps it."""
    return render_to_string(
        "legal/form_answers.html",
        {"days": store_settings((FORM_ANSWERS_SETTING,))[FORM_ANSWERS_SETTING]},
    )


def _reading_streak(tenant: object) -> str:
    if reading.current_terms() is None and not ReadingStreak.objects.exists():
        return ""
    return render_to_string(
        "legal/reading_streak.html",
        {"days": settings.LOYALTY_STREAK_RETENTION_DAYS},
    )


#: The marker id → what replaces it.
GENERATED_BLOCKS: Mapping[str, Callable[[object], str]] = {
    "store-identity": _store_identity,
    "data-protection-officer": _data_protection_officer,
    "cookie-services": _cookie_services,
    "data-recipients": _data_recipients,
    "checkout-reminders": _checkout_reminders,
    "email-log": _email_log,
    "form-answers": _form_answers,
    "reading-streak": _reading_streak,
}


class _Markers(HTMLParser):
    """Where each marker stands in a body: the whole ``<div>`` with one of
    the ids above, from its start tag to the ``</div>`` that closes it,
    whatever the merchant's note inside holds (a nested ``<div>``
    included), and wherever the id stands among its attributes (an editor
    may add others before it). A marker inside a marker is part of the
    outer one's note."""

    def __init__(self, body: str) -> None:
        super().__init__(convert_charrefs=False)
        self._body = body
        # ``getpos`` counts lines by "\n" alone (``str.splitlines`` would
        # also break at "\r", U+2028 and others, and shift every offset).
        self._line_starts = [0] + [
            index + 1 for index, char in enumerate(body) if char == "\n"
        ]
        self._open: tuple[str, int] | None = None
        self._depth = 0
        self.spans: list[tuple[int, int, str]] = []

    def _offset(self) -> int:
        line, column = self.getpos()
        return self._line_starts[line - 1] + column

    def handle_starttag(self, tag, attrs):
        if tag != "div":
            return
        if self._open is not None:
            self._depth += 1
            return
        block = dict(attrs).get("id")
        if block is not None and block in GENERATED_BLOCKS:
            self._open = (block, self._offset())

    def handle_endtag(self, tag):
        if tag != "div" or self._open is None:
            return
        if self._depth:
            self._depth -= 1
            return
        block, start = self._open
        end = self._body.index(">", self._offset()) + 1
        self.spans.append((start, end, block))
        self._open = None


def _marker_spans(body: str) -> list[tuple[int, int, str]]:
    """The ``(start, end, block)`` of each closed marker in *body*, in
    document order."""
    parser = _Markers(body)
    parser.feed(body)
    parser.close()
    return parser.spans


class _Shown(_Markers):
    """``_Markers``, and the elements a shopper never sees. A marker is
    replaced whole, so what its own tag or its note hides says nothing."""

    def __init__(self, body: str) -> None:
        super().__init__(body)
        self._hidden_from: int | None = None
        self._inside_hidden = 0
        self.hidden: list[tuple[int, int]] = []

    def handle_starttag(self, tag, attrs):
        super().handle_starttag(tag, attrs)
        if self._open is not None or tag in VOID_ELEMENTS:
            return
        if self._hidden_from is not None:
            self._inside_hidden += 1
        elif hides_content(tag, dict(attrs)):
            self._hidden_from = self._offset()

    def handle_endtag(self, tag):
        in_marker = self._open is not None
        super().handle_endtag(tag)
        if in_marker or tag in VOID_ELEMENTS or self._hidden_from is None:
            return
        if self._inside_hidden:
            self._inside_hidden -= 1
            return
        end = self._body.index(">", self._offset()) + 1
        self.hidden.append((self._hidden_from, end))
        self._hidden_from = None


def split_boxes(body: str) -> tuple[str, dict[str, str]]:
    """What a shopper sees of *body*: its text without the markers, and each
    marker by the block it marks, note included. A marker's code, not only
    its text, must reach a page it is copied to. Neither counts inside an
    element that hides it (``hides_content``)."""
    parser = _Shown(body)
    parser.feed(body)
    parser.close()
    shown = [
        (start, end, block)
        for start, end, block in parser.spans
        if not any(first < start < last for first, last in parser.hidden)
    ]
    text: list[str] = []
    cursor = 0
    for start, end in sorted(
        [*parser.hidden, *((start, end) for start, end, _block in shown)]
    ):
        text.append(body[cursor:start])
        cursor = end
    text.append(body[cursor:])
    return "".join(text), {
        block: body[start:end] for start, end, block in shown
    }


def marker(block: str, note: str) -> str:
    """The marker of *block* in a seeded text, holding *note* for the
    merchant who edits it."""
    if block not in GENERATED_BLOCKS:
        raise KeyError(block)
    return f'<div id="{block}"><p>{note}</p></div>'


def served_body(body: str | None, *, language: str) -> str:
    """*body* as a shopper reads it in *language*: its markers filled in
    with the bound store's facts of now, empty for no body. The only body
    a page serves, whether or not it shows anything, so a marker's note
    never reaches a shopper.
    """
    if not body:
        return ""
    return expand_generated_blocks(body, language=language)


def is_text(served: str) -> bool:
    """Whether a served body (``served_body``) is a text: it shows
    something (``has_visible_content``; an editor saves an emptied body
    as ``<p>&nbsp;</p>``, and a marker whose block renders nothing leaves
    nothing). A language whose body is not has no text: the storefront
    shows another language's there, and checkout refuses an order in it.

    The one judgement of whether a page has a text in a language: the
    languages a page is written in, the texts served and accepted
    (``page_config.models.LegalText``), the write guard
    (``legal_guard.body_error``) and the languages a store may serve
    (``content_pages.legal_translation_coverage``) all read it.
    """
    return has_visible_content(served)


def expand_generated_blocks(body: str, *, language: str) -> str:
    """*body* with each marker replaced by the bound store's facts, in
    *language*. A body without markers is returned as it is, unread."""
    spans = _marker_spans(body)
    if not spans:
        return body
    tenant = bound_tenant()
    parts: list[str] = []
    cursor = 0
    with translation.override(language):
        for start, end, block in spans:
            parts.append(body[cursor:start])
            parts.append(GENERATED_BLOCKS[block](tenant))
            cursor = end
    parts.append(body[cursor:])
    return "".join(parts)
