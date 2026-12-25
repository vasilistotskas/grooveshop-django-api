"""What the staging anonymiser does to every model, and why.

``anonymise_database`` resolves every concrete model to exactly one of:

* a ``Scrub`` — personal fields replaced in place with deterministic
  fakes; orders, products, stock and amounts stay real;
* a ``Delete`` — the rows are personal behaviour or a credential and have
  no value on staging;
* an entry in ``NOT_PERSONAL`` — the model holds nothing about a person,
  with the reason.

``tests/unit/devtools/test_anonymise_covers_every_model.py`` fails when a
model is in none of the three, when a field that looks personal is
neither scrubbed nor named in ``NOT_PERSONAL_FIELDS``, and when the GDPR
erasure (``user.services.gdpr.anonymise_and_delete_user``) handles a
model this table treats as not personal. A new model therefore cannot
reach staging un-decided — and ``scan.py`` independently refuses to
finish a run that leaves any scrubbed value behind.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum

from django.apps import apps
from django.db import models
from django.db.models import Q

from core.utils.json_paths import JsonPath
from devtools.anonymise import credentials


class Kind(StrEnum):
    """What a field holds, i.e. which fake replaces it."""

    EMAIL = "email"
    # An allauth address: the account's primary one becomes the account's
    # fake e-mail, every other one a unique fake of its own.
    ALT_EMAIL = "alt_email"
    FIRST_NAME = "first_name"
    LAST_NAME = "last_name"
    FULL_NAME = "full_name"
    USERNAME = "username"
    PHONE = "phone"
    STREET = "street"
    STREET_NUMBER = "street_number"
    STREET_LINE = "street_line"
    CITY = "city"
    ZIPCODE = "zipcode"
    PLACE = "place"
    COMPANY = "company"
    VAT_ID = "vat_id"
    TAX_OFFICE = "tax_office"
    ACTIVITY = "activity"
    # Text a person typed: replaced whole by a neutral sentence.
    FREE_TEXT = "free_text"
    # System text that may quote a person (an error echoing a request):
    # e-mail addresses, phone numbers and the row's own known values are
    # rewritten, the rest is kept.
    TEXT = "text"
    # A JSON document: personal keys are replaced, strings are rewritten
    # like ``TEXT``, the structure is kept.
    JSON = "json"
    BLANK = "blank"
    NULL = "null"
    IP = "ip"
    # A unique opaque string for a column that must stay unique.
    TOKEN = "token"
    PASSWORD = "password"
    FILENAME = "filename"
    # A bearer UUID (guest order, guest cart, gift-card purchase page):
    # whoever holds it can read the record on PRODUCTION, so it is
    # replaced by its deterministic staging twin everywhere it appears.
    UUID = "uuid"
    # A bearer code (gift card, personal coupon): valid on production,
    # replaced by its staging twin.
    CODE = "code"
    # A reference that can carry a bearer value (``offline_<order uuid>``):
    # that value becomes its twin, everything else is kept as it is.
    REFERENCE = "reference"
    # A link that opens a document outside the platform for whoever holds
    # it: replaced by one that opens nothing, so "has a link" stays true.
    URL = "url"


@dataclass(frozen=True)
class F:
    """A field whose value belongs to the row, not to the linked account.

    A gift card's recipient is the account it is issued to, but its
    ``sender_name`` is someone else: ``F(Kind.FULL_NAME, own=True)``
    gives it a person of its own.

    ``drop`` names paths removed from a ``JSON`` document before the rest
    of it is rewritten: a value no fake can stand for, because neither its
    key nor its shape says whose it is (``core.utils.json_paths``).
    ``drop_personal`` removes the paths the model itself names in
    ``PERSONAL_METADATA``, the ones GDPR erasure clears.
    """

    kind: Kind
    own: bool = False
    drop: tuple[JsonPath, ...] = ()
    drop_personal: bool = False


@dataclass(frozen=True)
class Scrub:
    """Replace personal fields in place.

    ``user_fk`` / ``order_fk`` name the foreign key that says whose data
    the row is, so an order, its address and its invoice all resolve the
    same fake person. ``is_user`` marks the account row itself. With
    neither, the row is its own subject.

    A kept account (a platform operator, a store's shared demo login) keeps
    only what is said here; every other row of theirs is scrubbed.
    ``kept_for_operator``: the whole row stays in the public schema.
    ``kept_for_demo``: these fields stay in a store's schema. The password of
    a demo login is published, so whatever else its rows hold may be a
    visitor's.
    """

    fields: Mapping[str, Kind | F]
    user_fk: str | None = None
    order_fk: str | None = None
    is_user: bool = False
    kept_for_operator: bool = False
    kept_for_demo: tuple[str, ...] = ()
    # Restrict the rule to these rows (a personal coupon's code is a
    # bearer secret; a public one is marketing and stays).
    where: Q | None = None
    # Columns set to a constant on every row, by one UPDATE that never
    # reads them back (so an encrypted token no key opens cannot stop
    # the run). Lazy: it reads the model's fields.
    clear: Callable[[], Mapping[str, object]] | None = None

    def handled_fields(self) -> set[str]:
        """Every field this rule scrubs or clears."""
        cleared = set(self.clear()) if self.clear else set()
        return set(self.fields) | cleared


@dataclass(frozen=True)
class Delete:
    """Delete every row.

    ``tenant_only`` leaves the public schema alone: its sessions belong
    to platform staff, whose logins staging keeps.
    """

    tenant_only: bool = False


#: Where ``shipping_acs.observability.cap`` keeps the start of an answer too
#: long to store: JSON cut mid-way, as one string. No key rule applies to it,
#: so an address or a recipient who is no customer would stay.
_TRUNCATED: tuple[JsonPath, ...] = (("preview",),)


def _credentials(label: str) -> Mapping[str, object]:
    """The credential columns of ``label``, derived from its fields."""
    return credentials.cleared_fields(apps.get_model(label))


def _scrub_all(**fields: Kind | F) -> Scrub:
    return Scrub(fields=fields)


_ADDRESS = {
    "street": Kind.STREET,
    "street_number": Kind.STREET_NUMBER,
    "city": Kind.CITY,
    "zipcode": Kind.ZIPCODE,
}

#: AADE's page of one document, which the printed QR opens for anyone who
#: scans it, and the code that is part of its address.
_AADE_LINK = {
    "mydata_qr_url": Kind.URL,
    "mydata_authentication_code": Kind.BLANK,
}

REGISTRY: dict[str, Scrub | Delete] = {
    # ── identity ────────────────────────────────────────────────────
    "user.UserAccount": Scrub(
        is_user=True,
        kept_for_operator=True,
        kept_for_demo=("email", "password"),
        fields={
            "password": Kind.PASSWORD,
            "username": Kind.USERNAME,
            "email": Kind.EMAIL,
            "first_name": Kind.FIRST_NAME,
            "last_name": Kind.LAST_NAME,
            "phone": Kind.PHONE,
            "city": Kind.CITY,
            "zipcode": Kind.ZIPCODE,
            "address": Kind.STREET_LINE,
            "place": Kind.PLACE,
            "image": Kind.NULL,
            "image_width": Kind.NULL,
            "image_height": Kind.NULL,
            "birth_date": Kind.NULL,
            "twitter": Kind.BLANK,
            "linkedin": Kind.BLANK,
            "facebook": Kind.BLANK,
            "instagram": Kind.BLANK,
            "website": Kind.BLANK,
            "youtube": Kind.BLANK,
            "github": Kind.BLANK,
            "bio": Kind.FREE_TEXT,
        },
    ),
    "account.EmailAddress": Scrub(
        user_fk="user",
        kept_for_operator=True,
        kept_for_demo=("email",),
        fields={"email": Kind.ALT_EMAIL},
    ),
    "user.UserAddress": Scrub(
        user_fk="user",
        fields={
            "first_name": Kind.FIRST_NAME,
            "last_name": Kind.LAST_NAME,
            "phone": Kind.PHONE,
            # The customer's own label for the address ("Mum's house").
            "title": Kind.FREE_TEXT,
            "notes": Kind.FREE_TEXT,
            "address_line_2": Kind.BLANK,
            **_ADDRESS,
        },
    ),
    "user.UserSubscription": Scrub(
        user_fk="user",
        fields={
            "email": Kind.EMAIL,
            "confirmation_token": Kind.TOKEN,
            "confirmed_ip": Kind.IP,
            "consent_ip": Kind.IP,
            "consent_user_agent": Kind.BLANK,
            "metadata": Kind.JSON,
        },
    ),
    "b2b.BusinessProfile": Scrub(
        user_fk="user",
        fields={
            "company_name": Kind.COMPANY,
            "vat_id": Kind.VAT_ID,
            "tax_office": Kind.TAX_OFFICE,
            "activity": Kind.ACTIVITY,
            "billing_street": Kind.STREET,
            "billing_street_number": Kind.STREET_NUMBER,
            "billing_city": Kind.CITY,
            "billing_zipcode": Kind.ZIPCODE,
            "vies_name": Kind.COMPANY,
            "vies_address": Kind.STREET_LINE,
            "vies_error": Kind.TEXT,
            "rejection_reason": Kind.FREE_TEXT,
        },
    ),
    "blog.BlogAuthor": Scrub(
        user_fk="user",
        fields={"website": Kind.BLANK},
        # The author's own profiles on other sites.
        clear=lambda: {"same_as": []},
    ),
    "blog.BlogAuthorTranslation": _scrub_all(bio=Kind.FREE_TEXT),
    # ── orders ──────────────────────────────────────────────────────
    "order.Order": Scrub(
        user_fk="user",
        fields={
            "email": Kind.EMAIL,
            "first_name": Kind.FIRST_NAME,
            "last_name": Kind.LAST_NAME,
            "phone": Kind.PHONE,
            "address_line_2": Kind.BLANK,
            "customer_notes": Kind.FREE_TEXT,
            "billing_vat_id": Kind.VAT_ID,
            "billing_company_name": Kind.COMPANY,
            "billing_tax_office": Kind.TAX_OFFICE,
            "billing_activity": Kind.ACTIVITY,
            "billing_street": Kind.STREET,
            "billing_street_number": Kind.STREET_NUMBER,
            "billing_city": Kind.CITY,
            "billing_zipcode": Kind.ZIPCODE,
            # The ids an ad or analytics platform knows the visitor by, the
            # reason they typed for a cancel and the checkout's fingerprint:
            # nothing in one says whose it is, so ``scan.py`` cannot find it.
            "metadata": F(Kind.JSON, drop_personal=True),
            "private_metadata": Kind.JSON,
            "uuid": Kind.UUID,
            # Names the checkout at production's agent gateway.
            "agent_checkout": Kind.UUID,
            "payment_id": Kind.REFERENCE,
            **_ADDRESS,
        },
    ),
    "order.OrderItem": _scrub_all(notes=Kind.FREE_TEXT),
    "order.Invoice": Scrub(
        order_fk="order",
        fields={
            "buyer_snapshot": Kind.JSON,
            # A receipt with movement names the buyer, by name and address,
            # to AADE (its counterpart, which AADE requires of a movement
            # document), and a home delivery's address.
            "movement": Kind.JSON,
            "mydata_error_message": Kind.TEXT,
            **_AADE_LINK,
        },
    ),
    "order.RetailCredit": Scrub(
        order_fk="order",
        fields={
            "mydata_error_message": Kind.TEXT,
            "reason": Kind.TEXT,
            **_AADE_LINK,
        },
    ),
    # What it declares is the receipt's own movement block, scrubbed above.
    "order.ReturnReceipt": Scrub(
        order_fk="order",
        fields={
            "mydata_error_message": Kind.TEXT,
            "movement_close_message": Kind.TEXT,
            **_AADE_LINK,
        },
    ),
    "order.PaymentTransaction": Scrub(
        order_fk="order",
        fields={
            "description": Kind.TEXT,
            "provider_reference": Kind.REFERENCE,
        },
    ),
    # The staff-typed reason of a refund: the same text as the ledger row's
    # description, and it can name the person who sent the goods back.
    "order.RefundAttempt": Scrub(
        order_fk="order", fields={"reason": Kind.TEXT}
    ),
    "order.OrderHistory": Scrub(
        order_fk="order",
        fields={
            "previous_value": Kind.JSON,
            "new_value": Kind.JSON,
            "ip_address": Kind.IP,
            "user_agent": Kind.BLANK,
        },
    ),
    "order.OrderHistoryTranslation": _scrub_all(description=Kind.TEXT),
    "order.OrderItemHistory": _scrub_all(
        previous_value=Kind.JSON, new_value=Kind.JSON
    ),
    "order.OrderItemHistoryTranslation": _scrub_all(description=Kind.TEXT),
    # A cancel's reason, as the customer typed it, follows the order's number.
    "order.StockLog": Scrub(order_fk="order", fields={"reason": Kind.TEXT}),
    "order.OrderWithdrawal": Scrub(
        order_fk="order",
        fields={
            "full_name": Kind.FULL_NAME,
            "email": Kind.EMAIL,
            "reason": Kind.FREE_TEXT,
            "staff_note": Kind.FREE_TEXT,
        },
    ),
    # Typed from an invoice: a payroll line can name the employee.
    "order.Expense": _scrub_all(description=Kind.FREE_TEXT),
    # ── carriers ────────────────────────────────────────────────────
    "shipping_acs.AcsShipment": Scrub(
        order_fk="order",
        fields={
            "metadata": F(Kind.JSON, drop_personal=True),
            "cod_received_outside_acs_note": Kind.TEXT,
        },
    ),
    "shipping_acs.HistoricalAcsShipment": Scrub(
        order_fk="order",
        fields={
            "cod_received_outside_acs_note": Kind.TEXT,
            "history_change_reason": Kind.TEXT,
        },
    ),
    # The courier's note names who took the parcel, anyone at the door.
    "shipping_acs.AcsTrackingEvent": _scrub_all(
        notes=Kind.FREE_TEXT, raw_payload=Kind.JSON
    ),
    "shipping_acs.AcsCodPayout": _scrub_all(
        pod=Kind.FULL_NAME,
        # Usually the store, but ACS also reports parcels a person sent.
        parcel_sender=F(Kind.FULL_NAME, own=True),
        parcel_receiver=Kind.FULL_NAME,
        # ACS echoes the voucher's references: the second is the order's
        # bearer UUID.
        customer_ref_no_1=Kind.REFERENCE,
        customer_ref_no_2=Kind.REFERENCE,
        raw_payload=Kind.JSON,
        reconciliation_note=Kind.TEXT,
    ),
    "shipping_acs.AcsApiCall": _scrub_all(
        request_params=F(Kind.JSON, drop=_TRUNCATED),
        response=F(Kind.JSON, drop=_TRUNCATED),
        error_message=Kind.TEXT,
    ),
    # Staff describe the voucher in their own words, which can name the
    # recipient.
    "shipping_acs.AcsUnrecognisedVoucher": _scrub_all(
        resolution_note=Kind.FREE_TEXT
    ),
    # The text of the exception that lost an answer: the client's own
    # wording, or an unclassified error that may quote the request.
    "shipping_acs.AcsVoucherHold": _scrub_all(reason=Kind.TEXT),
    "shipping_boxnow.BoxNowShipment": Scrub(
        order_fk="order",
        fields={
            "metadata": F(Kind.JSON, drop_personal=True),
            # The parcel's label at BoxNow, which prints the recipient.
            "label_url": Kind.URL,
        },
    ),
    "shipping_boxnow.HistoricalBoxNowShipment": Scrub(
        order_fk="order",
        fields={"history_change_reason": Kind.TEXT, "label_url": Kind.URL},
    ),
    "shipping_boxnow.BoxNowParcelEvent": _scrub_all(
        additional_information=Kind.TEXT, raw_payload=Kind.JSON
    ),
    # ── enquiries and free text ─────────────────────────────────────
    "contact.Contact": _scrub_all(
        name=Kind.FULL_NAME,
        email=Kind.EMAIL,
        message=Kind.FREE_TEXT,
        company=Kind.COMPANY,
        phone=Kind.PHONE,
        subject=Kind.FREE_TEXT,
    ),
    # Whoever holds an upload's UUID can attach it to a message; the file is
    # stored under it.
    "contact.ContactAttachment": _scrub_all(
        original_name=Kind.FILENAME, uuid=Kind.UUID, file=Kind.REFERENCE
    ),
    "contact.Feedback": _scrub_all(
        name=Kind.FULL_NAME,
        email=Kind.EMAIL,
        message=Kind.FREE_TEXT,
    ),
    "product.ProductReviewTranslation": _scrub_all(comment=Kind.FREE_TEXT),
    "blog.BlogCommentTranslation": _scrub_all(content=Kind.FREE_TEXT),
    "product.ProductAlert": Scrub(user_fk="user", fields={"email": Kind.EMAIL}),
    "loyalty.PointsTransaction": Scrub(
        user_fk="user", fields={"description": Kind.TEXT}
    ),
    "loyalty.ReferralCode": Scrub(user_fk="user", fields={"code": Kind.CODE}),
    # ── gift cards and promotions ───────────────────────────────────
    "giftcard.GiftCard": Scrub(
        user_fk="issued_to",
        fields={
            "recipient_email": Kind.EMAIL,
            "recipient_name": Kind.FULL_NAME,
            "sender_name": F(Kind.FULL_NAME, own=True),
            "message": Kind.FREE_TEXT,
            "code": Kind.CODE,
        },
    ),
    "giftcard.GiftCardPurchase": Scrub(
        user_fk="buyer",
        fields={
            "buyer_email": Kind.EMAIL,
            "sender_name": Kind.FULL_NAME,
            "recipient_email": F(Kind.EMAIL, own=True),
            "recipient_name": F(Kind.FULL_NAME, own=True),
            "message": Kind.FREE_TEXT,
            "uuid": Kind.UUID,
        },
    ),
    "giftcard.GiftCardTransaction": _scrub_all(description=Kind.TEXT),
    "giftcard.GiftCardWithdrawal": _scrub_all(
        full_name=Kind.FULL_NAME,
        email=Kind.EMAIL,
        reason=Kind.FREE_TEXT,
        staff_note=Kind.FREE_TEXT,
    ),
    "promotion.PromotionCode": Scrub(
        user_fk="assigned_to",
        where=Q(assigned_to__isnull=False) | ~Q(assigned_to_email=""),
        fields={"assigned_to_email": Kind.EMAIL, "code": Kind.CODE},
    ),
    "promotion.PromotionRedemption": Scrub(
        user_fk="user", fields={"email": Kind.EMAIL}
    ),
    # ── behavioural ─────────────────────────────────────────────────
    "recommendation.RecommendationEvent": Scrub(
        user_fk="user",
        fields={"session_key": Kind.BLANK, "cart_uuid": Kind.UUID},
    ),
    "cart.Cart": Scrub(user_fk="user", fields={"uuid": Kind.UUID}),
    # ── platform control plane ──────────────────────────────────────
    # The owner's address is scrubbed; every credential column (every
    # encrypted field, the integrations' ids and keys, the live-mode
    # switches) is cleared, and staging re-arms its own sandbox ones.
    "tenant.Tenant": Scrub(
        fields={"owner_email": Kind.EMAIL},
        clear=lambda: _credentials("tenant.Tenant"),
    ),
    "tenant.HistoricalTenant": Scrub(
        fields={"owner_email": Kind.EMAIL},
        clear=lambda: _credentials("tenant.HistoricalTenant"),
    ),
    # The operator who purged a cache: kept with their account, and faked
    # once that account is no longer an operator's.
    "core.CachePurgeLog": Scrub(
        user_fk="actor",
        kept_for_operator=True,
        fields={"actor_email": Kind.EMAIL},
    ),
    "socialaccount.SocialApp": Scrub(
        fields={
            "client_id": Kind.BLANK,
            "secret": Kind.BLANK,
            "key": Kind.BLANK,
        },
        # Some providers keep a private key here (Apple's certificate).
        clear=lambda: {"settings": {}},
    ),
    "djstripe.Account": _scrub_all(stripe_data=Kind.JSON, metadata=Kind.JSON),
    # A proposal waiting for a person keeps what the AI app asked for, in
    # text it wrote that no key marks as personal (a reply naming a
    # customer), and the digest of the values it would overwrite, which a
    # guess at a small value (a price, a status) can be checked against:
    # both are emptied on every row. A decided change keeps ids only, and
    # its input is already gone.
    "agent.AgentChange": Scrub(
        fields={},
        clear=lambda: {
            # A decided change's input is already gone: kept null.
            "input": models.Case(
                models.When(input__isnull=True, then=models.F("input")),
                default=models.Value({}, output_field=models.JSONField()),
            ),
            "expected_state": "",
        },
    ),
    # ── credentials, sessions and logs ──────────────────────────────
    "account.EmailConfirmation": Delete(),
    "knox.AuthToken": Delete(),
    # Work waiting to be published: its payload may name people and
    # must not be replayed from a restored copy.
    "tenant.DeferredDispatch": Delete(),
    "mfa.Authenticator": Delete(),
    "allauth_idp_oidc.Token": Delete(),
    "socialaccount.SocialAccount": Delete(),
    "socialaccount.SocialToken": Delete(),
    "usersessions.UserSession": Delete(tenant_only=True),
    "sessions.Session": Delete(tenant_only=True),
    "user.UserDataExport": Delete(),
    # The files themselves are not in the dump.
    "product.CatalogueJob": Delete(),
    # A photo's file name can hold its person's name.
    "user.PhotoRemoval": Delete(),
    "meta_capi.MetaCapiEventLog": Delete(),
    "ga4_mp.Ga4MpEventLog": Delete(),
    "google_ads_dm.GoogleAdsDmEventLog": Delete(),
    # Order events owed to production's agent gateway: staging must not
    # send them from a restored copy.
    "agent.AgentOrderEvent": Delete(),
    # Changes waiting to be announced to search engines: staging must not
    # replay production's pages from a restored copy.
    "indexnow.PendingUrl": Delete(),
    "search.SearchQuery": Delete(),
    "notification.Notification": Delete(),
    "notification.NotificationTranslation": Delete(),
    "order.StockReservation": Delete(),
    # A reminder is owed to a real shopper: staging must not send one from
    # a restored copy.
    "cart.CheckoutVisit": Delete(),
    "cart.ReminderConsent": Delete(),
    "emails.EmailOptOut": Delete(),
    "emails.EmailLog": Delete(),
    "emails.EmailEvent": Delete(),
    "emails.EmailSuppression": Delete(),
    "emails.EmailSuppressionRemoval": Delete(),
    "emails.EmailInboxNotice": Delete(),
    "newsletter.CampaignRecipient": Delete(),
    "admin.LogEntry": Delete(),
    # Names of production's files (a customer's photo among them), and since
    # when they are unreferenced there: staging counts its own grace period.
    "core.UnreferencedFile": Delete(),
    # A share-preview link is a bearer credential to unpublished pages.
    "builder.BuilderPreviewLink": Delete(),
}

#: Boolean store settings forced off in every schema after the restore.
#: ``extra_settings.Setting`` rows are copied from production as they are
#: (a store's configuration), so a switch that makes the application
#: reach OUT to the public internet would arrive on. ``INDEXNOW_ENABLED``
#: is one: staging would announce its own URLs to the public IndexNow
#: endpoint, which search engines then crawl and index. A switch with a
#: visible outside effect belongs here; the row stays, only its value
#: changes, and a store that has no row keeps the declared default (off).
FORCED_OFF_SETTINGS: tuple[str, ...] = ("INDEXNOW_ENABLED",)

#: Apps whose every model is deleted except the named ones. A model added
#: to one of them is wiped by default, which is the safe direction: dj-stripe
#: mirrors Stripe objects whose JSON carries billing details, and the Celery
#: result table keeps task arguments.
WIPE_APPS: dict[str, frozenset[str]] = {
    # Account is scrubbed (REGISTRY). APIKey and WebhookEndpoint hold the
    # production Stripe secret and webhook signing secret, so they go;
    # ``manage.py bootstrap_stripe`` rebuilds both from the tenant's
    # sandbox key.
    "djstripe": frozenset({"Account"}),
    "django_celery_results": frozenset(),
}


def _exempt(reason: str, *labels: str) -> dict[str, str]:
    return dict.fromkeys(labels, reason)


#: Models that hold nothing about a person, with the reason. Grouped by
#: reason so that adding a model is a one-line decision.
NOT_PERSONAL: dict[str, str] = {
    **_exempt(
        "global reference data, identical for every store",
        "country.Country",
        "country.CountryTranslation",
        "region.Region",
        "region.RegionTranslation",
        "vat.Vat",
        "contenttypes.ContentType",
        "auth.Permission",
        "auth.Group",
        "sites.Site",
        "core.Translation",
        "tenant.TenantStatsSnapshot",
    ),
    **_exempt(
        "token counts of a store's AI key per day and model, no prompt text",
        "tenant.AIUsage",
    ),
    **_exempt(
        "scheduler configuration of the platform, no customer data",
        "scheduler.PeriodicTask",
    ),
    **_exempt(
        "platform release notes and What's New entries, no customer data",
        "releases.Release",
        "releases.WhatsNewEntry",
        "releases.WhatsNewEntryTranslation",
    ),
    **_exempt(
        "how far a periodic sweep has got: a store name and a date",
        "core.SweepCursor",
    ),
    **_exempt(
        "catalogue and storefront content the merchant authored",
        "product.Attribute",
        "product.AttributeTranslation",
        "product.AttributeValue",
        "product.AttributeValueTranslation",
        "product.Brand",
        "product.Product",
        "product.HistoricalProduct",
        # Contact details recorded to be shown on the product pages, as the
        # law asks; they are printed on the products too.
        "product.Manufacturer",
        "product.ProductAttribute",
        "product.ProductCategory",
        "product.ProductCategoryImage",
        "product.ProductCategoryImageTranslation",
        "product.ProductCategoryTranslation",
        "product.ProductHighlight",
        "product.ProductHighlightTranslation",
        "product.ProductImage",
        "product.ProductImageTranslation",
        "product.ProductPriceSpell",
        "product.ProductRelation",
        "product.ProductTranslation",
        "product.ProductVariantGroup",
        "product.ProductVariantGroupTranslation",
        "blog.BlogCategory",
        "blog.BlogCategoryTranslation",
        "blog.BlogPost",
        "blog.BlogPostTranslation",
        "blog.BlogQuizQuestion",
        "blog.BlogQuizQuestionTranslation",
        "blog.BlogSeries",
        "blog.BlogSeriesTranslation",
        "blog.BlogTag",
        "blog.BlogTagTranslation",
        # The videos the store's texts embed, and YouTube's public details of
        # them.
        "videos.EmbeddedVideo",
        "videos.YouTubeVideo",
        "tag.Tag",
        "tag.TagTranslation",
        "tag.TaggedItem",
        "page_config.ContentPage",
        "builder.BuilderDocument",
        "builder.BuilderVersion",
        "builder.BuilderRelease",
        "builder.BuilderReference",
        "builder.BuilderPageText",
        "builder.MediaAsset",
        "builder.MediaAssetTranslation",
        "builder.BuilderScheduledPublish",
        # A copy of a draft or a version above, as it was before a rewrite,
        # and its run: the decisions kept there are library image ids and alt
        # text for them, which is what ``MediaAssetTranslation`` holds.
        "builder.BuilderRewriteBackup",
        "builder.BuilderRewriteRun",
        "page_config.ContentPageTranslation",
        "page_config.LegalDocumentVersion",
        "user.SubscriptionTopic",
        "user.SubscriptionTopicTranslation",
        "loyalty.LoyaltyTier",
        "loyalty.LoyaltyTierTranslation",
        "recommendation.RecommendationCandidate",
        "recommendation.RecommendationSlot",
    ),
    **_exempt(
        "store configuration (payment, shipping, pricing, promotion and "
        "B2B rules); carriers' public network data (stations, lockers)",
        "b2b.CustomerGroup",
        "b2b.PriceListItem",
        "pay_way.PayWay",
        "pay_way.PayWayShippingExclusion",
        "pay_way.PayWayTranslation",
        "shipping.ShippingProvider",
        "shipping.ShippingRate",
        "shipping.HistoricalShippingRate",
        "shipping.ShippingZone",
        "shipping.ShippingZoneRegion",
        "shipping.HistoricalShippingZone",
        "shipping.HistoricalShippingZoneRegion",
        "shipping_acs.AcsStation",
        "shipping_acs.AcsPickupList",
        "shipping_acs.AcsPickupListRun",
        "shipping_boxnow.BoxNowLocker",
        "promotion.Promotion",
        "promotion.PromotionTranslation",
        "promotion.CartPromotionCode",
        "loyalty.LoyaltyPause",
        "giftcard.GiftCardPause",
        "extra_settings.Setting",
        "texts.TextOverride",
        "texts.HistoricalTextOverride",
        "builder.BrandGuide",
        "builder.HistoricalBrandGuide",
        "emails.EmailSwitch",
        "emails.HistoricalEmailSwitch",
        "newsletter.NewsletterCampaign",
        "newsletter.NewsletterCampaignTranslation",
        "newsletter.HistoricalNewsletterCampaign",
        "newsletter.CampaignProduct",
        "allauth_idp_oidc.Client",
        "redirects.Redirect",
    ),
    **_exempt(
        "operational record of an order, keyed by an opaque id: amounts, "
        "stock, counters, provider references; the buyer's identity lives "
        "on the Order and the account, both scrubbed",
        "order.CreditCounter",
        "order.InvoiceCounter",
        "order.ReturnCounter",
        "order.OrderAttribution",
        "order.OrderLegalAcceptance",
        "order.OrderVatLine",
        "order.OrderWithdrawalItem",
        "order.CreditAllocation",
        "order.RefundNotification",
        "order.VivaWebhookEvent",
        "order.PendingPaymentFee",
        "cart.CartAttribution",
        "cart.CartItem",
    ),
    **_exempt(
        "pseudonymous link to an account: it carries no identity of its "
        "own and the account is scrubbed",
        "loyalty.Referral",
        "loyalty.ReferralReward",
        "product.ProductFavourite",
        "product.ProductReview",
        "blog.BlogComment",
        "blog.BlogQuizCompletion",
        "notification.NotificationUser",
        "search.SearchClick",
        "tenant.UserTenantMembership",
    ),
    **_exempt(
        "platform staff identity or the platform's own record: staging "
        "keeps operator logins, and these rows are operator-made",
        "tenant.PlatformStaffToken",
        "tenant.TenantArchive",
        "tenant.TenantDomain",
    ),
    **_exempt(
        "a staff decision about a lost dispute: a yes/no, a timestamp and "
        "the platform staff member's id, nothing about the customer; "
        "staging keeps operator identities",
        "order.ChargebackDecision",
    ),
}

#: Individual fields that look personal (an e-mail or phone column, an IP,
#: a name-shaped attribute) and are deliberately kept, with the reason.
#: What they hold is no leak wherever else it stands: a store's owner can be
#: a customer with the store's own mailbox, and that address is on every page.
NOT_PERSONAL_FIELDS: dict[str, str] = {
    "extra_settings.Setting.value_email": (
        "store configuration: the published business mailbox, not a customer"
    ),
    "tenant.Tenant.contact_email": (
        "the store's published contact mailbox, shown on its storefront"
    ),
    "tenant.Tenant.from_email": (
        "the store's sender address, tied to its SPF/DKIM domain"
    ),
    "tenant.HistoricalTenant.contact_email": (
        "the store's published contact mailbox, shown on its storefront"
    ),
    "tenant.HistoricalTenant.from_email": (
        "the store's sender address, tied to its SPF/DKIM domain"
    ),
    "product.Manufacturer.email": (
        "a business contact recorded to be shown on the product pages"
    ),
    "product.Manufacturer.responsible_email": (
        "a business contact recorded to be shown on the product pages"
    ),
    "shipping_acs.AcsStation.city": "a carrier branch, public network data",
    "shipping_acs.AcsStation.phone": "a carrier branch, public network data",
    "shipping_acs.AcsStation.postal_code": (
        "a carrier branch, public network data"
    ),
    "shipping_boxnow.BoxNowLocker.postal_code": (
        "a locker's location, public network data"
    ),
    "shipping_boxnow.BoxNowParcelEvent.postal_code": (
        "the locker or depot where the parcel event happened, not the recipient"
    ),
}

#: Text, list, file and UUID columns of a model that holds personal data, kept
#: because they hold none themselves. Every one must be here or in its ``Scrub``: a payout's
#: "customer reference" sounds like nothing personal and carries the bearer
#: UUID of the order.
KEPT_COLUMNS: dict[str, str] = {
    **_exempt(
        "a random id that opens nothing to whoever holds it: what reads a row "
        "by one also asks for a sign-in, a signed token or a bearer UUID",
        "agent.AgentChange.id",
        "b2b.BusinessProfile.uuid",
        "blog.BlogAuthor.uuid",
        "contact.Contact.uuid",
        "contact.Feedback.uuid",
        "giftcard.GiftCard.uuid",
        "giftcard.GiftCardWithdrawal.uuid",
        "loyalty.PointsTransaction.uuid",
        "loyalty.ReferralCode.uuid",
        "order.Expense.uuid",
        "order.Invoice.uuid",
        "order.OrderHistory.uuid",
        "order.OrderItem.recommendation_impression_id",
        "order.OrderItem.uuid",
        "order.OrderItemHistory.uuid",
        "order.OrderWithdrawal.uuid",
        "order.RefundAttempt.idempotency_key",
        "order.RefundAttempt.request_id",
        "order.RetailCredit.uuid",
        "order.ReturnReceipt.uuid",
        "product.ProductAlert.uuid",
        "recommendation.RecommendationEvent.event_key",
        "recommendation.RecommendationEvent.impression_id",
        "shipping_acs.AcsShipment.uuid",
        "shipping_acs.HistoricalAcsShipment.uuid",
        "shipping_boxnow.BoxNowShipment.uuid",
        "shipping_boxnow.HistoricalBoxNowShipment.uuid",
        "user.UserAccount.uuid",
        "user.UserAddress.uuid",
        "user.UserSubscription.uuid",
    ),
    **_exempt(
        "the path of a private file, named by an id or a document number; "
        "the refresh does not copy the file",
        "order.Expense.attachment",
        "order.Invoice.document_file",
        "order.RetailCredit.document_file",
    ),
    **_exempt(
        "the catalogue's own name, code or language, not the buyer's",
        "order.OrderItem.product_name",
        "order.OrderItem.sku",
        "order.Order.billing_country",
        "user.UserSubscription.language",
    ),
    **_exempt(
        "the consent wording the store showed, the same for every visitor",
        "user.UserSubscription.consent_text",
    ),
    **_exempt(
        "a fiscal document's number, type, mark, amounts or the store's own "
        "identity as its seller",
        "order.Invoice.currency",
        "order.Invoice.invoice_number",
        "order.Invoice.mydata_error_code",
        "order.Invoice.mydata_invoice_type",
        "order.Invoice.mydata_series",
        "order.Invoice.mydata_uid",
        "order.Invoice.seller_snapshot",
        "order.Invoice.vat_breakdown",
        "order.Order.timologio_credit_number",
        "order.Order.timologio_invoice_number",
        "order.RetailCredit.credit_number",
        "order.RetailCredit.currency",
        "order.RetailCredit.mydata_error_code",
        "order.RetailCredit.mydata_invoice_type",
        "order.RetailCredit.mydata_series",
        "order.RetailCredit.mydata_uid",
        "order.RetailCredit.vat_breakdown",
        "order.ReturnReceipt.movement_close_code",
        "order.ReturnReceipt.mydata_error_code",
        "order.ReturnReceipt.mydata_invoice_type",
        "order.ReturnReceipt.mydata_series",
        "order.ReturnReceipt.mydata_uid",
        "order.ReturnReceipt.return_number",
    ),
    **_exempt(
        "the payment provider's name or its own id of a payment",
        "djstripe.Account.id",
        "giftcard.GiftCardPurchase.dispute_id",
        "giftcard.GiftCardPurchase.payment_id",
        "giftcard.GiftCardPurchase.provider_code",
        "giftcard.GiftCardPurchase.provider_transaction_id",
        "order.Order.payment_method",
        "order.PaymentTransaction.provider",
    ),
    **_exempt(
        "the carrier's name, or its number, code or status of a parcel",
        "order.Order.shipping_carrier",
        "order.Order.tracking_number",
        "shipping_acs.AcsApiCall.alias",
        "shipping_acs.AcsApiCall.reference_no",
        "shipping_acs.AcsApiCall.voucher_no",
        "shipping_acs.AcsCodPayout.customer_code",
        "shipping_acs.AcsCodPayout.row_fingerprint",
        "shipping_acs.AcsCodPayout.voucher_no",
        "shipping_acs.AcsTrackingEvent.checkpoint_action",
        "shipping_acs.AcsTrackingEvent.checkpoint_location",
        "shipping_acs.AcsTrackingEvent.event_fingerprint",
        "shipping_acs.AcsUnrecognisedVoucher.voucher_no",
        "shipping_acs.AcsVoucherHold.trial_request",
        "shipping_boxnow.BoxNowParcelEvent.data_fingerprint",
        "shipping_boxnow.BoxNowParcelEvent.display_name",
        "shipping_boxnow.BoxNowParcelEvent.parcel_state",
        "shipping_boxnow.BoxNowParcelEvent.webhook_message_id",
        *(
            f"shipping_acs.{model}.{column}"
            for model in ("AcsShipment", "HistoricalAcsShipment")
            for column in (
                "delivery_flag",
                "delivery_products",
                "raw_shipment_status",
                "returned_flag",
                "station_branch_destination",
                "station_destination_external_id",
                "voucher_no",
            )
        ),
        *(
            f"shipping_boxnow.{model}.{column}"
            for model in ("BoxNowShipment", "HistoricalBoxNowShipment")
            for column in (
                "delivery_request_id",
                "locker_external_id",
                "parcel_id",
            )
        ),
    ),
    **_exempt(
        "what an uploaded file is and how its virus scan ended, not its name",
        "contact.ContactAttachment.checksum",
        "contact.ContactAttachment.content_type",
        "contact.ContactAttachment.scan_detail",
    ),
    **_exempt(
        "which AI app asked for a change and to which record, by id",
        "agent.AgentChange.action",
        "agent.AgentChange.agent_client",
        "agent.AgentChange.agent_client_id",
        "agent.AgentChange.input_ids",
        "agent.AgentChange.target_id",
        "agent.AgentChange.target_type",
    ),
    **_exempt(
        "which sign-in provider an OAuth app is for",
        "socialaccount.SocialApp.name",
        "socialaccount.SocialApp.provider",
        "socialaccount.SocialApp.provider_id",
    ),
    **_exempt(
        "which caches a purge touched and what it removed",
        "core.CachePurgeLog.detail",
        "core.CachePurgeLog.schema_name",
        "core.CachePurgeLog.surfaces",
    ),
}

#: Store settings that say who the store is: its legal name, which for a sole
#: trader is a person's, and its published mailboxes and phones. They stay
#: (``extra_settings.Setting`` is configuration), the storefront and the legal
#: texts print them, and so they are no leak where the owner is a customer too.
STORE_IDENTITY_SETTINGS: tuple[str, ...] = (
    "CONTACT_EMAIL",
    "DATA_PROTECTION_OFFICER_CONTACT",
    "DEMO_ACCOUNT_B2B_EMAIL",
    "DEMO_ACCOUNT_EMAIL",
    "INVOICE_SELLER_DISTINCTIVE_TITLE",
    "INVOICE_SELLER_EMAIL",
    "INVOICE_SELLER_NAME",
    "INVOICE_SELLER_PHONE",
    "STORE_OFFICES",
)


def resolve(model) -> Scrub | Delete | str | None:
    """The decision for ``model``: a rule, a not-personal reason, or None."""
    label = model._meta.label
    if label in REGISTRY:
        return REGISTRY[label]
    keep = WIPE_APPS.get(model._meta.app_label)
    if keep is not None and model.__name__ not in keep:
        return Delete()
    if label in NOT_PERSONAL:
        return NOT_PERSONAL[label]
    return None


def concrete_models():
    return list(apps.get_models())
