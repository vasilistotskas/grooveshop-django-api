"""A content page saved from a form that shows what the page no longer holds.

The page changes under an open form: a platform update rewrites its text, or
a colleague saves it. Saved as it was, the form put the old text back, and
after an update the page still counted as holding the new one, so its
merchant was never asked to review it (django#1225).
"""

from __future__ import annotations

import importlib
import threading
from collections.abc import Callable
from types import SimpleNamespace

import pytest
from django.apps import apps as live_apps
from django.db import connection, transaction
from django.test import Client
from django.urls import reverse
from django.utils import translation
from django.utils.html import escape

from page_config.content_pages import pending_legal_reviews
from page_config.forms import LEGAL_UPDATE_SINCE, PAGE_CHANGED
from page_config.legal_documents import current_legal_revision
from page_config.models import ContentPage, ContentPageTranslation
from tenant.auth_backends import PLATFORM_STAFF_BACKEND_PATH
from tenant.models import Tenant, TenantDomain
from tests.utils.admin_forms import form_data
from tests.utils.concurrency import in_thread
from user.factories.account import UserAccountFactory

pytestmark = pytest.mark.django_db

SCHEMA = "a-real-tenant"
HOST = "a-real-tenant.example.gr"
STORE = "A Real Tenant"
#: Seconds the other connection's save has to end.
WAIT = 20

SERVER_LOGS, COMPLIANCE, BACKUPS, REMINDERS = (
    importlib.import_module(f"page_config.migrations.{name}")
    for name in (
        "0032_privacy_server_logs_section",
        "0042_legal_texts_compliance_review",
        "0043_privacy_backups_retention",
        "0045_privacy_checkout_reminders",
    )
)

#: By revision: the page, its revision before, the platform's text before
#: and the rollout.
ROLLOUTS: dict[int, tuple[str, int | None, str, Callable[..., None]]] = {
    1: (
        "privacy",
        None,
        SERVER_LOGS.PREVIOUS_BODY,
        SERVER_LOGS.add_server_logs_section,
    ),
    2: (
        "terms",
        None,
        COMPLIANCE.PREVIOUS["terms"][0],
        COMPLIANCE.rewrite_legal_texts,
    ),
    3: (
        "privacy",
        1,
        COMPLIANCE.PREVIOUS["privacy"][0],
        COMPLIANCE.rewrite_legal_texts,
    ),
    4: (
        "cookies",
        None,
        COMPLIANCE.PREVIOUS["cookies"][0],
        COMPLIANCE.rewrite_legal_texts,
    ),
    5: ("privacy", 3, BACKUPS.PREVIOUS["el"], BACKUPS.add_backups_retention),
    11: (
        "privacy",
        5,
        REMINDERS.PREVIOUS["el"],
        REMINDERS.add_checkout_reminders,
    ),
}


def _signed_in() -> Client:
    client = Client()
    client.force_login(
        UserAccountFactory(is_staff=True, is_superuser=True, num_addresses=0),
        backend=PLATFORM_STAFF_BACKEND_PATH,
    )
    return client


def _page(slug: str = "about", **texts: str) -> ContentPage:
    page = ContentPage.objects.create(slug=slug, is_published=True)
    for language, body in texts.items():
        ContentPageTranslation.objects.create(
            master=page, language_code=language, title="Τίτλος", body=body
        )
    return page


def _url(page: ContentPage, language: str = "el") -> str:
    change = reverse("admin:page_config_contentpage_change", args=[page.pk])
    return f"{change}?language={language}"


def _open(client: Client, url: str) -> dict[str, object]:
    """What a browser posts from the page at *url*: the fields it shows."""
    response = client.get(url)
    assert response.status_code == 200
    data = form_data(response.context["adminform"].form)
    # The form posts what is drawn in it, so the digest is.
    digest = f'name="shown_version" value="{data["shown_version"]}"'
    assert digest in response.content.decode()
    return data


