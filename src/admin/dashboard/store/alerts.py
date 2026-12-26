"""The store dashboard's alerts: what needs someone's attention.

``StoreAlerts`` is an Unfold component like the widgets in
``admin.dashboard.store.widgets``, rendered by the same layout
(``src/core/templates/admin/index.html``), and registered by importing
this module (``admin.apps.MyAdminConfig.ready``).

Alerts are the exception to caching by design: a merchant who fixes a
missing setting must see the banner go on the next load.
"""

from __future__ import annotations

from typing import Any

from django.db.models import Max, Min, Q
from django.utils.translation import gettext_lazy as _
from django.utils.translation import ngettext
from unfold.components import register_component

from admin.dashboard.alert import alert, inbox_alerts
from admin.dashboard.base import DashboardWidget
from admin.displays import link_cell
from admin.features import RETAIL_DOCUMENTS, store_features
from admin.navigation import changelist_link
from admin.setting_texts import SETTING_TEXTS
from builder.models import BuilderScheduledPublish, document_label
from builder.services.access import PUBLISH_PERMISSION
from core import store_settings
from emails import inboxes, setup
from newsletter.emails import NOT_STARTED_ADVICE, PAUSE_ADVICE
from newsletter.models import (
    NewsletterCampaign,
    NotStartedReason,
    PauseReason,
)
from order.accounting.credit_allocation.blockers import (
    beyond_receipt_orders,
    describe_blockers,
    understated_orders,
)
from order.accounting.credit_allocation.reversals import reversed_credits
from order.accounting.movement import loading_address
from order.accounting.mydata.config import (
    CREDENTIALS,
    REQUEST_TIMEOUT_MAX_SECONDS,
    MyDataRequirement,
    load_config,
)
from order.models import Order
from order.models.invoice import Invoice
from order.models.refund_attempt import RefundAttempt
from page_config.content_pages import pending_legal_reviews
from product.admin.filters import ManufacturerFilter
from product.models.manufacturer import Manufacturer
from product.models.product import Product
from tenant import legal_identity
from tenant.membership import bound_tenant


