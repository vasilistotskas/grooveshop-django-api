"""No change page takes a box nobody touched for an edited one.

Each change page the project registers is opened and read as a browser reads
it: every box it would post must be what the page says it showed
(``admin.older_page``). One that is not (a widget that writes its value in
another way) would refuse a save for a change nobody made.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest
from django.contrib import admin as django_admin
from django.http import QueryDict
from django.test import Client
from django.urls import reverse

from admin.base import BaseModelAdmin
from admin.older_page import OlderPageForm
from tests.utils.admin_forms import browser_posts
from tests.utils.admin_rows import (
    EXEMPT,
    builder_for,
    registered_models,
)
from user.factories.account import UserAccountFactory

pytestmark = pytest.mark.django_db


def test_every_admin_saves_through_the_base_class():
    assert [
        model._meta.label
        for model in registered_models()
        if not isinstance(django_admin.site._registry[model], BaseModelAdmin)
    ] == []


@pytest.mark.parametrize(
    "model",
    [
        pytest.param(model, id=model._meta.label)
        for model in registered_models()
        if model._meta.label not in EXEMPT
    ],
)
def test_an_untouched_page_posts_what_it_says_it_showed(model):
    build = builder_for(model)
    assert build is not None
    build()
    client = Client()
    client.force_login(
        UserAccountFactory(admin=True),
        backend="tenant.auth_backends.PlatformStaffBackend",
    )
    row = model._default_manager.latest("pk")
    response = client.get(
        reverse(
            f"admin:{model._meta.app_label}_{model._meta.model_name}_change",
            args=[row.pk],
        )
    )
    if response.status_code == 302:
        pytest.skip("its rows have no page")
    assert response.status_code == 200
    posts = QueryDict(mutable=True)
    for name, values in browser_posts(response).items():
        posts.setlist(name, values)

    forms = [response.context["adminform"].form]
    for inline in response.context["inline_admin_formsets"]:
        forms += inline.formset.initial_forms
    for form in forms:
        assert isinstance(form, OlderPageForm)
        shown = form.shown()
        assert posts.get(form.shown_name, "") == shown
        if not shown:
            continue
        posted = type(form)(
            posts, {}, instance=form.instance, prefix=form.prefix
        )
        assert [
            bound.name
            for bound in posted._boxes()
            if posted._is_edited(bound, posted._typed(posted._now(bound)))
        ] == []


@pytest.mark.parametrize(
    "model",
    [
        pytest.param(model, id=model._meta.label)
        for model in registered_models()
        if model._meta.label not in EXEMPT
        and django_admin.site._registry[model].inlines
    ],
)
def test_every_page_with_sections_asks_for_those_that_went(model, rf):
    """An admin that keeps ``change`` from the base ``get_form`` would drop
    what was entered in such a section without a word."""
    build = builder_for(model)
    assert build is not None
    build()
    request = rf.post("/", {})
    request.user = UserAccountFactory(admin=True)
    row = model._default_manager.latest("pk")
    page = django_admin.site._registry[model]
    assert isinstance(page, BaseModelAdmin)
    possible = set(page.possible_inlines())

    with patch.object(
        BaseModelAdmin, "_gone_sections", return_value=("asked",)
    ):
        form = page.get_form(request, row, change=True)

    assert issubclass(form, OlderPageForm)
    assert form.gone_sections == ("asked",)
    assert set(page.get_inlines(request, row)) <= possible
