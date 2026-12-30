"""The answers in the store's admin."""

from __future__ import annotations

import csv
import io

import pytest
from django.contrib import admin as django_admin
from django.test import Client
from django.urls import reverse
from extra_settings.models import Setting

from admin.dashboard.store import queries
from forms.admin import FormAnswerAdmin
from forms.factories import FormAnswerFactory
from forms.models import FormAnswer
from tenant.enum import TenantMembershipRole
from tests.integration.forms.conftest import body, quote_page, send
from tests.utils.staff import store_staff
from user.factories.account import UserAccountFactory

pytestmark = [pytest.mark.django_db, pytest.mark.assert_english]

LIST = "admin:forms_formanswer_changelist"


@pytest.fixture
def client():
    client = Client(headers={"accept-language": "en"})
    client.force_login(
        UserAccountFactory(admin=True),
        backend="tenant.auth_backends.PlatformStaffBackend",
    )
    return client


def _answers(*pairs, **fields) -> FormAnswer:
    return FormAnswerFactory(
        answers=[
            {"id": f"f{n}", "type": "input", "label": label, "value": value}
            for n, (label, value) in enumerate(pairs)
        ],
        **fields,
    )


def _listed(client, **query) -> list[int]:
    response = client.get(reverse(LIST), query)
    assert response.status_code == 200, response.content[:500]
    return [row.pk for row in response.context["cl"].result_list]


def test_the_newest_answer_is_first(client):
    older, newer = FormAnswerFactory(), FormAnswerFactory()

    assert _listed(client) == [newer.pk, older.pk]


def test_the_answers_of_one_form_and_of_one_page(client):
    first = FormAnswerFactory()
    second = FormAnswerFactory(form_id="form_2")
    FormAnswerFactory(document_key="page:jobs")

    assert _listed(client, form="page:quote/form_1") == [first.pk]
    assert _listed(client, page="page:quote") == [second.pk, first.pk]


def test_a_renamed_form_is_one_choice_under_its_newest_name(client):
    FormAnswerFactory(form_name="Old name")
    FormAnswerFactory(form_name="New name")

    response = client.get(reverse(LIST))

    (form_filter,) = [
        spec
        for spec in response.context["cl"].filter_specs
        if spec.title == "Form"
    ]
    assert form_filter.lookup_choices == [
        ("page:quote/form_1", "New name (quote)")
    ]


@pytest.mark.parametrize(
    ("state", "expected"),
    [("waiting", "waiting"), ("handled", "handled"), ("spam", "spam")],
)
def test_the_states(client, state, expected):
    from_state = {
        "waiting": FormAnswerFactory(),
        "handled": FormAnswerFactory(handled_at="2026-12-01T10:00Z"),
        "spam": FormAnswerFactory(suspected_spam=True),
    }

    assert _listed(client, state=state) == [from_state[expected].pk]


@pytest.mark.parametrize(
    "term",
    ["στέγη", "ΣΤΕΓΗ", "στεγη μαρια", "maria@", "/roof", "5 μέτρα", "quote"],
)
def test_the_search_reads_the_answers_and_not_the_questions(client, term):
    roof = _answers(
        ("Τι χρειάζεστε;", "Μια στέγη"),
        ("Όνομα", "Μαρία"),
        ("Πόσο;", '5 μέτρα "περίπου"\nίσως 6'),
        email="Maria@example.com",
        path="/roof",
    )
    _answers(
        ("Στέγη;", "Όχι"),
        ("Όνομα", "Νίκος"),
        form_name="Contact",
        path="/other",
    )

    assert _listed(client, q=term) == [roof.pk]


def test_an_answer_that_is_sent_can_be_found(client, release):
    """The text the search reads is written with the answer."""
    release_version = release(quote_page())
    send(body(release_version, values={"full_name": "Μαρία Παπαδοπούλου"}))

    assert _listed(client, q="παπαδοπουλου") == [FormAnswer.objects.get().pk]


def test_an_answer_is_read_and_not_edited(client):
    answer = _answers(("Your <b>name</b>", "<script>x</script>\nMaria"))

    page = client.get(
        reverse("admin:forms_formanswer_change", args=[answer.pk])
    )

    text = page.content.decode()
    assert "&lt;script&gt;x&lt;/script&gt;" in text
    assert "<script>x</script>" not in text
    assert "Your &lt;b&gt;name&lt;/b&gt;" in text
    assert page.context["adminform"].form.fields == {}


def _act(client, action: str, *answers: FormAnswer):
    return client.post(
        reverse(LIST),
        {
            "action": action,
            "_selected_action": [answer.pk for answer in answers],
        },
    )


