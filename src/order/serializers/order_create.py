from django.utils.translation import gettext_lazy as _
from phonenumber_field.serializerfields import PhoneNumberField
from rest_framework import serializers

from b2b.validators import normalise_greek_vat
from core.enum import FloorChoicesEnum, LocationChoicesEnum
from core.utils.email import is_disposable_domain
from country import address as address_rules
from country.models import Country
from order.checkout.attribution import AGENT_PROTOCOLS, CLICK_ID_PARAMS
from order.checkout.billing import (
    BILLING_COUNTRY_INVALID,
    BillingCountryInvalid,
    InvoiceDetailsRefused,
    billing_fields,
    normalise_billing_country,
)
from order.checkout.ga4_context import (
    CLIENT_ID_MAX_LENGTH,
    CLIENT_ID_PATTERN,
    SESSION_ID_MAX_LENGTH,
    SESSION_ID_PATTERN,
)
from order.checkout.google_ads_context import (
    CLICK_ID_MAX_LENGTH,
    CLICK_ID_PATTERN,
)
from order.checkout.quote_types import ShippingChoice
from order.enum.create_error import OrderCreateErrorType
from order.enum.document_type import OrderCreateDocumentTypeEnum
from order.serializers.quote import (
    CheckoutQuoteSerializer,
    ExpectedTotalSerializer,
    PickupPointSerializer,
)
from page_config.legal_documents import CHECKOUT_CONSENT_SLUGS
from region.models import Region
from shipping.api_errors import SHIPPING_PROVIDER_REQUIRED_MESSAGE
from shipping.enum import ShippingKind
from shipping.interfaces import (
    PICKUP_POINT_IN_ANOTHER_COUNTRY,
    PICKUP_POINT_UNAVAILABLE,
    PickupPointInAnotherCountry,
    PickupPointUnknown,
    get_provider,
    is_registered,
    providers_by_field_rank,
)
from shipping.services import ShippingService
from shipping.zones import destination_errors


class Ga4ContextSerializer(serializers.Serializer):
    """The shopper's Google Analytics identity, from their own GA tag.

    Refused when malformed, never trimmed or repaired: a wrong id would send
    a purchase to a visitor who does not exist. The storefront sends the
    object only for a shopper who accepted analytics cookies.
    """

    client_id = serializers.RegexField(
        CLIENT_ID_PATTERN,
        max_length=CLIENT_ID_MAX_LENGTH,
        trim_whitespace=False,
        help_text=_(
            "The GA client id as the tag uses it: two numbers joined by a "
            "dot, e.g. ``1234567890.1234567890`` (the ``_ga`` cookie "
            "without its ``GA1.1.`` prefix)."
        ),
    )
    session_id = serializers.RegexField(
        SESSION_ID_PATTERN,
        max_length=SESSION_ID_MAX_LENGTH,
        trim_whitespace=False,
        required=False,
        help_text=_(
            "The GA session id of the visit, digits only. Leave it out when "
            "the tag has no session: the server never makes one up."
        ),
    )
    ad_user_data = serializers.BooleanField(
        help_text=_(
            "Whether the shopper consented to sending their data to Google "
            "for advertising (Consent Mode ``ad_user_data``)."
        )
    )
    ad_personalization = serializers.BooleanField(
        help_text=_(
            "Whether the shopper consented to personalised advertising "
            "(Consent Mode ``ad_personalization``)."
        )
    )


class GoogleAdsContextSerializer(serializers.Serializer):
    """The shopper's Google Ads click identifier and ad consent: the click id
    the storefront read from the landing URL and kept with ad consent, as
    Google's "capture and store the GCLID" guide describes.

    Refused when malformed, never trimmed or repaired: a wrong click id would
    credit a click that never happened. The storefront sends the object only
    for a shopper who accepted advertising cookies. Where more than one click
    id arrives, the server sends the first of ``gclid``, ``gbraid``,
    ``wbraid`` (``google_ads_dm.services``): a click carries one.
    """

    gclid = serializers.RegexField(
        CLICK_ID_PATTERN,
        max_length=CLICK_ID_MAX_LENGTH,
        trim_whitespace=False,
        required=False,
        help_text=_(
            "The Google Ads click id of the visit (``gclid``). Leave it "
            "out when the shopper did not arrive from a Google ad."
        ),
    )
    gbraid = serializers.RegexField(
        CLICK_ID_PATTERN,
        max_length=CLICK_ID_MAX_LENGTH,
        trim_whitespace=False,
        required=False,
        help_text=_(
            "The Google Ads click id of an iOS web-to-app visit (``gbraid``)."
        ),
    )
    wbraid = serializers.RegexField(
        CLICK_ID_PATTERN,
        max_length=CLICK_ID_MAX_LENGTH,
        trim_whitespace=False,
        required=False,
        help_text=_(
            "The Google Ads click id of an iOS app-to-web visit (``wbraid``)."
        ),
    )
    ad_user_data = serializers.BooleanField(
        help_text=_(
            "Whether the shopper consented to sending their data to Google "
            "for advertising (Consent Mode ``ad_user_data``)."
        )
    )
    ad_personalization = serializers.BooleanField(
        help_text=_(
            "Whether the shopper consented to personalised advertising "
            "(Consent Mode ``ad_personalization``)."
        )
    )