def _texts(page: ContentPage) -> dict[str, tuple[str, str]]:
    return {
        row.language_code: (row.title, row.body)
        for row in ContentPageTranslation.objects.filter(master=page)
    }


def _in_greek(message) -> str:
    with translation.override("el"):
        return escape(str(message))


def _assert_refused(response, **typed: str) -> None:
    """The save was refused for the page's change alone, and the form still
    shows what was *typed*, with what to do with it."""
    assert response.status_code == 200
    form = response.context["adminform"].form
    assert {
        name: [error.code for error in errors]
        for name, errors in form.errors.as_data().items()
    } == {"__all__": ["page_changed"]}
    assert {name: form[name].value() for name in typed} == typed
    html = response.content.decode()
    assert _in_greek(PAGE_CHANGED) in html
    for text in typed.values():
        assert escape(text) in html


@pytest.mark.parametrize("revision", ROLLOUTS)
def test_a_form_opened_before_a_platform_update_is_not_saved_after(revision):
    slug, stamp, text, rollout = ROLLOUTS[revision]
    tenant = Tenant(schema_name=SCHEMA, name=STORE, store_name=STORE)
    tenant.save()
    TenantDomain.objects.create(tenant=tenant, domain=HOST, is_primary=True)
    page = _page(
        slug,
        el=text.replace("{site_host}", HOST).replace("{store_name}", STORE),
    )
    ContentPage.objects.filter(pk=page.pk).update(legal_text_revision=stamp)
    client = _signed_in()
    before = _texts(page)["el"][1]
    data = _open(client, _url(page))
    store = SimpleNamespace(
        schema_name=SCHEMA, alias=connection.alias, cursor=connection.cursor
    )

    rollout(live_apps, SimpleNamespace(connection=store))
    updated = _texts(page)
    assert updated["el"][1] != before
    response = client.post(_url(page), {**data, "title": "Νέος τίτλος"})

    _assert_refused(response, title="Νέος τίτλος", body=before)
    assert _texts(page) == updated
    page.refresh_from_db()
    assert page.legal_text_revision == revision


def test_two_staff_members_on_one_page():
    """The second save is refused, again when it is sent again, and goes
    through from the page opened again."""
    page = _page(el="<p>Αρχικό.</p>")
    first, second = _signed_in(), _signed_in()
    url = _url(page)
    first_data, second_data = _open(first, url), _open(second, url)

    saved = first.post(url, {**first_data, "body": "<p>Της πρώτης.</p>"})
    assert saved.status_code == 302
    typed = {**second_data, "body": "<p>Της δεύτερης.</p>"}
    refused = second.post(url, typed)
    _assert_refused(refused, body="<p>Της δεύτερης.</p>")
    again = second.post(url, form_data(refused.context["adminform"].form))
    _assert_refused(again, body="<p>Της δεύτερης.</p>")
    assert _texts(page) == {"el": ("Τίτλος", "<p>Της πρώτης.</p>")}

    both = "<p>Της πρώτης.</p><p>Της δεύτερης.</p>"
    reopened = second.post(url, {**_open(second, url), "body": both})
    assert reopened.status_code == 302
    assert _texts(page) == {"el": ("Τίτλος", both)}


def test_a_second_click_on_save_is_not_refused():
    """The page holds what it posts: the first click saved it. The markup is
    the editor's, which the save stores normalised."""
    page = _page(el="<p>Αρχικό.</p>")
    client = _signed_in()
    data = {
        **_open(client, _url(page)),
        "title": "Νέος",
        "body": '<h2></h2><p onclick="x()">Νέο.</p>',
        "seo_title": "Για μηχανές",
    }

    answers = [client.post(_url(page), data).status_code for _ in range(2)]

    assert answers == [302, 302]
    assert _texts(page) == {"el": ("Νέος", "<p>Νέο.</p>")}


def test_a_digest_that_is_no_text_is_refused():
    page = _page(el="<p>Αρχικό.</p>")
    client = _signed_in()
    data = _open(client, _url(page))

    response = client.post(
        _url(page), {**data, "title": "Νέος", "shown_version": "\x00"}
    )

    assert response.status_code == 200
    assert _texts(page) == {"el": ("Τίτλος", "<p>Αρχικό.</p>")}


