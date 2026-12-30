"""The admin page of the store settings (``admin.store_settings``)."""

from __future__ import annotations

from collections.abc import Callable
from urllib.parse import urlencode

import pytest
from django.conf import settings
from django.contrib import admin
from django.test import Client, RequestFactory
from django.urls import reverse
from django.utils import translation
from extra_settings.models import Setting

from admin.admin import MyAdminSite
from admin.setting_texts import SETTING_TEXTS, matching_names, names_for
from admin.store_settings import NOT_CHOSEN
from tenant.enum import TenantMembershipRole
from tests.utils.admin_forms import submit_change_page
from tests.utils.staff import (
    bind_store_tenant,
    stamp_platform_identity,
    store_staff,
    store_tenant,
    unbind_store_tenant,
)
from user.factories.account import UserAccountFactory

pytestmark = pytest.mark.django_db

CHANGELIST = "admin:extra_settings_setting_changelist"
CHANGE = "admin:extra_settings_setting_change"


@pytest.fixture(autouse=True)
def _english():
    with translation.override("en"):
        yield


@pytest.fixture(autouse=True)
def every_declared_row():
    Setting.set_defaults_from_settings()


@pytest.fixture
def tenant():
    tenant = store_tenant("settings_store")
    previous = bind_store_tenant(tenant)
    yield tenant
    unbind_store_tenant(previous)


@pytest.fixture
def owner(tenant):
    return store_staff(tenant, role=TenantMembershipRole.OWNER)


@pytest.fixture
def platform(tenant):
    return stamp_platform_identity(UserAccountFactory(admin=True))


@pytest.fixture
def model_admin():
    return admin.site._registry[Setting]


@pytest.fixture
def ask(model_admin) -> Callable:
    """The settings page as *user* opens it."""

    def _ask(user, **query):
        request = RequestFactory().get(reverse(CHANGELIST), query)
        request.user = user
        return model_admin.changelist_view(request)

    return _ask


@pytest.fixture
def client():
    client = Client(headers={"accept-language": "en"})
    client.force_login(
        UserAccountFactory(admin=True),
        backend="tenant.auth_backends.PlatformStaffBackend",
    )
    return client


def _row(name: str) -> Setting:
    return Setting.objects.get(name=name)


def _listed(response) -> dict[str, list[str]]:
    return {
        str(subject["title"]): [
            setting["text"].name for setting in subject["settings"]
        ]
        for subject in response.context_data["subjects"]
    }


class TestTheList:
    def test_an_owner_sees_every_setting_of_a_store_by_subject(
        self, ask, owner
    ):
        listed = _listed(ask(owner))

        assert list(listed) == [
            "Store and contact",
            "How the store looks",
            "Products and reviews",
            "Orders and checkout",
            "Shipping and returns",
            "Business details",
            "Receipts and myDATA",
            "Promotions and gift cards",
            "Loyalty",
            "Wholesale",
            "Emails to customers",
            "Blog",
            "AI assistants",
            "Ads, statistics and search engines",
            "How long data is kept",
        ]
        assert listed["Wholesale"] == [
            "B2B_WHOLESALE_ENABLED",
            "B2B_ALLOW_PROMOTIONS",
            "B2B_LOYALTY_ENABLED",
        ]
        assert {name for names in listed.values() for name in names} == (
            names_for(platform=False)
        )

    def test_the_platform_sees_its_own_too(self, ask, platform):
        listed = _listed(ask(platform))

        assert set(listed["Platform only"]) == names_for(
            platform=True
        ) - names_for(platform=False)

    def test_a_row_shows_its_name_its_value_in_words_and_its_text(
        self, ask, owner
    ):
        Setting.objects.filter(name="CART_ABANDONED_HOURS").update(value_int=36)

        page = ask(owner).render().content.decode()

        assert "When a cart counts as abandoned" in page
        assert "36 hours" in page
        assert "It sends no email and deletes nothing." in page
        assert "CART_ABANDONED_HOURS" in page

    def test_the_page_reads_in_greek(self, ask, owner):
        with translation.override("el"):
            page = ask(owner).render().content.decode()

        assert "Μεταφορικά και επιστροφές" in page
        assert "Πότε ένα καλάθι θεωρείται εγκαταλελειμμένο" in page

    def test_a_row_the_code_no_longer_declares_is_not_listed(
        self, ask, platform
    ):
        Setting.objects.create(name="RETIRED_SETTING", value_type="bool")

        listed = _listed(ask(platform))

        assert "RETIRED_SETTING" not in {
            name for names in listed.values() for name in names
        }

    def test_nobody_adds_or_deletes_a_setting(self, model_admin, platform):
        request = RequestFactory().get("/")
        request.user = platform

        assert model_admin.has_add_permission(request) is False
        assert (
            model_admin.has_delete_permission(request, _row("CART_ENABLED"))
            is False
        )


