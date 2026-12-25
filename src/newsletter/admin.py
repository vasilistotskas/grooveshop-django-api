"""The store admin's campaign pages: writing, the preview, the test and Send.

The preview, the test and Send take the SAVED campaign, through the pipeline
the mail itself goes through. Send, Pause, Continue and Cancel only ask
``newsletter.sending``, which decides. A campaign that left the draft is
read-only: who got it got what it says.
"""

from __future__ import annotations

import logging

from django import forms, urls
from django.conf import settings
from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import redirect
from django.template.response import TemplateResponse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.utils.decorators import method_decorator
from django.utils.translation import gettext, pgettext_lazy
from django.utils.translation import gettext_lazy as _
from django.views.decorators.http import require_http_methods
from parler.models import TranslatedFieldsModel
from unfold.admin import TabularInline
from unfold.dataclasses import ActionDialog
from unfold.decorators import action, display
from unfold.enums import ActionVariant
from unfold.widgets import UnfoldAdminSelectWidget

from admin.base import BaseTranslatableAdmin
from admin.responses import hx_redirect
from core.utils.i18n import active_language_code
from emails import testsend
from newsletter import daily, sending
from newsletter.emails import CAMPAIGN
from newsletter.mail import CampaignTextMissing
from newsletter.models import (
    MAX_PRODUCTS,
    CampaignProduct,
    NewsletterCampaign,
)
from newsletter.preview import preview_campaign
from newsletter.reach import progress, reach
from newsletter.readiness import Readiness, readiness

logger = logging.getLogger(__name__)

Status = NewsletterCampaign.Status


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


class CampaignProductInline(TabularInline):
    model = CampaignProduct
    extra = 0
    max_num = MAX_PRODUCTS
    autocomplete_fields = ["product"]
    fields = ["product", "sort_order"]
    ordering_field = "sort_order"
    hide_ordering_field = True
    prefetch_translations = ("product__translations",)

    def has_add_permission(self, request, obj=None) -> bool:
        return self._may_write(request, obj)

    def has_change_permission(self, request, obj=None) -> bool:
        return self._may_write(request, obj)

    def has_delete_permission(self, request, obj=None) -> bool:
        # Taking a product off a draft is writing it: whoever may change a
        # campaign may, STAFF included, who delete nothing else.
        return self._may_write(request, obj)

    @staticmethod
    def _may_write(request, campaign) -> bool:
        return request.user.has_perm(
            "newsletter.change_newslettercampaign"
        ) and (campaign is None or campaign.status == Status.DRAFT)

    def get_formset(self, request, obj=None, **kwargs):
        # ``max_num`` alone only hides the "add" button.
        return super().get_formset(request, obj, validate_max=True, **kwargs)


@admin.register(NewsletterCampaign)
class NewsletterCampaignAdmin(BaseTranslatableAdmin):
    list_display = [
        "name_display",
        "topic",
        "status",
        "started_at",
        "updated_at",
    ]
    list_filter = ["status"]
    list_select_related = ["topic"]
    prefetch_translations = ("topic__translations",)
    search_fields = ["name", "translations__subject"]
    autocomplete_fields = ["topic"]
    readonly_fields = [
        "status",
        "pause_reason",
        "started_at",
        "finished_at",
        "sent_by_display",
    ]
    inlines = [CampaignProductInline]
    fieldsets = (
        (None, {"fields": ("name", "topic", "status")}),
        (
            SENDING_SECTION,
            {
                "fields": (
                    "pause_reason",
                    "started_at",
                    "finished_at",
                    "sent_by_display",
                )
            },
        ),
        (_("Message"), {"fields": ("subject", "preheader", "body")}),
        (_("Button"), {"fields": ("button_label", "button_url")}),
    )
    change_form_before_template = "admin/newsletter/state.html"
    actions_detail = [
        "open_preview",
        "open_send",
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

    @display(description=_("Sent by"))
    def sent_by_display(self, obj: NewsletterCampaign) -> str:
        return str(obj.sent_by or "-")

    def get_fieldsets(self, request, obj=None):
        fieldsets = super().get_fieldsets(request, obj)
        if obj is None or obj.status == Status.DRAFT:
            # Nothing to say about a campaign nobody has sent.
            return [each for each in fieldsets if each[0] != SENDING_SECTION]
        return fieldsets

    def has_change_permission(self, request, obj=None) -> bool:
        return super().has_change_permission(request, obj) and _is_draft(obj)

    def has_delete_permission(self, request, obj=None) -> bool:
        # One that was sent says who got it.
        return super().has_delete_permission(request, obj) and _is_draft(obj)

    def save_model(self, request, obj, form, change) -> None:
        if not change:
            obj.created_by = request.user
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
        return super().changeform_view(
            request,
            object_id,
            form_url,
            {
                **(extra_context or {}),
                "readiness": (
                    readiness(campaign)
                    if campaign and campaign.status == Status.DRAFT
                    else None
                ),
                "progress": progress(campaign) if campaign else None,
            },
        )

    def has_send_permission(self, request, object_id=None) -> bool:
        return request.user.has_perm(SEND) and _is_in(object_id, Status.DRAFT)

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
                "duplicate of it would go to everybody, whoever got it "
                "included."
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
                "Makes a new draft with the same texts, products and topic. "
                "Sent, it goes to everybody subscribed then, whoever got "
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
                "<int:pk>/send-test/",
                self.admin_site.admin_view(self.test_send_view),
                name=f"{info[0]}_{info[1]}_test_send",
            ),
            urls.path(
                "<int:pk>/send/",
                self.admin_site.admin_view(self.send_view),
                name=f"{info[0]}_{info[1]}_send",
            ),
            *super().get_urls(),
        ]

    def _reverse(self, name: str, pk) -> str:
        return urls.reverse(
            f"{self.admin_site.name}:"
            f"{self.opts.app_label}_{self.opts.model_name}_{name}",
            args=[pk],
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
        languages = reach(campaign)
        total = sum(each.count for each in languages)
        return TemplateResponse(
            request,
            "admin/newsletter/send.html",
            {
                **self.admin_site.each_context(request),
                "title": str(campaign),
                "opts": self.opts,
                "campaign": campaign,
                "readiness": Readiness(
                    blockers=sending.refusals(campaign),
                    warnings=readiness(campaign).warnings,
                ),
                "languages": languages,
                "total": total,
                "days": daily.days_for(total, timezone.now()),
                "limit": daily.limit(),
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
                    "There is no saved subject and body in this language."
                ),
            )
        return TemplateResponse(
            request,
            "admin/newsletter/preview.html",
            {
                **self.admin_site.each_context(request),
                "title": str(campaign),
                "opts": self.opts,
                "readiness": readiness(campaign),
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
                gettext("There is no saved subject and body in this language."),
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