def test_a_page_a_colleague_took_down_is_not_published_again():
    page = _page(el="<p>Αρχικό.</p>")
    client = _signed_in()
    data = _open(client, _url(page))
    ContentPage.objects.filter(pk=page.pk).update(is_published=False)

    response = client.post(_url(page), {**data, "title": "Νέος"})

    _assert_refused(response, title="Νέος")
    page.refresh_from_db()
    assert page.is_published is False


def test_one_language_is_saved_while_the_other_changes():
    page = _page(el="<p>Αρχικό.</p>", en="<p>First.</p>")
    greek, english = _signed_in(), _signed_in()
    greek_data = _open(greek, _url(page, "el"))
    english_data = _open(english, _url(page, "en"))

    changed = english.post(
        _url(page, "en"), {**english_data, "body": "<p>Second.</p>"}
    )
    saved = greek.post(
        _url(page, "el"), {**greek_data, "body": "<p>Δεύτερο.</p>"}
    )

    assert (changed.status_code, saved.status_code) == (302, 302)
    assert _texts(page) == {
        "el": ("Τίτλος", "<p>Δεύτερο.</p>"),
        "en": ("Τίτλος", "<p>Second.</p>"),
    }


def test_a_language_a_colleague_added_meanwhile_is_kept():
    page = _page(el="<p>Αρχικό.</p>")
    client = _signed_in()
    url = _url(page, "en")
    data = _open(client, url)
    ContentPageTranslation.objects.create(
        master=page, language_code="en", title="Hers", body="<p>Hers.</p>"
    )

    response = client.post(url, {**data, "title": "Mine", "body": "<p>M</p>"})

    _assert_refused(response, title="Mine", body="<p>M</p>")
    assert _texts(page)["en"] == ("Hers", "<p>Hers.</p>")


def test_a_form_opened_before_the_release_that_compares_is_refused():
    page = _page(el="<p>Αρχικό.</p>")
    client = _signed_in()
    data = _open(client, _url(page))
    del data["shown_version"]

    response = client.post(_url(page), {**data, "title": "Νέος"})

    _assert_refused(response, title="Νέος")
    assert _texts(page) == {"el": ("Τίτλος", "<p>Αρχικό.</p>")}


def test_a_new_page_is_added():
    """There is nothing it could have shown."""
    client = _signed_in()
    url = reverse("admin:page_config_contentpage_add")

    response = client.post(
        f"{url}?language=el",
        {"title": "Νέα", "body": "<p>Κείμενο.</p>", "slug": "nea"},
    )

    assert response.status_code == 302
    page = ContentPage.objects.get(slug="nea")
    assert _texts(page) == {"el": ("Νέα", "<p>Κείμενο.</p>")}


def test_an_address_that_is_no_page_is_not_found():
    url = reverse("admin:page_config_contentpage_change", args=["no-page"])

    assert _signed_in().post(url, {}).status_code == 302


@pytest.mark.django_db(transaction=True)
def test_a_save_waits_for_the_update_being_written_and_compares_with_it():
    """An update holds the page's row while it rewrites the text: a save
    sent meanwhile is compared with what the update leaves."""
    page = _page(el="<p>Αρχικό.</p>")
    client = _signed_in()
    data = _open(client, _url(page))
    responses: list = []
    failures: list[BaseException] = []
    written, release = threading.Event(), threading.Event()

    def update() -> None:
        with transaction.atomic():
            ContentPage.objects.select_for_update().get(pk=page.pk)
            ContentPageTranslation.objects.filter(master=page).update(
                body="<p>Της πλατφόρμας.</p>"
            )
            ContentPage.objects.filter(pk=page.pk).update(legal_text_revision=9)
            written.set()
            assert release.wait(WAIT)

    updating = in_thread(update, failures)
    assert written.wait(WAIT), failures
    saving = in_thread(
        lambda: responses.append(
            client.post(_url(page), {**data, "title": "Νέος"})
        ),
        failures,
    )
    waited = saving.blocked_within(WAIT)
    release.set()
    updating.finish(WAIT)
    saving.finish(WAIT)

    assert failures == []
    assert waited
    _assert_refused(responses[0], title="Νέος", body="<p>Αρχικό.</p>")
    assert _texts(page) == {"el": ("Τίτλος", "<p>Της πλατφόρμας.</p>")}
    page.refresh_from_db()
    assert page.legal_text_revision == 9


