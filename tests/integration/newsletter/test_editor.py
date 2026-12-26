"""The blocks on the campaign's admin page (``newsletter.editor``)."""

from __future__ import annotations

import pytest
from django.urls import reverse
from django.utils import translation

from newsletter.blocks import new_block
from newsletter.models import NewsletterCampaign
from tenant.enum import TenantMembershipRole
from tests.integration.newsletter.conftest import (
    campaign_of,
    seen_now,
    shown_product,
    started,
    subscriber,
)
from tests.integration.newsletter.test_blocks import coupon
from tests.integration.texts.conftest import staff_client
from tests.utils.admin_forms import shown_by

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _english():
    with translation.override("en"):
        yield


@pytest.fixture
def client(store):
    return staff_client(store, TenantMembershipRole.STAFF)[0]


def url(name: str, *args) -> str:
    return reverse(f"admin:newsletter_newslettercampaign_{name}", args=args)


def _post(topic, *blocks, **fields):
    data = {
        "name": "Spring",
        "topic": topic.pk,
        "subject": "Subject",
        "preheader": "",
        "content-editor": "1",
        "content-seen": seen_now(topic),
        "content-block": [f"{block_id}:{name}" for block_id, name, _ in blocks],
        **fields,
    }
    for block_id, _name, filled in blocks:
        for name, value in filled.items():
            data[f"content-{block_id}-{name}"] = value
    return data


def _save(client, campaign, data):
    """Post *data* from the campaign's page as it is now."""
    address = url("change", campaign.pk) + "?language=en"
    return client.post(address, {**shown_by(client, address), **data})


def _shape(campaign):
    campaign.refresh_from_db()
    return [(each["id"], each["texts"]) for each in campaign.content["blocks"]]


@pytest.fixture
def campaign(topic):
    texts = {"el": {"text": "Ένα"}, "en": {"text": "One"}}
    return campaign_of(
        topic,
        content={
            "blocks": [
                {**new_block("heading", texts=texts), "id": "a"},
                {**new_block("line"), "id": "b"},
            ]
        },
    )


def test_a_save_keeps_the_order_posted_and_the_other_language(client, campaign):
    response = _save(
        client,
        campaign,
        _post(
            campaign.topic,
            ("b", "line", {}),
            ("a", "heading", {"text": "First"}),
            ("c", "heading", {"text": "New"}),
        ),
    )

    assert response.status_code == 302
    assert _shape(campaign) == [
        ("b", {}),
        ("a", {"el": {"text": "Ένα"}, "en": {"text": "First"}}),
        ("c", {"en": {"text": "New"}}),
    ]


def test_a_page_opened_before_somebody_elses_save_is_refused(client, campaign):
    """Ada adds a block and saves; Bob saves the page he had open."""
    opened = client.get(url("change", campaign.pk) + "?language=en")
    seen = seen_now(campaign.topic)
    assert f'name="content-seen" value="{seen}"' in opened.content.decode()
    ada = _post(
        campaign.topic,
        ("a", "heading", {"text": "One"}),
        ("b", "line", {}),
        ("n", "heading", {"text": "Ada's"}),
    )
    bob = _post(campaign.topic, ("a", "heading", {"text": "Bob's"}))
    address = url("change", campaign.pk) + "?language=en"
    shown = shown_by(client, address)
    ada, bob = {**shown, **ada}, {**shown, **bob}
    assert client.post(address, ada).status_code == 302
    after_ada = _shape(campaign)

    for _press in range(2):
        page = client.post(address, bob)
        form = page.context["adminform"].form
        [error] = form.non_field_errors()
        assert "saved after you opened this page" in error
        # What Bob wrote is still on his page, and so is what he had seen.
        html = page.content.decode()
        assert "Bob&#x27;s" in html
        assert f'name="content-seen" value="{seen}"' in html
    del bob["content-seen"]
    assert client.post(address, bob).status_code == 200

    assert _shape(campaign) == after_ada


