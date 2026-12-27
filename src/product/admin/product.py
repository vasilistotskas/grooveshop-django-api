from datetime import timedelta

from django.conf import settings
from django.contrib import admin, messages
from django.db import transaction
from django.db.models import Count, Prefetch, Sum
from django.http import HttpRequest, HttpResponse
from django.template.defaultfilters import floatformat
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils import timezone
from django.utils.html import format_html
from django.utils.translation import gettext_lazy as _
from django.utils.translation import ngettext
from simple_history.admin import SimpleHistoryAdmin
from unfold.contrib.filters.admin import (
    RangeDateTimeFilter,
)
from unfold.dataclasses import ActionDialog
from unfold.decorators import action, display
from unfold.enums import ActionVariant

from admin.base import (
    BaseModelAdmin,
    TranslatableAdminMixin,
)
from admin.bulk import update_each
from admin.displays import (
    format_dt,
    header_two_line,
    money,
    relative_time,
)
from admin.features import Gate, Kind
from admin.filters import (
    LikesCountFilter,
    NumberRangeFilter,
    RelatedDropdownFilter,
)
from admin.responses import hx_redirect
from core.forms.measurement import MeasurementWidget
from core.measurement import DistanceUnits, WeightUnits
from order.models.stock_log import StockLog
from order.models.stock_reservation import StockReservation
from product.admin.catalogue_files import CatalogueFilesMixin
from product.admin.customer_price import CustomerPriceMixin
from product.admin.filters import (
    DiscountStatusFilter,
    ManufacturerFilter,
    PopularityFilter,
    PriceRangeFilter,
    ReviewAverageFilter,
    StockReservationStatusFilter,
    StockStatusFilter,
)
from product.admin.product_inlines import (
    ProductAttributeInline,
    ProductHighlightInline,
    ProductImageInline,
    ProductOfferSpellInline,
    ProductPriceSpellInline,
    ProductRelationInline,
    StockReservationInline,
)
from product.admin.saving import ProductSavingMixin
from product.admin.stock_history import (
    StockHistoryAdminMixin,
    StockLogDataset,
)
from product.admin.variants import STOCK_STATUS_VARIANT
from product.forms import ApplyDiscountForm, ProductForm
from product.models.image import ProductImage
from product.models.product import (
    COST_PRICE_PERMISSION,
    NET_QUANTITY_FIELDS,
    Product,
)
from product.services import ProductDuplicationError, ProductService
from tag.admin import TaggedItemInline


