"""An order records the legal texts its buyer accepted, whatever its pay way.

``POST /order`` requires ``termsAccepted``, and the creation
transaction stores one ``OrderLegalAcceptance`` per checkout legal
document (terms of use, privacy policy): the version in force in the
order's language and how it was accepted, the storefront's checkout
consent or an agent gateway checkout (proven by its shared secret). A
page with no published text in that language refuses the order.
"""

from __future__ import annotations

import importlib
import json
from unittest.mock import patch
from urllib.parse import urlencode
from uuid import uuid4

import pytest
from django.apps import apps
from django.test import override_settings
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient, APITestCase

from cart.factories.cart import CartFactory
from cart.factories.item import CartItemFactory
from country.factories import CountryFactory
from order.enum.create_error import OrderCreateErrorType
from order.enum.legal_acceptance import LegalAcceptanceSource
from order.inventory.reservations import StockReservations
from order.models import Order, OrderLegalAcceptance
from order.models.stock_reservation import StockReservation
from page_config.models import ContentPage, ContentPageTranslation
from pay_way.enum.settlement import PaySettlement
from pay_way.factories import PayWayFactory
from product.factories.product import ProductFactory
from product.models import Product
from region.factories import RegionFactory
from tests.utils import privacy
from tests.utils.checkout import quoted_body
from tests.utils.legal import UNJUDGED_LEGAL_DOCUMENTS
from tests.utils.shipping import enable_rate
from tests.utils.staff import bind_store_tenant, unbind_store_tenant
from tests.utils.store_settings import (
    set_store_setting_int,
    switch_store_settings,
)
from user.factories.account import UserAccountFactory

TEXTS = {
    ("terms", "el"): ("Όροι χρήσης", "<p>Όροι</p>"),
    ("terms", "en"): ("Terms of use", "<p>Terms</p>"),
    ("privacy", "el"): ("Πολιτική απορρήτου", "<p>Απόρρητο</p>"),
    ("privacy", "en"): ("Privacy policy", "<p>Privacy</p>"),
}


class _LegalCheckout(APITestCase):
    """A store with both checkout legal texts in two languages, and a
    signed-in buyer's cart."""

    def setUp(self):
        super().setUp()
        patcher = patch(
            "tenant.credentials.stripe_credentials",
            return_value={
                "secret_key": "sk_test_dummy_tenant_key",
                "publishable_key": "pk_test_dummy_tenant_key",
                "live_mode": False,
            },
        )
        patcher.start()
        self.addCleanup(patcher.stop)

        self.pages = {}
        for (slug, language), (title, body) in TEXTS.items():
            page = self.pages.get(slug) or ContentPage.objects.create(
                slug=slug, is_published=True
            )
            self.pages[slug] = page
            ContentPageTranslation.objects.create(
                master=page, language_code=language, title=title, body=body
            )

        self.user = UserAccountFactory()
        self.country = CountryFactory()
        self.region = RegionFactory(country=self.country)
        enable_rate(self.country)
        self.cart = CartFactory(user=self.user)
        CartItemFactory(
            cart=self.cart,
            product=ProductFactory(
                active=True, stock=10, num_images=0, num_reviews=0
            ),
            quantity=1,
        )
        self.url = reverse("order-list")
        self.client.force_authenticate(user=self.user)

    def _headers(self, *, language="el", gateway_secret="", cart=None):
        return {
            "HTTP_X_CART_ID": str((cart or self.cart).uuid),
            "HTTP_X_LANGUAGE": language,
            "HTTP_X_INTERNAL_GATEWAY": gateway_secret,
        }

    def _body(self, pay_way, *, language="el", gateway_secret="", **extra):
        """The order body a client sends, at the total its quote gave."""
        body = {
            "payWayId": pay_way.id,
            "firstName": "Maria",
            "lastName": "Papadopoulou",
            "email": "maria@example.com",
            "street": "Ermou",
            "streetNumber": "1",
            "city": "Athens",
            "zipcode": "10563",
            "countryId": self.country.alpha_2,
            "regionId": self.region.alpha,
            "phone": "+306900000000",
            **extra,
        }
        return quoted_body(
            self.client,
            body,
            **self._headers(language=language, gateway_secret=gateway_secret),
        )

    def _send(self, body, **headers):
        return self.client.post(
            self.url, body, format="json", **self._headers(**headers)
        )

    def _post(self, pay_way, *, language="el", gateway_secret="", **extra):
        """The order of the pages as they are served now, unless the test
        names the versions it was shown."""
        if "legalDocuments" not in extra:
            extra["legalDocuments"] = self._served(language)
        return self._send(
            self._body(
                pay_way,
                language=language,
                gateway_secret=gateway_secret,
                **extra,
            ),
            language=language,
            gateway_secret=gateway_secret,
        )

    def _served(self, language="el") -> list[dict[str, str]]:
        """``legalDocuments`` as a client builds it from the pages it
        showed in *language*."""
        shown = []
        for slug in ("terms", "privacy"):
            response = self.client.get(f"/api/v1/content-page/{slug}")
            assert response.status_code == status.HTTP_200_OK
            shown.append(
                {
                    "slug": slug,
                    "contentHash": response.json()["contentHashes"][language],
                }
            )
        return shown

    def _cod(self):
        return PayWayFactory(
            provider_code="cod",
            settlement=PaySettlement.COURIER_CASH,
            active=True,
        )

    def _accepted(self, response):
        rows = OrderLegalAcceptance.objects.filter(
            order_id=response.json()["id"]
        ).select_related("document__page")
        return {
            row.document.page.slug: (
                row.document.language_code,
                row.document.title,
                row.document.body,
                row.source,
            )
            for row in rows
        }


