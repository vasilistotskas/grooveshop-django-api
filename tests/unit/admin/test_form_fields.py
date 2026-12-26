"""Every form of the admin, field by field: a decimal takes a comma and a
point, and a box is drawn as one."""

from __future__ import annotations

import pytest
from django import forms
from django.contrib import admin as django_admin
from django.contrib.admin.utils import get_fields_from_path
from django.contrib.auth import get_user_model
from django.db import models
from django.test import RequestFactory
from extra_settings.models import Setting
from unfold.contrib.filters.admin.mixins import RangeNumericMixin

from admin.filters import TypedRangeMixin
from admin.platform_site import platform_admin_site
from admin.setting_texts import SETTING_TEXTS
from core.forms.numbers import (
    TypedDecimalField,
    TypedFloatField,
    TypedMoneyField,
)

pytestmark = pytest.mark.django_db

#: Libraries that bring their own forms to pages only the platform opens.
PLATFORM_LIBRARIES = {"djstripe", "allauth_idp_oidc", "socialaccount"}


def _one_setting_of_each_type() -> list[Setting]:
    return list(
        {
            text.type: Setting(name=text.name, value_type=text.type)
            for text in SETTING_TEXTS.values()
        }.values()
    )


def _forms():
    request = RequestFactory().get("/")
    request.user = get_user_model()(
        pk=1, is_superuser=True, is_staff=True, is_active=True
    )
    for site in (django_admin.site, platform_admin_site):
        for model, model_admin in site._registry.items():
            if model._meta.app_label in PLATFORM_LIBRARIES:
                continue
            name = type(model_admin).__name__
            if model is Setting:
                # One box, by the setting's type.
                for setting in _one_setting_of_each_type():
                    yield (
                        f"{name}: {setting.name}",
                        model_admin.get_form(request, setting, change=True),
                    )
                continue
            # A model nobody adds by hand has only a change form.
            obj = None if model_admin.has_add_permission(request) else model()
            yield (
                name,
                model_admin.get_form(request, obj, change=obj is not None),
            )
            for inline in model_admin.get_inline_instances(request):
                yield (
                    f"{name}.{type(inline).__name__}",
                    inline.get_formset(request, None).form,
                )


def _is_typed(field: forms.Field) -> bool:
    if isinstance(field, forms.DecimalField):
        return isinstance(field, TypedDecimalField)
    if isinstance(field, forms.FloatField):
        return isinstance(field, TypedFloatField)
    if isinstance(field, TypedMoneyField):
        return True
    if isinstance(field, forms.MultiValueField):
        return all(_is_typed(each) for each in field.fields)
    return True


def test_every_decimal_takes_a_comma_and_a_point():
    untyped = {
        f"{name}: {field_name}"
        for name, form in _forms()
        for field_name, field in form.base_fields.items()
        if not _is_typed(field)
    }
    assert untyped == set()


def test_every_range_over_a_decimal_is_typed_as_prices_are():
    """Unfold's number boxes and its slider lose a comma."""
    untyped = {
        f"{type(model_admin).__name__}: {entry[0]}"
        for site in (django_admin.site, platform_admin_site)
        for model_admin in site._registry.values()
        for entry in model_admin.list_filter
        if isinstance(entry, tuple)
        and issubclass(entry[1], RangeNumericMixin)
        and isinstance(
            get_fields_from_path(model_admin.model, entry[0])[-1],
            models.DecimalField | models.FloatField,
        )
        and not issubclass(entry[1], TypedRangeMixin)
    }
    assert untyped == set()


def test_every_text_box_is_drawn_as_one():
    """A form with its own ``Meta.model`` makes parler build the translated
    fields before the admin can style them: they came out with no box."""
    bare = {
        f"{name}: {field_name}"
        for name, form in _forms()
        for field_name, field in form.base_fields.items()
        if type(field.widget)
        in (forms.TextInput, forms.Textarea, forms.NumberInput, forms.URLInput)
    }
    assert bare == set()