@register_component
class StoreAlerts(DashboardWidget):
    """What needs someone's attention, checked on every load.

    Legal-page updates go to whoever may edit content pages (the
    merchant). The legal-identity alerts go to whoever may change store
    settings (superusers, and the merchant's owner and admins - not
    staff), since that is where the fix is made. myDATA configuration
    goes to superusers.
    """

    def shape(self, data: None) -> dict[str, Any]:
        alerts = self._legal_updates() + self._failed_schedules()
        if self.request.user.has_perm("extra_settings.change_setting"):
            alerts += self._legal_identity()
        if self.is_superuser:
            alerts += self._mydata()
        if self.request.user.has_perm("order.view_retailcredit"):
            alerts += self._reversed_credits()
            alerts += self._uncovered_refunds()
            alerts += self._understated_receipts()
        if self.request.user.has_perm("order.change_order"):
            alerts += self._unknown_refunds()
            alerts += self._unfinished_returns()
            alerts += self._deferred_receipts()
        if self.request.user.has_perm("extra_settings.change_setting"):
            alerts += self._email_setup()
        if self.request.user.has_perm("emails.view_emailsuppression"):
            alerts += self._suppressed_inboxes()
        if self.request.user.has_perm("newsletter.send_campaign"):
            alerts += self._stopped_campaigns()
        if self.request.user.has_perm("product.change_product"):
            alerts += self._products_without_manufacturer()
        return {"alerts": alerts}

    def _stopped_campaigns(self) -> list[dict[str, Any]]:
        """The campaigns something other than the store's team paused, and the
        scheduled ones that did not start and nobody has touched since. The
        mail about them (``team.campaign_paused``,
        ``team.campaign_not_started``) does not arrive when the provider
        refuses the store's mail, so it is said here too."""
        campaigns = changelist_link(
            self.request, "newsletter.NewsletterCampaign"
        )
        if campaigns is None:
            return []
        paused = Q(status=NewsletterCampaign.Status.PAUSED) & ~Q(
            pause_reason=PauseReason.STAFF
        )
        unstarted = Q(status=NewsletterCampaign.Status.DRAFT) & ~Q(
            not_started_reason=""
        )
        alerts = []
        for campaign in NewsletterCampaign.objects.filter(paused | unstarted):
            if campaign.status == NewsletterCampaign.Status.PAUSED:
                icon, title = (
                    "pause_circle",
                    _("The campaign %(campaign)s is paused"),
                )
                reason = PauseReason(campaign.pause_reason)
                advice = PAUSE_ADVICE[reason]
            else:
                icon, title = (
                    "event_busy",
                    _("The campaign %(campaign)s did not start"),
                )
                reason = NotStartedReason(campaign.not_started_reason)
                advice = NOT_STARTED_ADVICE[reason]
            alerts.append(
                alert(
                    "warning",
                    icon,
                    title % {"campaign": campaign},
                    f"{reason.label}. {advice}",
                    link=(
                        f"{campaigns}?status__exact={campaign.status}",
                        _("Open the campaigns"),
                    ),
                )
            )
        return alerts

    def _products_without_manufacturer(self) -> list[dict[str, Any]]:
        """Products on sale whose page cannot say who makes them.

        Information, not a breach: Regulation (EU) 2023/988 leaves out food,
        medicines, living plants and others (art. 2(2)), and nothing here
        knows what a product is. So only a store that has recorded a
        manufacturer is told; one whose goods are all left out never is."""
        # None for staff of a store whose catalogue is off: they may change
        # products, but their admin has no such page.
        products = changelist_link(
            self.request,
            "product.Product",
            f"{ManufacturerFilter.parameter_name}="
            f"{ManufacturerFilter.MISSING}&active__exact=1",
        )
        if products is None or not Manufacturer.objects.exists():
            return []
        count = Product.objects.active().without_manufacturer().count()
        if not count:
            return []
        return [
            alert(
                "info",
                "factory",
                _("Products without a manufacturer"),
                ngettext(
                    "%(count)s active product has no manufacturer. If the "
                    "European product safety rules cover it, set the "
                    "manufacturer on its brand or on the product. Food, "
                    "feed, medicines, living plants and animals, plant "
                    "protection products and antiques are not covered.",
                    "%(count)s active products have no manufacturer. For "
                    "the ones the European product safety rules cover, set "
                    "the manufacturer on their brand or on the product. "
                    "Food, feed, medicines, living plants and animals, plant "
                    "protection products and antiques are not covered.",
                    count,
                )
                % {"count": count},
                link=(products, _("Open the products")),
            )
        ]

    def _suppressed_inboxes(self) -> list[dict[str, Any]]:
        """The store's inboxes on the suppression list: its alerts to them
        are skipped until the platform unblocks them."""
        tenant = bound_tenant()
        if tenant is None:
            return []
        return inbox_alerts(inboxes.suppressed(tenant))

    def _email_setup(self) -> list[dict[str, Any]]:
        """A store on its own domain whose email service connection the
        platform has not finished: nothing it sends reaches a customer, and
        only the platform can fix it, so the merchant is told to ask."""
        tenant = bound_tenant()
        if tenant is None or not setup.lacks_resend_key(tenant):
            return []
        return [
            alert(
                "danger",
                "mail",
                _("Your store's emails are not being sent"),
                _(
                    "Order and account emails from %(domain)s cannot reach "
                    "your customers until the email service connection for "
                    "your domain is finished. Contact support: the platform "
                    "completes it."
                )
                % {"domain": setup.sender_domain(tenant)},
            )
        ]

    def _legal_updates(self) -> list[dict[str, Any]]:
        if not self.request.user.has_perm("page_config.change_contentpage"):
            return []
        pages = {page.pk: page for page, _update in pending_legal_reviews()}
        if not pages:
            return []
        return [
            alert(
                "warning",
                "gavel",
                _("Your legal pages need an update"),
                _(
                    "The platform has changed its legal documents. These "
                    "pages wait for your review, because their text is yours "
                    "in at least one language. Open each one to see what to "
                    "do."
                ),
                items=[
                    link_cell(
                        self.change_url("page_config.ContentPage", pk), page
                    )
                    for pk, page in pages.items()
                ],
            )
        ]

    def _failed_schedules(self) -> list[dict[str, Any]]:
        """Scheduled publishes that failed and that nobody has
        acknowledged yet, for whoever may publish. Acknowledging in the
        list takes the alert away."""
        if not self.request.user.has_perm(PUBLISH_PERMISSION):
            return []
        failed = list(
            BuilderScheduledPublish.objects.all()
            .failed_unacknowledged()
            .order_by("-scheduled_for")[:5]
        )
        if not failed:
            return []
        return [
            alert(
                "danger",
                "event_busy",
                _("A scheduled publish failed"),
                _(
                    "These changes did not go live at their time and your "
                    "live pages are unchanged. Open one to see why."
                ),
                items=[
                    link_cell(
                        self.change_url(
                            "builder.BuilderScheduledPublish", schedule.pk
                        ),
                        ", ".join(
                            document_label(key)
                            for key in sorted(schedule.versions)
                        ),
                    )
                    for schedule in failed
                ],
                link=(
                    self.changelist_url(
                        "builder.BuilderScheduledPublish",
                        "status__exact=failed",
                    ),
                    _("Open the failed publishes"),
                ),
            )
        ]

    def _settings_link(self, text: Any) -> tuple[str, Any]:
        return (
            self.changelist_url("extra_settings.Setting", "q=INVOICE_SELLER_"),
            text,
        )

    def _legal_identity(self) -> list[dict[str, Any]]:
        identity = legal_identity.merchant_legal_identity()
        alerts = []
        # A compliance gap, not an outage: calm, and always shown.
        if missing := legal_identity.missing_disclosure_fields(identity):
            alerts.append(
                alert(
                    "warning",
                    "policy",
                    _("Your business's legal details are missing"),
                    _(
                        "The law requires your online store to show your "
                        "business details. Please fill in what is missing:"
                    ),
                    items=[
                        legal_identity.IDENTITY_FIELD_LABELS[f] for f in missing
                    ],
                    link=self._settings_link(_("Fill in details")),
                )
            )
        # Only a store that issues tax documents needs these, and for it
        # a gap is an outage: every submission to AADE fails.
        if store_settings.store_setting("MYDATA_ENABLED") and (
            missing := legal_identity.missing_tax_document_fields(identity)
        ):
            alerts.append(
                alert(
                    "danger",
                    "receipt_long",
                    _("Details needed to issue receipts are missing"),
                    _(
                        "myDATA is on, but receipts cannot be sent to AADE "
                        "without the following:"
                    ),
                    items=[
                        legal_identity.IDENTITY_FIELD_LABELS[f] for f in missing
                    ],
                    link=self._settings_link(_("Fill in details")),
                )
            )
        return alerts

    def _reversed_credits(self) -> list[dict[str, Any]]:
        """Credit documents of refunds the payment provider later reported
        failed. The document stands (it records what was sent to AADE), so
        an accountant has to decide whether to cancel it; cancelling takes
        the alert away."""
        documents = list(reversed_credits().select_related("order")[:5])
        if not documents:
            return []
        return [
            alert(
                "warning",
                "currency_exchange",
                _("A refunded credit document was reversed"),
                _(
                    "The payment provider reported these refunds failed after "
                    "their credit documents were issued. The money did not "
                    "go back to the customer: cancel the document if it was "
                    "issued in error."
                ),
                items=[
                    link_cell(
                        self.change_url("order.RetailCredit", credit.pk),
                        f"{credit.credit_number} (#{credit.order_id})",
                    )
                    for credit in documents
                ],
                link=(
                    self.changelist_url("order.RetailCredit"),
                    _("Open the credit documents"),
                ),
            )
        ]

    def _uncovered_refunds(self) -> list[dict[str, Any]]:
        """Orders whose refunded money is more than their receipt could
        credit: the part past the receipt has no credit document (a credit
        for it would exceed the receipt, and AADE cannot check that), so an
        accountant has to look at each. The order's history says how much."""
        order_ids = [
            row["order_id"]
            for row in beyond_receipt_orders()
            .values("order_id")
            .annotate(latest=Max("pk"))
            .order_by("-latest")[:5]
        ]
        if not order_ids:
            return []
        return [
            alert(
                "warning",
                "receipt_long",
                _("Refunded money beyond the receipt"),
                _(
                    "These orders were refunded more than their receipt "
                    "holds. No credit document can be issued for the part "
                    "past the receipt: check each order's history, then "
                    "use Acknowledge receipt differences on the order to "
                    "clear it."
                ),
                items=[
                    link_cell(self.change_url("order.Order", pk), f"#{pk}")
                    for pk in order_ids
                ],
                link=(
                    self.changelist_url("order.Order", "books=beyond_receipt"),
                    _("Open the orders"),
                ),
            )
        ]

    def _understated_receipts(self) -> list[dict[str, Any]]:
        """Receipts left short of goods the customer kept: a refund the
        receipt was issued net of was reported failed by the provider
        afterwards. There is no credit document to cancel; an accountant
        has to correct the receipt."""
        order_ids = [
            row["order_id"]
            for row in understated_orders()
            .values("order_id")
            .annotate(latest=Max("pk"))
            .order_by("-latest")[:5]
        ]
        if not order_ids:
            return []
        return [
            alert(
                "warning",
                "receipt_long",
                _("Receipts short of goods the customer kept"),
                _(
                    "A refund these receipts were issued net of was "
                    "reported failed by the payment provider, so the "
                    "customer kept the goods: check each order's history "
                    "and have the receipt corrected, then use Acknowledge "
                    "receipt differences on the order to clear it."
                ),
                items=[
                    link_cell(self.change_url("order.Order", pk), f"#{pk}")
                    for pk in order_ids
                ],
                link=(
                    self.changelist_url("order.Order", "books=beyond_receipt"),
                    _("Open the orders"),
                ),
            )
        ]

    def _unfinished_returns(self) -> list[dict[str, Any]]:
        """Gift card and points returns a crash left unfinished. Nothing
        asks a provider about them and no outcome is recorded: repeating the
        refund of the same amount finishes them. Until then each holds its
        money, keeps the order's receipt waiting and refuses a new refund."""
        # One entry per order, the one stalled longest first: grouped before
        # the limit, or an order with several would fill the whole list.
        orders = list(
            RefundAttempt.objects.stalled()
            .values("order_id")
            .annotate(oldest=Min("created_at"))
            .order_by("oldest", "order_id")
            .values_list("order_id", flat=True)[:5]
        )
        if not orders:
            return []
        return [
            alert(
                "danger",
                "currency_exchange",
                _("Gift card and points refunds left unfinished"),
                _(
                    "These refunds stopped before the value went back onto "
                    "the customer's gift cards and points. They hold their "
                    "money and block the order's receipt and any new refund "
                    "until finished: refund the same amount again on the "
                    "order."
                ),
                items=[
                    link_cell(self.change_url("order.Order", pk), f"#{pk}")
                    for pk in orders
                ],
                link=(
                    self.changelist_url("order.Order"),
                    _("Open the orders"),
                ),
            )
        ]

    def _deferred_receipts(self) -> list[dict[str, Any]]:
        """Receipts waiting for a refund claim to resolve
        (``order.accounting.receipt_rules.ReceiptDeferred``). A receipt is due when the
        goods are dispatched, so each order is listed with what it waits
        for."""
        waiting = list(Order.objects.receipt_deferred().order_by("-pk")[:5])
        if not waiting:
            return []
        return [
            alert(
                "danger",
                "receipt_long",
                _("Receipts waiting for a refund"),
                _(
                    "These orders have shipped but their receipt is issued "
                    "only once the refund it waits for is settled. Resolve "
                    "that refund (Record refund outcome, or refund the same "
                    "amount again) so the receipt can be issued."
                ),
                items=[
                    link_cell(
                        self.change_url("order.Order", order.pk),
                        f"#{order.pk}: {describe_blockers(order)}",
                    )
                    for order in waiting
                ],
                link=(
                    self.changelist_url("order.Order", "books=receipt_waiting"),
                    _("Open the orders"),
                ),
            )
        ]

    def _unknown_refunds(self) -> list[dict[str, Any]]:
        """Refunds sent to the payment provider whose outcome is still
        unknown after the automatic lookup. Each holds its money until
        resolved, so the store is told: staff check the provider's
        dashboard and record the outcome on the order. Recording it takes
        the refund away."""
        overdue = RefundAttempt.objects.awaiting_staff()
        count = overdue.count()
        if not count:
            return []
        orders = dict.fromkeys(
            overdue.order_by("created_at").values_list("order_id", flat=True)[
                :5
            ]
        )
        return [
            alert(
                "danger",
                "currency_exchange",
                _("Refunds with an unknown outcome"),
                ngettext(
                    "%(count)s refund was sent to the payment provider and "
                    "its result is still unknown. It holds its money until "
                    "it is resolved: check the provider's dashboard and use "
                    "Record refund outcome on the order.",
                    "%(count)s refunds were sent to the payment provider and "
                    "their results are still unknown. They hold their money "
                    "until resolved: check the provider's dashboard and use "
                    "Record refund outcome on each order.",
                    count,
                )
                % {"count": count},
                items=[
                    link_cell(
                        self.change_url("order.Order", order_id),
                        f"#{order_id}",
                    )
                    for order_id in orders
                ],
                link=(
                    self.changelist_url("order.Order"),
                    _("Open the orders"),
                ),
            )
        ]

    def _mydata(self) -> list[dict[str, Any]]:
        # The request already knows whether myDATA is on; the rest of the
        # config is read only for a store that switched it on.
        if not store_features(self.request).live(RETAIL_DOCUMENTS):
            return []
        config = load_config()
        unmet = config.unmet()
        # A setting is named as the settings page names it.
        environment = SETTING_TEXTS["MYDATA_ENVIRONMENT"]
        alerts = []
        settings_link = (
            self.changelist_url("extra_settings.Setting", "q=MYDATA_"),
            _("Open the myDATA settings"),
        )
        if MyDataRequirement.ENVIRONMENT in unmet:
            alerts.append(
                alert(
                    "danger",
                    "cloud_off",
                    _("myDATA has no valid environment"),
                    _(
                        "“%(setting)s” must be “%(test)s” or “%(real)s”. "
                        "Until it is, no receipt is issued."
                    )
                    % {
                        "setting": environment.label,
                        "test": environment.in_words("dev"),
                        "real": environment.in_words("prod"),
                    },
                    link=settings_link,
                )
            )
        # The ERP channel is only for a business exempt from the fiscal
        # device (ΦΗΜ); a store that takes real orders and has not recorded
        # the ground issues nothing. Sandbox test documents need none.
        elif MyDataRequirement.FHM_EXEMPTION_GROUND in unmet:
            alerts.append(
                alert(
                    "danger",
                    "gavel",
                    _("myDATA is on, but no receipt is issued"),
                    _(
                        "The platform may issue retail receipts only for a "
                        "business exempt from the fiscal device (ΦΗΜ). "
                        "Record the legal ground in “%(ground)s”, or switch "
                        "“%(mydata)s” off and issue receipts in your fiscal "
                        "device or e-invoicing provider."
                    )
                    % {
                        "ground": SETTING_TEXTS[
                            "MYDATA_FHM_EXEMPTION_GROUND"
                        ].label,
                        "mydata": SETTING_TEXTS["MYDATA_ENABLED"].label,
                    },
                    link=settings_link,
                )
            )
        if MyDataRequirement.REQUEST_TIMEOUT in unmet:
            alerts.append(
                alert(
                    "danger",
                    "timer_off",
                    _("myDATA has no valid request timeout"),
                    _(
                        "The store must wait from 1 to %(most)s seconds for "
                        "AADE's answer. Until it does, no receipt is issued. "
                        "The platform's team sets this."
                    )
                    % {"most": REQUEST_TIMEOUT_MAX_SECONDS},
                    link=settings_link,
                )
            )
        missing = [str(field) for field in CREDENTIALS if field in unmet]
        if missing:
            alerts.append(
                alert(
                    "danger",
                    "cloud_off",
                    _("myDATA is enabled but its credentials are missing"),
                    _("Every submission to AADE will fail until they are set."),
                    items=missing,
                    link=(
                        self.changelist_url("tenant.Tenant"),
                        _("Fix in settings"),
                    ),
                )
            )
        waiting = Invoice.objects.transmission_failed().count()
        if waiting:
            alerts.append(
                alert(
                    "warning",
                    "cloud_sync",
                    _("Parcels that left while myDATA was unreachable"),
                    ngettext(
                        "%(count)s parcel left before myDATA registered its "
                        "receipt, because myDATA did not answer. The receipt "
                        "is sent again automatically, with AADE's "
                        "loss-of-connection indication, until it is "
                        "registered.",
                        "%(count)s parcels left before myDATA registered "
                        "their receipts, because myDATA did not answer. The "
                        "receipts are sent again automatically, with AADE's "
                        "loss-of-connection indication, until they are "
                        "registered.",
                        waiting,
                    )
                    % {"count": waiting},
                )
            )
        # Set aside when their orders were canceled before the parcel left,
        # and settled within minutes; one still here waits for myDATA to
        # answer (sent and canceled automatically), or for staff: myDATA
        # refused the receipt or the store's credentials (its order's notes
        # say so).
        held = Invoice.objects.cancel_overdue().count()
        if held:
            alerts.append(
                alert(
                    "warning",
                    "cancel_schedule_send",
                    _("Receipts of canceled orders not canceled in myDATA"),
                    ngettext(
                        "%(count)s receipt of an order canceled before its "
                        "parcel left is still waiting to be canceled in "
                        "myDATA. It is canceled automatically once myDATA "
                        "answers; if myDATA refused the receipt or the "
                        "store's credentials, the order's notes say what "
                        "to do.",
                        "%(count)s receipts of orders canceled before their "
                        "parcels left are still waiting to be canceled in "
                        "myDATA. They are canceled automatically once "
                        "myDATA answers; if myDATA refused a receipt or the "
                        "store's credentials, its order's notes say what "
                        "to do.",
                        held,
                    )
                    % {"count": held},
                )
            )
        # Only a store whose parcels a carrier integration takes owes a
        # movement receipt (``order.accounting.movement``).
        uses_a_carrier = store_features(self.request).uses_a_carrier_app()
        if uses_a_carrier and loading_address() is None:
            alerts.append(
                alert(
                    "warning",
                    "local_shipping",
                    _("Set the dispatch point for courier receipts"),
                    _(
                        "A receipt for a courier or locker order must carry "
                        "the movement of goods and be issued before the "
                        "courier collects the parcel. Until the dispatch "
                        "point is set, receipts are issued when the order "
                        "ships, without it. Fill in its street, number, "
                        "postcode and city."
                    ),
                    link=(
                        self.changelist_url(
                            "extra_settings.Setting", "q=MYDATA_LOADING_"
                        ),
                        _("Open the dispatch point settings"),
                    ),
                )
            )
        if not missing and config.environment == "dev":
            alerts.append(
                alert(
                    "info",
                    "science",
                    _("myDATA is using the AADE sandbox"),
                    _("Set “%(setting)s” to “%(real)s” when you are ready.")
                    % {
                        "setting": environment.label,
                        "real": environment.in_words("prod"),
                    },
                )
            )
        return alerts