def _list_action(client: Client, page: ContentPage, **posted) -> list[str]:
    """Mark *page* as reviewed from the list as it was opened, and the
    messages the list then shows."""
    url = reverse("admin:page_config_contentpage_changelist")
    opened = client.get(url)
    data = form_data(opened.context["action_form"])
    newest = data["newest_legal_revision"]
    drawn = f'name="newest_legal_revision" value="{newest}"'
    assert drawn in opened.content.decode()
    data.update(
        {
            "action": "mark_legal_update_reviewed",
            "_selected_action": page.pk,
            **posted,
        }
    )
    response = client.post(url, data, follow=True)
    return [str(message) for message in response.context["messages"]]


def test_a_page_is_marked_as_reviewed_from_the_list_as_it_is():
    page = _page("privacy", el="<p>Δικό μας.</p>")

    _list_action(_signed_in(), page)

    page.refresh_from_db()
    assert page.legal_text_revision == current_legal_revision("privacy")


@pytest.mark.parametrize("shown", ["1", ""])
def test_a_list_opened_before_an_update_marks_nothing_reviewed(shown):
    """The update came with a release since: its reader never saw it."""
    page = _page("privacy", el="<p>Δικό μας.</p>")

    messages = _list_action(_signed_in(), page, newest_legal_revision=shown)

    with translation.override("el"):
        assert str(LEGAL_UPDATE_SINCE) in messages
    page.refresh_from_db()
    assert page.legal_text_revision is None
    assert [p.pk for p, _update in pending_legal_reviews()] == [page.pk]


def _open_list(client: Client) -> tuple[str, dict[str, object]]:
    """The list's address, and what a browser posts from it as it opened."""
    url = reverse("admin:page_config_contentpage_changelist")
    response = client.get(url)
    formset = response.context["cl"].formset
    data = form_data(formset.management_form)
    for form in formset.forms:
        data.update(form_data(form))
        shown = f'name="{form["is_published"].html_initial_name}"'
        assert shown in response.content.decode()
    return url, data


def test_the_lists_untouched_box_leaves_a_colleagues_change():
    """One page is unpublished from a list that still shows as published the
    page a colleague took down."""
    taken_down, other = _page("about"), _page("faq")
    client = _signed_in()
    url, data = _open_list(client)
    rows = {
        data[f"form-{index}-id"]: index
        for index in range(int(str(data["form-TOTAL_FORMS"])))
    }
    ContentPage.objects.filter(pk=taken_down.pk).update(is_published=False)
    del data[f"form-{rows[other.pk]}-is_published"]

    response = client.post(url, {**data, "_save": "Save"})

    assert response.status_code == 302
    assert dict(ContentPage.objects.values_list("slug", "is_published")) == {
        "about": False,
        "faq": False,
    }


def test_the_lists_published_box_leaves_the_text_and_its_revision():
    page = _page(el="<p>Αρχικό.</p>")
    client = _signed_in()
    url, data = _open_list(client)
    ContentPageTranslation.objects.filter(master=page).update(
        body="<p>Νεότερο.</p>"
    )
    ContentPage.objects.filter(pk=page.pk).update(legal_text_revision=9)
    del data["form-0-is_published"]

    response = client.post(url, {**data, "_save": "Save"})

    assert response.status_code == 302
    page.refresh_from_db()
    assert (page.is_published, page.legal_text_revision) == (False, 9)
    assert _texts(page) == {"el": ("Τίτλος", "<p>Νεότερο.</p>")}
