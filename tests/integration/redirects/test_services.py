"""The writer: chains move in the same save, a paste is all or nothing, two
saves cannot make a loop together."""

from __future__ import annotations

import threading

import pytest
from django.core.exceptions import ValidationError
from django.db import connection, transaction

from redirects import services
from redirects.models import Redirect
from tests.utils.staff import bind_store_tenant

pytestmark = pytest.mark.django_db


def stored() -> dict[str, tuple[str, bool]]:
    return {
        row.from_path: (row.to_path, row.is_active)
        for row in Redirect.objects.all()
    }


def add(source: str, target: str, **kwargs) -> Redirect:
    row = Redirect(from_path=source, to_path=target, **kwargs)
    services.save_redirects([row])
    return row


def test_a_redirect_from_an_address_others_lead_to_moves_them(tenant):
    add("/a", "/b")
    add("/off", "/b", is_active=False)

    moved = services.save_redirects([Redirect(from_path="/b", to_path="/c")])

    assert moved == 1
    assert stored() == {
        "/a": ("/c", True),
        "/b": ("/c", True),
        "/off": ("/b", False),
    }


def test_a_refused_save_writes_nothing(tenant):
    add("/b", "/c")

    with pytest.raises(ValidationError) as refused:
        add("/a", "/b")

    assert [e.code for e in refused.value.error_list] == [
        "redirect_loop_or_chain"
    ]
    assert stored() == {"/b": ("/c", True)}


def test_switching_one_on_is_checked(tenant):
    add("/b", "/a")
    row = add("/a", "/b", is_active=False)

    row.is_active = True
    with pytest.raises(ValidationError):
        services.save_redirects([row])

    assert stored()["/a"] == ("/b", False)


def test_editing_a_redirect_does_not_count_its_old_self(tenant):
    row = add("/a", "/b")

    row.from_path, row.to_path = "/b", "/a"
    services.save_redirects([row])

    assert stored() == {"/b": ("/a", True)}


def test_the_store_has_a_limit(tenant, settings):
    settings.REDIRECTS_MAX_PER_STORE = 1
    row = add("/a", "/b", is_active=False)

    with pytest.raises(ValidationError) as refused:
        add("/c", "/d")

    assert refused.value.code == "too_many_redirects"
    # Editing one already there is no new redirect.
    row.to_path = "/e"
    services.save_redirects([row])
    assert stored() == {"/a": ("/e", False)}


def test_a_paste_adds_every_line_and_moves_what_led_there(tenant):
    add("/first", "/Second")

    result = services.import_redirects(
        "/Second/ /third\n\n  /%CF%80/\t/p?x=1  \n", permanent=False
    )

    assert result == services.ImportResult(created=2, moved=1)
    assert stored() == {
        "/first": ("/third", True),
        "/second": ("/third", True),
        "/π": ("/p?x=1", True),
    }
    assert set(
        Redirect.objects.exclude(from_path="/first").values_list(
            "permanent", flat=True
        )
    ) == {False}


def test_a_paste_with_wrong_lines_writes_nothing_and_names_each(tenant):
    add("/taken", "/x")
    text = """\
/ok /fine
/one
/two //evil.example
/OK/ /other
/taken /y
/c /d
/d /e
"""

    result = services.import_redirects(text, permanent=True)

    assert result.errors == [
        (2, "Write the old address, a space, and the new one."),
        (
            3,
            (
                "Enter a path starting with '/', or a full address on one of "
                "your store's own domains."
            ),
        ),
        (4, "Line 1 has the same old address."),
        (5, "/taken is already redirected. Edit it in the list."),
        (6, "/d is itself redirected, to /e. Lead there instead."),
    ]
    assert services.check_paste(text) == result.errors
    assert stored() == {"/taken": ("/x", True)}


def test_a_paste_over_the_limit_is_refused(tenant, settings):
    settings.REDIRECTS_MAX_PER_STORE = 1

    result = services.import_redirects("/a /b\n/c /d", permanent=True)

    assert result.errors == [(0, "A store can have at most 1 redirects.")]
    assert stored() == {}


@pytest.mark.django_db(transaction=True)
def test_a_second_save_waits_for_the_first_and_sees_it(tenant):
    outcome: list[object] = []

    def second() -> None:
        bind_store_tenant(tenant)
        try:
            add("/b", "/a")
            outcome.append("saved")
        except ValidationError as error:
            outcome.extend(e.code for e in error.error_list)
        finally:
            connection.close()

    thread = threading.Thread(target=second, daemon=True)
    with transaction.atomic():
        add("/a", "/b")
        thread.start()
        thread.join(timeout=1)
        assert thread.is_alive(), "the second save did not wait"

    thread.join(timeout=10)
    assert outcome == ["redirect_loop_or_chain"]