def test_a_subject_two_people_changed_stays_as_it_was_typed(client, campaign):
    """The page is refused as a whole and says so alone: the subject has no
    message of its own, nor the colleague's text in its box."""
    address = url("change", campaign.pk) + "?language=en"
    shown = shown_by(client, address)
    ada = {**shown, **_post(campaign.topic, subject="Ada's")}
    bob = {**shown, **_post(campaign.topic, subject="Bob's")}
    assert client.post(address, ada).status_code == 302

    for _press in range(2):
        page = client.post(address, bob)
        form = page.context["adminform"].form
        assert list(form.errors) == ["__all__"]
        [error] = form.non_field_errors()
        assert "saved after you opened this page" in error
        assert form["subject"].value() == "Bob's"
        bob["_shown"] = form.shown()

    campaign.refresh_from_db()
    campaign.set_current_language("en")
    assert campaign.subject == "Ada's"


def test_a_block_left_out_is_removed_and_a_form_without_them_changes_none(
    client, campaign
):
    before = _shape(campaign)
    data = _post(campaign.topic)
    del data["content-editor"], data["content-block"]
    _save(client, campaign, data)
    assert _shape(campaign) == before

    _save(
        client,
        campaign,
        _post(campaign.topic, ("b", "line", {})),
    )
    assert _shape(campaign) == [("b", {})]


def test_what_was_never_on_the_page_is_ignored(client, campaign):
    data = _post(campaign.topic, ("b", "line", {}))
    data["content-block"] += ["b:line", "x:video", "<b>:line", "nonsense"]

    _save(client, campaign, data)

    assert [block_id for block_id, _texts in _shape(campaign)] == ["b"]


def test_a_fault_is_shown_at_its_block_and_nothing_is_saved(client, campaign):
    before = _shape(campaign)

    page = _save(
        client,
        campaign,
        _post(
            campaign.topic,
            ("a", "heading", {"text": "x" * 201}),
            ("n", "button", {"label": "Go", "url": "javascript:x"}),
        ),
    )

    form = page.context["adminform"].form
    assert list(form.errors) == ["content_editor"]
    assert "text" in form.editor.forms[0].errors
    assert _shape(campaign) == before
    # What was typed is still there.
    assert 'value="Go"' in page.content.decode()


def test_a_link_a_mail_may_not_hold_names_its_block(client, campaign):
    page = _save(
        client,
        campaign,
        _post(
            campaign.topic,
            ("n", "button", {"label": "Go", "url": "javascript:x"}),
        ),
    )

    [error] = page.context["adminform"].form.errors["content_editor"]
    assert error.startswith("Block 1 (Button): ")


@pytest.mark.usefixtures("offers_on")
def test_only_offers_with_a_public_code_can_be_picked(client, topic):
    public, personal = coupon("PUBLIC1"), coupon("MINE1")
    personal.codes.update(assigned_to_email="ada@example.test")
    campaign = campaign_of(
        topic,
        content={
            "blocks": [
                {
                    **new_block("coupon", settings={"promotion": public.pk}),
                    "id": "c",
                }
            ]
        },
    )

    page = client.get(url("change", campaign.pk))
    [form] = page.context["adminform"].form.editor.forms
    assert [value for value, _name in form.fields["promotion"].choices] == [
        "",
        public.pk,
    ]
    _save(
        client,
        campaign,
        _post(topic, ("c", "coupon", {"promotion": personal.pk})),
    )
    campaign.refresh_from_db()
    assert campaign.content["blocks"][0]["settings"] == {"promotion": public.pk}

    # One that stopped stays picked until somebody changes it.
    type(public).objects.filter(pk=public.pk).update(is_active=False)
    _save(
        client,
        campaign,
        _post(topic, ("c", "coupon", {"promotion": public.pk})),
    )
    campaign.refresh_from_db()
    assert campaign.content["blocks"][0]["settings"] == {"promotion": public.pk}


