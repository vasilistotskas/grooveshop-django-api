"""The store admin: ADMIN and OWNER manage redirects, STAFF look."""

from __future__ import annotations

import pytest
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from redirects.admin import RedirectForm
from redirects.factories import RedirectFactory
from redirects.models import Redirect
from tenant.enum import TenantMembershipRole
from tests.utils.admin_forms import form_data
from tests.utils.staff import store_staff

pytestmark = pytest.mark.django_db


def client_of(tenant, role=TenantMembershipRole.ADMIN) -> Client:
    client = Client()
    client.force_login(
        store_staff(tenant, role=role),
        backend="tenant.auth_backends.PlatformStaffBackend",
    )
    return client


def url(name: str = "changelist", *args) -> str:
    return reverse(f"admin:redirects_redirect_{name}", args=args)


def stored() -> dict[str, tuple[str, bool]]:
    return {
        row.from_path: (row.to_path, row.is_active)
        for row in Redirect.objects.all()
    }


def messages_of(response) -> list[str]:
    return [str(message) for message in response.context["messages"]]


def form(source: str, target: str) -> dict[str, str]:
    return {
        "from_path": source,
        "to_path": target,
        "permanent": "on",
        "is_active": "on",
    }


def test_adding_stores_the_normalised_address_and_moves_a_chain(tenant):
    RedirectFactory(from_path="/a", to_path="/b")

    response = client_of(tenant).post(
        url("add"), form("/B/", "/c"), follow=True
    )

    assert stored() == {"/a": ("/c", True), "/b": ("/c", True)}
    assert (
        "1 redirect that led to this old address now leads to the new one."
        in messages_of(response)
    )


def test_a_percent_encoded_address_longer_than_the_column_is_accepted(tenant):
    path = "α" * 200
    encoded = "%CE%B1" * 200

    client_of(tenant).post(url("add"), form(f"/{encoded}", "/c"))

    assert stored() == {f"/{path}": ("/c", True)}


def test_a_redirect_with_an_encoded_character_can_be_edited(tenant):
    row = RedirectFactory(from_path="/100% off", to_path="/c")
    client = client_of(tenant)

    shown = client.get(url("change", row.pk)).context["adminform"].form
    client.post(
        url("change", row.pk),
        {**form_data(shown), **form(shown["from_path"].value(), "/d")},
    )

    assert shown["from_path"].value() == "/100%25%20off"
    assert stored() == {"/100% off": ("/d", True)}


def test_a_chain_is_a_field_error(tenant):
    RedirectFactory(from_path="/b", to_path="/c")

    response = client_of(tenant).post(url("add"), form("/a", "/b"))

    errors = response.context["adminform"].form.errors
    assert errors["to_path"] == [
        "/b is itself redirected, to /c. Lead there instead."
    ]
    assert stored() == {"/b": ("/c", True)}


def test_the_same_old_address_twice_is_refused(tenant):
    RedirectFactory(from_path="/a", to_path="/b")

    response = client_of(tenant).post(url("add"), form("/A/", "/c"))

    assert "from_path" in response.context["adminform"].form.errors
    assert stored() == {"/a": ("/b", True)}


def test_switching_on_a_loop_is_refused_and_off_works(tenant):
    on = RedirectFactory(from_path="/a", to_path="/b")
    off = RedirectFactory(from_path="/b", to_path="/a", is_active=False)
    client = client_of(tenant)

    response = client.post(
        url(), {"action": "activate", "_selected_action": [off.pk]}, follow=True
    )

    assert stored()["/b"] == ("/a", False)
    assert messages_of(response) == ["/b would send visitors round in a loop."]

    client.post(url(), {"action": "deactivate", "_selected_action": [on.pk]})

    assert stored()["/a"] == ("/b", False)


def test_the_form_checks_under_the_stores_lock(tenant):
    with CaptureQueriesContext(connection) as queries:
        RedirectForm(data=form("/a", "/b")).is_valid()

    assert any("pg_advisory_xact_lock" in query["sql"] for query in queries)


