"""The store admin's campaign pages: writing, the preview and the test.

Nothing sends a campaign to its subscribers from here yet. The preview and
the test render the SAVED campaign, through the pipeline the mail itself goes
through.
"""

from __future__ import annotations

import logging

from django import forms, urls
from django.conf import settings
from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import redirect
from django.template.response import TemplateResponse
from django.utils.decorators import method_decorator
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _
from django.views.decorators.http import require_http_methods
from unfold.admin import TabularInline
from unfold.decorators import action, display
from unfold.widgets import UnfoldAdminSelectWidget

from admin.base import BaseTranslatableAdmin
from core.utils.i18n import active_language_code
from emails import testsend
from newsletter.emails import CAMPAIGN
from newsletter.mail import CampaignTextMissing
from newsletter.models import (
    MAX_PRODUCTS,
    CampaignProduct,
    NewsletterCampaign,
)
from newsletter.preview import preview_campaign
from newsletter.readiness import readiness

logger = logging.getLogger(__name__)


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

    def has_delete_permission(self, request, obj=None) -> bool:
        # Taking a product off a draft is writing it: whoever may change a
        # campaign may, STAFF included, who delete nothing else.
        return request.user.has_perm("newsletter.change_newslettercampaign")

    def get_formset(self, request, obj=None, **kwargs):
        # ``max_num`` alone only hides the "add" button.
        return super().get_formset(request, obj, validate_max=True, **kwargs)


@admin.register(NewsletterCampaign)
class NewsletterCampaignAdmin(BaseTranslatableAdmin):
    list_display = ["name_display", "topic", "status", "updated_at"]
    list_filter = ["status"]
    list_select_related = ["topic"]
    prefetch_translations = ("topic__translations",)
    search_fields = ["name", "translations__subject"]
    autocomplete_fields = ["topic"]
    readonly_fields = ["status"]
    inlines = [CampaignProductInline]
    fieldsets = (
        (None, {"fields": ("name", "topic", "status")}),
        (_("Message"), {"fields": ("subject", "preheader", "body")}),
        (_("Button"), {"fields": ("button_label", "button_url")}),
    )
    change_form_before_template = "admin/newsletter/problems.html"
    actions_detail = ["open_preview"]
    #: A link to the preview page, which changes nothing.
    read_actions = frozenset({"open_preview"})

    @display(description=_("Name"), ordering="name")
    def name_display(self, obj: NewsletterCampaign) -> str:
        return str(obj)

    def save_model(self, request, obj, form, change) -> None:
        if not change:
            obj.created_by = request.user
        super().save_model(request, obj, form, change)

    def changeform_view(
        self, request, object_id=None, form_url="", extra_context=None
    ):
        # A save redirects here again, so only the page shown is checked.
        campaign = (
            self.get_object(request, object_id)
            if object_id and request.method == "GET"
            else None
        )
        return super().changeform_view(
            request,
            object_id,
            form_url,
            {
                **(extra_context or {}),
                "readiness": readiness(campaign) if campaign else None,
            },
        )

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
            *super().get_urls(),
        ]

    def _reverse(self, name: str, pk) -> str:
        return urls.reverse(
            f"{self.admin_site.name}:"
            f"{self.opts.app_label}_{self.opts.model_name}_{name}",
            args=[pk],
        )

    def _campaign_or_404(
        self, request: HttpRequest, pk: int
    ) -> NewsletterCampaign:
        campaign = self.get_object(request, str(pk))
        if campaign is None:
            raise Http404
        return campaign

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
