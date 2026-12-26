"""The answers to the store's forms, as its team reads them.

An answer is what a visitor sent, so nothing of it is edited: it is read,
marked as handled, exported or deleted.
"""

from __future__ import annotations

from collections.abc import Callable

from django import urls
from django.conf import settings
from django.contrib import admin, messages
from django.db import models
from django.db.models import QuerySet
from django.http import Http404, HttpRequest, HttpResponse
from django.utils import timezone
from django.utils.html import format_html_join
from django.utils.translation import gettext, ngettext
from django.utils.translation import gettext_lazy as _
from unfold.contrib.filters.admin import DropdownFilter, RangeDateTimeFilter
from unfold.dataclasses import ActionDialog
from unfold.decorators import action, display
from unfold.enums import ActionVariant

from admin.base import BaseModelAdmin
from admin.displays import change_link, format_dt
from admin.export import ExportActionMixin
from admin.mixins import RetentionNoticeMixin
from admin.responses import hx_redirect
from admin.search import fold
from core.store_settings import store_setting
from forms.display import answered
from forms.models import FormAnswer
from tenant.staff_actors import staff_id
from user.models.account import UserAccount

#: How much of an answer a row of the list shows.
_SUMMARY_LENGTH = 100

_STATE_VARIANT: dict[str, str] = {
    "waiting": "warning",
    "handled": "success",
    "spam": "danger",
}


class FormFilter(DropdownFilter):
    """One form of one page. A form that was renamed is one form, under the
    name of its newest answer."""

    title = _("Form")
    parameter_name = "form"

    def lookups(self, request, model_admin):
        newest = (
            FormAnswer.objects.order_by(
                "document_key", "form_id", "-created_at"
            )
            .distinct("document_key", "form_id")
            .values_list("document_key", "form_id", "form_name")
        )
        return [
            (f"{document}/{form}", f"{name} ({document.partition(':')[2]})")
            for document, form, name in newest
        ]

    def queryset(self, request, queryset):
        document, separator, form = (self.value() or "").partition("/")
        if not separator:
            return queryset
        return queryset.filter(document_key=document, form_id=form)


class PageFilter(DropdownFilter):
    title = _("Page")
    parameter_name = "page"

    def lookups(self, request, model_admin):
        keys = (
            FormAnswer.objects.order_by("document_key")
            .distinct()
            .values_list("document_key", flat=True)
        )
        return [(key, key.partition(":")[2]) for key in keys]

    def queryset(self, request, queryset):
        if not self.value():
            return queryset
        return queryset.filter(document_key=self.value())


class StateFilter(DropdownFilter):
    title = _("State")
    parameter_name = "state"

    def lookups(self, request, model_admin):
        return [
            ("waiting", _("To look at")),
            ("handled", _("Handled")),
            ("spam", _("Suspected spam")),
        ]

    def queryset(self, request, queryset):
        match self.value():
            case "waiting":
                return queryset.waiting()
            case "handled":
                return queryset.filter(handled_at__isnull=False)
            case "spam":
                return queryset.filter(
                    suspected_spam=True, handled_at__isnull=True
                )
        return queryset