class TestTheSearch:
    @pytest.mark.parametrize(
        "term",
        ["μεταφορικά", "μεταφορικα", "metaforika", "shipping", "ACS_", "ΦΠΑ"],
    )
    def test_the_list_and_the_palette_find_the_same_settings(
        self, ask, owner, term
    ):
        names = [
            name
            for name in matching_names(term)
            if name in names_for(platform=False)
        ]
        assert names

        listed = _listed(ask(owner, q=term))
        request = RequestFactory().get("/admin/search/", {"s": term})
        request.user = owner
        assert isinstance(admin.site, MyAdminSite)
        results = admin.site.search(request).context_data["results"]

        assert {n for found in listed.values() for n in found} == set(names)
        base = reverse(CHANGELIST)
        assert [
            (result.title, result.link)
            for result in results
            if result.link.startswith(base) and result.link != base
        ] == [
            *(
                (
                    str(SETTING_TEXTS[name].label),
                    reverse(CHANGE, args=[_row(name).pk]),
                )
                for name in names[:5]
            ),
            *(
                [("View all", f"{base}?{urlencode({'q': term})}")]
                if len(names) > 5
                else []
            ),
        ]

    def test_an_owner_does_not_find_a_setting_of_the_platform(self, ask, owner):
        assert _listed(ask(owner, q="DEMO_ACCOUNT")) == {}


class TestOneSetting:
    @pytest.mark.parametrize(
        ("name", "box"),
        [
            ("CART_ENABLED", "value_bool"),
            ("CART_ABANDONED_HOURS", "value_int"),
            ("GIFT_CARD_MAX_AMOUNT", "value_decimal"),
            ("INVOICE_SELLER_CITY", "value_string"),
            ("BUSINESS_HOURS", "value_json"),
        ],
    )
    def test_it_has_the_one_box_of_its_type(self, client, name, box):
        page = client.get(reverse(CHANGE, args=[_row(name).pk]))

        assert list(page.context["adminform"].form.fields) == [box]
        content = page.content.decode()
        assert str(SETTING_TEXTS[name].label) in content
        assert name in content

    def test_only_the_platform_sees_its_type_and_validator(
        self, model_admin, owner, platform
    ):
        row = _row("RETURN_WINDOW_DAYS")
        fields = {}
        for user in (owner, platform):
            request = RequestFactory().get("/")
            request.user = user
            fields[user] = [
                field
                for _title, options in model_admin.get_fieldsets(request, row)
                for field in options["fields"]
            ]

        assert fields[owner] == ["value_int"]
        assert fields[platform] == ["value_int", "value_type", "validator"]

    def test_an_owner_cannot_open_a_setting_of_the_platform(
        self, model_admin, owner
    ):
        request = RequestFactory().get("/")
        request.user = owner

        assert (
            model_admin.get_object(request, _row("SEARCH_MAX_LIMIT").pk) is None
        )

    def test_a_saved_value_is_named_as_its_owner_knows_it(self, client):
        row = _row("CART_ABANDONED_HOURS")

        response = submit_change_page(
            client, reverse(CHANGE, args=[row.pk]), value_int="48"
        )

        assert response.status_code == 302
        row.refresh_from_db()
        assert row.value == 48
        [message] = [
            str(m) for m in client.get(response["Location"]).context["messages"]
        ]
        assert "When a cart counts as abandoned" in message
        assert "CART_ABANDONED_HOURS" not in message

    def test_a_refused_value_says_so_on_its_box(self, client):
        row = _row("RETURN_WINDOW_DAYS")

        response = submit_change_page(
            client, reverse(CHANGE, args=[row.pk]), value_int="400"
        )

        assert response.status_code == 200
        assert response.context["adminform"].form.errors == {
            "value_int": [
                (
                    "This value cannot be used here. The text above says what "
                    "the setting accepts."
                )
            ]
        }
        row.refresh_from_db()
        assert row.value == 0

    @pytest.mark.parametrize(
        ("name", "typed", "stored"),
        [
            ("BOXNOW_DEFAULT_COMPARTMENT_SIZE", "3", 3),
            ("RETURN_FEES", "free", "free"),
            ("RETURN_FEES", "", ""),
        ],
    )
    def test_a_choice_is_stored_as_the_code_reads_it(
        self, client, name, typed, stored
    ):
        row = _row(name)
        Setting.objects.filter(pk=row.pk).update(
            value_string="customer", value_int=1
        )

        response = submit_change_page(
            client,
            reverse(CHANGE, args=[row.pk]),
            **{row.value_field_name: typed},
        )

        assert response.status_code == 302
        row.refresh_from_db()
        assert row.value == stored

    def test_a_stored_value_that_is_no_choice_is_never_changed_unseen(
        self, client
    ):
        """The browser would show the first choice as if it were chosen."""
        row = _row("MYDATA_ENVIRONMENT")
        Setting.objects.filter(pk=row.pk).update(value_string="staging")

        response = submit_change_page(client, reverse(CHANGE, args=[row.pk]))

        assert response.status_code == 200
        choices = (
            response.context["adminform"].form.fields["value_string"].choices
        )
        assert [value for value, _label in choices] == [
            NOT_CHOSEN,
            "dev",
            "prod",
        ]
        row.refresh_from_db()
        assert row.value == "staging"

    @pytest.mark.parametrize(
        ("name", "posted", "status", "stored"),
        [
            ("RETURN_FEES", NOT_CHOSEN, 200, "shop"),
            ("RETURN_FEES", "", 302, ""),
            ("RETURN_FEES", "free", 302, "free"),
            # No validator of its own refuses the placeholder here.
            ("LOYALTY_PRICE_BASIS", NOT_CHOSEN, 200, "shop"),
        ],
    )
    def test_the_placeholder_is_never_saved_as_a_choice(
        self, client, name, posted, status, stored
    ):
        """An empty text is a choice of the return fees ("Not stated"), so the
        placeholder cannot be one: it was saved as it."""
        row = _row(name)
        Setting.objects.filter(pk=row.pk).update(value_string="shop")

        response = submit_change_page(
            client, reverse(CHANGE, args=[row.pk]), value_string=posted
        )

        assert response.status_code == status
        row.refresh_from_db()
        assert row.value == stored

    def test_json_is_shown_a_key_to_a_line_and_saved_as_typed(self, client):
        row = _row("AUTH_PANEL")
        url = reverse(CHANGE, args=[row.pk])

        saved = submit_change_page(
            client, url, value_json='{"tagline": "Καλώς ήρθατε"}'
        )

        assert saved.status_code == 302
        row.refresh_from_db()
        assert row.value == {"tagline": "Καλώς ήρθατε"}
        box = client.get(url).context["adminform"].form["value_json"]
        assert box.value() == '{\n  "tagline": "Καλώς ήρθατε"\n}'

    def test_a_text_that_is_not_json_is_shown_back_as_typed(self, client):
        row = _row("AUTH_PANEL")

        response = submit_change_page(
            client, reverse(CHANGE, args=[row.pk]), value_json="{oops"
        )

        assert response.status_code == 200
        form = response.context["adminform"].form
        assert list(form.errors) == ["value_json"]
        assert form["value_json"].value() == "{oops"


