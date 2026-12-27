from __future__ import annotations

from urllib.parse import unquote

from django import forms, urls
from django.contrib import admin, messages
from django.core.exceptions import ValidationError
from django.http import HttpRequest, HttpResponse
from django.utils.translation import gettext_lazy as _
from django.utils.translation import ngettext
from unfold.dataclasses import ActionDialog
from unfold.decorators import action, display
from unfold.forms import BaseDialogForm
from unfold.widgets import (
    UnfoldAdminTextareaWidget,
    UnfoldAdminTextInputWidget,
    UnfoldBooleanSwitchWidget,
)

from admin.base import AlreadyGone, BaseModelAdmin
from redirects import services
from redirects.addresses import read_source, read_target, store_hosts
from redirects.models import Redirect
from redirects.paths import editable

#: Refused lines a pasted list is told about at once.
_SHOWN_LINE_ERRORS = 20


class RedirectForm(forms.ModelForm):
    # Declared, so the model's length limits apply to the stored forms
    # (``redirects.addresses``), not to what was typed: a percent-encoded
    # Greek address is several times longer than the path it names.
    from_path = forms.CharField(
        label=_("Old address"),
        widget=UnfoldAdminTextInputWidget,
        help_text=_(
            "A path like /product/blue-shoes, or a full address on one of "
            "your store's domains. Capital letters and a closing slash make "
            "no difference. It answers only where your store would show "
            "'not found'."
        ),
    )
    to_path = forms.CharField(
        label=_("New address"),
        widget=UnfoldAdminTextInputWidget,
        help_text=_(
            "A path of your store, like /products/12/blue-shoes. Anyone can "
            "see the list of your active redirects, so do not lead one to a "
            "page that should stay private."
        ),
    )

    class Meta:
        model = Redirect
        fields = ("from_path", "to_path", "permanent", "is_active")

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        if self.instance.pk:
            self.initial["from_path"] = editable(self.instance.from_path)

    def clean_from_path(self) -> str:
        return read_source(self.cleaned_data["from_path"], store_hosts())

    def clean_to_path(self) -> str:
        return read_target(self.cleaned_data["to_path"], store_hosts())

    def clean(self):
        super().clean()
        data = self.cleaned_data
        if self.errors:
            return data
        # The admin saves in the transaction that validates, so the lock
        # holds from this check to the write.
        services.lock()
        if self.instance.pk is None and (message := services.over_the_limit(1)):
            raise ValidationError(message, code="too_many_redirects")
        planned = services.plan_rows(
            [
                Redirect(
                    pk=self.instance.pk,
                    from_path=data["from_path"],
                    to_path=data["to_path"],
                    permanent=data["permanent"],
                    is_active=data["is_active"],
                )
            ]
        )
        for message in planned.errors.values():
            self.add_error("to_path", message)
        return data


class ImportRedirectsForm(BaseDialogForm):
    lines = forms.CharField(
        label=_("Redirects"),
        widget=UnfoldAdminTextareaWidget(
            attrs={"rows": 12, "placeholder": "/old-page /new-page"}
        ),
        help_text=_(
            "One per line: the old address, a space, the new one. Nothing is "
            "saved while any line is wrong."
        ),
    )
    permanent = forms.BooleanField(
        label=_("Permanent"),
        required=False,
        initial=True,
        widget=UnfoldBooleanSwitchWidget,
    )

    def clean(self):
        super().clean()
        data = self.cleaned_data
        if "lines" in data and (
            errors := services.check_paste(
                data["lines"], permanent=data["permanent"]
            )
        ):
            self.add_error("lines", ValidationError(_line_errors(errors)))
        return data


def _line_errors(errors: list[tuple[int, str]]) -> list[ValidationError]:
    shown = [
        ValidationError(
            _("Line %(line)d: %(why)s"),
            params={"line": line, "why": why},
        )
        if line
        else ValidationError(why)
        for line, why in errors[:_SHOWN_LINE_ERRORS]
    ]
    more = len(errors) - _SHOWN_LINE_ERRORS
    if more > 0:
        shown.append(
            ValidationError(
                _("%(count)d more lines are wrong."),
                params={"count": more},
            )
        )
    return shown


