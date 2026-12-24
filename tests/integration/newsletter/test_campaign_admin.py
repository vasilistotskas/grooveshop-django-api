"""The store admin's campaign pages: writing, what is missing, the preview
and the test send."""

from __future__ import annotations

import pytest
from django.core import mail
from django.test import Client
from django.urls import reverse
from django.utils import translation
from extra_settings.models import Setting

from emails.models import EmailLog
from newsletter.models import (
    MAX_PRODUCTS,
    CampaignProduct,
    NewsletterCampaign,
)
from product.factories.product import ProductFactory
from product.models import Product
from tenant.enum import TenantMembershipRole
from tests.integration.newsletter.conftest import campaign_of
from tests.integration.texts.conftest import staff_client
from tests.utils.store_settings import switch_store_settings
from user.factories.subscription import UserSubscriptionFactory

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _english():
    with translation.override("en"):
        yield


@pytest.fixture
def writer(store):
    return staff_client(store, TenantMembershipRole.STAFF)


def url(name: str, *args) -> str:
    return reverse(f"admin:newsletter_newslettercampaign_{name}", args=args)


def _form(topic, *, products=(), **fields):
    """What the change form posts, with one line per product."""
    data = {
        "name": "Spring",
        "topic": topic.pk,
        "subject": "Θέμα",
        "preheader": "",
        "body": "<p>Κείμενο</p>",
        "button_label": "",
        "button_url": "",
        "campaign_products-TOTAL_FORMS": str(len(products)),
        "campaign_products-INITIAL_FORMS": "0",
        "campaign_products-MIN_NUM_FORMS": "0",
        "campaign_products-MAX_NUM_FORMS": str(MAX_PRODUCTS),
        **fields,
    }
    for number, product in enumerate(products):
        data[f"campaign_products-{number}-product"] = product.pk
        data[f"campaign_products-{number}-sort_order"] = number
    return data


def _products(count: int):
    return ProductFactory.create_batch(count, num_images=0, num_reviews=0)


def _identity():
    for key, value in {
        "INVOICE_SELLER_NAME": "Acme",
        "INVOICE_SELLER_ADDRESS_LINE_1": "Ermou 1",
        "INVOICE_SELLER_CITY": "Athens",
        "INVOICE_SELLER_POSTAL_CODE": "10563",
        "INVOICE_SELLER_VAT_ID": "123456789",
        "INVOICE_SELLER_TAX_OFFICE": "Athens",
        "INVOICE_SELLER_LEGAL_FORM": "IKE",
        "INVOICE_SELLER_REGISTRATION_NUMBER": "1",
        "INVOICE_SELLER_PHONE": "2100000000",
        "INVOICE_SELLER_EMAIL": "seller@store.test",
        "INVOICE_SELLER_COUNTRY": "GR",
        "INVOICE_SELLER_BUSINESS_ACTIVITY": "Retail",
    }.items():
        Setting.objects.update_or_create(
            name=key, defaults={"value_type": "string", "value_string": value}
        )


def _problems(client, campaign) -> str:
    response = client.get(url("change", campaign.pk))
    assert response.status_code == 200
    found = response.context["readiness"]
    return " | ".join([*found.blockers, *found.warnings])


def test_staff_write_a_campaign_with_its_products(writer, topic):
    client, user = writer
    products = _products(2)

    response = client.post(
        url("add") + "?language=el", _form(topic, products=products)
    )

    assert response.status_code == 302, response.context["errors"]
    campaign = NewsletterCampaign.objects.get()
    assert campaign.created_by_id == user.pk
    campaign.set_current_language("el")
    assert campaign.subject == "Θέμα"
    assert [line.product_id for line in campaign.campaign_products.all()] == [
        product.pk for product in products
    ]


def test_a_campaign_takes_no_more_products_than_the_limit(writer, topic):
    client, _user = writer

    response = client.post(
        url("add") + "?language=el",
        _form(topic, products=_products(MAX_PRODUCTS + 1)),
    )

    assert response.status_code == 200
    assert not NewsletterCampaign.objects.exists()


def test_a_full_campaign_can_swap_one_product_in_one_save(writer, topic):
    client, _user = writer
    campaign = campaign_of(topic, languages=("el",))
    *kept, replaced, added = _products(MAX_PRODUCTS + 1)
    lines = [
        CampaignProduct.objects.create(campaign=campaign, product=product)
        for product in (*kept, replaced)
    ]
    data = _form(
        topic,
        products=[*kept, replaced, added],
        **{
            "campaign_products-INITIAL_FORMS": str(len(lines)),
            f"campaign_products-{MAX_PRODUCTS - 1}-DELETE": "on",
        },
    )
    for number, line in enumerate(lines):
        data[f"campaign_products-{number}-id"] = line.pk
        data[f"campaign_products-{number}-campaign"] = campaign.pk

    response = client.post(url("change", campaign.pk) + "?language=el", data)

    assert response.status_code == 302, response.context["errors"]
    assert set(
        campaign.campaign_products.values_list("product_id", flat=True)
    ) == {product.pk for product in (*kept, added)}


