"""What staging keeps as it is, and why.

The other half of ``rules.py``: whatever is neither named here nor kept for a
sign-in by a ``Scrub`` is replaced or deleted. ``NOT_PERSONAL`` names whole
models, ``NOT_PERSONAL_FIELDS`` and ``KEPT_COLUMNS`` single columns, and
``STORE_IDENTITY_SETTINGS`` the settings that say who the store is.
"""

from __future__ import annotations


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
        "product.ProductOfferSpell",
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
        "promotion.OfferPeriod",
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
        "tenant.TenantArchive",
        "tenant.TenantDomain",
    ),
    **_exempt(
        "when a store was told that its place for form answers fills up: a "
        "level and a timestamp",
        "forms.FormAnswersNotice",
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
    "tenant.Tenant.newsletter_from_email": (
        "the store's newsletter sender address, on that same domain"
    ),
    "tenant.HistoricalTenant.contact_email": (
        "the store's published contact mailbox, shown on its storefront"
    ),
    "tenant.HistoricalTenant.from_email": (
        "the store's sender address, tied to its SPF/DKIM domain"
    ),
    "tenant.HistoricalTenant.newsletter_from_email": (
        "the store's newsletter sender address, on that same domain"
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
        "an operator's own API token, which staging keeps with their login: "
        "its digest and the prefix it is looked up by, never the token",
        "tenant.PlatformStaffToken.digest",
        "tenant.PlatformStaffToken.token_key",
    ),
    **_exempt(
        "a random id that opens nothing to whoever holds it: what reads a row "
        "by one also asks for a sign-in, a signed token or a bearer UUID",
        "agent.AgentChange.id",
        "b2b.BusinessProfile.uuid",
        "blog.BlogAuthor.uuid",
        "contact.Contact.uuid",
        "contact.Feedback.uuid",
        "giftcard.GiftCard.delivery_ref",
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
        "a random value that ends a staff member's older sessions; it says "
        "nothing about the person and opens nothing",
        "user.UserAccount.security_stamp",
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
        "giftcard.GiftCardDispute.dispute_id",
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
