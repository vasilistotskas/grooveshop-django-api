"""Every form of the admin, field by field: a decimal takes a comma and a
point, and a box is drawn as one."""

from __future__ import annotations

import pytest
from django import forms
from django.contrib import admin as django_admin
from django.contrib.auth import get_user_model
from django.test import RequestFactory
from extra_settings.models import Setting
from unfold.contrib.filters.admin import SliderNumericFilter
from unfold.contrib.filters.admin.mixins import RangeNumericMixin

from admin.filters import TypedRangeMixin
from admin.platform_site import platform_admin_site
from admin.setting_texts import SETTING_TEXTS
from core.forms.numbers import (
    TypedDecimalField,
    TypedFloatField,
    TypedIntegerField,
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
    if isinstance(field.widget, forms.HiddenInput):
        return True
    if isinstance(field, forms.DecimalField):
        return isinstance(field, TypedDecimalField)
    if isinstance(field, forms.FloatField):
        return isinstance(field, TypedFloatField)
    if isinstance(field, forms.IntegerField):
        return isinstance(field, TypedIntegerField)
    if isinstance(field, TypedMoneyField):
        return True
    if isinstance(field, forms.MultiValueField):
        return all(_is_typed(each) for each in field.fields)
    return True


def test_every_number_field_refuses_unclear_input():
    untyped = {
        f"{name}: {field_name}"
        for name, form in _forms()
        for field_name, field in form.base_fields.items()
        if not _is_typed(field)
    }
    assert untyped == set()


def test_every_range_filter_is_typed_as_numbers_are():
    """Unfold's number boxes lose a comma, read 1.000 as 1, and drop bad
    bounds to show the whole list."""
    untyped = set()
    for site in (django_admin.site, platform_admin_site):
        for model_admin in site._registry.values():
            for entry in model_admin.list_filter:
                if isinstance(entry, tuple):
                    field_name, filter_cls = entry
                    label = f"{type(model_admin).__name__}: {field_name}"
                elif isinstance(entry, type):
                    filter_cls = entry
                    label = f"{type(model_admin).__name__}: {entry.__name__}"
                else:
                    continue
                if not issubclass(filter_cls, RangeNumericMixin):
                    continue
                if issubclass(filter_cls, SliderNumericFilter):
                    continue
                if not issubclass(filter_cls, TypedRangeMixin):
                    untyped.add(label)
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