@admin.register(Product)
class ProductAdmin(
    ProductSavingMixin,
    CustomerPriceMixin,
    StockHistoryAdminMixin,
    CatalogueFilesMixin,
    TranslatableAdminMixin,
    SimpleHistoryAdmin,
    BaseModelAdmin,
):
    """``ProductSavingMixin`` wraps every save, so it is first. Parler owns
    forms/urls (ahead of unfold, matching ``BaseTranslatableAdmin``'s
    contract). ``CatalogueFilesMixin`` only
    adds the export actions (no cooperative-``super()`` methods of its
    own) and ``SimpleHistoryAdmin`` adds the audit-history view without
    redefining unfold's plumbing, so it sits between parler and
    ``BaseModelAdmin`` without breaking either chain.
    ``BaseTranslatableAdmin`` cannot express that order (its bases are
    parler then ``BaseModelAdmin``), which is why this one admin lists
    the bases itself.
    """

    form = ProductForm

    class Media:
        js = ("admin/js/product_customer_price.js",)

    # A feature that is off keeps its surface off the product form: its
    # setup (points, the alert switch) for those who can switch it on,
    # what shoppers produced (likes) only while there is some.
    feature_gates = (
        Gate(
            "loyalty",
            fields=("points_coefficient", "points"),
            kind=Kind.SETUP,
        ),
        Gate(
            "product_alerts",
            fields=("price_drop_alerts_enabled",),
            filters=("price_drop_alerts_enabled",),
            kind=Kind.SETUP,
        ),
        Gate(
            "favourites",
            fields=("likes_count",),
            filters=(LikesCountFilter,),
        ),
        Gate("product_reviews", filters=(ReviewAverageFilter,)),
    )

    prefetch_translations = ("category__translations",)
    list_display = (
        "product_info",
        "pricing_info",
        "stock_status",
        "active",
        "category_display",
        "variant_group_display",
        "created_display",
    )
    card_columns = (
        "product_info",
        "pricing_info",
        "stock_status",
        "active",
    )
    search_fields = [
        "id",
        "sku",
        "external_reference",
        "translations__name",
        "translations__description",
        "category__translations__name",
        "brand__name",
    ]
    list_filter = [
        StockStatusFilter,
        StockReservationStatusFilter,
        PriceRangeFilter,
        DiscountStatusFilter,
        PopularityFilter,
        "active",
        ("category", RelatedDropdownFilter),
        ("variant_group", RelatedDropdownFilter),
        ("brand", RelatedDropdownFilter),
        ManufacturerFilter,
        ("vat", RelatedDropdownFilter),
        ("stock", NumberRangeFilter),
        ("price", NumberRangeFilter),
        ("discount_percent", NumberRangeFilter),
        ("view_count", NumberRangeFilter),
        ("created_at", RangeDateTimeFilter),
        ("updated_at", RangeDateTimeFilter),
        LikesCountFilter,
        ReviewAverageFilter,
        "price_drop_alerts_enabled",
    ]
    inlines = [
        ProductAttributeInline,
        ProductImageInline,
        ProductHighlightInline,
        StockReservationInline,
        ProductPriceSpellInline,
        ProductOfferSpellInline,
        TaggedItemInline,
        ProductRelationInline,
    ]
    change_form_datasets = [StockLogDataset]
    readonly_fields = (
        "id",
        "uuid",
        "sku",
        "created_at",
        "updated_at",
        "view_count",
        "likes_count",
        "stock_reservation_summary",
        # Worked out by ``product.pricing.service``; shown, never edited.
        "customer_price",
        "prior_price",
        "reduction_started_at",
        # Stamped from the saving admin (``Product._history_user``).
        "changed_by",
    )
    list_select_related = ["category", "vat", "brand"]
    # Not the VAT: a store has a handful of rates, and a plain box is one tap.
    autocomplete_fields = [
        "category",
        "variant_group",
        "brand",
        "manufacturer",
    ]
    search_help_text = _(
        "Search by ID, SKU, name, description, or category name."
    )
    actions = [
        "make_active",
        "make_inactive",
        "mark_no_identifiers",
        "apply_custom_discount",
        "clear_discount",
        "export_selected",
    ]
    actions_list = ["import_file", "export_list"]
    # Per-row quick action: clone a product into a new draft for the
    # catalog team to riff on without leaving the list page.
    actions_row = ["duplicate_product_row"]
    date_hierarchy = "created_at"

    fieldsets = (
        (
            _("Product"),
            {
                "fields": (
                    "name",
                    "price",
                    "customer_price",
                    "vat",
                    "category",
                    "stock",
                    "active",
                    "description",
                ),
                "classes": ("tab",),
            },
        ),
        (
            _("Discount, stock alert and size"),
            {
                "fields": (
                    "discount_percent",
                    "prior_price",
                    "reduction_started_at",
                    "low_stock_threshold",
                    "weight",
                    "length",
                    "width",
                    "height",
                ),
                "classes": ("tab",),
            },
        ),
        (
            _("Price per unit"),
            {
                "fields": NET_QUANTITY_FIELDS,
                "classes": ("tab",),
                "description": _(
                    "For goods sold by weight, volume, length or area, the "
                    "law asks for the price per kilogram, litre or metre "
                    "beside the price. Write what the pack holds and the "
                    "store works it out: a bottle of 750 ml that costs "
                    "6.00 € comes to 8.00 € per litre. Kitchen and toilet "
                    "paper, napkins and tissues go by the kilogram, laundry "
                    "detergents by the wash and fabric softeners by the "
                    "dose, when the pack says how many it gives, nappies and wet wipes by the piece, foil and baking "
                    "paper by the square metre. Leave "
                    "both empty for cosmetics, perfumes and jewellery, for "
                    "packs up to 50 g or 50 ml that are usually sold by "
                    "the piece, and for everything sold one by one."
                ),
            },
        ),
        (
            _("Brand, codes and variants"),
            {
                "fields": (
                    "brand",
                    "sku",
                    "external_reference",
                    "gtin",
                    "mpn",
                    "has_no_identifiers",
                    "feed_title",
                    "variant_group",
                ),
                "classes": ("tab",),
                "description": _(
                    "Assign a variant group to link this product with its "
                    "sibling variations (e.g. other colours). Flag the relevant "
                    "attributes (Colour, Memory) as variant axes under "
                    "Attributes for them to render as storefront selectors."
                ),
            },
        ),
        (
            _("Product Safety"),
            {
                "fields": ("manufacturer", "safety_information"),
                "classes": ("tab",),
                "description": _(
                    "For the goods the European product safety rules cover, "
                    "the product page shows who makes the product, how to "
                    "reach them and the product's warnings. Food, feed, "
                    "medicines, living plants and animals, plant protection "
                    "products and antiques are not covered: leave these "
                    "empty for them. Also fill in the GTIN or MPN, if the "
                    "product has one: they say exactly which product it is."
                ),
            },
        ),
        (
            _("Loyalty Points"),
            {
                "fields": (
                    "points_coefficient",
                    "points",
                ),
                "classes": ("tab",),
                "description": _(
                    "Configure loyalty points earning for this product. "
                    "Points coefficient multiplies the global points factor, "
                    "and bonus points are awarded as a fixed amount on purchase."
                ),
            },
        ),
        (
            _("Customer Alerts"),
            {
                "fields": ("price_drop_alerts_enabled",),
                "classes": ("tab",),
                "description": _(
                    "Control which self-service alert features customers "
                    "can subscribe to for this product. Disabled by default "
                    "— admins opt products in per SKU."
                ),
            },
        ),
        (
            _("Stock Audit"),
            {
                "fields": ("stock_reservation_summary",),
                "classes": ("tab",),
                "description": _(
                    "View active stock reservations and recent stock operations for this product."
                ),
            },
        ),
        (
            _("SEO"),
            {
                "fields": (
                    "slug",
                    "seo_title",
                    "seo_description",
                    "seo_keywords",
                ),
                "classes": ("tab",),
            },
        ),
        (
            _("Performance"),
            {
                "fields": ("view_count", "likes_count"),
                "classes": ("tab",),
            },
        ),
        (
            _("System Information"),
            {
                "fields": (
                    "id",
                    "uuid",
                    "created_at",
                    "updated_at",
                    "changed_by",
                ),
                "classes": ("tab",),
            },
        ),
    )

    def get_fieldsets(self, request, obj=None):
        """The cost price sits under the price, for the OWNER only: it is left
        out of the form altogether for everyone else, so a crafted POST cannot
        write it either. A new product has only what can be filled in."""
        with_cost = request.user.has_perm(COST_PRICE_PERMISSION)
        left_out = (
            set(self.get_readonly_fields(request)) - {"customer_price"}
            if obj is None
            else set()
        )
        fieldsets = []
        for title, options in super().get_fieldsets(request, obj):
            fields = [
                name for name in options["fields"] if name not in left_out
            ]
            if with_cost and "price" in fields:
                fields.insert(fields.index("customer_price") + 1, "cost_price")
            if fields:
                fieldsets.append((title, {**options, "fields": tuple(fields)}))
        return fieldsets

    def get_inlines(self, request, obj):
        """A new product has nothing to read yet."""
        if obj is not None:
            return self.inlines
        return [
            inline
            for inline in self.inlines
            if inline
            not in (
                StockReservationInline,
                ProductPriceSpellInline,
                ProductOfferSpellInline,
            )
        ]

    def get_changeform_initial_data(self, request):
        """An empty price box, not one that holds 0.00: a product nobody
        priced is refused, not sold for nothing."""
        return {
            "price": [None, settings.DEFAULT_CURRENCY],
            **super().get_changeform_initial_data(request),
        }

    def get_formset_kwargs(self, request, obj, inline, prefix):
        """The first photo of a new product is its main one."""
        kwargs = super().get_formset_kwargs(request, obj, inline, prefix)
        if obj.pk is None and isinstance(inline, ProductImageInline):
            kwargs["initial"] = [{"is_main": True}]
        return kwargs

    def get_form(self, request, obj=None, change=False, **kwargs):
        form = super().get_form(request, obj, change=change, **kwargs)
        form.base_fields["weight"].widget = MeasurementWidget(
            unit_choices=WeightUnits.CHOICES
        )
        for name in ("length", "width", "height"):
            form.base_fields[name].widget = MeasurementWidget(
                unit_choices=DistanceUnits.CHOICES
            )
        return form

    def get_queryset(self, request):
        # Only apply expensive annotations when filtering/sorting requires
        # them. The ``else`` branches used to annotate unconditionally
        # "to avoid attribute errors", but that fired both joins
        # (``LEFT JOIN productfavourite`` + ``LEFT JOIN productreview``
        # + ``GROUP BY``) on every changelist load — a cartesian product
        # of favourites × reviews per product, costing 2.4s on the
        # main query and 875ms on the date-hierarchy DATE_TRUNC.
        # ``Product.likes_count`` / ``review_average`` properties
        # already fall back to per-row queries when no annotation is
        # present, so removing the unconditional annotation just shifts
        # the cost from "2.4s once" to "~1ms × 25 rows = ~25ms". These
        # two properties are no longer rendered as a list_display column
        # at all (dropped along with ``performance_metrics`` — see
        # ``PopularityFilter``/the "Performance" fieldset for where
        # views/likes/rating are still surfaced), but the conditional
        # annotation stays for the filter/ordering paths above.
        qs = super().get_queryset(request)

        # Check if we need likes_count or review_average based on filters/ordering
        needs_likes = (
            any("likes_count" in str(param) for param in request.GET)
            or request.GET.get("o", "").find("likes") != -1
        )

        needs_reviews = (
            any("review_average" in str(param) for param in request.GET)
            or request.GET.get("o", "").find("review") != -1
        )

        if needs_likes:
            qs = qs.with_likes_count()

        if needs_reviews:
            qs = qs.with_review_average()

        # Optimize related queries
        main_images = Prefetch(
            "images",
            queryset=ProductImage.objects.filter(is_main=True).only(
                "id", "product_id", "image", "is_main"
            ),
            to_attr="main_images_list",
        )

        # Sibling ids per group via prefetch (one cheap extra query) instead
        # of a Count() annotation — an unconditional multi-valued join here
        # would cartesian with the conditional likes/reviews annotations
        # above, the exact blowup this method exists to avoid.
        variant_siblings = Prefetch(
            "variant_group__variants",
            queryset=Product.objects.only("id", "variant_group_id"),
        )

        qs = qs.select_related(
            "category", "vat", "variant_group"
        ).prefetch_related(
            main_images,
            variant_siblings,
            "variant_group__translations",
        )
        if not self.serves_changelist(request):
            # The change form edits and saves the whole row.
            return qs
        return qs.only(
            # Only load fields the list displays
            "id",
            "sku",
            "active",
            "price",
            "price_currency",
            "discount_percent",
            "effective_price",
            "stock",
            "low_stock_threshold",
            "view_count",
            "created_at",
            "updated_at",
            "category_id",
            "vat_id",
            "changed_by_id",
            "variant_group_id",
        )

    def get_prepopulated_fields(self, request, obj=None):
        return {"slug": ("name",)}

    @display(
        description=_("Product"), header=True, ordering="translations__name"
    )
    def product_info(self, obj):
        name = obj.safe_translation_getter("name", any_language=True) or _(
            "Untitled Product"
        )
        main_images = getattr(obj, "main_images_list", [])
        main_image = main_images[0] if main_images else None
        image_path = (
            main_image.image.url if main_image and main_image.image else None
        )
        return header_two_line(
            name,
            _("SKU %(sku)s") % {"sku": obj.sku[:8]},
            image_path=image_path,
        )

    @admin.display(
        description=_("Category"), ordering="category__translations__name"
    )
    def category_display(self, obj):
        if not obj.category:
            return "—"
        return obj.category.safe_translation_getter(
            "name", any_language=True
        ) or _("Unnamed")

    @admin.display(description=_("Variants"))
    def variant_group_display(self, obj):
        """Which variant family this product belongs to, linked to the
        group page, with the sibling count. Reads only prefetched data."""
        group = obj.variant_group
        if group is None:
            return "—"
        name = group.safe_translation_getter("name", any_language=True) or _(
            "Group #%(id)s"
        ) % {"id": group.pk}
        # len() over the prefetch cache — no per-row COUNT query.
        siblings = len(group.variants.all())
        return format_html(
            '<a href="{url}">{name}</a> ({count} {label})',
            url=reverse(
                "admin:product_productvariantgroup_change", args=[group.pk]
            ),
            name=name,
            count=siblings,
            label=_("variants"),
        )

    @display(
        description=_("The customer pays"),
        header=True,
        ordering="effective_price",
    )
    def pricing_info(self, obj):
        """What a customer pays now, as recorded with the product
        (``product.pricing.service``), over the price without VAT."""
        net = _("%(price)s without VAT") % {"price": money(obj.price.amount)}
        if obj.discount_percent > 0:
            net = _("%(net)s, -%(discount)s%%") % {
                "net": net,
                "discount": floatformat(obj.discount_percent, -2),
            }
        paid = obj.effective_price
        return ["—" if paid is None else money(paid), net]

    @display(
        description=_("Stock"), label=STOCK_STATUS_VARIANT, ordering="stock"
    )
    def stock_status(self, obj):
        state = obj.stock_state
        return state, _("%(state)s (%(stock)s)") % {
            "state": state.label,
            "stock": obj.stock,
        }

    @display(description=_("Created"), ordering="created_at")
    def created_display(self, obj):
        return (
            f"{format_dt(obj.created_at, fmt='SHORT_DATE_FORMAT')} "
            f"({relative_time(obj.created_at)})"
        )

    @admin.display(description=_("Stock Reservation Summary"))
    def stock_reservation_summary(self, obj):
        """Active reservations + last-7-days stock ops, with a link to
        the full stock-history chart (``stock_history_view``)."""
        now = timezone.now()

        active_reservations = StockReservation.objects.active().filter(
            product=obj
        )
        reservation_count = active_reservations.count()
        reserved_qty = (
            active_reservations.aggregate(total=Sum("quantity"))["total"] or 0
        )
        available_stock = obj.stock - reserved_qty

        seven_days_ago = now - timedelta(days=7)
        ops_by_type = dict(
            StockLog.objects.filter(product=obj, created_at__gte=seven_days_ago)
            .values_list("operation_type")
            .annotate(count=Count("id"))
        )

        history_url = reverse(
            "admin:product_product_stock_history", args=[obj.pk]
        )

        return format_html(
            "<p>{stock_line}</p><p>{ops_line}</p>"
            '<p><a href="{url}">{label}</a></p>',
            stock_line=_(
                "Stock %(stock)s — reserved %(reserved)s, available "
                "%(available)s across %(count)s active reservation(s)."
            )
            % {
                "stock": obj.stock,
                "reserved": reserved_qty,
                "available": available_stock,
                "count": reservation_count,
            },
            ops_line=_(
                "Last 7 days: %(reserve)s reserved, %(release)s released, "
                "%(decrement)s decremented, %(increment)s incremented."
            )
            % {
                "reserve": ops_by_type.get("RESERVE", 0),
                "release": ops_by_type.get("RELEASE", 0),
                "decrement": ops_by_type.get("DECREMENT", 0),
                "increment": ops_by_type.get("INCREMENT", 0),
            },
            url=history_url,
            label=_("Open full stock history chart"),
        )

    @action(
        description=_(
            "Mark products as having no barcode or manufacturer part number"
        ),
        permissions=["change"],
    )
    @transaction.atomic
    def mark_no_identifiers(self, request, queryset):
        # Lock only the selected product rows, without the admin's joins.
        rows = Product.objects.filter(pk__in=queryset.values("pk"))
        locked = rows.select_for_update().order_by("pk")
        selected = list(locked.values_list("pk", flat=True))
        rows = Product.objects.filter(pk__in=selected)
        skipped = rows.exclude(gtin="", mpn="").count()
        updated = update_each(
            rows.filter(gtin="", mpn=""), has_no_identifiers=True
        )
        self.message_user(
            request,
            _(
                "Products marked without identifiers: %(updated)d. "
                "Skipped with a GTIN or MPN: %(skipped)d."
            )
            % {"updated": updated, "skipped": skipped},
            messages.SUCCESS,
        )

    @action(
        description=_("Activate selected products"),
        permissions=["change"],
        variant=ActionVariant.SUCCESS,
        icon="check_circle",
    )
    def make_active(self, request, queryset):
        # Through `save`, so the post_save receivers run: the Meilisearch
        # documents keep their `active` value and the storefront cache
        # surfaces are marked stale.
        updated = update_each(queryset, active=True)
        self.message_user(
            request,
            ngettext(
                "%(count)d product was successfully activated.",
                "%(count)d products were successfully activated.",
                updated,
            )
            % {"count": updated},
            messages.SUCCESS,
        )

    @action(
        description=_("Deactivate selected products"),
        permissions=["change"],
        variant=ActionVariant.WARNING,
        icon="cancel",
    )
    def make_inactive(self, request, queryset):
        # Through `save`, so the post_save receivers run: the Meilisearch
        # documents keep their `active` value and the storefront cache
        # surfaces are marked stale.
        updated = update_each(queryset, active=False)
        self.message_user(
            request,
            ngettext(
                "%(count)d product was successfully deactivated.",
                "%(count)d products were successfully deactivated.",
                updated,
            )
            % {"count": updated},
            messages.SUCCESS,
        )

    @action(
        description=_("Apply custom discount to selected products"),
        variant=ActionVariant.INFO,
        icon="local_offer",
        permissions=["change"],
    )
    def apply_custom_discount(self, request, queryset):
        """Ask for the percentage, then apply it to the selection.

        A bulk action over a selection cannot open an Unfold dialog, so
        this is Django's intermediate-page pattern (``delete_selected``):
        the page re-posts the action and the selection, and Django hands
        the action the queryset built from that POST. Never the session
        — it is shared across tabs, and a selection stored there by one
        tab was discounted from another.
        """
        form = ApplyDiscountForm(
            request.POST if "discount_percent" in request.POST else None
        )
        if not form.is_valid():
            active_count = queryset.filter(active=True).count()
            total_count = queryset.count()
            return TemplateResponse(
                request,
                "admin/product/apply_discount.html",
                {
                    **self.admin_site.each_context(request),
                    "title": _("Apply Custom Discount"),
                    "opts": self.opts,
                    "form": form,
                    "queryset": queryset,
                    "total_count": total_count,
                    "active_count": active_count,
                    "inactive_count": total_count - active_count,
                },
            )

        discount_percent = form.cleaned_data["discount_percent"]
        if not form.cleaned_data["apply_to_inactive"]:
            queryset = queryset.filter(active=True)

        updated = ProductService.set_discount(queryset, discount_percent)

        self.message_user(
            request,
            ngettext(
                "Applied %(discount)s%% discount to %(count)d product.",
                "Applied %(discount)s%% discount to %(count)d products.",
                updated,
            )
            % {"count": updated, "discount": discount_percent},
            messages.SUCCESS,
        )
        # None: Django returns to the changelist, filters kept.
        return None

    @action(
        description=_("Clear discount from selected products"),
        permissions=["change"],
        variant=ActionVariant.DANGER,
        icon="cancel",
    )
    def clear_discount(self, request, queryset):
        updated = ProductService.clear_discount(queryset)
        self.message_user(
            request,
            ngettext(
                "%(count)d product's discount was cleared.",
                "%(count)d products' discounts were cleared.",
                updated,
            )
            % {"count": updated},
            messages.SUCCESS,
        )

    @action(
        description=_("Duplicate as draft"),
        permissions=["add"],
        icon="content_copy",
        variant=ActionVariant.INFO,
        dialog=ActionDialog(
            title=_("Duplicate as draft"),
            description=_(
                "Creates an inactive draft copy of this product and opens it for "
                "editing."
            ),
        ),
    )
    def duplicate_product_row(
        self, request: HttpRequest, form, object_id=None, **kwargs
    ) -> HttpResponse:
        """Clone the row into an inactive draft and open it for editing
        (``ProductService.duplicate_as_draft`` holds the rules)."""

        try:
            original = Product.objects.get(pk=object_id)
        except Product.DoesNotExist:
            messages.error(request, _("Product not found."))
            return hx_redirect(reverse("admin:product_product_changelist"))

        try:
            clone = ProductService.duplicate_as_draft(original)
        except ProductDuplicationError:
            messages.error(
                request,
                _("Couldn't find a free slug — try renaming the source."),
            )
            return hx_redirect(
                reverse("admin:product_product_change", args=[object_id])
            )

        messages.success(
            request,
            _(
                "Cloned product #%(orig)s to draft #%(clone)s. Edit the copy "
                "and re-activate when ready."
            )
            % {"orig": original.id, "clone": clone.id},
        )
        return hx_redirect(
            reverse("admin:product_product_change", args=[clone.id])
        )

    def get_urls(self):
        urls = super().get_urls()
        custom_urls = [
            path(
                "<int:product_id>/stock-history/",
                self.admin_site.admin_view(self.stock_history_view),
                name="product_product_stock_history",
            ),
        ]
        return custom_urls + urls