@admin.register(Redirect)
class RedirectAdmin(BaseModelAdmin):
    form = RedirectForm
    list_display = (
        "from_path",
        "new_address",
        "permanent",
        "is_active",
        "updated_at",
    )
    list_filter = ("is_active", "permanent")
    search_fields = ("from_path", "to_path")
    actions = ["activate", "deactivate"]
    actions_list = ["import_lines"]

    @display(description=_("New address"), ordering="to_path")
    def new_address(self, obj: Redirect) -> str:
        return unquote(obj.to_path)

    def _moved_message(self, request: HttpRequest, moved: int) -> None:
        if moved:
            self.message_user(
                request,
                ngettext(
                    "%(count)d redirect that led to this old address now "
                    "leads to the new one.",
                    "%(count)d redirects that led to these old addresses now "
                    "lead to the new ones.",
                    moved,
                )
                % {"count": moved},
                messages.INFO,
            )

    def lock_first(self, request, pk) -> None:
        services.lock()

    def save_model(self, request, obj, form, change):
        self._moved_message(request, services.save_redirects([obj]))

    def get_deleted_objects(self, objs, request):
        # What the admin shows as protected cannot be deleted: a removal
        # that would leave a loop, with the redirect to change first.
        deletable, counts, needed, protected = super().get_deleted_objects(
            objs, request
        )
        refused = services.check_removal([obj.pk for obj in objs])
        return deletable, counts, needed, [*protected, *refused]

    def delete_model(self, request, obj):
        if not services.delete_redirects([obj.pk]):
            raise AlreadyGone

    def delete_queryset(self, request, queryset):
        services.delete_redirects(list(queryset.values_list("pk", flat=True)))

    def _switch(self, request, queryset, *, on: bool) -> None:
        try:
            switched, moved = services.switch_redirects(
                list(queryset.values_list("pk", flat=True)), on=on
            )
        except ValidationError as error:
            for message in error.messages:
                self.message_user(request, message, messages.ERROR)
            return
        said = (
            ngettext(
                "%(count)d redirect switched on.",
                "%(count)d redirects switched on.",
                switched,
            )
            if on
            else ngettext(
                "%(count)d redirect switched off.",
                "%(count)d redirects switched off.",
                switched,
            )
        )
        self.message_user(request, said % {"count": switched}, messages.SUCCESS)
        self._moved_message(request, moved)

    @action(description=_("Switch on"), permissions=["change"])
    def activate(self, request, queryset):
        self._switch(request, queryset, on=True)

    @action(description=_("Switch off"), permissions=["change"])
    def deactivate(self, request, queryset):
        self._switch(request, queryset, on=False)

    @action(
        description=_("Paste many"),
        permissions=["add"],
        icon="upload",
        dialog=ActionDialog(
            title=_("Paste many redirects"),
            form_class=ImportRedirectsForm,
        ),
    )
    def import_lines(self, request: HttpRequest, form) -> HttpResponse:
        result = services.import_redirects(
            form.cleaned_data["lines"],
            permanent=form.cleaned_data["permanent"],
        )
        if result.errors:
            # Something changed between the dialog's check and this write.
            for error in _line_errors(result.errors):
                for message in error.messages:
                    self.message_user(request, message, messages.ERROR)
        else:
            self.message_user(
                request,
                ngettext(
                    "%(count)d redirect added.",
                    "%(count)d redirects added.",
                    result.created,
                )
                % {"count": result.created},
                messages.SUCCESS,
            )
            self._moved_message(request, result.moved)
        return HttpResponse(
            headers={
                "HX-Redirect": urls.reverse(
                    "admin:redirects_redirect_changelist"
                )
            }
        )
