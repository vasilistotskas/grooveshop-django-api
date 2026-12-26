from django import forms
from django.conf import settings
from django.contrib import admin, messages
from django.core.exceptions import ValidationError
from django.db.models import Prefetch
from django.http import HttpRequest, HttpResponse
from django.urls import reverse
from django.utils.html import format_html, format_html_join
from django.utils.text import Truncator
from django.utils.translation import gettext_lazy as _
from django.utils.translation import ngettext
from django_stubs_ext import StrOrPromise
from simple_history.utils import get_history_manager_for_model
from unfold.contrib.filters.admin import (
    RangeDateTimeFilter,
)
from unfold.dataclasses import ActionDialog
from unfold.decorators import action, display
from unfold.enums import ActionVariant
from unfold.forms import BaseDialogForm
from unfold.widgets import UnfoldAdminSelectWidget, UnfoldAdminTextareaWidget

from admin.base import (
    BaseTranslatableAdmin,
)
from admin.displays import (
    REVIEW_STATUS_VARIANT,
    change_link,
    choice_label,
    format_dt,
    header_two_line,
)
from admin.filters import NumberRangeFilter
from admin.responses import hx_redirect
from core.utils.i18n import store_language
from core.utils.translations import translation_rows
from product import review_answers
from product.admin.filters import ReviewStatusFilter
from product.enum.review import RateEnum, ReviewStatus
from product.models.image import ProductImage
from product.models.review import ProductReview
from product.models.review_answer import ANSWER_MAX_LENGTH, ReviewAnswer
from tenant.staff_actors import resolve_staff
from user.models.account import UserAccount

#: What a history row of the answer says happened, by simple-history's type.
ANSWER_CHANGES: dict[str, StrOrPromise] = {
    "+": _("Created"),
    "~": _("Edited"),
    "-": _("Removed"),
}

#: How much of a review the changelist quotes; the change page has it all.
COMMENT_EXCERPT_CHARS = 80


class AnswerReviewForm(BaseDialogForm):
    """The store's answer, opened on the one the review has. The rules are
    the service's (``clean_answer``), so a refusal shows under the field and
    what was typed stays."""

    text = forms.CharField(
        label=_("Answer"),
        widget=UnfoldAdminTextareaWidget(
            attrs={"rows": 6, "maxlength": ANSWER_MAX_LENGTH}
        ),
        help_text=_(
            "Everybody reads it on the product page, signed with the store's "
            "name. No links, email addresses or phone numbers, and nothing "
            "about the customer's order."
        ),
    )
    language = forms.ChoiceField(
        label=_("Language"),
        choices=settings.LANGUAGES,
        widget=UnfoldAdminSelectWidget,
        help_text=_("The language you write the answer in."),
    )

    def __init__(self, request, object_id=None, *args, **kwargs):
        super().__init__(request, object_id, *args, **kwargs)
        review = ProductReview.objects.with_answer().get(pk=object_id)
        answer = review.store_answer
        if answer:
            self.initial = {
                "text": answer.text,
                "language": answer.language_code,
            }
        else:
            self.initial = {"language": _language_of(review)}

    def clean_text(self) -> str:
        return review_answers.clean_answer(self.cleaned_data["text"])


def _language_of(review: ProductReview) -> str:
    """The language the customer wrote in, the store's where they wrote in
    several (a seeded review) or nothing at all."""
    written = [
        row.language_code
        for row in translation_rows(review).all()
        if row.comment
    ]
    return written[0] if len(written) == 1 else store_language()


