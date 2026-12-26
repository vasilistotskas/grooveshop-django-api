"""The store admin's campaign pages: writing, the preview, the test and Send.

The preview, the test and Send take the SAVED campaign, through the pipeline
the mail itself goes through. Send, Schedule, Back to draft, Pause, Continue
and Cancel only ask ``newsletter.sending``, which decides. A campaign that left
the draft is read-only: who got it got what it says, and a scheduled one goes
out as it was confirmed.
"""

from __future__ import annotations

import logging
from typing import Any
from urllib.parse import urlencode

from django import forms, urls
from django.conf import settings
from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.http import Http404, HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import redirect
from django.template.response import TemplateResponse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.utils.decorators import method_decorator
from django.utils.translation import gettext, pgettext_lazy
from django.utils.translation import gettext_lazy as _
from django.views.decorators.http import require_http_methods
from parler.models import TranslatedFieldsModel
from unfold.dataclasses import ActionDialog
from unfold.decorators import action, display
from unfold.enums import ActionVariant
from unfold.widgets import UnfoldAdminSelectWidget, UnfoldAdminTextInputWidget

from admin.base import BaseTranslatableAdmin
from admin.displays import format_dt
from admin.navigation import changelist_link
from admin.responses import hx_redirect
from core.utils.i18n import active_language_code
from emails import testsend
from newsletter import daily, sending
from newsletter.audience import audience_of, describe
from newsletter.blocks import blocks_of
from newsletter.emails import CAMPAIGN, NOT_STARTED_ADVICE
from newsletter.forms import PART_FIELDS, CampaignForm
from newsletter.mail import CampaignTextMissing
from newsletter.models import (
    NewsletterCampaign,
    NotStartedReason,
)
from newsletter.part import Part
from newsletter.preview import preview_campaign, preview_unsaved
from newsletter.reach import ahead_of, reach
from newsletter.readiness import Readiness, missing_in, readiness, warnings_of
from newsletter.report import lines, orders, report, with_results
from newsletter.starts import STARTS
from user.models import SubscriptionTopic

logger = logging.getLogger(__name__)

Status = NewsletterCampaign.Status


#: The page's part about whom of the topic it is for.
PART_SECTION = _("Who gets it")
MESSAGE_SECTION = _("Message")

#: Who may send: ADMIN and OWNER, by the role rules.
SEND = "newsletter.send_campaign"


#: The page's part about the sending; the state of the same name reads "is
#: being sent" in Greek.
SENDING_SECTION = pgettext_lazy("part of a campaign's page", "Sending")


def _is_draft(
    obj: NewsletterCampaign | TranslatedFieldsModel | str | None,
) -> bool:
    """Whether the campaign may still be written. Unfold hands a detail
    action's permission the object's id, Django none for the list, and parler
    the translation that is deleted."""
    if obj is None:
        return True
    if isinstance(obj, TranslatedFieldsModel):
        obj = obj.master
    if isinstance(obj, NewsletterCampaign):
        return obj.status == Status.DRAFT
    return _is_in(obj, Status.DRAFT)


def _lock(object_id: str) -> None:
    """Hold the campaign's row until the transaction ends. An id that names
    none is the view's to refuse."""
    if object_id.isdecimal():
        NewsletterCampaign.objects.select_for_update(no_key=True).filter(
            pk=object_id
        ).first()


def _is_in(object_id: str | int | None, *statuses: str) -> bool:
    """Whether the campaign of an action's URL, which can name anything, is
    in one of *statuses*."""
    return (
        str(object_id).isdecimal()
        and NewsletterCampaign.objects.filter(
            pk=object_id, status__in=statuses
        ).exists()
    )


class PreviewForm(forms.Form):
    """What the preview shows. A GET form, so a preview is a URL."""

    language = forms.ChoiceField(
        label=_("Language"),
        choices=settings.LANGUAGES,
        widget=UnfoldAdminSelectWidget,
    )
    format = forms.ChoiceField(
        label=_("Format"),
        choices=[("html", "HTML"), ("text", _("Text"))],
        widget=UnfoldAdminSelectWidget,
    )


class ScheduleForm(forms.Form):
    """When the campaign starts, in the store's time. A time the clocks skip
    in March, or have twice in October, is refused by the field."""

    when = forms.DateTimeField(
        label=_("Date and time"),
        widget=UnfoldAdminTextInputWidget(attrs={"type": "datetime-local"}),
    )


