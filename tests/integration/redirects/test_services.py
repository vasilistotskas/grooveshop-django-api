"""The writer: chains move in the same save, a paste is all or nothing, two
saves cannot make a loop together."""

from __future__ import annotations

import threading
from unittest import mock

import pytest
from django.core.exceptions import ValidationError
from django.db import connection, transaction

from redirects import services
from redirects.models import Redirect
from redirects.signals import redirects_changed
from tenant.models import Tenant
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


def serve(tenant, locales: list[str]) -> None:
    """Change the languages *tenant* serves, on the bound row too."""
    tenant.available_locales = locales
    tenant.save(update_fields=["available_locales"])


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
        "/Second/ /third\n\n  /%CF%80/\t/p?x=1  \n", permanent=True
    )

    assert result == services.ImportResult(created=2, moved=1)
    assert stored() == {
        "/first": ("/third", True),
        "/second": ("/third", True),
        "/π": ("/p?x=1", True),
    }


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
    assert services.check_paste(text, permanent=True) == result.errors
    assert stored() == {"/taken": ("/x", True)}


def test_a_paste_over_the_limit_is_refused(tenant, settings):
    settings.REDIRECTS_MAX_PER_STORE = 1

    result = services.import_redirects("/a /b\n/c /d", permanent=True)

    assert result.errors == [(0, "A store can have at most 1 redirects.")]
    assert stored() == {}


def test_a_paste_over_the_limit_is_not_read(tenant, settings):
    settings.REDIRECTS_MAX_PER_STORE = 2

    result = services.import_redirects("junk\n" * 3, permanent=True)

    assert result.errors == [(0, "A store can have at most 2 redirects.")]


def test_a_temporary_paste_moves_nothing(tenant):
    add("/old-sale", "/sale")

    result = services.import_redirects("/sale /soon", permanent=False)

    assert result == services.ImportResult(created=1)
    assert stored()["/old-sale"] == ("/sale", True)


def test_making_a_temporary_redirect_permanent_moves_what_led_there(tenant):
    add("/old-sale", "/sale")
    row = add("/sale", "/soon", permanent=False)

    row.permanent = True
    services.save_redirects([row])

    assert stored()["/old-sale"] == ("/soon", True)


def test_a_store_in_one_language_is_checked_without_the_prefix(tenant):
    tenant.available_locales = ["el"]
    tenant.save()
    add("/shop", "/products")

    add("/en/products", "/products")

    assert set(stored()) == {"/shop", "/en/products"}


class TestARemovalThatLeavesALoop:
    @pytest.fixture
    def pair(self, tenant):
        """ "/about" is fine only while "/en/about" answers itself."""
        other = add("/en/about", "/en/soon", permanent=False)
        add("/about", "/en/about")
        return other

    def refused(self, write) -> None:
        with pytest.raises(ValidationError) as error:
            write()

        assert [str(message) for message in error.value.messages] == [
            (
                "/about would then send visitors round in a loop. Change or "
                "switch off /about first."
            )
        ]
        assert stored() == {
            "/en/about": ("/en/soon", True),
            "/about": ("/en/about", True),
        }

    def test_switching_it_off(self, pair):
        self.refused(lambda: services.switch_redirects([pair.pk], on=False))

    def test_deleting_it(self, pair):
        assert services.check_removal([pair.pk]) != []
        self.refused(lambda: services.delete_redirects([pair.pk]))

    def test_deleting_both_is_fine(self, pair):
        pks = list(Redirect.objects.values_list("pk", flat=True))

        services.delete_redirects(pks)

        assert stored() == {}