@admin.register(FormAnswer)
class FormAnswerAdmin(RetentionNoticeMixin, ExportActionMixin, BaseModelAdmin):
    list_display = (
        "form_name",
        "summary",
        "email",
        "state",
        "sent",
    )
    card_columns = ("form_name", "summary", "email", "state")
    card_subtitle = "sent"
    list_filter = (
        FormFilter,
        PageFilter,
        StateFilter,
        ("created_at", RangeDateTimeFilter),
    )
    search_fields = ("search_text__contains",)
    date_hierarchy = "created_at"
    actions = ("mark_handled", "mark_waiting", "export_csv")
    actions_detail = ("mark_one_handled", "mark_one_waiting")
    # What the visitor was asked and answered comes as a column per question.
    export_exclude_fields = ExportActionMixin.export_exclude_fields | {
        "answer_id",
        "answers",
        "emailed",
        "form_id",
        "handled_by_staff_id",
        "search_text",
        "version_number",
    }
    fields = (
        "form_name",
        "state",
        "answers_shown",
        "sent",
        "page",
        "path",
        "locale",
        "customer",
        "purpose",
        "handled_at",
        "handled_by_staff",
    )
    readonly_fields = fields

    def get_search_results(self, request, queryset, search_term):
        """Without case or accents, as the text it reads is kept."""
        return super().get_search_results(request, queryset, fold(search_term))

    def has_add_permission(self, request):
        return False

    def retention_notice(self) -> str:
        days = int(store_setting("FORM_ANSWERS_RETENTION_DAYS"))
        spam_days = settings.FORM_ANSWERS_SPAM_RETENTION_DAYS
        if days <= 0:
            kept = gettext(
                "Answers are kept for ever: the store settings say so."
            )
        else:
            spam_days = min(spam_days, days)
            kept = ngettext(
                "An answer is deleted %(days)d day after it was sent, handled "
                "or not. Change the period in the store settings.",
                "An answer is deleted %(days)d days after it was sent, handled "
                "or not. Change the period in the store settings.",
                days,
            ) % {"days": days}
        spam = ngettext(
            "One held as suspected spam is not emailed to you, and is deleted "
            "after %(days)d day if nobody marks it as handled: look through "
            "them now and then.",
            "One held as suspected spam is not emailed to you, and is deleted "
            "after %(days)d days if nobody marks it as handled: look "
            "through them now and then.",
            spam_days,
        ) % {"days": spam_days}
        return f"{kept} {spam}"

    def export_extra_columns(
        self, queryset: QuerySet
    ) -> list[tuple[str, Callable[[models.Model], str]]]:
        """A column per question, in the order the rows bring them. Questions
        of one wording share a column, also across forms."""
        questions = dict.fromkeys(
            question
            for answer in queryset
            for question, _reply in answered(answer.answers)
        )

        def reply_to(question: str) -> Callable[[models.Model], str]:
            def value_of(row: models.Model) -> str:
                assert isinstance(row, FormAnswer)
                return " · ".join(
                    reply
                    for asked, reply in answered(row.answers)
                    if asked == question and reply
                )

            return value_of

        return [(question, reply_to(question)) for question in questions]

    @admin.display(description=_("Answers"))
    def summary(self, obj):
        text = " · ".join(
            reply for _question, reply in answered(obj.answers) if reply
        )
        if len(text) <= _SUMMARY_LENGTH:
            return text or "—"
        return f"{text[:_SUMMARY_LENGTH]}…"

    @display(description=_("State"), label=_STATE_VARIANT)
    def state(self, obj):
        if obj.handled_at is not None:
            return "handled", _("Handled")
        if obj.suspected_spam:
            return "spam", _("Suspected spam")
        return "waiting", _("To look at")

    @admin.display(description=_("Sent at"), ordering="created_at")
    def sent(self, obj):
        return format_dt(obj.created_at)

    @admin.display(description=_("Answers"))
    def answers_shown(self, obj):
        return format_html_join(
            "",
            '<p class="mb-3"><strong>{}</strong><br>'
            '<span class="whitespace-pre-line break-words">{}</span></p>',
            (
                (question, reply or "—")
                for question, reply in answered(obj.answers)
            ),
        )

    @admin.display(description=_("Page"))
    def page(self, obj):
        return obj.document_key.partition(":")[2]

    @admin.display(description=_("Customer"))
    def customer(self, obj):
        if obj.user_id is None:
            return "—"
        return change_link(
            self.admin_site, UserAccount, obj.user_id, str(obj.user)
        )

    def _mark(
        self, request: HttpRequest, queryset: QuerySet, *, handled: bool
    ) -> int:
        """Row by row, so the dashboard's count follows each save."""
        changed = 0
        for answer in queryset.filter(handled_at__isnull=handled):
            answer.handled_at = timezone.now() if handled else None
            answer.handled_by_staff_id = (
                staff_id(request.user) if handled else None
            )
            answer.save(update_fields=["handled_at", "handled_by_staff_id"])
            changed += 1
        return changed

    def _tell_handled(self, request: HttpRequest, count: int) -> None:
        messages.success(
            request,
            ngettext(
                "%(count)d answer was marked as handled.",
                "%(count)d answers were marked as handled.",
                count,
            )
            % {"count": count},
        )

    def _tell_waiting(self, request: HttpRequest, count: int) -> None:
        messages.success(
            request,
            ngettext(
                "%(count)d answer is to be looked at again.",
                "%(count)d answers are to be looked at again.",
                count,
            )
            % {"count": count},
        )

    @action(
        description=_("Mark as handled"),
        permissions=["change"],
        variant=ActionVariant.SUCCESS,
        icon="check_circle",
    )
    def mark_handled(self, request: HttpRequest, queryset: QuerySet):
        self._tell_handled(request, self._mark(request, queryset, handled=True))

    @action(
        description=_("Mark as not handled"),
        permissions=["change"],
        icon="undo",
    )
    def mark_waiting(self, request: HttpRequest, queryset: QuerySet):
        self._tell_waiting(
            request, self._mark(request, queryset, handled=False)
        )

    @action(
        description=_("Mark as handled"),
        permissions=["change", "handle"],
        variant=ActionVariant.SUCCESS,
        icon="check_circle",
        dialog=ActionDialog(
            title=_("Mark as handled"),
            description=_(
                "The answer stays in the list and is no longer counted as "
                "one to look at."
            ),
        ),
    )
    def mark_one_handled(
        self, request: HttpRequest, form, object_id=None, **kwargs
    ) -> HttpResponse:
        self._tell_handled(
            request, self._mark(request, self._one(object_id), handled=True)
        )
        return self._back_to(object_id)

    @action(
        description=_("Mark as not handled"),
        permissions=["change", "reopen"],
        icon="undo",
        dialog=ActionDialog(
            title=_("Mark as not handled"),
            description=_("The answer is one to look at again."),
        ),
    )
    def mark_one_waiting(
        self, request: HttpRequest, form, object_id=None, **kwargs
    ) -> HttpResponse:
        self._tell_waiting(
            request, self._mark(request, self._one(object_id), handled=False)
        )
        return self._back_to(object_id)

    def _one(self, object_id: str | None) -> QuerySet[FormAnswer]:
        found = FormAnswer.objects.filter(pk=object_id)
        if not found.exists():
            raise Http404
        return found

    def has_handle_permission(self, request, object_id=None) -> bool:
        """Offered for an answer that is not handled."""
        return FormAnswer.objects.filter(
            pk=object_id, handled_at__isnull=True
        ).exists()

    def has_reopen_permission(self, request, object_id=None) -> bool:
        return FormAnswer.objects.filter(
            pk=object_id, handled_at__isnull=False
        ).exists()

    def _back_to(self, object_id: str | None) -> HttpResponse:
        return hx_redirect(
            urls.reverse(
                f"{self.admin_site.name}:forms_formanswer_change",
                args=[object_id],
            )
        )