class OrderAttributionInputSerializer(serializers.Serializer):
    """The acquisition signals the storefront captured for this tab.

    Untrusted analytics — anyone can type a UTM — so nothing here is
    rejected for its content, only for its shape: a checkout must never
    fail over a strange referrer. Overlong strings are cut to their
    column when the order's attribution is classified, the referrer is
    reduced to its host there, and click ids are parameter NAMES, never
    values.
    """

    utm_source = serializers.CharField(required=False, allow_blank=True)
    utm_medium = serializers.CharField(required=False, allow_blank=True)
    utm_campaign = serializers.CharField(required=False, allow_blank=True)
    click_ids = serializers.ListField(
        child=serializers.ChoiceField(choices=list(CLICK_ID_PARAMS)),
        required=False,
        help_text=_(
            "Names of the ad click-id parameters the landing URL "
            "carried. Their values are never sent."
        ),
    )
    referrer = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text=_(
            "The landing page's ``document.referrer``. Only its host is "
            "kept, and not at all when it is one of the store's own "
            "domains."
        ),
    )
    landing_path = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text=_("Path of the first page, without its query string."),
    )
    agent_protocol = serializers.ChoiceField(
        choices=list(AGENT_PROTOCOLS),
        required=False,
        help_text=_(
            "Set by the agent gateway for an order an AI agent placed "
            "over UCP, ACP or MCP."
        ),
    )


class ShownLegalDocumentSerializer(serializers.Serializer):
    """The version of a checkout legal text the buyer was shown."""

    slug = serializers.ChoiceField(
        choices=CHECKOUT_CONSENT_SLUGS,
        help_text=_("The legal page's slug."),
    )
    content_hash = serializers.RegexField(
        r"^[0-9a-f]{64}\Z",
        help_text=_(
            "The page's contentHashes entry for the order's language, as "
            "served with the text shown."
        ),
    )