class TestAChangeOfLanguages:
    """Each pair is fine in Greek alone and loops once English is served."""

    @pytest.fixture
    def two_pairs(self, tenant):
        serve(tenant, ["el"])
        for old, new in (("/x", "/y"), ("/p", "/q")):
            add(old, new, permanent=False)
            add(f"/en{new}", f"/en{old}")

    def test_the_loops_it_makes_are_named(self, tenant, two_pairs):
        assert services.looping_redirects() == []

        serve(tenant, ["el", "en"])

        assert services.looping_redirects() == ["/en/q", "/en/y", "/p", "/x"]

    def test_one_that_is_switched_off_is_not_named(self, tenant, two_pairs):
        Redirect.objects.filter(from_path="/x").update(is_active=False)

        serve(tenant, ["el", "en"])

        assert services.looping_redirects() == ["/en/q", "/p"]

    def test_each_loop_can_be_ended_by_itself(self, tenant, two_pairs):
        serve(tenant, ["el", "en"])
        first = Redirect.objects.get(from_path="/x")
        second = Redirect.objects.get(from_path="/p")

        assert services.switch_redirects([first.pk], on=False) == (1, 0)
        assert services.looping_redirects() == ["/en/q", "/p"]
        services.delete_redirects([second.pk])

        assert services.looping_redirects() == []


def test_switching_changes_nothing_else_of_a_row(tenant):
    row = add("/a", "/b")
    Redirect.objects.filter(pk=row.pk).update(to_path="/edited-meanwhile")

    assert services.switch_redirects([row.pk], on=False) == (1, 0)

    assert stored() == {"/a": ("/edited-meanwhile", False)}


def test_switching_a_deleted_row_does_not_bring_it_back(tenant):
    row = add("/a", "/b")
    pk = row.pk
    row.delete()

    assert services.switch_redirects([pk], on=False) == (0, 0)
    assert stored() == {}


class TestAWriteOfManyRowsIsAnnouncedOnce:
    @pytest.fixture
    def announced(self, tenant):
        with (
            mock.patch.object(
                services.invalidation, "mark_model_stale"
            ) as mark,
            mock.patch.object(redirects_changed, "send") as send,
        ):
            yield mark, send

    def generation(self, tenant) -> int:
        return Tenant.objects.get(pk=tenant.pk).cache_generation

    def check(self, tenant, announced, before, paths) -> None:
        mark, send = announced
        assert self.generation(tenant) == before + 1
        mark.assert_called_once_with(Redirect)
        send.assert_called_once_with(sender=Redirect, paths=paths)
        mark.reset_mock()
        send.reset_mock()

    def test_paste_switch_and_delete(self, tenant, announced):
        before = self.generation(tenant)
        services.import_redirects("/a /x\n/b /y", permanent=True)
        self.check(tenant, announced, before, ["/a", "/b"])

        pks = list(Redirect.objects.values_list("pk", flat=True))
        before = self.generation(tenant)
        services.switch_redirects(pks, on=False)
        self.check(tenant, announced, before, ["/a", "/b"])

        before = self.generation(tenant)
        services.delete_redirects(pks)
        self.check(tenant, announced, before, ["/a", "/b"])
        assert stored() == {}

    def test_a_rename_announces_both_names(self, tenant, announced):
        row = add("/typo", "/x")
        announced[0].reset_mock()
        announced[1].reset_mock()
        before = self.generation(tenant)

        row.from_path = "/right"
        services.save_redirects([row])

        self.check(tenant, announced, before, ["/right", "/typo"])

    def test_a_moved_redirect_is_named_too(self, tenant, announced):
        add("/a", "/b")
        announced[0].reset_mock()
        announced[1].reset_mock()
        before = self.generation(tenant)

        add("/b", "/c")

        self.check(tenant, announced, before, ["/a", "/b"])


def save_a_loop() -> None:
    add("/b", "/a")


def paste_a_loop() -> None:
    result = services.import_redirects("/b /a", permanent=True)
    if result.errors:
        raise ValidationError(
            [ValidationError("", code="redirect_loop_or_chain")]
        )


@pytest.mark.parametrize("second_write", [save_a_loop, paste_a_loop])
@pytest.mark.django_db(transaction=True)
def test_a_second_write_waits_for_the_first_and_sees_it(tenant, second_write):
    outcome: list[object] = []

    def second() -> None:
        bind_store_tenant(tenant)
        try:
            second_write()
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
        assert thread.is_alive(), "the second write did not wait"

    thread.join(timeout=10)
    assert outcome == ["redirect_loop_or_chain"]