def test_marking_answers_as_handled_and_back(client):
    first, second, other = (FormAnswerFactory() for _each in range(3))

    _act(client, "mark_handled", first, second)

    handled = FormAnswer.objects.filter(handled_at__isnull=False)
    assert {answer.pk for answer in handled} == {first.pk, second.pk}
    assert queries.attention_counts.compute()["form_answers_waiting"] == 1

    _act(client, "mark_waiting", first)

    assert set(FormAnswer.objects.all().waiting()) == {first, other}


def test_handling_again_keeps_who_did_it_first(client):
    answer = FormAnswerFactory(
        handled_at="2026-12-01T10:00Z", handled_by_staff_id=7
    )

    _act(client, "mark_handled", answer)

    answer.refresh_from_db()
    assert answer.handled_by_staff_id == 7


def test_one_answer_is_handled_from_its_page(client):
    answer = FormAnswerFactory()
    url = reverse("admin:forms_formanswer_mark_one_handled", args=[answer.pk])

    asked = client.get(url)
    answer.refresh_from_db()
    assert (asked.status_code, answer.handled_at) == (200, None)

    done = client.post(url, {"_form_submitted": "1"})

    answer.refresh_from_db()
    assert answer.handled_at is not None, done.content[:500]


def test_the_file_has_a_column_for_each_question(client):
    first = _answers(("Name", "Maria"), ("Colours", ["Red", "Blue"]))
    second = _answers(
        ("Name", "=1+1"),
        ("=When", {"start": "2027-03-04", "end": "2027-03-05"}),
    )

    response = _act(client, "export_csv", first, second)

    header, *rows = csv.reader(io.StringIO(response.content.decode()))
    named = [dict(zip(header, row)) for row in rows]
    questions = ("Name", "Colours", "'=When")
    assert header[-3:] in (
        ["Name", "'=When", "Colours"],
        ["Name", "Colours", "'=When"],
    )
    assert {tuple(row[q] for q in questions) for row in named} == {
        ("Maria", "Red, Blue", ""),
        ("'=1+1", "", "2027-03-04 – 2027-03-05"),
    }
    assert "answers" not in {name.lower() for name in header}


@pytest.mark.parametrize("role", list(TenantMembershipRole))
def test_who_may_read_and_handle_them(tenant, role, rf):
    """As with the contact messages: everyone of the team reads and
    handles them, and STAFF may not delete."""
    member = store_staff(tenant, role=role)
    request = rf.get("/")
    request.user = member
    page = FormAnswerAdmin(FormAnswer, django_admin.site)

    assert page.has_view_permission(request)
    assert page.has_change_permission(request)
    assert page.has_delete_permission(request) is (
        role != TenantMembershipRole.STAFF
    )
    assert not page.has_add_permission(request)


def test_unread_suspected_spam_is_counted_apart(client):
    FormAnswerFactory()
    FormAnswerFactory.create_batch(2, suspected_spam=True)
    FormAnswerFactory(suspected_spam=True, handled_at="2026-12-01T10:00Z")

    counts = queries.attention_counts.compute()

    assert counts["form_answers_waiting"] == 1
    assert counts["suspected_spam_waiting"] == 2
    page = client.get(reverse("admin:index")).content.decode()
    assert "Form answers held as spam" in page
    assert "deleted unread within 30 days" in page


@pytest.mark.parametrize(
    ("days", "sentence", "spam"),
    [
        (365, "deleted 365 days after", "after 30 days if nobody"),
        (7, "deleted 7 days after", "after 7 days if nobody"),
        (1, "deleted 1 day after", "after 1 day if nobody"),
        (0, "for ever", "after 30 days if nobody"),
    ],
)
def test_the_list_says_how_long_answers_are_kept(client, days, sentence, spam):
    Setting.objects.update_or_create(
        name="FORM_ANSWERS_RETENTION_DAYS",
        defaults={"value_type": Setting.TYPE_INT, "value_int": days},
    )

    response = client.get(reverse(LIST))

    assert sentence in response.context["retention_notice"]
    assert spam in response.context["retention_notice"]


def test_the_settings_help_names_the_days_suspected_spam_is_kept(settings):
    """The help is a fixed text, so the number in it is checked here."""
    [help_text] = [
        str(entry["help"])
        for entry in settings.EXTRA_SETTINGS_DEFAULTS
        if entry["name"] == "FORM_ANSWERS_RETENTION_DAYS"
    ]

    days = settings.FORM_ANSWERS_SPAM_RETENTION_DAYS
    assert f"is deleted after {days} days at the latest" in help_text