class OrderCreateFromCartSerializer(PickupPointSerializer):
    """
    Serializer for creating orders from cart.

    Every pay way creates the order before any payment, whatever its
    ``settlement``:
    1. ``online``: the balance left after deductions (gift cards,
       promotions, loyalty points) is paid afterwards. In storefront
       checkout the shopper pays it on the provider's hosted page (Viva
       Wallet, Stripe). Deductions that cover the whole total settle the
       order at once, with no provider charge.
    2. Any other settlement (courier cash, carrier terminal, offline
       transfer): money is collected later.

    The order is created from an existing cart identified via X-Cart-Id header.
    Cart is NOT sent in request body - it's retrieved from the header using CartService.
    """

    # Payment method (required for all flows)
    pay_way_id = serializers.IntegerField(
        required=True, help_text=_("Payment method ID")
    )

    # Shipping address fields (required for all flows)
    first_name = serializers.CharField(
        max_length=150, required=True, help_text=_("Customer first name")
    )
    last_name = serializers.CharField(
        max_length=150, required=True, help_text=_("Customer last name")
    )
    email = serializers.EmailField(
        required=True, help_text=_("Customer email address")
    )
    # The buyer's own address: required for a home delivery. A
    # pickup-point order is delivered to the point, whose address
    # replaces it (``_deliver_to_pickup_point``).
    street = serializers.CharField(
        max_length=255,
        required=False,
        allow_blank=True,
        help_text=_(
            "Street name, or the whole street line with its number after "
            "the name (Ermou 12) when streetNumber is not sent. Required "
            "for a home delivery; a pickup-point order takes the point's "
            "address instead."
        ),
    )
    # The courier voucher needs a number: without this field it is split
    # from ``street`` (``address_rules.split_street_line``), and a line
    # with none is refused, so the order always stores both.
    street_number = serializers.CharField(
        max_length=50,
        required=False,
        allow_blank=True,
        help_text=_(
            "Street number. Optional: without it, street must end in the "
            "number, which is split from it; a street with no number is "
            "refused with code street_number_missing on street."
        ),
    )
    address_line_2 = serializers.CharField(
        max_length=255,
        required=False,
        allow_blank=True,
        help_text=_(
            "What the street line does not hold: a flat, a floor, a "
            "building. Optional free text, printed under the street and "
            "given to the courier."
        ),
    )
    city = serializers.CharField(
        max_length=100,
        required=False,
        allow_blank=True,
        help_text=_(
            "City name. Required for a home delivery; a pickup-point order "
            "takes the point's city instead."
        ),
    )
    zipcode = serializers.CharField(
        max_length=20,
        required=False,
        allow_blank=True,
        help_text=_(
            "Postal/ZIP code. Must match the country's "
            "``postal_code_pattern``; stored normalised (trimmed, "
            "upper-case, single spaces). Required for a home delivery; a "
            "pickup-point order takes the point's postcode instead."
        ),
    )
    country_id = serializers.CharField(
        required=True, help_text=_("Country alpha-2 code (e.g., 'GR', 'US')")
    )
    region_id = serializers.CharField(
        required=False,
        allow_null=True,
        allow_blank=True,
        help_text=_("Region alpha code"),
    )
    phone = PhoneNumberField(
        required=True, help_text=_("Customer phone number")
    )
    customer_notes = serializers.CharField(
        max_length=500,
        required=False,
        allow_blank=True,
        help_text=_("Customer notes or special instructions"),
    )
    # ChoiceField, not CharField: the MODEL constrains both of these to
    # their enum, and the generated OpenAPI read schema types them as
    # that enum — but `choices` is not enforced by Postgres and this
    # serializer never validated it, so any client could store free
    # text here. The demo seeder wrote a literal "3" and every order it
    # touched then failed the storefront's response parsing with a 422,
    # which the account's order list renders as "an error occurred":
    # a write that is accepted and then makes its own page unreadable.
    # The storefront has always sent enum members — `addresses/new.vue`
    # offers a select — so this rejects nothing a real client sends.
    floor = serializers.ChoiceField(
        choices=FloorChoicesEnum.choices,
        required=False,
        allow_blank=True,
        help_text=_("Floor, as a FloorChoicesEnum member (e.g. FIRST_FLOOR)"),
    )
    location_type = serializers.ChoiceField(
        choices=LocationChoicesEnum.choices,
        required=False,
        allow_blank=True,
        help_text=_("Location, as a LocationChoicesEnum member (e.g. HOME)"),
    )

    # B2B billing identity — required only when the buyer wants a
    # proper Τιμολόγιο Πώλησης (document_type=INVOICE). Normalised and
    # cross-validated in ``validate()`` so the Order row always has a
    # consistent (document_type, VAT) pair.
    billing_vat_id = serializers.CharField(
        max_length=12,
        required=False,
        allow_blank=True,
        help_text=_(
            "Buyer tax number (ΑΦΜ). Required when ``document_type`` "
            "is INVOICE; 9 digits for Greek ΑΦΜ, leading EL/GR "
            "prefix is stripped automatically."
        ),
    )
    billing_country = serializers.CharField(
        max_length=2,
        required=False,
        allow_blank=True,
        help_text=_(
            "ISO 3166-1 alpha-2 country code for the buyer's tax "
            "identity. A blank value means the buyer did not state one "
            "(informational, for staff who issue the invoice)."
        ),
    )
    document_type = serializers.ChoiceField(
        choices=OrderCreateDocumentTypeEnum.choices,
        required=False,
        default=OrderCreateDocumentTypeEnum.RECEIPT,
        help_text=_(
            "RECEIPT (Α.Λ.Π., Tier A — retail) or INVOICE (Τιμολόγιο "
            "Πώλησης, Tier B — B2B). Selecting INVOICE requires a "
            "valid ``billing_vat_id``."
        ),
    )
    # Company requisites for the invoice document. Optional at the field
    # level because a RECEIPT order has no use for them; ``validate()``
    # requires the identity trio on INVOICE orders.
    billing_company_name = serializers.CharField(
        max_length=255,
        required=False,
        allow_blank=True,
        help_text=_("Company legal name (Επωνυμία) for the invoice"),
    )
    billing_tax_office = serializers.CharField(
        max_length=100,
        required=False,
        allow_blank=True,
        help_text=_("Company tax office (ΔΟΥ)"),
    )
    billing_activity = serializers.CharField(
        max_length=255,
        required=False,
        allow_blank=True,
        help_text=_("Company business activity (Δραστηριότητα)"),
    )
    billing_street = serializers.CharField(
        max_length=255,
        required=False,
        allow_blank=True,
        help_text=_(
            "Company registered address street — blank copies the "
            "shipping street on INVOICE orders"
        ),
    )
    billing_street_number = serializers.CharField(
        max_length=50, required=False, allow_blank=True
    )
    billing_city = serializers.CharField(
        max_length=100, required=False, allow_blank=True
    )
    billing_zipcode = serializers.CharField(
        max_length=20, required=False, allow_blank=True
    )

    # Loyalty points redemption (optional)
    loyalty_points_to_redeem = serializers.IntegerField(
        required=False,
        allow_null=True,
        min_value=0,
        help_text=_(
            "Number of loyalty points to redeem for discount on this order"
        ),
    )

    # Gift cards to settle (part of) the order with (optional)
    gift_card_codes = serializers.ListField(
        child=serializers.CharField(max_length=32),
        required=False,
        allow_empty=True,
        max_length=3,
        help_text=_(
            "Gift card codes to redeem against this order (max 3). "
            "When they cover the full total, the order is settled at "
            "once and no provider charge happens at all."
        ),
    )

    # Shipping abstraction: ``(shipping_provider_code, shipping_kind)``
    # is the single source of truth for carrier dispatch. Validated
    # against the in-memory carrier registry; the dynamic home-delivery
    # auto-router fills ``shipping_provider`` server-side when callers
    # send only ``shipping_kind="home_delivery"``.
    shipping_provider_code = serializers.SlugField(
        max_length=32,
        required=False,
        allow_blank=True,
        help_text=_("Carrier code from /api/v1/shipping/options (e.g. 'acs')."),
    )
    shipping_kind = serializers.ChoiceField(
        choices=[
            ("home_delivery", _("Home delivery")),
            ("pickup_point", _("Pickup point / locker")),
        ],
        required=False,
        help_text=_("Generic fulfilment kind, independent of provider."),
    )
    # Then each carrier's options for the order (``checkout_fields``
    # outside its ``location_keys``): ``get_fields``. Its pickup point is
    # on ``PickupPointSerializer``.

    # ---------- The total the buyer was shown ----------
    # Required: the order is created only at the total the buyer saw
    # (``OrderTotalChangedError``, 409 ``total_changed``).
    expected_total = ExpectedTotalSerializer(
        write_only=True,
        help_text=_(
            "The total the buyer was shown: ``expectedTotal`` of "
            "``POST /cart/quote``. The order is created only if it is "
            "exactly the amount due computed now; otherwise the answer is "
            "409 ``total_changed`` with the new quote and nothing is "
            "created."
        ),
    )
    expected_cart_digest = serializers.CharField(
        write_only=True,
        max_length=64,
        help_text=_(
            "The ``cartDigest`` of the ``POST /cart/quote`` the buyer was "
            "shown. The order is created only if it is made of "
            "exactly what that quote priced (lines, promotions, delivery, "
            "pickup point); otherwise the answer is 409 "
            "``cart_changed`` with the new quote and nothing is created."
        ),
    )

    # ---------- Meta Conversions API context ----------
    # Forwarded by the Nuxt ``server/api/orders/index.post.ts`` proxy
    # at order creation. Persisted on ``order.metadata['meta']`` so
    # the server-side Purchase/InitiateCheckout/Refund dispatchers
    # can build a ``UserData`` payload with the same fbp/fbc cookies
    # the browser pixel saw — the *only* way to reach a high
    # Event Match Quality score on Meta's side. Strictly write-only;
    # never serialised on Order detail responses.
    meta = serializers.DictField(
        required=False,
        allow_null=True,
        write_only=True,
        help_text=_(
            "Meta Pixel context: keys ``fbp``, ``fbc``, "
            "``client_user_agent``, ``event_ids`` (dict of {purchase, "
            "initiate_checkout, add_payment_info}), ``consent`` (dict "
            "with ``ads`` boolean). A ``client_ip_address`` sent here is "
            "ignored: the server sets it from the verified edge address. "
            "Empty dict / null when the customer declined marketing "
            "cookies; the CAPI dispatcher then skips the send."
        ),
    )

    # ---------- GA4 Measurement Protocol context ----------
    # The server-side leg of the storefront's GA4 ``purchase``
    # (``ga4_mp``) needs the client id the browser's tag holds. Persisted
    # on ``order.metadata['ga4']`` as sent (it is validated, never
    # repaired), and never serialised on Order detail responses.
    #
    # Named ``ga_4``, not ``ga4``: the camel-case parser underscores a
    # digit (``ga4`` on the wire becomes ``ga_4``), and the schema writes
    # the field back as ``ga4``, which is the name a client sends.
    ga_4 = Ga4ContextSerializer(
        required=False,
        write_only=True,
        help_text=_(
            "The shopper's Google Analytics identity, sent only when they "
            "accepted analytics cookies. Without it the order is not "
            "reported to Google Analytics from the server."
        ),
    )

    # ---------- Google Ads Data Manager context ----------
    # The server-side leg of the storefront's Google Ads purchase
    # (``google_ads_dm``) needs the click id the browser's tag holds.
    # Persisted on ``order.metadata['google_ads']`` as sent (validated,
    # never repaired), and never serialised on Order detail responses.
    google_ads = GoogleAdsContextSerializer(
        required=False,
        write_only=True,
        help_text=_(
            "The shopper's Google Ads click id and advertising consent, "
            "sent only when they accepted advertising cookies. Without it "
            "the order is not reported to Google Ads from the server."
        ),
    )

    # ---------- The agent checkout ----------
    # Sent by the agent gateway alone, and believed only beside its shared
    # secret (``X-Internal-Gateway``), as ``attribution.agent_protocol``.
    agent_checkout = serializers.UUIDField(
        required=False,
        write_only=True,
        help_text=_(
            "Set by the agent gateway: the id of its checkout. A checkout "
            "places one order: a repeat with the same id is answered with "
            "the order it placed, and creates nothing."
        ),
    )

    # ---------- Acquisition source ----------
    # Sent by the storefront with the shopper's own submit, and by the
    # agent gateway (``agent_protocol`` only). Classified and stored on
    # ``OrderAttribution`` in the creation transaction; absent means a
    # ``direct`` row, never a refused order.
    attribution = OrderAttributionInputSerializer(
        required=False, write_only=True
    )

    # ---------- Legal acceptance ----------
    # The buyer accepts the store's terms of use and privacy policy by
    # ordering: the storefront sends its checkout consent, the agent
    # gateway the completion of a checkout that linked both. Each order
    # records the version of each it was placed under
    # (``OrderLegalAcceptanceService``).
    terms_accepted = serializers.BooleanField(
        write_only=True,
        help_text=_(
            "The buyer accepts the store's terms of use and privacy "
            "policy. Must be true."
        ),
    )

    legal_documents = ShownLegalDocumentSerializer(
        many=True,
        required=False,
        write_only=True,
        help_text=_(
            "The version of each of the terms of use and the privacy "
            "policy the buyer was shown, each named once. A version that "
            "is no longer the one in force refuses the order with 409 "
            "legal_document_changed. Optional for now; it will be "
            "required."
        ),
    )

    def validate_terms_accepted(self, value: bool) -> bool:
        if not value:
            raise serializers.ValidationError(
                _("Accept the terms of use to place your order."),
                code="terms_not_accepted",
            )
        return value

    def validate_legal_documents(
        self, value: list[dict[str, str]]
    ) -> dict[str, str]:
        """The version shown of each checkout legal text, by slug."""
        shown = {
            document["slug"]: document["content_hash"] for document in value
        }
        if len(shown) != len(value):
            raise serializers.ValidationError(
                _("Name each legal document once."),
                code="legal_document_repeated",
            )
        if set(shown) != set(CHECKOUT_CONSENT_SLUGS):
            raise serializers.ValidationError(
                _(
                    "Send the version of both the terms of use and the "
                    "privacy policy."
                ),
                code="legal_document_missing",
            )
        return shown

    def validate_email(self, value: str) -> str:
        """Validate email is not from disposable domain."""
        if not value:
            raise serializers.ValidationError(
                _("Email is required."), code="email_required"
            )

        email_domain = value.split("@")[-1]
        if is_disposable_domain(email_domain):
            raise serializers.ValidationError(
                _("Try using a different email address."),
                code="email_disposable",
            )
        return value

    def validate_billing_vat_id(self, value: str) -> str:
        """Strip ``EL`` / ``GR`` prefix then enforce 9-digit Greek ΑΦΜ.

        The prefix is VIES-convention but AADE's ``vatNumber`` field
        is unprefixed (error 104 otherwise). Normalising at the API
        boundary means both the admin and the PDF see the canonical
        value and we don't scatter normalisation across the pipeline.
        """
        if not value:
            return ""
        return normalise_greek_vat(value)

    def validate_billing_country(self, value: str) -> str:
        """Normalise to uppercase ISO-alpha2; allow empty."""
        try:
            return normalise_billing_country(value)
        except BillingCountryInvalid as exc:
            raise serializers.ValidationError(
                BILLING_COUNTRY_INVALID, code="country_code_invalid"
            ) from exc

    def get_fields(self):
        """The fields, and after ``shipping_kind`` every registered
        carrier's options for the order (its ``checkout_fields`` outside
        its ``location_keys``, by its ``field_rank``)."""
        options = {
            name: field
            for carrier in providers_by_field_rank()
            for name, field in carrier.checkout_fields().items()
            if name not in carrier.location_keys
        }
        fields = {}
        for name, field in super().get_fields().items():
            fields[name] = field
            if name == "shipping_kind":
                fields.update(options)
        return fields

    def validate(self, attrs):
        """Cross-field rules for B2B invoicing, the carrier and the
        delivery address.

        1. B2B invoice details and the ``b2b_invoicing`` gate are judged
           by :mod:`order.checkout.billing` (:func:`billing_fields`).
        2. A pickup-point order names its carrier, and the carrier named
           is active (``_validate_carrier``).
        3. A home delivery's address is required and passes
           ``country.address`` for its country, and the postcode
           is stored normalised. A street sent without ``street_number``
           is one line, split by ``split_street_line``; the errors of its
           number are the line's.
        4. A pickup-point order is delivered to the point: its address,
           from the carrier's catalogue, is the order's delivery address,
           and the buyer's own is neither required nor kept. It is
           resolved last, after every cheaper check, because a point the
           catalogue misses starts a resync of it.
        """
        country = Country.objects.filter(alpha_2=attrs["country_id"]).first()
        if country is None:
            raise serializers.ValidationError(
                {"country_id": _("Select a valid country.")},
                code="country_invalid",
            )
        self._validate_carrier(attrs)
        pickup = attrs.get("shipping_kind") == ShippingKind.PICKUP_POINT
        if not pickup:
            self._validate_home_address(attrs, country)

        try:
            attrs.update(billing_fields(attrs, pickup=pickup))
        except InvoiceDetailsRefused as exc:
            raise serializers.ValidationError(
                exc.errors, code=exc.code
            ) from exc

        # NOTE: pay-way active + carrier-compatibility is enforced in the
        # view (``PayWayQuote.offered_pay_way``) where the PayWay row is
        # resolved from the DB — keeping this cross-field validator free
        # of DB pay-way lookups.

        # Last: resolving the point can resync a carrier's catalogue, so
        # every cheaper refusal of the body has run before it.
        if pickup:
            self._deliver_to_pickup_point(attrs)

        return attrs

    def _validate_carrier(self, attrs) -> None:
        """The carrier of the delivery: named for a pickup point, and
        active. The pickup point itself is the carrier's
        ``location_keys``, refused when missing by
        :meth:`_deliver_to_pickup_point` for every carrier alike."""
        provider_code = attrs.get("shipping_provider_code")
        shipping_kind = attrs.get("shipping_kind")

        # A locker / pickup-point order MUST name its carrier. Without a
        # provider code the service-layer payload validation
        # (``ShippingService.validate_order_payload``, gated on a truthy
        # code) never runs, so the carrier's locker/station requirement is
        # skipped and the order is created with NO shipping provider — no
        # shipment row is ever minted and it silently never ships. The
        # frontend always pairs the two; a direct API call or stale client
        # cache can omit the code.
        if shipping_kind == "pickup_point" and not provider_code:
            raise serializers.ValidationError(
                {"shipping_provider_code": SHIPPING_PROVIDER_REQUIRED_MESSAGE},
                code="shipping_provider_required",
            )

        # ``ShippingProvider.is_active`` is the master switch — a provider
        # hidden from checkout must stay unusable even if a stale client
        # still POSTs its code. ``/api/v1/shipping/options`` already
        # filters on it; re-check here because order creation resolves the
        # code without re-checking. Applies to every carrier (the previous
        # guard only covered BoxNow, leaving ACS unchecked).
        if (
            provider_code
            and ShippingService.active_provider(provider_code) is None
        ):
            raise serializers.ValidationError(
                {
                    "shipping_provider_code": _(
                        "The selected shipping provider is currently "
                        "unavailable."
                    )
                },
                code="shipping_provider_unavailable",
            )

    def _validate_home_address(self, attrs, country: Country) -> None:
        """The buyer's address a home delivery goes to (rule 4)."""
        missing = {
            field: [self.fields[field].error_messages["required"]]
            for field in ("street", "city", "zipcode")
            if not (attrs.get(field) or "").strip()
        }
        if missing:
            raise serializers.ValidationError(missing, code="required")
        if errors := address_rules.region_errors(
            attrs["country_id"], attrs.get("region_id")
        ):
            raise serializers.ValidationError(errors, code="region_invalid")
        # A region the store's home deliveries skip, while they reach
        # the rest of its country (its shipping zones), is refused on the
        # region: no carrier would take it there. A country they do not
        # reach at all is the delivery's refusal (``shipping_unavailable``).
        errors = destination_errors(
            attrs["country_id"],
            attrs.get("region_id"),
            region_field="region_id",
        )
        if "region_id" in errors:
            raise serializers.ValidationError(
                {"region_id": errors["region_id"]}, code="region_not_served"
            )
        region = None
        if attrs.get("region_id"):
            region = Region.objects.filter(alpha=attrs["region_id"]).first()
        one_line = not (attrs.get("street_number") or "").strip()
        if one_line:
            split = address_rules.split_street_line(attrs["street"])
            if split is None:
                raise serializers.ValidationError(
                    {"street": [address_rules.street_number_missing()]},
                    code="street_number_missing",
                )
            street, number = split
            # Fields are validated before ``validate``: the number split
            # from the line gets the checks of the field it replaces.
            try:
                self.fields["street_number"].run_validation(number)
            except serializers.ValidationError as e:
                raise serializers.ValidationError(
                    {"street": e.detail}, code="street_number_invalid"
                ) from None
            attrs["street"], attrs["street_number"] = street, number
        errors = address_rules.address_errors(
            country=country,
            street=attrs["street"],
            street_number=attrs["street_number"],
            zipcode=attrs["zipcode"],
            region=region,
        )
        if one_line and "street_number" in errors:
            # The caller sent no number field: its error is the line's.
            errors.setdefault("street", []).extend(errors.pop("street_number"))
        if "region" in errors:
            # The rule names the model field; this body's is ``region_id``.
            errors["region_id"] = errors.pop("region")
        if errors:
            raise serializers.ValidationError(errors)
        attrs["zipcode"] = address_rules.normalize_postcode(attrs["zipcode"])

    def _deliver_to_pickup_point(self, attrs) -> None:
        """Make the pickup point's address the order's delivery address
        (rule 5).

        The one snapshot the receipt, the courier voucher and the order
        page read; the buyer's own address is not needed to deliver to a
        locker or a station, so it is not kept either. The point is the
        chosen carrier's own ``location_keys`` (``ShippingChoice.of``),
        its address the carrier's catalogue now, resynced once when it
        misses (``ShippingService.pickup_point_address``): a point neither
        holds is refused, as no address could be stored for it.
        """
        code = attrs["shipping_provider_code"]
        if not is_registered(code):
            raise serializers.ValidationError(
                {
                    "shipping_provider_code": _(
                        "The selected shipping provider is currently "
                        "unavailable."
                    )
                },
                code="shipping_provider_unavailable",
            )
        carrier = get_provider(code)
        location = dict(ShippingChoice.of(attrs).location)
        field = (
            carrier.location_keys[0]
            if carrier.location_keys
            else "shipping_provider_code"
        )
        if not location:
            raise serializers.ValidationError(
                {field: [_("Choose a pickup point.")]},
                code="pickup_point_required",
            )
        try:
            address = ShippingService.pickup_point_address(
                code, location, country_code=attrs["country_id"]
            )
        except PickupPointInAnotherCountry:
            raise serializers.ValidationError(
                {field: [PICKUP_POINT_IN_ANOTHER_COUNTRY]},
                code="pickup_point_in_another_country",
            ) from None
        except PickupPointUnknown:
            raise serializers.ValidationError(
                {field: [PICKUP_POINT_UNAVAILABLE]},
                code="pickup_point_unknown",
            ) from None
        street, number = address.street, address.street_number
        if not number:
            # Catalogues list the number in the street line ("Ιπποκράτους
            # 33"): split it as a buyer's line is, for the courier's two
            # voucher fields; a line that does not split stays whole.
            street, number = address_rules.split_street_line(street) or (
                street,
                "",
            )
        attrs["street"] = street
        attrs["street_number"] = number
        attrs["city"] = address.city
        attrs["zipcode"] = address_rules.normalize_postcode(address.postal_code)
        # Nothing else of the buyer's address is the point's: no region
        # (``ShippingChoice.of`` prices a pickup delivery without one), no
        # floor, no location type, no address line 2 (it would print under
        # the point's street and reach the courier's notes).
        attrs["region_id"] = None
        attrs["floor"] = ""
        attrs["location_type"] = ""
        attrs["address_line_2"] = ""