@pytest.mark.django_db
@patch(
    "order.checkout.validation.CheckoutValidation.validate_shipping_address",
    return_value=None,
)
@patch(
    "order.checkout.validation.CheckoutValidation.validate_cart_for_checkout",
    return_value={"valid": True, "errors": [], "warnings": []},
)
class TestOrderLegalAcceptanceOnCreate(_LegalCheckout):
    def test_the_checkout_consent_records_both_texts_in_force(self, *_mocks):
        response = self._post(self._cod(), termsAccepted=True)

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        consent = LegalAcceptanceSource.CHECKOUT_CONSENT
        assert self._accepted(response) == {
            "terms": ("el", "Όροι χρήσης", "<p>Όροι</p>", consent),
            "privacy": ("el", "Πολιτική απορρήτου", "<p>Απόρρητο</p>", consent),
        }

    def test_the_texts_are_those_of_the_order_language(self, *_mocks):
        response = self._post(self._cod(), language="en", termsAccepted=True)

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        accepted = self._accepted(response)
        assert accepted["terms"][:3] == ("en", "Terms of use", "<p>Terms</p>")
        assert accepted["privacy"][:3] == (
            "en",
            "Privacy policy",
            "<p>Privacy</p>",
        )

    def test_a_later_edit_does_not_change_what_the_order_accepted(
        self, *_mocks
    ):
        response = self._post(self._cod(), termsAccepted=True)
        translation = ContentPageTranslation.objects.get(
            master=self.pages["terms"], language_code="el"
        )
        translation.body = "<p>Νέοι όροι</p>"
        translation.save()

        assert self._accepted(response)["terms"][2] == "<p>Όροι</p>"

    def test_a_card_order_records_them_too(self, *_mocks):
        pay_way = PayWayFactory(
            provider_code="stripe",
            settlement=PaySettlement.ONLINE,
            active=True,
        )

        response = self._post(pay_way, termsAccepted=True)

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        assert set(self._accepted(response)) == {"terms", "privacy"}

    @override_settings(AGENT_GATEWAY_INTERNAL_SECRET="gateway-secret")
    def test_an_agent_gateway_order_is_an_agent_checkout(self, *_mocks):
        response = self._post(
            self._cod(), gateway_secret="gateway-secret", termsAccepted=True
        )

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        sources = {row[3] for row in self._accepted(response).values()}
        assert sources == {LegalAcceptanceSource.AGENT_CHECKOUT}

    @override_settings(AGENT_GATEWAY_INTERNAL_SECRET="gateway-secret")
    def test_a_wrong_gateway_secret_is_the_checkout_consent(self, *_mocks):
        response = self._post(
            self._cod(), gateway_secret="guess", termsAccepted=True
        )

        sources = {row[3] for row in self._accepted(response).values()}
        assert sources == {LegalAcceptanceSource.CHECKOUT_CONSENT}

    def test_terms_refused_is_no_order(self, *_mocks):
        response = self._post(self._cod(), termsAccepted=False)

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        body = response.json()
        assert body["fields"]["termsAccepted"][0]["code"] == (
            "terms_not_accepted"
        )
        assert not Order.objects.exists()

    def test_a_text_missing_in_the_order_language_refuses_the_order(
        self, *_mocks
    ):
        ContentPageTranslation.objects.filter(
            master=self.pages["privacy"], language_code="en"
        ).delete()

        response = self._post(
            self._cod(),
            language="en",
            termsAccepted=True,
            legalDocuments=UNJUDGED_LEGAL_DOCUMENTS,
        )

        assert response.status_code == status.HTTP_409_CONFLICT
        assert response.json()["code"] == (
            OrderCreateErrorType.LEGAL_DOCUMENT_UNAVAILABLE
        )
        assert response.json()["error"]["document"] == "privacy"
        assert not Order.objects.exists()
        assert not OrderLegalAcceptance.objects.exists()

    def test_a_text_that_shows_nothing_refuses_the_order(self, *_mocks):
        """An emptied editor body is no text: the storefront shows the
        Greek one to an English visitor, and an English order would
        record a text nobody read."""
        ContentPageTranslation.objects.filter(
            master=self.pages["terms"], language_code="en"
        ).update(body="<p>&nbsp;</p>")

        response = self._post(
            self._cod(),
            language="en",
            termsAccepted=True,
            legalDocuments=UNJUDGED_LEGAL_DOCUMENTS,
        )

        assert response.status_code == status.HTTP_409_CONFLICT
        assert response.json()["code"] == (
            OrderCreateErrorType.LEGAL_DOCUMENT_UNAVAILABLE
        )
        assert response.json()["error"]["document"] == "terms"
        assert not Order.objects.exists()

    def test_a_missing_text_refuses_a_card_order_too(self, *_mocks):
        """Refused before the order exists, so no payment is ever opened
        for it."""
        ContentPageTranslation.objects.filter(
            master=self.pages["terms"], language_code="el"
        ).delete()
        pay_way = PayWayFactory(
            provider_code="stripe",
            settlement=PaySettlement.ONLINE,
            active=True,
        )

        response = self._post(
            pay_way,
            termsAccepted=True,
            legalDocuments=UNJUDGED_LEGAL_DOCUMENTS,
        )

        assert response.status_code == status.HTTP_409_CONFLICT
        assert response.json()["error"]["document"] == "terms"
        assert not Order.objects.exists()
        assert not OrderLegalAcceptance.objects.exists()

    def test_no_order_without_the_consent(self, *_mocks):
        response = self._post(self._cod())

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["fields"]["termsAccepted"][0]["code"] == (
            "required"
        )
        assert not Order.objects.exists()