@admin.register(NewsletterCampaign)
class NewsletterCampaignAdmin(BaseTranslatableAdmin):
    form = CampaignForm
    list_display = [
        "name_display",
        "topic",
        "status",
        "moment_display",
        "sent_display",
        "delivered_display",
        "orders_display",
    ]
    card_columns = (
        "name_display",
        "status",
        "moment_display",
        "sent_display",
    )
    list_filter = ["status"]
    list_select_related = ["topic"]
    prefetch_translations = ("topic__translations",)
    search_fields = ["name", "translations__subject"]
    autocomplete_fields = ["topic"]
    readonly_fields = [
        "status",
        "part_display",
        "content_display",
        "scheduled_for",
        "pause_reason",
        "started_at",
        "finished_at",
        "sent_by_display",
    ]
    fieldsets = (
        (None, {"fields": ("name", "topic", "status")}),
        (
            PART_SECTION,
            {
                "fields": tuple(PART_FIELDS.values()),
                "description": _(
                    "With nothing chosen, all subscribers of the topic get "
                    "it. Each choice leaves out whoever does not meet it, so "
                    "a reader has to meet them all. Nobody outside the topic "
                    "gets it."
                ),
            },
        ),
        (
            SENDING_SECTION,
            {
                "fields": (
                    "scheduled_for",
                    "pause_reason",
                    "started_at",
                    "finished_at",
                    "sent_by_display",
                )
            },
        ),
        (
            MESSAGE_SECTION,
            {"fields": ("subject", "preheader", "content_editor")},
        ),
    )
    change_form_before_template = "admin/newsletter/state.html"
    actions_detail = [
        "open_preview",
        "open_send",
        "back_to_draft",
        "pause_sending",
        "continue_sending",
        "cancel_sending",
        "duplicate_campaign",
    ]
    #: Links to the preview and the Send page, which change nothing.
    read_actions = frozenset({"open_preview", "open_send"})

    @display(description=_("Name"), ordering="name")
    def name_display(self, obj: NewsletterCampaign) -> str:
        return str(obj)

    @display(description=_("Date"), ordering="started_at")
    def moment_display(self, obj: NewsletterCampaign) -> str:
        """When it starts, or started."""
        moment = (
            obj.scheduled_for
            if obj.status == Status.SCHEDULED
            else obj.started_at
        )
        return format_dt(moment) if moment else "-"

    @display(description=_("Sent"))
    def sent_display(self, obj) -> int | str:
        if obj.started_at is None:
            return "-"
        found = report(obj) if obj.totals else None
        return found.sent if found else obj.result_sent

    @display(description=_("Delivered"))
    def delivered_display(self, obj) -> int | str:
        if obj.started_at is None:
            return "-"
        found = report(obj) if obj.totals else None
        delivered = found.delivered if found else obj.result_delivered
        if delivered is None or not obj.counts_results:
            return "-"
        return delivered

    @display(description=_("Orders"))
    def orders_display(self, obj) -> int | str:
        return "-" if obj.started_at is None else obj.result_orders

    def get_queryset(self, request):
        return with_results(super().get_queryset(request))

    def get_list_display(self, request):
        shown = super().get_list_display(request)
        if request.user.has_perm("order.view_order"):
            return shown
        return [name for name in shown if name != "orders_display"]

    @display(description=_("Sent by"))
    def sent_by_display(self, obj: NewsletterCampaign) -> str:
        return str(obj.sent_by or "-")

    @display(description=PART_SECTION)
    def part_display(self, obj: NewsletterCampaign) -> str:
        """The conditions in words, where they cannot be changed."""
        words = describe(Part.read(obj.part)).values()
        return "; ".join(words) or gettext("All subscribers of the topic")

    @display(description=_("Blocks"))
    def content_display(self, obj: NewsletterCampaign) -> str:
        """The message's blocks by name; the preview shows them."""
        return (
            ", ".join(str(block.type.title) for block in blocks_of(obj.content))
            or "-"
        )

    def get_fieldsets(self, request, obj=None):
        fieldsets = super().get_fieldsets(request, obj)
        if obj is not None and not self.has_change_permission(request, obj):
            # The form's own fields show nothing on a page that is only read.
            read_only = {
                PART_SECTION: ("part_display",),
                MESSAGE_SECTION: ("subject", "preheader", "content_display"),
            }
            fieldsets = [
                (title, {"fields": read_only[title]})
                if title in read_only
                else (title, options)
                for title, options in fieldsets
            ]
        if obj is None or obj.status == Status.DRAFT:
            # Nothing to say about a campaign nobody has sent.
            return [each for each in fieldsets if each[0] != SENDING_SECTION]
        if obj.status == Status.SCHEDULED:
            return [
                (title, {"fields": ("scheduled_for",)})
                if title == SENDING_SECTION
                else (title, options)
                for title, options in fieldsets
            ]
        return fieldsets

    def has_change_permission(self, request, obj=None) -> bool:
        return super().has_change_permission(request, obj) and _is_draft(obj)

    def has_delete_permission(self, request, obj=None) -> bool:
        # One that was sent says who got it.
        return super().has_delete_permission(request, obj) and _is_draft(obj)

    def get_form(self, request, obj=None, change=False, **kwargs):
        form = super().get_form(request, obj, change=change, **kwargs)
        # In the language of the page's tab, as its fields are.
        asked = {"language": self.get_form_language(request, obj)}
        if obj is not None:
            asked["campaign"] = obj.pk
        url = f"{self._url('draft_preview')}?{urlencode(asked)}"
        start = request.GET.get("start", "") if obj is None else ""

        class Opened(form):
            preview_url = url
            starting_point = start

        return Opened

    def save_model(self, request, obj, form, change) -> None:
        if not change:
            obj.created_by = request.user
        # Whoever writes on has seen that it did not start.
        obj.scheduled_for = None
        obj.not_started_reason = ""
        super().save_model(request, obj, form, change)

    def delete_translation(self, request, object_id, language_code):
        # As a save (:meth:`changeform_view`): never beside a Send.
        with transaction.atomic():
            _lock(object_id)
            return super().delete_translation(request, object_id, language_code)

    def changeform_view(
        self, request, object_id=None, form_url="", extra_context=None
    ):
        if object_id and request.method == "POST":
            # A Send at the same moment waits for this save, or this save
            # finds a campaign that is no draft any more and is refused.
            with transaction.atomic():
                _lock(object_id)
                return super().changeform_view(
                    request, object_id, form_url, extra_context
                )
        # A save redirects here again, so only the page shown is checked.
        campaign = self.get_object(request, object_id) if object_id else None
        waits = {}
        if campaign and campaign.status in (Status.DRAFT, Status.SCHEDULED):
            audience = audience_of(campaign)
            waits = {
                "readiness": readiness(campaign, audience),
                "audience": audience,
            }
        return super().changeform_view(
            request,
            object_id,
            form_url,
            {
                **(extra_context or {}),
                **waits,
                **self._state(request, campaign),
            },
        )

    @staticmethod
    def _starts(request) -> list[dict[str, Any]]:
        """The starting points of a new campaign, as links to its page."""
        chosen = request.GET.get("start", "")
        return [
            {
                "title": title,
                "url": f"?{urlencode({**request.GET.dict(), 'start': name})}",
                "is_chosen": name == chosen,
            }
            for name, (title, _blocks) in STARTS.items()
        ]

    def _state(self, request, campaign) -> dict[str, Any]:
        """What the campaign's page says of it beside its fields."""
        if campaign is None:
            return {"starts": self._starts(request)}
        if campaign.not_started_reason:
            reason = NotStartedReason(campaign.not_started_reason)
            return {
                "not_started": {
                    "when": campaign.scheduled_for,
                    "reason": reason.label,
                    "what_to_do": NOT_STARTED_ADVICE[reason],
                }
            }
        if (found := report(campaign)) is None:
            return {"campaign_status": campaign.status}
        sees_orders = request.user.has_perm("order.view_order")
        return {
            "report": lines(found),
            "waits_until": daily.waits_until(campaign, timezone.now()),
            "orders": orders(campaign) if sees_orders else None,
            "orders_url": changelist_link(
                request, "order.Order", f"newsletter_campaign={campaign.pk}"
            ),
            "currency": settings.DEFAULT_CURRENCY,
        }

    def has_send_permission(self, request, object_id=None) -> bool:
        return request.user.has_perm(SEND) and _is_in(object_id, Status.DRAFT)

    def has_unschedule_permission(self, request, object_id=None) -> bool:
        return request.user.has_perm(SEND) and _is_in(
            object_id, Status.SCHEDULED
        )

    def has_pause_permission(self, request, object_id=None) -> bool:
        return request.user.has_perm(SEND) and _is_in(object_id, Status.SENDING)

    def has_continue_permission(self, request, object_id=None) -> bool:
        return request.user.has_perm(SEND) and _is_in(object_id, Status.PAUSED)

    def has_cancel_permission(self, request, object_id=None) -> bool:
        return request.user.has_perm(SEND) and _is_in(
            object_id, Status.SENDING, Status.PAUSED
        )

    def has_duplicate_permission(self, request, object_id=None) -> bool:
        """A copy is a new campaign, so it asks what adding one asks."""
        return self.has_add_permission(request)

    def _ask(self, request, object_id, move, done: str) -> HttpResponse:
        """Ask ``newsletter.sending`` for *move* and say what came of it."""
        try:
            move(object_id)
        except sending.SendRefused as refused:
            messages.error(request, refused.message)
        else:
            messages.success(request, done)
        return hx_redirect(self._reverse("change", object_id))

    @action(
        description=_("Send"),
        url_path="open-send",
        permissions=["send"],
        icon="send",
        variant=ActionVariant.PRIMARY,
    )
    def open_send(self, request: HttpRequest, object_id: str):
        return redirect(self._reverse("send", object_id))

    @action(
        description=_("Back to draft"),
        url_path="back-to-draft",
        permissions=["unschedule"],
        icon="edit_calendar",
        dialog=ActionDialog(
            title=_("Take this campaign off the schedule"),
            description=_(
                "It is not sent at its time, and you can edit it again."
            ),
        ),
    )
    def back_to_draft(self, request, form, object_id=None, **kwargs):
        return self._ask(
            request,
            object_id,
            sending.unschedule,
            gettext("The campaign is a draft again."),
        )

    @action(
        description=_("Pause"),
        url_path="pause",
        permissions=["pause"],
        icon="pause",
        dialog=ActionDialog(
            title=_("Pause this campaign"),
            description=_(
                "Nobody else gets it until you press Continue. Emails that "
                "have already left cannot be called back."
            ),
        ),
    )
    def pause_sending(self, request, form, object_id=None, **kwargs):
        return self._ask(
            request,
            object_id,
            sending.pause,
            gettext("The campaign is paused."),
        )

    @action(
        description=_("Continue"),
        url_path="continue",
        permissions=["continue"],
        icon="play_arrow",
        variant=ActionVariant.PRIMARY,
        dialog=ActionDialog(
            title=_("Continue this campaign"),
            description=_(
                "It goes on with those who have not got it yet and are still "
                "subscribed. Nobody gets it twice."
            ),
        ),
    )
    def continue_sending(self, request, form, object_id=None, **kwargs):
        return self._ask(
            request,
            object_id,
            sending.resume,
            gettext("The campaign is being sent again."),
        )

    @action(
        description=_("Cancel"),
        url_path="cancel",
        permissions=["cancel"],
        icon="cancel",
        variant=ActionVariant.DANGER,
        dialog=ActionDialog(
            title=_("Cancel this campaign"),
            description=_(
                "Nobody else gets it, and it cannot be started again. A "
                'duplicate of it keeps the choices under "Who gets it" '
                "and would go to whoever is subscribed and meets them "
                "then, whoever got it included."
            ),
        ),
    )
    def cancel_sending(self, request, form, object_id=None, **kwargs):
        return self._ask(
            request,
            object_id,
            sending.cancel,
            gettext("The campaign is cancelled."),
        )

    @action(
        description=_("Duplicate"),
        url_path="duplicate",
        permissions=["duplicate"],
        icon="content_copy",
        dialog=ActionDialog(
            title=_("Duplicate this campaign"),
            description=_(
                "Makes a new draft with the same texts, products, topic "
                'and choices under "Who gets it". Sent, it goes to '
                "whoever is subscribed and meets them then, whoever got "
                "this one included."
            ),
        ),
    )
    def duplicate_campaign(self, request, form, object_id: str, **kwargs):
        copy = sending.duplicate(
            self._campaign_or_404(request, object_id), staff=request.user
        )
        messages.success(request, gettext("This is the new draft."))
        return hx_redirect(self._reverse("change", copy.pk))

    @action(
        description=_("Preview and test"),
        url_path="preview-and-test",
        permissions=["view"],
        icon="visibility",
    )
    def open_preview(self, request: HttpRequest, object_id: str):
        return redirect(self._reverse("preview", object_id))

    def get_urls(self):
        info = (self.opts.app_label, self.opts.model_name)
        return [
            urls.path(
                "<int:pk>/preview/",
                self.admin_site.admin_view(self.preview_view),
                name=f"{info[0]}_{info[1]}_preview",
            ),
            urls.path(
                "draft-preview/",
                self.admin_site.admin_view(self.draft_preview_view),
                name=f"{info[0]}_{info[1]}_draft_preview",
            ),
            urls.path(
                "<int:pk>/send-test/",
                self.admin_site.admin_view(self.test_send_view),
                name=f"{info[0]}_{info[1]}_test_send",
            ),
            urls.path(
                "<int:pk>/send/",
                self.admin_site.admin_view(self.send_view),
                name=f"{info[0]}_{info[1]}_send",
            ),
            urls.path(
                "<int:pk>/schedule/",
                self.admin_site.admin_view(self.schedule_view),
                name=f"{info[0]}_{info[1]}_schedule",
            ),
            *super().get_urls(),
        ]

    def _reverse(self, name: str, pk) -> str:
        return self._url(name, pk)

    def _url(self, name: str, *args: Any) -> str:
        return urls.reverse(
            f"{self.admin_site.name}:"
            f"{self.opts.app_label}_{self.opts.model_name}_{name}",
            args=args,
        )

    def _campaign_or_404(
        self, request: HttpRequest, pk: int | str
    ) -> NewsletterCampaign:
        campaign = self.get_object(request, str(pk))
        if campaign is None:
            raise Http404
        return campaign

    def send_view(self, request: HttpRequest, pk: int) -> HttpResponse:
        """What Send will do, and the second click that does it."""
        if not request.user.has_perm(SEND):
            raise PermissionDenied
        campaign = self._campaign_or_404(request, pk)
        if request.method == "POST":
            # A second one, from another tab, is told that it was sent.
            return self._send(request, pk)
        if not self.has_send_permission(request, pk):
            raise PermissionDenied
        return self._send_page(request, campaign, ScheduleForm())

    def _send_page(
        self,
        request: HttpRequest,
        campaign: NewsletterCampaign,
        form: ScheduleForm,
    ) -> HttpResponse:
        audience = audience_of(campaign)
        total = len(audience.readers)
        return TemplateResponse(
            request,
            "admin/newsletter/send.html",
            {
                **self.admin_site.each_context(request),
                "title": str(campaign),
                "opts": self.opts,
                "campaign": campaign,
                "readiness": Readiness(
                    blockers=sending.refusals(campaign, audience),
                    warnings=warnings_of(campaign, audience.languages()),
                ),
                "chosen_from": audience,
                "languages": reach(campaign, audience.languages()),
                "total": total,
                "days": daily.days_for(total, timezone.now()),
                "limit": daily.limit(),
                "ahead": ahead_of(campaign, audience.everybody),
                "another_is_sending": sending.another_is_sending(),
                "schedule_form": form,
                "schedule_url": self._reverse("schedule", campaign.pk),
                "time_zone": settings.TIME_ZONE,
                "seen": campaign.updated_at.isoformat(),
                "back_url": self._reverse("change", campaign.pk),
            },
        )

    def _send(self, request: HttpRequest, pk: int) -> HttpResponse:
        seen = parse_datetime(request.POST.get("seen", ""))
        try:
            if seen is None:
                raise Http404
            sending.start(pk, staff=request.user, seen=seen)
        except sending.SendRefused as refused:
            messages.error(request, refused.message)
        else:
            messages.success(request, gettext("The campaign is being sent."))
        return redirect(self._reverse("change", pk))

    @method_decorator(require_http_methods(["POST"]))
    def schedule_view(self, request: HttpRequest, pk: int) -> HttpResponse:
        """Have the campaign start by itself at the time picked."""
        if not request.user.has_perm(SEND):
            raise PermissionDenied
        campaign = self._campaign_or_404(request, pk)
        seen = parse_datetime(request.POST.get("seen", ""))
        if seen is None:
            raise Http404
        form = ScheduleForm(request.POST)
        try:
            # The page is shown again with a new ``seen``: only to whoever
            # saw the campaign as it is.
            sending.check_confirmed(campaign, seen)
            if form.is_valid():
                sending.schedule(
                    pk,
                    staff=request.user,
                    seen=seen,
                    when=form.cleaned_data["when"],
                )
                messages.success(
                    request,
                    gettext("On %(when)s the campaign starts by itself.")
                    % {
                        "when": format_dt(
                            form.cleaned_data["when"], fmt="DATETIME_FORMAT"
                        )
                    },
                )
                return redirect(self._reverse("change", pk))
        except sending.SendRefused as refused:
            if refused.refusal != sending.Refusal.TOO_SOON:
                messages.error(request, refused.message)
                return redirect(self._reverse("change", pk))
            form.add_error("when", refused.message)
        # What was picked stays, with what is wrong with it.
        return self._send_page(request, campaign, form)

    def preview_view(self, request: HttpRequest, pk: int) -> HttpResponse:
        if not self.has_view_permission(request):
            raise PermissionDenied
        campaign = self._campaign_or_404(request, pk)
        chosen = {
            "language": active_language_code(),
            "format": "html",
            **request.GET.dict(),
        }
        form = PreviewForm(chosen)
        preview = None
        if form.is_valid():
            preview = preview_campaign(
                campaign,
                form.cleaned_data["language"],
                missing=gettext(
                    "The saved campaign is not complete in this language."
                ),
            )
        return TemplateResponse(
            request,
            "admin/newsletter/preview.html",
            {
                **self.admin_site.each_context(request),
                "title": str(campaign),
                "opts": self.opts,
                "readiness": readiness(campaign, audience_of(campaign)),
                "form": form,
                "preview": preview,
                "format": chosen["format"],
                "language": chosen["language"],
                "back_url": self._reverse("change", campaign.pk),
                "test_send_url": self._reverse("test_send", campaign.pk),
                "can_test": self.has_change_permission(request, campaign),
            },
        )

    @method_decorator(require_http_methods(["POST"]))
    def draft_preview_view(self, request: HttpRequest) -> JsonResponse:
        """The mail of what the campaign's page holds now, saved or not."""
        pk = request.GET.get("campaign", "")
        campaign = self._campaign_or_404(request, pk) if pk else None
        if not (
            self.has_change_permission(request, campaign)
            if campaign
            else self.has_add_permission(request)
        ):
            raise PermissionDenied
        form = self.get_form(request, campaign)(
            request.POST, instance=campaign or NewsletterCampaign()
        )
        # A name not given yet is no reason to show nothing.
        form.is_valid()
        if "content_editor" in form.errors:
            return JsonResponse(
                {
                    "html": "",
                    "note": " ".join(form.errors["content_editor"]),
                }
            )
        draft = form.instance
        language = form.editor.language
        if draft.topic_id is None:
            topic = SubscriptionTopic(
                category=SubscriptionTopic.TopicCategory.NEWSLETTER
            )
            topic.set_current_language(language)
            topic.name = "…"
            draft.topic = topic
        lacks = missing_in(draft, language)
        preview = preview_unsaved(draft, language)
        note = preview.error or (
            gettext("Still missing in this language: %(missing)s.")
            % {"missing": ", ".join(lacks)}
            if lacks
            else ""
        )
        return JsonResponse({"html": preview.html, "note": note})

    @method_decorator(require_http_methods(["POST"]))
    def test_send_view(self, request: HttpRequest, pk: int) -> HttpResponse:
        """Send the campaign to the signed-in staff member, and nobody else:
        the address is the account's, never a posted one."""
        if not self.has_change_permission(request):
            raise PermissionDenied
        campaign = self._campaign_or_404(request, pk)
        language = request.POST.get("language", "")
        if language not in dict(settings.LANGUAGES):
            language = active_language_code()
        try:
            testsend.send_test_of(
                request.user, CAMPAIGN, campaign, language=language
            )
        except testsend.Throttled:
            messages.error(
                request,
                gettext(
                    "You have used all your test emails for this hour. "
                    "Try again later."
                ),
            )
        except testsend.NoAddress:
            messages.error(
                request,
                gettext("Your account has no email address to send it to."),
            )
        except CampaignTextMissing:
            messages.error(
                request,
                gettext("The saved campaign is not complete in this language."),
            )
        except Exception:
            logger.exception(
                "Test send of campaign %s failed",
                campaign.pk,
                extra={"campaign_id": campaign.pk},
            )
            messages.error(
                request,
                gettext(
                    "The test email could not be sent. Try again, and tell "
                    "us if it keeps failing."
                ),
            )
        else:
            assert request.user.is_authenticated
            messages.success(
                request,
                gettext("A test of “%(title)s” was sent to %(address)s.")
                % {"title": campaign, "address": request.user.email},
            )
        return redirect(
            f"{self._reverse('preview', campaign.pk)}?language={language}"
        )
