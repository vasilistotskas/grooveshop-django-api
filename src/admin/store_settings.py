"""The admin page of the store settings (``extra_settings.Setting``).

One list, by subject, that a shop owner reads: each setting's name, what its
value says and what it does (``admin.setting_texts``). A setting's own page
shows that text and the one box its value is typed in.

The settings are the platform's list: a store changes values, and nobody adds
or deletes one here, since a setting that is not declared in the code is read
by nothing. Those of the ``platform`` subject are shown to the platform's team
only, as are a setting's type and validator.
"""

from __future__ import annotations

import json
from typing import Any

from django import forms
from django.apps import apps
from django.contrib import admin
from django.core.exceptions import ValidationError
from django.db.models import Case, IntegerField, QuerySet, Value, When
from django.http import HttpRequest
from django.template.loader import render_to_string
from django.utils.translation import gettext_lazy as _
from extra_settings.models import Setting
from unfold.widgets import UnfoldAdminSelectWidget, UnfoldAdminTextareaWidget

from admin.base import BaseModelAdmin
from admin.setting_texts import (
    SETTING_TEXTS,
    SettingText,
    by_subject,
    matching_names,
    names_for,
)
from tenant.membership import is_platform_superuser

_NUMBERS = frozenset({"int", "decimal"})


def setting_name(row: Setting) -> str:
    """The name its owner knows a setting by: what ``str()`` of a row says in
    the page's title, the admin's messages and its history, and the ⌘K
    palette. A row the code no longer declares has only its code name."""
    text = SETTING_TEXTS.get(row.name)
    return str(text.label) if text else row.name


class IndentedJSONField(forms.JSONField):
    """JSON a person can read and edit: one key to a line."""

    widget = UnfoldAdminTextareaWidget

    def prepare_value(self, value: Any) -> Any:
        value = super().prepare_value(value)
        try:
            return json.dumps(json.loads(value), ensure_ascii=False, indent=2)
        except ValueError:
            # What was typed is not JSON: it is shown back as typed.
            return value


#: What the placeholder posts. Not an empty text, which is itself a choice of
#: some settings ("Not stated").
NOT_CHOSEN = "not-chosen"


class MadeChoiceField(forms.TypedChoiceField):
    """A choice a person has made: the placeholder is no answer."""

    def validate(self, value: Any) -> None:
        if value == NOT_CHOSEN:
            raise ValidationError(
                self.error_messages["required"], code="required"
            )
        super().validate(value)


class SettingValueForm(forms.ModelForm):
    """The one box of a setting's value."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.box = self.instance.value_field_name
        # A person who may only look at the settings has no box.
        if self.box not in self.fields:
            return
        text = SETTING_TEXTS[self.instance.name]
        if text.is_choice:
            self.fields[self.box] = self._choice(text)
        elif text.type == "json":
            self.fields[self.box] = IndentedJSONField(required=False)
        field = self.fields[self.box]
        if text.type in _NUMBERS:
            # The library's columns may be blank but not null.
            field.required = True
        field.label = text.box_label
        field.help_text = _("At the start: %(value)s.") % {
            "value": text.in_words(text.default)
        }

    def _choice(self, text: SettingText) -> forms.TypedChoiceField:
        choices = list((text.choices or {}).items())
        if self.instance.value not in dict(choices):
            # Else the browser would preselect the first, and a save would
            # change a value nobody looked at.
            choices.insert(0, (NOT_CHOSEN, _("Select value")))
        return MadeChoiceField(
            choices=choices,
            coerce=type(text.default),
            empty_value="",
            required="" not in (text.choices or {}),
            widget=UnfoldAdminSelectWidget,
        )

    def clean(self) -> dict[str, Any]:
        """The declared validator's refusal, in the person's language and on
        the box itself: the library's own message is English and names the
        validator's path."""
        cleaned = super().clean() or {}
        if self.box in cleaned:
            text = SETTING_TEXTS[self.instance.name]
            if text.type == "json" and cleaned[self.box] is None:
                # An emptied box: nothing is configured.
                cleaned[self.box] = type(text.default)()
            self.instance.value = cleaned[self.box]
            try:
                self.instance.validate()
            except ValidationError:
                self.instance.value = self.initial[self.box]
                self.add_error(
                    self.box,
                    ValidationError(
                        _(
                            "This value cannot be used here. The text above "
                            "says what the setting accepts."
                        ),
                        code="invalid",
                    ),
                )
        return cleaned


class SettingAdmin(BaseModelAdmin):
    form = SettingValueForm
    # The changelist's rows are drawn by its own template.
    list_display = ["__str__"]
    list_filter = ()
    list_filter_submit = False
    ordering = ["name"]
    # ``get_search_results`` decides what is searched; without a name here
    # Django draws no search box.
    search_fields = ["name"]
    # Every setting on one page: the subjects are folded, not paged.
    list_per_page = len(SETTING_TEXTS)

    def has_add_permission(self, request: HttpRequest) -> bool:
        return False

    def has_delete_permission(
        self, request: HttpRequest, obj: Setting | None = None
    ) -> bool:
        """Its row is how the admin, the builder's "turn on" link and the
        switch itself find it, and ``migrate`` would only make it again."""
        return False

    def get_queryset(self, request: HttpRequest) -> QuerySet[Setting]:
        names = names_for(platform=is_platform_superuser(request.user))
        return super().get_queryset(request).filter(name__in=names)

    def get_search_results(
        self, request: HttpRequest, queryset: QuerySet, search_term: str
    ) -> tuple[QuerySet, bool]:
        if not search_term.strip():
            return queryset, False
        names = matching_names(search_term)
        places = [When(name=name, then=at) for at, name in enumerate(names)]
        return (
            queryset.filter(name__in=names).order_by(
                Case(
                    *places,
                    default=Value(len(names)),
                    output_field=IntegerField(),
                )
            ),
            False,
        )

    def changelist_view(self, request: HttpRequest, extra_context=None):
        response = super().changelist_view(request, extra_context)
        context = getattr(response, "context_data", None) or {}
        if "cl" in context:
            context["subjects"] = by_subject(context["cl"].result_list)
        return response

    def get_fieldsets(self, request: HttpRequest, obj: Setting | None = None):
        if obj is None:
            return []
        text = SETTING_TEXTS[obj.name]
        fieldsets: list[tuple[Any, dict[str, Any]]] = [
            (
                # The header cuts a long name on a phone.
                text.label,
                {
                    "fields": (obj.value_field_name,),
                    "description": render_to_string(
                        "admin/extra_settings/setting/about.html",
                        {"text": text},
                    ),
                },
            )
        ]
        if is_platform_superuser(request.user):
            fieldsets.append(
                (
                    _("For the platform"),
                    {
                        "fields": ("value_type", "validator"),
                        "classes": ("collapse",),
                    },
                )
            )
        return fieldsets

    def get_readonly_fields(
        self, request: HttpRequest, obj: Setting | None = None
    ):
        """Both are the code's: a deploy writes the validator again, and a
        type that changed would orphan the value."""
        return ("value_type", "validator")


def register_setting_admin() -> None:
    """Put this page in the place of the library's own."""
    admin.site.unregister(Setting)
    admin.site.register(Setting, SettingAdmin)
    Setting.add_to_class("__str__", setting_name)
    # The library has no Greek: its app is "Extra Settings" in every language.
    apps.get_app_config("extra_settings").verbose_name = _("Store Settings")
    Setting._meta.verbose_name = _("Setting")
    Setting._meta.verbose_name_plural = _("Settings")