def test_every_setting_takes_an_emptied_box_or_says_why_not(
    model_admin, platform
):
    """An emptied number or JSON box was a server error: the library's columns
    are never null."""
    request = RequestFactory().get("/")
    request.user = platform
    stored: dict[str, object] = {}
    refused: set[str] = set()

    for row in Setting.objects.filter(name__in=SETTING_TEXTS):
        form = model_admin.get_form(request, row, change=True)(
            {row.value_field_name: ""}, instance=row
        )
        if form.is_valid():
            form.save()
            row.refresh_from_db()
            stored[row.name] = row.value
        else:
            assert list(form.errors) == [row.value_field_name], row.name
            refused.add(row.name)

    types = {name: text.type for name, text in SETTING_TEXTS.items()}
    assert refused == {
        *(name for name, kind in types.items() if kind in {"int", "decimal"}),
        # A text that has to be one of its choices, or one kind of file.
        "BLOG_COVER_CROP_POSITION",
        "CONTACT_ATTACHMENTS_TYPES",
        "LOYALTY_PRICE_BASIS",
        "MYDATA_ENVIRONMENT",
        # Off is said with ``enabled``.
        "FUNDING_BANNER",
    }
    assert stored == {
        name: {
            "bool": False,
            "string": "",
            "json": type(SETTING_TEXTS[name].default)(),
        }[kind]
        for name, kind in types.items()
        if name not in refused
    }


@pytest.mark.parametrize(
    ("name", "status", "value"),
    [
        ("CART_ABANDONED_HOURS", 200, 24),
        ("GIFT_CARD_MAX_AMOUNT", 200, 500),
        ("BUSINESS_HOURS", 302, {}),
        ("STORE_OFFICES", 302, []),
        ("INVOICE_SELLER_CITY", 302, ""),
    ],
)
def test_the_page_answers_an_emptied_box(client, name, status, value):
    row = _row(name)

    response = submit_change_page(
        client,
        reverse(CHANGE, args=[row.pk]),
        **{row.value_field_name: ""},
    )

    assert response.status_code == status
    row.refresh_from_db()
    assert row.value == value


def test_no_text_is_stored_in_a_stores_row():
    """The library copies nothing of ours, so a release changes every text."""
    Setting.objects.all().delete()

    Setting.set_defaults_from_settings()

    assert Setting.objects.count() == len(settings.EXTRA_SETTINGS_DEFAULTS)
    assert set(Setting.objects.values_list("description", flat=True)) == {""}
