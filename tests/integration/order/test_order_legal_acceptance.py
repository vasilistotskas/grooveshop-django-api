"""An order records the legal texts its buyer accepted, whatever its pay way.

``POST /order`` requires ``termsAccepted``, and the creation
transaction stores one ``OrderLegalAcceptance`` per checkout legal
document (terms of use, privacy policy): the version in force in the
order's language and how it was accepted, the storefront's checkout
consent or an agent gateway checkout (proven by its shared secret). A
page with no published text in that language refuses the order.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest
from django.test import override_settings
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from cart.factories.cart import CartFactory
from cart.factories.item import CartItemFactory
from country.factories import CountryFactory
from order.enum.create_error import OrderCreateErrorType
from order.enum.legal_acceptance import LegalAcceptanceSource
from order.models import Order, OrderLegalAcceptance
from page_config.models import ContentPage, ContentPageTranslation
from pay_way.enum.settlement import PaySettlement
from pay_way.factories import PayWayFactory
from product.factories.product import ProductFactory
from region.factories import RegionFactory
from tests.utils.checkout import quoted_body
from tests.utils.shipping import enable_rate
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

    def _post(self, pay_way, *, language="el", gateway_secret="", **extra):
        headers = {
            "HTTP_X_CART_ID": str(self.cart.uuid),
            "HTTP_X_LANGUAGE": language,
            "HTTP_X_INTERNAL_GATEWAY": gateway_secret,
        }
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
        return self.client.post(
            self.url,
            quoted_body(self.client, body, **headers),
            format="json",
            **headers,
        )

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

        response = self._post(self._cod(), language="en", termsAccepted=True)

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

        response = self._post(self._cod(), language="en", termsAccepted=True)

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

        response = self._post(pay_way, termsAccepted=True)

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
    ``legal_document_changed``) before anything is created; without the
    field, the order records the texts in force (#1140)."""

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

    def _edit(self, slug, body, language="el"):
        translation = ContentPageTranslation.objects.get(
            master=self.pages[slug], language_code=language
        )
        translation.body = body
        translation.save()

    def _recorded_hashes(self, order_id) -> dict[str, str]:
        return {
            row.document.page.slug: row.document.content_hash
            for row in OrderLegalAcceptance.objects.filter(
                order_id=order_id
            ).select_related("document__page")
        }

    def _changed(self, response, documents):
        assert response.status_code == status.HTTP_409_CONFLICT
        assert response.json()["code"] == "legal_document_changed"
        assert response.json()["error"] == {
            "type": OrderCreateErrorType.INVALID_ORDER_DATA,
            "documents": documents,
        }

    def test_the_hash_served_is_the_version_the_order_records(self, *_mocks):
        shown = self._served()

        response = self._post(
            self._cod(), termsAccepted=True, legalDocuments=shown
        )

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        assert self._recorded_hashes(response.json()["id"]) == {
            document["slug"]: document["contentHash"] for document in shown
        }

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
        """No order, so no payment is ever opened for it."""
        shown = self._served()
        self._edit("privacy", "<p>Νέο απόρρητο</p>")
        pay_way = PayWayFactory(
            provider_code="stripe",
            settlement=PaySettlement.ONLINE,
            active=True,
        )

        response = self._post(pay_way, termsAccepted=True, legalDocuments=shown)

        self._changed(response, ["privacy"])
        assert not Order.objects.exists()

    def test_the_text_shown_again_places_the_order(self, *_mocks):
        self._edit("terms", "<p>Νέοι όροι</p>")

        response = self._post(
            self._cod(), termsAccepted=True, legalDocuments=self._served()
        )

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        assert self._accepted(response)["terms"][2] == "<p>Νέοι όροι</p>"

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
    def test_an_agent_checkout_is_refused_too(self, *_mocks):
        shown = self._served()
        self._edit("terms", "<p>Νέοι όροι</p>")

        response = self._post(
            self._cod(),
            gateway_secret="gateway-secret",
            termsAccepted=True,
            legalDocuments=shown,
        )

        self._changed(response, ["terms"])
        assert not Order.objects.exists()

    def test_without_the_versions_the_texts_in_force_are_recorded(
        self, *_mocks
    ):
        self._served()
        self._edit("terms", "<p>Νέοι όροι</p>")

        response = self._post(self._cod(), termsAccepted=True)

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        assert self._accepted(response)["terms"][2] == "<p>Νέοι όροι</p>"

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
        recorded = self._recorded_hashes(order.id)
        self._edit("terms", "<p>Νέοι όροι</p>")

        refused = self._post(pay_way, termsAccepted=True, legalDocuments=shown)
        resumed = self._post(
            pay_way, termsAccepted=True, legalDocuments=self._served()
        )

        self._changed(refused, ["terms"])
        assert resumed.status_code == status.HTTP_201_CREATED, resumed.json()
        assert resumed.json()["id"] == order.id
        assert Order.objects.count() == 1
        now = self._recorded_hashes(order.id)
        assert now["privacy"] == recorded["privacy"]
        assert now["terms"] != recorded["terms"]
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

    def test_a_text_left_out_is_refused(self, *_mocks):
        fields = self._refused_field(self._served()[:1])

        assert [error["code"] for error in fields] == ["legal_document_missing"]

    def test_a_text_named_twice_is_refused(self, *_mocks):
        terms = self._served()[0]

        fields = self._refused_field([terms, terms])

        assert [error["code"] for error in fields] == [
            "legal_document_repeated"
        ]