@admin.register(ProductReview)
class ProductReviewAdmin(BaseTranslatableAdmin):
    show_full_result_count = False  # Disable expensive COUNT(*) query

    list_display = (
        "product_header",
        "reviewer",
        "rating_display",
        "comment_excerpt",
        "status_label",
        "verified_purchase_display",
        "created_display",
    )
    card_columns = (
        "product_header",
        "rating_display",
        "comment_excerpt",
        "status_label",
    )
    date_hierarchy = "created_at"
    list_filter = [
        ReviewStatusFilter,
        ("rate", NumberRangeFilter),
        ("created_at", RangeDateTimeFilter),
        # Removed RelatedDropdownFilter for product and user - too expensive with 1.2M products
        # Use search instead to find specific products/users
    ]
    actions = [
        "approve_reviews",
        "reject_reviews",
    ]
    actions_detail = [
        "approve_review",
        "reject_review",
        "answer_review",
        "remove_answer",
    ]
    search_fields = [
        "user__email",
        "user__username",
        # Removed translations__comment search - too expensive with 100k+ reviews
        # Removed product__translations__name - too expensive with 1.2M products
    ]
    list_select_related = ["product", "user"]
    autocomplete_fields = ("product", "user")
    readonly_fields = (
        "created_at",
        "updated_at",
        "uuid",
        "is_published",
        "published_at",
        "answer_shown",
        "notify_on_answer",
        "answer_notified_at",
        "answer_history",
    )

    def get_queryset(self, request):
        qs = super().get_queryset(request)

        # ``product__translations`` and the main-image prefetch keep
        # ``product_header`` and ``comment_excerpt`` from querying per
        # row; the verified-purchase flag is one annotation.
        qs = (
            qs.select_related("product", "user")
            .prefetch_related(
                "translations",
                "product__translations",
                Prefetch(
                    "product__images",
                    queryset=ProductImage.objects.filter(is_main=True),
                    to_attr="_prefetched_main_images",
                ),
            )
            .with_verified_purchase()
        )
        if not self.serves_changelist(request):
            # The change form edits and saves the whole row.
            return qs
        return qs.only(
            # Review fields - minimal set
            "id",
            "product_id",
            "user_id",
            "rate",
            "status",
            "created_at",
            # Product fields
            "product__id",
            "product__slug",
            # User fields
            "user__id",
            "user__email",
            "user__username",
            "user__first_name",
            "user__last_name",
        )

    fieldsets = (
        (
            _("Review Information"),
            {
                "fields": ("product", "user", "rate", "status"),
            },
        ),
        (
            _("Content"),
            {
                "fields": ("comment",),
            },
        ),
        (
            _("The store's answer"),
            {
                "fields": (
                    "answer_shown",
                    "notify_on_answer",
                    "answer_notified_at",
                    "answer_history",
                ),
            },
        ),
        (
            _("System Information"),
            {
                "fields": (
                    "is_published",
                    "published_at",
                    "uuid",
                    "created_at",
                    "updated_at",
                ),
                "classes": ("collapse",),
            },
        ),
    )

    @display(description=_("Product"), header=True)
    def product_header(self, obj):
        name = obj.product.safe_translation_getter(
            "name", any_language=True
        ) or str(obj.product_id)
        # The image's URL, not ``main_image_path``: that is the storage path
        # the storefront hands to media-stream, and the admin page resolved
        # it relative to itself (``…/productreview/media/…``, a 404).
        main_images = getattr(obj.product, "_prefetched_main_images", [])
        main_image = main_images[0] if main_images else None
        return header_two_line(
            name,
            _("Review #%(id)s") % {"id": obj.id},
            image_path=(
                main_image.image.url
                if main_image and main_image.image
                else None
            ),
            squared=True,
        )

    @admin.display(description=_("Customer"))
    def reviewer(self, obj):
        return change_link(
            self.admin_site, UserAccount, obj.user_id, obj.reviewer_label
        )

    @admin.display(description=_("Comment"))
    def comment_excerpt(self, obj):
        comment = obj.safe_translation_getter("comment", any_language=True)
        if not comment:
            return _("No comment")
        return Truncator(comment).chars(COMMENT_EXCERPT_CHARS)

    def formfield_for_choice_field(self, db_field, request, **kwargs):
        """The rating reads in the form as it does in the list: 4.5/5."""
        if db_field.name == "rate":
            kwargs["choices"] = [
                ("", _("Select value")),
                *((rate.value, rate.stars) for rate in RateEnum),
            ]
        return super().formfield_for_choice_field(db_field, request, **kwargs)

    @admin.display(description=_("Rating"), ordering="rate")
    def rating_display(self, obj):
        return obj.stars

    @admin.display(description=_("Verified purchase"), boolean=True)
    def verified_purchase_display(self, obj):
        return obj.is_verified_purchase

    status_label = choice_label(
        "status", variants=REVIEW_STATUS_VARIANT, description=_("Status")
    )

    @admin.display(description=_("Created"), ordering="created_at")
    def created_display(self, obj):
        return format_dt(obj.created_at)

    @admin.display(description=_("Answer"))
    def answer_shown(self, obj):
        answer = obj.store_answer
        if answer is None:
            return _("No answer yet")
        return format_html(
            '<span class="whitespace-pre-line break-words">{}</span>',
            answer.text,
        )

    @admin.display(description=_("History of the answer"))
    def answer_history(self, obj):
        rows = list(
            get_history_manager_for_model(ReviewAnswer)
            .filter(review_id=obj.pk)
            .order_by("-history_date", "-history_id")
        )
        staff = resolve_staff(row.history_user_id for row in rows)
        if not rows:
            return _("Nothing has been changed yet.")
        return format_html_join(
            "",
            '<p class="mb-2"><strong>{}</strong> · {} · {}<br>'
            '<span class="whitespace-pre-line break-words">{}</span></p>',
            (
                (
                    ANSWER_CHANGES[row.history_type],
                    format_dt(row.history_date),
                    staff.get(row.history_user_id) or _("Unknown"),
                    row.text,
                )
                for row in rows
            ),
        )

    @action(
        description=_("Approve selected reviews"),
        permissions=["change"],
        variant=ActionVariant.SUCCESS,
        icon="check_circle",
    )
    def approve_reviews(self, request, queryset):
        updated = queryset.moderate(ReviewStatus.TRUE)
        self.message_user(
            request,
            ngettext(
                "%(count)d review was approved.",
                "%(count)d reviews were approved.",
                updated,
            )
            % {"count": updated},
            messages.SUCCESS,
        )

    @action(
        description=_("Reject selected reviews"),
        permissions=["change"],
        variant=ActionVariant.DANGER,
        icon="cancel",
    )
    def reject_reviews(self, request, queryset):
        updated = queryset.moderate(ReviewStatus.FALSE)
        self.message_user(
            request,
            ngettext(
                "%(count)d review was rejected.",
                "%(count)d reviews were rejected.",
                updated,
            )
            % {"count": updated},
            messages.SUCCESS,
        )

    def _back_to(self, object_id):
        return hx_redirect(
            reverse(
                f"{self.admin_site.name}:product_productreview_change",
                args=[object_id],
            )
        )

    @action(
        description=_("Approve"),
        permissions=["change"],
        variant=ActionVariant.SUCCESS,
        icon="check_circle",
        dialog=ActionDialog(
            title=_("Approve the review"),
            description=_("Publishes the review on the product page."),
        ),
    )
    def approve_review(
        self, request: HttpRequest, form, object_id=None, **kwargs
    ) -> HttpResponse:
        ProductReview.objects.filter(pk=object_id).moderate(ReviewStatus.TRUE)
        self.message_user(
            request, _("The review was approved."), messages.SUCCESS
        )
        return self._back_to(object_id)

    @action(
        description=_("Reject"),
        permissions=["change"],
        variant=ActionVariant.DANGER,
        icon="cancel",
        dialog=ActionDialog(
            title=_("Reject the review"),
            description=_("Hides the review from the product page."),
        ),
    )
    def reject_review(
        self, request: HttpRequest, form, object_id=None, **kwargs
    ) -> HttpResponse:
        ProductReview.objects.filter(pk=object_id).moderate(ReviewStatus.FALSE)
        self.message_user(
            request, _("The review was rejected."), messages.SUCCESS
        )
        return self._back_to(object_id)

    def has_answer_permission(self, request, object_id=None) -> bool:
        """Offered on an approved review only: the answer is public the
        moment it is written."""
        return ProductReview.objects.filter(
            pk=object_id, status=ReviewStatus.TRUE
        ).exists()

    def has_remove_answer_permission(self, request, object_id=None) -> bool:
        return ReviewAnswer.objects.filter(review_id=object_id).exists()

    @action(
        description=_("Answer"),
        permissions=["change", "answer"],
        icon="reply",
        dialog=ActionDialog(
            title=_("Answer the review"),
            description=_(
                "Shown at once under the review, with the store's name and "
                "the date. The customer is told once, if they asked to be."
            ),
            form_class=AnswerReviewForm,
        ),
    )
    def answer_review(
        self, request: HttpRequest, form, object_id=None, **kwargs
    ) -> HttpResponse:
        try:
            review_answers.answer_review(
                request.user,
                object_id,
                text=form.cleaned_data["text"],
                language=form.cleaned_data["language"],
            )
        except ValidationError as error:
            self.message_user(request, error.messages[0], messages.ERROR)
        else:
            self.message_user(
                request, _("The answer was saved."), messages.SUCCESS
            )
        return self._back_to(object_id)

    @action(
        description=_("Remove the answer"),
        permissions=["change", "remove_answer"],
        variant=ActionVariant.DANGER,
        icon="delete",
        dialog=ActionDialog(
            title=_("Remove the answer"),
            description=_(
                "Shoppers no longer see it. Its text stays in the history "
                "on this page."
            ),
        ),
    )
    def remove_answer(
        self, request: HttpRequest, form, object_id=None, **kwargs
    ) -> HttpResponse:
        review_answers.remove_answer(request.user, object_id)
        self.message_user(
            request, _("The answer was removed."), messages.SUCCESS
        )
        return self._back_to(object_id)