def test_switching_off_says_how_many(tenant):
    row = RedirectFactory(from_path="/a", to_path="/b")

    response = client_of(tenant).post(
        url(),
        {"action": "deactivate", "_selected_action": [row.pk]},
        follow=True,
    )

    assert messages_of(response) == ["1 redirect switched off."]


def test_deleting_from_the_list_removes_them(tenant):
    row = RedirectFactory(from_path="/a", to_path="/b")

    client_of(tenant).post(
        url(),
        {
            "action": "delete_selected",
            "_selected_action": [row.pk],
            "post": "yes",
        },
    )

    assert stored() == {}


@pytest.mark.parametrize("from_the_list", [True, False])
def test_a_delete_that_would_leave_a_loop_is_not_done(tenant, from_the_list):
    other = RedirectFactory(
        from_path="/en/about", to_path="/en/soon", permanent=False
    )
    RedirectFactory(from_path="/about", to_path="/en/about")
    client = client_of(tenant)

    if from_the_list:
        response = client.post(
            url(),
            {
                "action": "delete_selected",
                "_selected_action": [other.pk],
                "post": "yes",
            },
        )
    else:
        response = client.post(url("delete", other.pk), {"post": "yes"})

    assert response.status_code == 200
    assert any(
        "/about would then send visitors round in a loop" in str(item)
        for item in response.context["protected"]
    )
    assert set(stored()) == {"/en/about", "/about"}


def test_a_temporary_paste_is_checked_as_temporary(tenant):
    RedirectFactory(from_path="/old-sale", to_path="/sale")

    response = client_of(tenant).post(
        url("import_lines"),
        {"_form_submitted": "true", "lines": "/sale /soon"},
    )

    assert response.headers["HX-Redirect"] == url()
    assert stored()["/old-sale"] == ("/sale", True)
    assert Redirect.objects.get(from_path="/sale").permanent is False


def test_pasting_many_adds_them(tenant):
    response = client_of(tenant).post(
        url("import_lines"),
        {"_form_submitted": "true", "lines": "/a /b\n/c /d", "permanent": "on"},
    )

    assert response.headers["HX-Redirect"] == url()
    assert stored() == {"/a": ("/b", True), "/c": ("/d", True)}


def test_pasting_a_wrong_line_says_which_and_saves_nothing(tenant):
    response = client_of(tenant).post(
        url("import_lines"),
        {"_form_submitted": "true", "lines": "/a /b\n/c", "permanent": "on"},
    )

    assert response.context["form"].errors["lines"] == [
        "Line 2: Write the old address, a space, and the new one."
    ]
    assert stored() == {}


def test_only_the_first_wrong_lines_are_listed(tenant):
    response = client_of(tenant).post(
        url("import_lines"),
        {"_form_submitted": "true", "lines": "/a\n" * 23},
    )

    errors = response.context["form"].errors["lines"]
    assert len(errors) == 21
    assert errors[-1] == "3 more lines are wrong."


@pytest.mark.parametrize(
    "role", [TenantMembershipRole.ADMIN, TenantMembershipRole.OWNER]
)
def test_admin_and_owner_may_manage(tenant, role):
    user = store_staff(tenant, role=role)

    for action in ("view", "add", "change", "delete"):
        assert user.has_perm(f"redirects.{action}_redirect"), action


def test_staff_may_only_look(tenant):
    RedirectFactory(from_path="/a", to_path="/b")
    client = client_of(tenant, TenantMembershipRole.STAFF)

    assert client.get(url()).status_code == 200
    assert client.post(url("add"), form("/c", "/d")).status_code == 403
    pasted = client.post(
        url("import_lines"), {"_form_submitted": "true", "lines": "/c /d"}
    )
    assert pasted.status_code == 403
    assert stored() == {"/a": ("/b", True)}