class TestDraftPreview:
    def _ask(self, client, on, *blocks, campaign=None, **fields):
        query = "?language=en" + (
            f"&campaign={campaign.pk}" if campaign else ""
        )
        response = client.post(
            url("draft_preview") + query, {**_post(on, *blocks), **fields}
        )
        assert response.status_code == 200
        return response.json()

    def test_draws_what_the_page_holds_and_saves_nothing(
        self, client, campaign
    ):
        before = _shape(campaign)

        answer = self._ask(
            client,
            campaign.topic,
            ("a", "heading", {"text": "Not saved"}),
            ("t", "text", {"body": ""}),
            campaign=campaign,
        )

        assert "Not saved" in answer["html"]
        assert answer["note"] == (
            "Still missing in this language: block 2 (Text)."
        )
        assert _shape(campaign) == before
        assert NewsletterCampaign.objects.count() == 1

    def test_works_before_the_first_save_with_nothing_else_filled_in(
        self, client, topic
    ):
        product = shown_product(campaign_of(topic), 700_001)
        answer = self._ask(
            client,
            topic,
            ("p", "products", {"products": [product.pk], "per_row": "1"}),
            name="",
            topic="",
            subject="",
        )

        assert "Earbuds 700001" in answer["html"]
        assert answer["note"] == "Still missing in this language: subject."

    def test_says_what_is_wrong_and_that_nothing_is_written(
        self, client, topic
    ):
        faulty = self._ask(client, topic, ("a", "heading", {"text": "x" * 201}))
        empty = self._ask(client, topic, subject="")

        assert faulty == {
            "html": "",
            "note": "Correct the blocks marked below.",
        }
        assert empty["html"] == ""
        assert empty["note"] == "Nothing is written in this language yet."

    @pytest.mark.parametrize("language", ["el", "en"])
    def test_the_page_asks_for_it_in_the_language_of_its_tab(
        self, client, campaign, language
    ):
        page = client.get(
            url("change", campaign.pk) + f"?language={language}"
        ).content.decode()

        assert (
            f'data-preview-url="{url("draft_preview")}?language={language}'
            f'&amp;campaign={campaign.pk}"'
        ) in page

    def test_a_product_with_no_price_yet_is_said_and_not_a_failure(
        self, client, topic, caplog
    ):
        product = shown_product(campaign_of(topic), 700_001)
        type(product).objects.filter(pk=product.pk).update(effective_price=None)

        answer = self._ask(
            client,
            topic,
            ("p", "products", {"products": [product.pk], "per_row": "1"}),
        )

        assert answer == {
            "html": "",
            "note": "The email cannot be built now. A product in it may have "
            "no price yet.",
        }

    def test_an_older_page_is_still_previewed(self, client, campaign):
        """Only a save is refused."""
        answer = self._ask(
            client,
            campaign.topic,
            ("a", "heading", {"text": "Older"}),
            campaign=campaign,
            **{"content-seen": "2020-01-01T00:00:00+00:00"},
        )

        assert "Older" in answer["html"]

    def test_is_for_whoever_may_write_the_campaign(self, client, topic, sender):
        subscriber(topic, "ada@example.test")
        sent = started(topic, sender)

        response = client.post(
            url("draft_preview") + f"?campaign={sent.pk}", _post(topic)
        )

        assert response.status_code == 403
        assert client.get(url("draft_preview")).status_code == 405


def test_a_start_keeps_both_languages_through_the_first_save(client, topic):
    page = client.get(url("add") + "?language=en&start=news")
    editor = page.context["adminform"].form.editor
    assert [form.kind for form in editor.forms] == [
        "heading",
        "picture",
        "text",
        "button",
    ]

    client.post(
        url("add") + "?language=en&start=news",
        _post(topic, ("start1", "heading", {"text": "Our news"})),
    )

    [block] = NewsletterCampaign.objects.get().content["blocks"]
    assert block["texts"] == {
        "el": {"text": "Τα νέα μας"},
        "en": {"text": "Our news"},
    }


def test_a_sent_campaign_names_its_blocks_and_has_no_editor(
    client, topic, sender
):
    subscriber(topic, "ada@example.test")
    sent = started(topic, sender, button_url="https://shop.example/offers")

    html = client.get(url("change", sent.pk)).content.decode()

    assert "Text, Button" in html
    assert "data-blocks-editor" not in html