@pytest.mark.django_db
@patch(
    "order.checkout.validation.CheckoutValidation.validate_shipping_address",
    return_value=None,
)
@patch(
    "order.checkout.validation.CheckoutValidation.validate_cart_for_checkout",
    return_value={"valid": True, "errors": [], "warnings": []},
)
class TestTheTextsShownAreTheTextsRecorded(_LegalCheckout):
    """``legalDocuments`` names the version of each text the buyer was
    shown, as the content page served it (``contentHashes``). A version
    that is not the one in force refuses the order (409
    ``legal_document_changed``) before anything is created; a request
    without the field is refused (#1140)."""

    def _edit(self, slug, body, language="el"):
        translation = ContentPageTranslation.objects.get(
            master=self.pages[slug], language_code=language
        )
        translation.body = body
        translation.save()

    def _recorded(self, order_id) -> list[tuple[str, str]]:
        """Every acceptance row of the order, as (slug, hash)."""
        return sorted(
            OrderLegalAcceptance.objects.filter(order_id=order_id).values_list(
                "document__page__slug", "document__content_hash"
            )
        )

    def _cart_state(self, cart):
        """What a checkout can write before it creates the order: the
        cart, its lines, its stock holds and the products' stock."""
        cart.refresh_from_db()
        return (
            cart.user_id,
            cart.last_activity,
            sorted(cart.items.values_list("product_id", "quantity")),
            sorted(
                StockReservation.objects.values_list(
                    "session_id", "product_id", "quantity", "consumed"
                )
            ),
            sorted(Product.objects.values_list("id", "stock")),
        )

    def _changed(self, response, documents):
        assert response.status_code == status.HTTP_409_CONFLICT
        assert response.json()["code"] == "legal_document_changed"
        assert response.json()["error"] == {
            "type": OrderCreateErrorType.INVALID_ORDER_DATA,
            "documents": documents,
        }

    def test_the_hash_served_is_the_version_the_order_records(self, *_mocks):
        shown = self._served()
        body = self._body(self._cod(), termsAccepted=True)
        another = [{**shown[0], "contentHash": "0" * 64}, shown[1]]

        refused = self._send({**body, "legalDocuments": another})
        response = self._send({**body, "legalDocuments": shown})

        self._changed(refused, ["terms"])
        assert response.status_code == status.HTTP_201_CREATED, response.json()
        assert self._recorded(response.json()["id"]) == sorted(
            (document["slug"], document["contentHash"]) for document in shown
        )

    def test_a_text_edited_after_it_was_shown_refuses_the_order(self, *_mocks):
        shown = self._served()
        self._edit("terms", "<p>Νέοι όροι</p>")

        response = self._post(
            self._cod(), termsAccepted=True, legalDocuments=shown
        )

        self._changed(response, ["terms"])
        assert not Order.objects.exists()
        assert not OrderLegalAcceptance.objects.exists()

    def test_every_text_that_changed_is_named(self, *_mocks):
        shown = self._served()
        self._edit("terms", "<p>Νέοι όροι</p>")
        self._edit("privacy", "<p>Νέο απόρρητο</p>")

        response = self._post(
            self._cod(), termsAccepted=True, legalDocuments=shown
        )

        self._changed(response, ["terms", "privacy"])
        assert not Order.objects.exists()

    def test_a_card_order_is_refused_before_it_exists(self, *_mocks):
        """No order, so no payment is ever opened for it, and the cart,
        its stock holds and the stock are as they were."""
        shown = self._served()
        self._edit("privacy", "<p>Νέο απόρρητο</p>")
        pay_way = PayWayFactory(
            provider_code="stripe",
            settlement=PaySettlement.ONLINE,
            active=True,
        )
        body = self._body(pay_way, termsAccepted=True, legalDocuments=shown)
        StockReservations.reserve_cart_stock(
            self.cart,
            dict(self.cart.items.values_list("product_id", "quantity")),
        )
        before = self._cart_state(self.cart)

        response = self._send(body)

        self._changed(response, ["privacy"])
        assert not Order.objects.exists()
        assert self._cart_state(self.cart) == before

    def test_a_guest_cart_is_not_merged_for_a_refused_order(self, *_mocks):
        """A signed-in buyer ordering from a guest cart: looking the cart
        up merges it into theirs, its lines and stock holds with it. A
        stale request is refused before, so both carts stay as they were."""
        shown = self._served()
        self._edit("terms", "<p>Νέοι όροι</p>")
        guest = CartFactory(user=None)
        line = CartItemFactory(
            cart=guest,
            product=ProductFactory(
                active=True, stock=10, num_images=0, num_reviews=0
            ),
            quantity=2,
        )
        StockReservations.reserve_cart_stock(guest, {line.product_id: 2})
        # Quoted as the guest it was, so the quote merges nothing.
        headers = self._headers(cart=guest)
        body = quoted_body(
            APIClient(),
            {
                "payWayId": self._cod().id,
                "firstName": "Maria",
                "lastName": "Papadopoulou",
                "email": "maria@example.com",
                "street": "Ermou",
                "streetNumber": "1",
                "city": "Athens",
                "zipcode": "10563",
                "countryId": self.country.alpha_2,
                "regionId": self.region.alpha,
                "phone": "+306900000000",
                "termsAccepted": True,
                "legalDocuments": shown,
            },
            **headers,
        )
        before = (self._cart_state(guest), self._cart_state(self.cart))

        response = self._send(body, cart=guest)

        self._changed(response, ["terms"])
        assert (self._cart_state(guest), self._cart_state(self.cart)) == before

    def test_a_stale_request_is_refused_before_its_body_is_judged(
        self, *_mocks
    ):
        """The body's validation can resync a carrier's catalogue for an
        unknown pickup point; the legal texts are judged before it."""
        shown = self._served()
        self._edit("terms", "<p>Νέοι όροι</p>")

        response = self._send({"legalDocuments": shown})

        self._changed(response, ["terms"])

    def test_the_text_shown_again_places_the_order(self, *_mocks):
        before = self._served()
        self._edit("terms", "<p>Νέοι όροι</p>")
        body = self._body(self._cod(), termsAccepted=True)

        refused = self._send({**body, "legalDocuments": before})
        response = self._send({**body, "legalDocuments": self._served()})

        self._changed(refused, ["terms"])
        assert response.status_code == status.HTTP_201_CREATED, response.json()
        assert self._accepted(response)["terms"][2] == "<p>Νέοι όροι</p>"

    def test_daily_reading_policy_migration_requires_the_fresh_hash(
        self, *_mocks
    ):
        migration = importlib.import_module(
            "page_config.migrations.0051_privacy_reading_streak"
        )
        self.addCleanup(
            unbind_store_tenant, bind_store_tenant(privacy.make_tenant())
        )
        switch_store_settings(LOYALTY_ENABLED=True)
        set_store_setting_int("LOYALTY_STREAK_POINTS", 9)
        for language in privacy.LANGUAGES:
            self._edit(
                "privacy",
                privacy.render(migration.PREVIOUS[language]),
                language,
            )
        body = self._body(self._cod(), termsAccepted=True)
        before = self._served()

        migration.add_reading_streak(apps, privacy.SchemaEditor(privacy.SCHEMA))

        refused = self._send({**body, "legalDocuments": before})
        self._changed(refused, ["privacy"])
        assert not Order.objects.exists()
        fresh = self._served()
        response = self._send({**body, "legalDocuments": fresh})
        assert response.status_code == status.HTTP_201_CREATED, response.json()
        assert self._recorded(response.json()["id"]) == sorted(
            (document["slug"], document["contentHash"]) for document in fresh
        )

    def test_the_version_is_that_of_the_order_language(self, *_mocks):
        shown = self._served(language="en")

        refused = self._post(
            self._cod(), language="el", termsAccepted=True, legalDocuments=shown
        )
        placed = self._post(
            self._cod(), language="en", termsAccepted=True, legalDocuments=shown
        )

        self._changed(refused, ["terms", "privacy"])
        assert placed.status_code == status.HTTP_201_CREATED, placed.json()

    @override_settings(AGENT_GATEWAY_INTERNAL_SECRET="gateway-secret")
    def test_an_agent_checkout_is_refused_and_its_repeat_answered(
        self, *_mocks
    ):
        """The gateway names its checkout. A stale version refuses it and
        places nothing; once placed, a repeat with the same id answers the
        order it placed before anything is judged, stale version or not."""
        shown = self._served()
        self._edit("terms", "<p>Νέοι όροι</p>")
        gateway = {"gateway_secret": "gateway-secret"}
        body = self._body(
            self._cod(),
            termsAccepted=True,
            agentCheckout=str(uuid4()),
            **gateway,
        )

        refused = self._send({**body, "legalDocuments": shown}, **gateway)
        assert not Order.objects.exists()
        placed = self._send(
            {**body, "legalDocuments": self._served()}, **gateway
        )
        repeat = self._send({**body, "legalDocuments": shown}, **gateway)

        self._changed(refused, ["terms"])
        assert placed.status_code == status.HTTP_201_CREATED, placed.json()
        assert repeat.status_code == status.HTTP_201_CREATED, repeat.json()
        assert repeat.json()["id"] == placed.json()["id"]
        assert Order.objects.count() == 1

    def _refused_as_required(self, response, before):
        """The answer to a request that names no ``legalDocuments``: 400
        under that field alone, with its ``required`` code, and nothing
        written: no order, no acceptance, no change to the cart."""
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert list(response.json()["fields"]) == ["legalDocuments"]
        assert _codes(response.json()["fields"]["legalDocuments"]) == [
            "required"
        ]
        assert not Order.objects.exists()
        assert not OrderLegalAcceptance.objects.exists()
        assert self._cart_state(self.cart) == before

    def test_a_request_without_the_versions_is_refused(self, *_mocks):
        """The field is required (#1140): no order records "the texts in
        force" for a buyer who was not shown any, a complete body or not."""
        self._served()
        self._edit("terms", "<p>Νέοι όροι</p>")
        complete = self._body(self._cod(), termsAccepted=True)
        before = self._cart_state(self.cart)

        complete = self._send(complete)
        incomplete = self._send({})

        self._refused_as_required(complete, before)
        self._refused_as_required(incomplete, before)

    @override_settings(AGENT_GATEWAY_INTERNAL_SECRET="gateway-secret")
    def test_an_agent_checkout_without_the_versions_is_refused(self, *_mocks):
        body = self._body(
            self._cod(),
            gateway_secret="gateway-secret",
            termsAccepted=True,
            agentCheckout=str(uuid4()),
        )
        before = self._cart_state(self.cart)

        response = self._send(body, gateway_secret="gateway-secret")

        self._refused_as_required(response, before)

    def test_a_resumed_order_is_refused_and_keeps_what_it_recorded(
        self, *_mocks
    ):
        pay_way = PayWayFactory(
            provider_code="stripe",
            settlement=PaySettlement.ONLINE,
            active=True,
        )
        shown = self._served()
        placed = self._post(pay_way, termsAccepted=True, legalDocuments=shown)
        assert placed.status_code == status.HTTP_201_CREATED, placed.json()
        order = Order.objects.get()
        recorded = self._recorded(order.id)
        terms_version = order.terms_version_id
        self._edit("terms", "<p>Νέοι όροι</p>")

        refused = self._post(pay_way, termsAccepted=True, legalDocuments=shown)

        self._changed(refused, ["terms"])
        assert self._recorded(order.id) == recorded
        order.refresh_from_db()
        assert order.terms_version_id == terms_version

        served = self._served()
        resumed = self._post(pay_way, termsAccepted=True, legalDocuments=served)

        assert resumed.status_code == status.HTTP_201_CREATED, resumed.json()
        assert resumed.json()["id"] == order.id
        assert Order.objects.count() == 1
        new_terms = (served[0]["slug"], served[0]["contentHash"])
        assert self._recorded(order.id) == sorted([*recorded, new_terms])
        order.refresh_from_db()
        assert order.terms_version.body == "<p>Νέοι όροι</p>"

    def _refused_field(self, legal_documents) -> list[dict[str, str]]:
        response = self._post(
            self._cod(), termsAccepted=True, legalDocuments=legal_documents
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not Order.objects.exists()
        return response.json()["fields"]["legalDocuments"]

    def test_a_page_that_is_not_a_checkout_legal_text_is_refused(self, *_mocks):
        shown = self._served()
        shown[1] = {"slug": "cookies", "contentHash": shown[1]["contentHash"]}

        fields = self._refused_field(shown)

        assert fields["1"]["slug"][0]["code"] == "invalid_choice"

    def test_a_malformed_version_is_refused(self, *_mocks):
        shown = self._served()
        shown[0]["contentHash"] = shown[0]["contentHash"].upper()

        fields = self._refused_field(shown)

        assert fields["0"]["contentHash"][0]["code"] == "invalid"

    def test_a_version_is_compared_as_sent(self, *_mocks):
        """A version is the exact string served: never trimmed into the
        one in force, never a number read as digits."""
        sent = {
            "wrapped in whitespace": f" {self._served()[0]['contentHash']}\n",
            "a number": int("1" * 64),
        }

        for case, content_hash in sent.items():
            with self.subTest(case):
                shown = self._served()
                shown[0]["contentHash"] = content_hash

                fields = self._refused_field(shown)

                assert fields == {
                    "0": {"contentHash": [fields["0"]["contentHash"][0]]}
                }
                assert fields["0"]["contentHash"][0]["code"] == "invalid"

    def test_each_malformed_entry_is_refused_with_its_own_code(self, *_mocks):
        """The codes ``docs/order/creation-records.md`` §3.6 lists, for a
        request judged on its legal texts alone: what is refused at the
        entry's index, by field or as a whole."""
        privacy = self._served()[1]
        valid = "a" * 64
        entries = {
            "empty hash": (
                {"slug": "terms", "contentHash": ""},
                {"contentHash": ["blank"]},
            ),
            "null hash": (
                {"slug": "terms", "contentHash": None},
                {"contentHash": ["null"]},
            ),
            "hash left out": ({"slug": "terms"}, {"contentHash": ["required"]}),
            "empty slug": (
                {"slug": "", "contentHash": valid},
                {"slug": ["invalid_choice"]},
            ),
            "NUL in the hash": (
                {"slug": "terms", "contentHash": "a" * 63 + "\x00"},
                {"contentHash": ["invalid", "null_characters_not_allowed"]},
            ),
            "lone surrogate in the hash": (
                {"slug": "terms", "contentHash": "a" * 63 + chr(0xD800)},
                {
                    "contentHash": [
                        "invalid",
                        "surrogate_characters_not_allowed",
                    ]
                },
            ),
            "null entry": (None, ["null"]),
            "number entry": (5, {"nonFieldErrors": ["invalid"]}),
            "string entry": ("terms", {"nonFieldErrors": ["invalid"]}),
        }

        for case, (entry, expected) in entries.items():
            with self.subTest(case):
                # As JSON escapes it: a lone surrogate has no UTF-8 form.
                response = self.client.post(
                    self.url,
                    json.dumps({"legalDocuments": [entry, privacy]}),
                    content_type="application/json",
                    **self._headers(),
                )

                assert response.status_code == status.HTTP_400_BAD_REQUEST
                refused = response.json()["fields"]["legalDocuments"]
                assert list(refused) == ["0"]
                assert _codes(refused["0"]) == expected

        response = self._send({"legalDocuments": None})
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert _codes(response.json()["fields"]["legalDocuments"]) == ["null"]
        assert not Order.objects.exists()

    def test_a_text_left_out_is_refused(self, *_mocks):
        fields = self._refused_field(self._served()[:1])

        assert [error["code"] for error in fields] == ["legal_document_missing"]

    def test_a_text_named_twice_is_refused(self, *_mocks):
        terms = self._served()[0]

        fields = self._refused_field([terms, terms])

        assert [error["code"] for error in fields] == [
            "legal_document_repeated"
        ]

    def _send_form(self, data, encoding):
        if encoding == "multipart":
            return self.client.post(
                self.url, data, format="multipart", **self._headers()
            )
        return self.client.post(
            self.url,
            urlencode(data, doseq=True),
            content_type="application/x-www-form-urlencoded",
            **self._headers(),
        )

    def test_a_form_body_names_the_versions_by_index(self, *_mocks):
        shown = self._served()
        self._edit("terms", "<p>Νέοι όροι</p>")
        data = {
            f"legalDocuments[{index}]{key}": document[key]
            for index, document in enumerate(shown)
            for key in ("slug", "contentHash")
        }

        for encoding in ("multipart", "form"):
            with self.subTest(encoding=encoding):
                self._changed(self._send_form(data, encoding), ["terms"])

    def test_a_form_body_that_does_not_index_them_is_refused(self, *_mocks):
        """A form body names a list of objects only by index; any other
        key for the field would otherwise read as no field at all, and
        the versions would go unchecked."""
        shown = self._served()
        self._edit("terms", "<p>Νέοι όροι</p>")
        sent = {
            "legalDocuments": json.dumps(shown),
            "legalDocuments[]": shown[0]["contentHash"],
            "legalDocuments.0.slug": "terms",
        }

        for encoding in ("multipart", "form"):
            for key, value in sent.items():
                with self.subTest(encoding=encoding, key=key):
                    response = self._send_form({key: value}, encoding)

                    assert response.status_code == (
                        status.HTTP_400_BAD_REQUEST
                    ), response.json()
                    fields = response.json()["fields"]
                    assert list(fields) == ["legalDocuments"]
                    refused = fields["legalDocuments"]
                    assert list(refused) == ["nonFieldErrors"]
                    assert [e["code"] for e in refused["nonFieldErrors"]] == [
                        "not_a_list"
                    ]
                    assert not Order.objects.exists()


def _codes(errors):
    """The codes of a field-error answer, keeping its shape: a list of
    errors, or a map of field to its list."""
    if isinstance(errors, list):
        return [error["code"] for error in errors]
    return {field: _codes(nested) for field, nested in errors.items()}