class OrderCreateErrorDetailSerializer(serializers.Serializer):
    type = serializers.ChoiceField(
        choices=OrderCreateErrorType.choices,
        help_text=_(
            "Stable code for why the order was refused. Branch on this, "
            "never on ``detail`` or ``cart``, which are in the request's "
            "language."
        ),
    )
    product_id = serializers.IntegerField(
        required=False, help_text=_("``insufficient_stock`` only.")
    )
    available = serializers.IntegerField(
        required=False, help_text=_("``insufficient_stock`` only.")
    )
    requested = serializers.IntegerField(
        required=False, help_text=_("``insufficient_stock`` only.")
    )
    code = serializers.CharField(
        required=False, help_text=_("``invalid_coupon`` only.")
    )
    document = serializers.CharField(
        required=False,
        help_text=_(
            "``legal_document_unavailable`` only: the slug of the legal "
            "page the store cannot show."
        ),
    )
    documents = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        help_text=_(
            "``legal_document_changed`` only: the slug of each legal page "
            "whose version shown is no longer the one in force."
        ),
    )
    reason = serializers.CharField(
        required=False,
        help_text=_("``invalid_coupon`` / ``invalid_gift_card`` only."),
    )
    quote = CheckoutQuoteSerializer(
        required=False,
        help_text=_(
            "``total_changed`` and ``cart_changed`` only: what checkout "
            "charges for the cart now. Show it and send its "
            "``expectedTotal``, and its ``cartDigest`` as "
            "``expectedCartDigest``, to order at it."
        ),
    )


class OrderCreateErrorSerializer(serializers.Serializer):
    """The 400 or 409 body of ``POST /order``.

    409 is ``legal_document_unavailable`` (a checkout legal text the
    store cannot show in the order's language) or ``total_changed``
    (the request's ``expectedTotal`` is not the amount due computed
    now) or ``cart_changed`` (its ``expectedCartDigest`` is not the
    cart digest computed now) or ``legal_document_changed`` (a
    ``legalDocuments`` version is not the one in force). Tell the last
    three by ``code`` and the status: their ``error.type`` is
    ``invalid_order_data`` until every client lists the new values.

    A refusal the order service understands carries ``error.type``; a
    malformed payload is DRF's field-error map instead (``{field:
    [messages]}``), which is why every key here is optional.
    """

    detail = serializers.CharField(required=False)
    code = serializers.CharField(
        required=False, help_text=_("The same value as ``error.type``.")
    )
    error = OrderCreateErrorDetailSerializer(required=False)
    cart = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        help_text=_(
            "``insufficient_stock`` / ``cart_invalid`` from the cart "
            "check: one message per problem, for display."
        ),
    )
    field_errors = serializers.DictField(
        child=serializers.ListField(child=serializers.CharField()),
        required=False,
    )