@pytest.mark.parametrize(
    ("body", "refused"),
    [
        ("<p><img src='https://a.example/a.png'></p>", True),
        ("<p>ok</p>", False),
    ],
)
def test_the_form_holds_the_body_to_the_mail_rules(
    writer, topic, body, refused
):
    client, _user = writer

    client.post(url("add") + "?language=el", _form(topic, body=body))

    assert NewsletterCampaign.objects.exists() is not refused


def test_the_page_names_what_is_missing(writer, topic):
    client, _user = writer
    campaign = campaign_of(topic, languages=("el",))
    for email in ("one@example.test", "two@example.test"):
        UserSubscriptionFactory(
            topic=topic, user=None, language="en", email=email
        )

    missing = _problems(client, campaign)

    assert "2 subscribers read English" in missing
    assert "main language" not in missing
    assert "legal details are incomplete" in missing
    assert "no sending domain of its own" in missing
    assert "102 KB" not in missing


def test_a_complete_campaign_of_a_store_with_a_domain_lacks_nothing(
    writer, topic, store
):
    client, _user = writer
    campaign = campaign_of(topic)
    _identity()
    store.from_email = "news@store.test"
    store.from_email_verified = True
    store.save(update_fields=["from_email", "from_email_verified"])

    assert _problems(client, campaign) == ""


def test_the_page_names_the_products_a_reader_would_not_get(writer, topic):
    client, _user = writer
    campaign = campaign_of(topic, languages=("el",))
    sold, gone, fine = ProductFactory.create_batch(
        3, num_images=0, num_reviews=0, active=True, stock=5
    )
    Product.objects.filter(pk=sold.pk).update(stock=0)
    Product.objects.filter(pk=gone.pk).update(active=False)
    for product in (sold, gone, fine):
        CampaignProduct.objects.create(campaign=campaign, product=product)

    warnings = [
        line
        for line in _problems(client, campaign).split(" | ")
        if "sold out" in line or "not for sale" in line
    ]

    assert len(warnings) == 2
    assert "sold out" in warnings[0]
    assert "not for sale" in warnings[1]


def test_the_page_says_the_main_language_has_no_text(writer, topic):
    client, _user = writer
    campaign = campaign_of(topic, languages=("en",))

    assert "no subject and body in Greek" in _problems(client, campaign)


def test_the_page_says_a_message_gmail_would_cut(writer, topic):
    client, _user = writer
    campaign = campaign_of(topic, languages=("el",))
    campaign.set_current_language("el")
    campaign.body = "<p>" + "word " * 22_000 + "</p>"
    campaign.save()

    assert "over 102 KB" in _problems(client, campaign)


def test_the_preview_shows_the_saved_campaign_in_each_language(writer, topic):
    client, _user = writer
    campaign = campaign_of(topic, languages=("el",))

    greek = client.get(url("preview", campaign.pk), {"language": "el"})
    english = client.get(url("preview", campaign.pk), {"language": "en"})

    assert greek.context["preview"].subject == "Ανοιξιάτικες προσφορές"
    assert greek.context["preview"].error is None
    assert english.context["preview"].html == ""
    assert "no saved subject and body" in english.context["preview"].error


def test_a_test_goes_to_the_signed_in_person_alone(writer, topic):
    client, user = writer
    campaign = campaign_of(topic)

    response = client.post(
        url("test_send", campaign.pk),
        {"language": "en", "to": "stranger@example.test"},
    )

    assert response.status_code == 302
    [message] = mail.outbox
    assert message.to == [user.email]
    assert message.subject == "[Test] Spring offers"
    assert EmailLog.objects.get().is_test


def test_a_test_is_never_sent_by_opening_its_address(writer, topic):
    client, _user = writer
    campaign = campaign_of(topic)

    response = client.get(url("test_send", campaign.pk))

    assert response.status_code == 405
    assert mail.outbox == []


def test_no_store_staff_no_campaign_page(topic):
    campaign = campaign_of(topic)

    response = Client().post(url("test_send", campaign.pk), {"language": "en"})

    assert response.status_code == 302
    assert "login" in response.headers["Location"]
    assert mail.outbox == []


def test_a_subscriber_who_has_not_confirmed_is_not_counted(writer, topic):
    client, _user = writer
    campaign = campaign_of(topic, languages=("el",))
    UserSubscriptionFactory(
        topic=topic,
        user=None,
        language="en",
        email="waiting@example.test",
        status="PENDING",
    )

    assert "English" not in _problems(client, campaign)


def test_test_sends_are_held_to_the_hourly_allowance(writer, topic, settings):
    client, _user = writer
    campaign = campaign_of(topic)
    settings.EMAIL_TEST_SENDS_PER_HOUR = 1

    for _attempt in range(2):
        client.post(url("test_send", campaign.pk), {"language": "en"})

    assert len(mail.outbox) == 1


def test_a_store_without_the_newsletter_has_no_campaign_page(writer):
    client, _user = writer
    switch_store_settings(NEWSLETTER_ENABLED=False)

    assert client.get(url("changelist")).status_code == 403


def test_a_message_that_cannot_be_built_leaves_the_page_editable(writer, topic):
    client, _user = writer
    campaign = campaign_of(topic, languages=("el",))
    product = ProductFactory(num_images=0, num_reviews=0, active=True)
    CampaignProduct.objects.create(campaign=campaign, product=product)
    Product.objects.filter(pk=product.pk).update(effective_price=None)

    assert "cannot be built" in _problems(client, campaign)
