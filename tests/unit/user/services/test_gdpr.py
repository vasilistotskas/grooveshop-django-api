"""Unit tests for the GDPR erasure service (``anonymise_and_delete_user``).

Focus: right-to-erasure must leave no recipient PII behind, including the
carrier shipment ``metadata['last_error']`` envelope that persists a failed
voucher/parcel request payload (name, address, phone) outside the order row.
"""

from __future__ import annotations

import json
from base64 import b64decode
from unittest.mock import patch

import pytest
from allauth.account.models import EmailAddress
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import transaction
from django.utils import timezone

from cart.factories.cart import CartFactory
from cart.factories.item import CartItemFactory
from contact.models import Contact, ContactAttachment
from order.factories.order import OrderFactory
from order.models.order import Order
from product.factories.product import ProductFactory
from product.models.alert import ProductAlert, ProductAlertKind
from search.models import SearchQuery
from shipping_acs.factories import (
    AcsShipmentFactory,
    AcsTrackingEventFactory,
)
from shipping_acs.models import AcsCodPayout
from shipping_boxnow.factories import (
    BoxNowParcelEventFactory,
    BoxNowShipmentFactory,
)
from tenant.storage import TenantFileSystemStorage
from tests.integration.builder.test_media import image_bytes
from tests.utils.receipt_movement import deferred_on_commit
from user.factories.account import UserAccountFactory
from user.factories.address import UserAddressFactory
from user.services.gdpr import (
    anonymise_and_delete_user,
    compile_user_data,
)


@pytest.mark.django_db
class TestAnonymiseAndDeleteUserCarrierPII:
    def test_last_error_pii_scrubbed_from_carrier_shipments(self):
        """The ``last_error`` envelope (recipient PII) is removed from both
        ACS and BoxNow shipments linked to the user's orders, while the
        non-personal operational metadata is retained."""
        user = UserAccountFactory()

        acs = AcsShipmentFactory(
            order__user=user,
            with_voucher=True,
            metadata={
                "billing_code": "TEST_BILLING",
                "last_error": {
                    "occurred_at": "2026-07-14T00:00:00+00:00",
                    "error": "Error fill data error",
                    "request_params": {
                        "Recipient_Name": "Jane Doe",
                        "Recipient_Address": "10 Main St",
                        "Recipient_Phone": "6900000000",
                    },
                },
            },
        )
        boxnow = BoxNowShipmentFactory(
            order__user=user,
            with_parcel=True,
            metadata={
                "create_response": {"ok": True},
                "last_error": {
                    "error": "boxnow rejected",
                    "request_params": {
                        "destinationContactName": "Jane Doe",
                        "destinationContactPhone": "6900000000",
                    },
                },
            },
        )

        counts = anonymise_and_delete_user(user)

        assert counts["carrier_pii_scrubbed"] == 2

        acs.refresh_from_db()
        boxnow.refresh_from_db()

        assert "last_error" not in acs.metadata
        assert "last_error" not in boxnow.metadata
        # Non-personal operational metadata is retained.
        assert acs.metadata["billing_code"] == "TEST_BILLING"
        assert boxnow.metadata["create_response"] == {"ok": True}

    def test_scrub_skips_shipments_without_last_error(self):
        """Shipments with no ``last_error`` are left untouched and not
        counted as scrubbed."""
        user = UserAccountFactory()
        acs = AcsShipmentFactory(
            order__user=user,
            with_voucher=True,
            metadata={"billing_code": "TEST_BILLING"},
        )

        counts = anonymise_and_delete_user(user)

        assert counts["carrier_pii_scrubbed"] == 0
        acs.refresh_from_db()
        assert acs.metadata == {"billing_code": "TEST_BILLING"}


@pytest.mark.django_db
class TestTheProfilePhotoIsExported:
    @pytest.fixture(autouse=True)
    def media(self, tmp_path, settings) -> None:
        settings.MEDIA_ROOT = str(tmp_path / "media")

    def _with_photo(self):
        user = UserAccountFactory(image=None)
        user.image = SimpleUploadedFile("me.png", image_bytes(), "image/png")
        user.save()
        return user

    def test_the_bundle_holds_its_name_and_content(self):
        user = self._with_photo()

        photo = compile_user_data(user)["profile"]["photo"]

        assert photo == {
            "file_name": user.image.name.removeprefix("uploads/users/"),
            "content_base64": photo["content_base64"],
        }
        with user.image.storage.open(user.image.name) as stored:
            assert b64decode(photo["content_base64"]) == stored.read()
        json.dumps(photo)

    def test_a_missing_file_leaves_the_rest_of_the_export(self):
        user = self._with_photo()
        user.image.storage.delete(user.image.name)

        profile = compile_user_data(user)["profile"]

        assert profile["email"] == user.email
        assert profile["photo"] == {
            "file_name": user.image.name.removeprefix("uploads/users/"),
            "content_base64": None,
        }

    def test_a_photo_that_cannot_be_read_now_fails_the_export(self):
        """A volume error is not a missing file: the task tries again."""
        user = self._with_photo()

        with (
            patch.object(
                TenantFileSystemStorage, "_open", side_effect=PermissionError
            ),
            pytest.raises(PermissionError),
        ):
            compile_user_data(user)

    def test_a_volume_that_is_not_mounted_fails_the_export(self, tmp_path):
        """Every photo of the store would read as missing."""
        user = self._with_photo()
        (tmp_path / "media").rename(tmp_path / "unmounted")

        with pytest.raises(FileNotFoundError):
            compile_user_data(user)

    def test_an_account_without_one_says_so(self):
        user = UserAccountFactory(image=None)

        assert compile_user_data(user)["profile"]["photo"] is None


@pytest.mark.django_db
class TestCompileUserDataCompleteness:
    def test_export_includes_search_history_and_cart(self):
        """Right-of-access must include the user's search history and their
        current cart — both are personal data linked to the subject."""
        user = UserAccountFactory()

        SearchQuery.objects.create(
            user=user,
            query="running shoes",
            language_code="en",
            content_type="product",
            results_count=5,
            estimated_total_hits=42,
            ip_address="203.0.113.7",
            user_agent="pytest-agent",
        )
        cart = CartFactory(user=user)
        item = CartItemFactory(cart=cart, quantity=3)

        data = compile_user_data(user)

        assert "search_history" in data
        assert len(data["search_history"]) == 1
        entry = data["search_history"][0]
        assert entry["query"] == "running shoes"
        assert entry["ip_address"] == "203.0.113.7"

        assert data["cart"] is not None
        assert data["cart"]["id"] == cart.id
        assert len(data["cart"]["items"]) == 1
        assert data["cart"]["items"][0]["product_id"] == item.product_id
        assert data["cart"]["items"][0]["quantity"] == 3

    def test_an_order_exports_every_personal_field_it_erases(self):
        """The export lists an order's ``Order.PERSONAL_FIELDS`` (contact,
        address, the customer's note, the invoice's counterparty) and its
        ``Order.PERSONAL_METADATA``, the same definition erasure clears."""
        user = UserAccountFactory()
        meta = {"client_ip_address": "203.0.113.7", "fbp": "fb.1.2.3"}
        ga4 = {
            "client_id": "1234567890.1234567890",
            "ad_user_data": True,
            "ad_personalization": False,
        }
        google_ads = {"gclid": "subject-click", "ad_user_data": True}
        OrderFactory(
            user=user,
            customer_notes="Θυρωρός",
            billing_vat_id="123456789",
            billing_company_name="Εταιρεία ΑΕ",
            billing_street="Ερμού",
            metadata={
                "meta": meta,
                "ga4": ga4,
                "google_ads": google_ads,
                "cancellation": {"reason": "Λάθος μέγεθος", "by": 1},
                "promotions": [{"code": "WELCOME"}],
            },
        )

        [exported] = compile_user_data(user)["orders"]

        assert set(Order.PERSONAL_FIELDS) <= set(exported)
        assert exported["customer_notes"] == "Θυρωρός"
        assert exported["billing_vat_id"] == "123456789"
        assert exported["billing_company_name"] == "Εταιρεία ΑΕ"
        assert exported["billing_street"] == "Ερμού"
        assert exported["metadata"] == {
            "meta": meta,
            "ga4": ga4,
            "google_ads": google_ads,
            "cancellation": {"reason": "Λάθος μέγεθος"},
        }

    def test_a_soft_deleted_order_is_exported(self):
        """Deleting an order in the admin only hides it: its data is still
        the subject's, so the export lists it."""
        user = UserAccountFactory()
        order = OrderFactory(user=user)
        Order.objects.filter(pk=order.pk).delete()

        [exported] = compile_user_data(user)["orders"]

        assert exported["id"] == order.id

    def test_an_order_exports_what_its_carriers_reported(self):
        """What the carriers wrote about the recipient (who took delivery,
        a COD receiver, BOX NOW's event text), which erasure clears, is
        exported with its order."""
        user = UserAccountFactory()
        by_acs = OrderFactory(user=user)
        acs = AcsShipmentFactory(order=by_acs, voucher_no="7400000009")
        AcsTrackingEventFactory(shipment=acs, notes="Παρέλαβε ο θυρωρός")
        AcsCodPayout.objects.create(
            voucher_no="7400000009", shipment=acs, parcel_receiver="Ζ. Α."
        )
        by_boxnow = OrderFactory(user=user)
        BoxNowParcelEventFactory(
            shipment=BoxNowShipmentFactory(order=by_boxnow),
            additional_information="Στο ντουλάπι 12",
            raw_payload={
                "data": {
                    "customer": {"name": "Ζ. Α.", "phoneNumber": "+3069"},
                    "additionalInformation": "Στο ντουλάπι 12",
                }
            },
        )

        exported = {o["id"]: o for o in compile_user_data(user)["orders"]}

        assert exported[by_acs.id]["carrier"] == {
            "acs_tracking_notes": ["Παρέλαβε ο θυρωρός"],
            "acs_cod_receivers": ["Ζ. Α."],
        }
        assert exported[by_boxnow.id]["carrier"] == {
            "boxnow_event_texts": ["Στο ντουλάπι 12"],
            "boxnow_customers": [{"name": "Ζ. Α.", "phoneNumber": "+3069"}],
        }

    def test_a_saved_address_exports_its_address_line_2(self):
        user = UserAccountFactory(num_addresses=0)
        UserAddressFactory(user=user, address_line_2="Διαμ. 3")

        [address] = compile_user_data(user)["addresses"]

        assert address["address_line_2"] == "Διαμ. 3"

    def test_export_cart_is_none_without_cart(self):
        """No cart → the ``cart`` key is present and explicitly null."""
        user = UserAccountFactory()

        data = compile_user_data(user)

        assert data["cart"] is None
        assert data["search_history"] == []


@pytest.mark.django_db
class TestCompileUserDataAlertsAndContacts:
    """Product alerts and contact messages are personal data too."""

    @staticmethod
    def _verified(user, email):
        EmailAddress.objects.filter(user=user).delete()
        EmailAddress.objects.create(
            user=user, email=email, verified=True, primary=True
        )

    def test_export_includes_the_users_product_alerts(self):
        user = UserAccountFactory()
        other = UserAccountFactory()
        product = ProductFactory(num_images=0, num_reviews=0)
        ProductAlert.objects.create(
            user=user, product=product, kind=ProductAlertKind.RESTOCK
        )
        ProductAlert.objects.create(
            user=other, product=product, kind=ProductAlertKind.RESTOCK
        )

        alerts = compile_user_data(user)["product_alerts"]

        assert [a["product_id"] for a in alerts] == [product.pk]
        assert alerts[0]["kind"] == ProductAlertKind.RESTOCK

    def test_export_includes_guest_alerts_on_a_verified_address(self):
        user = UserAccountFactory()
        self._verified(user, "me@example.com")
        product = ProductFactory(num_images=0, num_reviews=0)
        ProductAlert.objects.create(
            email="ME@example.com",
            product=product,
            kind=ProductAlertKind.RESTOCK,
        )
        ProductAlert.objects.create(
            email="stranger@example.com",
            product=product,
            kind=ProductAlertKind.RESTOCK,
        )

        alerts = compile_user_data(user)["product_alerts"]

        assert [a["email"] for a in alerts] == ["ME@example.com"]

    def test_export_includes_contact_messages_from_a_verified_address(self):
        user = UserAccountFactory()
        self._verified(user, "me@example.com")
        Contact.objects.create(
            name="Me", email="Me@Example.com", message="Where is my order?"
        )
        Contact.objects.create(
            name="Stranger", email="x@example.com", message="Not mine"
        )

        messages = compile_user_data(user)["contact_messages"]

        assert [m["message"] for m in messages] == ["Where is my order?"]

    def test_unverified_address_exports_no_contact_messages(self):
        user = UserAccountFactory()
        EmailAddress.objects.filter(user=user).delete()
        EmailAddress.objects.create(
            user=user, email="me@example.com", verified=False, primary=True
        )
        Contact.objects.create(
            name="Someone", email="me@example.com", message="Not proven"
        )

        data = compile_user_data(user)

        assert data["contact_messages"] == []


@pytest.mark.django_db
class TestErasureMatchesTheExport:
    """What the export hands the subject, the erasure removes.

    Product alerts and contact messages made with a verified address carry
    no account link, so deleting the account never reaches them on its
    own; the export finds them by that address and so must the erasure.
    """

    @staticmethod
    def _verified(user, email, *, verified=True):
        EmailAddress.objects.filter(user=user).delete()
        EmailAddress.objects.create(
            user=user, email=email, verified=verified, primary=True
        )

    @staticmethod
    def _alert(**kwargs):
        return ProductAlert.objects.create(
            product=ProductFactory(num_images=0, num_reviews=0),
            kind=ProductAlertKind.RESTOCK,
            **kwargs,
        )

    def test_guest_alerts_on_a_verified_address_are_erased(self):
        user = UserAccountFactory()
        self._verified(user, "me@example.com")
        own = self._alert(user=user)
        guest = self._alert(email="ME@example.com")
        stranger = self._alert(email="stranger@example.com")

        counts = anonymise_and_delete_user(user)

        assert counts["product_alerts"] == 2
        assert not ProductAlert.objects.filter(
            pk__in=[own.pk, guest.pk]
        ).exists()
        assert ProductAlert.objects.filter(pk=stranger.pk).exists()

    def test_contact_messages_from_a_verified_address_are_erased(self):
        user = UserAccountFactory()
        self._verified(user, "me@example.com")
        mine = Contact.objects.create(
            name="Me", email="Me@Example.com", message="Where is my order?"
        )
        stranger = Contact.objects.create(
            name="Stranger", email="x@example.com", message="Not mine"
        )

        counts = anonymise_and_delete_user(user)

        assert counts["contact_messages"] == 1
        assert not Contact.objects.filter(pk=mine.pk).exists()
        assert Contact.objects.filter(pk=stranger.pk).exists()

    def _attachment(self, contact: Contact) -> ContactAttachment:
        attachment = ContactAttachment(
            contact=contact,
            original_name="photo.png",
            content_type="image/png",
            size=1,
            checksum="a" * 64,
            claim_deadline=timezone.now(),
        )
        attachment.file.save("photo.png", ContentFile(b"x"), save=False)
        attachment.save()
        return attachment

    def test_their_attachments_go_with_the_message(
        self,
        tmp_path,
        settings,
        monkeypatch,
        django_capture_on_commit_callbacks,
    ):
        monkeypatch.setattr(transaction, "on_commit", deferred_on_commit)
        settings.PRIVATE_MEDIA_ROOT = str(tmp_path)
        user = UserAccountFactory()
        self._verified(user, "me@example.com")
        contact = Contact.objects.create(
            name="Me", email="me@example.com", message="See the photo"
        )
        attachment = self._attachment(contact)
        file = attachment.file
        assert file.storage.exists(file.name)

        with django_capture_on_commit_callbacks(execute=True):
            anonymise_and_delete_user(user)
            assert file.storage.exists(file.name)

        assert not ContactAttachment.objects.filter(pk=attachment.pk).exists()
        assert not file.storage.exists(file.name)

    def test_an_erasure_that_fails_later_keeps_their_files(
        self,
        tmp_path,
        settings,
        monkeypatch,
        django_capture_on_commit_callbacks,
    ):
        """The rollback brings the row back, and nothing could bring back
        its file."""
        monkeypatch.setattr(transaction, "on_commit", deferred_on_commit)
        settings.PRIVATE_MEDIA_ROOT = str(tmp_path)
        user = UserAccountFactory()
        self._verified(user, "me@example.com")
        contact = Contact.objects.create(
            name="Me", email="me@example.com", message="See the photo"
        )
        file = self._attachment(contact).file

        with (
            django_capture_on_commit_callbacks(execute=True),
            patch(
                "user.services.gdpr._delete_export_files", side_effect=OSError
            ),
            pytest.raises(OSError),
        ):
            anonymise_and_delete_user(user)

        assert ContactAttachment.objects.filter(contact=contact).exists()
        assert file.storage.exists(file.name)

    def test_an_unverified_address_erases_nothing_of_a_stranger(self):
        user = UserAccountFactory()
        self._verified(user, "me@example.com", verified=False)
        alert = self._alert(email="me@example.com")
        contact = Contact.objects.create(
            name="Someone", email="me@example.com", message="Not proven"
        )

        counts = anonymise_and_delete_user(user)

        assert counts["contact_messages"] == 0
        assert ProductAlert.objects.filter(pk=alert.pk).exists()
        assert Contact.objects.filter(pk=contact.pk).exists()

    def test_an_address_differing_in_a_non_ascii_letter_is_another(self):
        """Addresses are compared ASCII case aside and nothing more: the
        rows of an address that differs in a non-ASCII letter are another
        mailbox's, neither exported nor erased."""
        user = UserAccountFactory()
        self._verified(user, f"me@t{chr(0x131)}.example.test")
        alert = self._alert(email="me@ti.example.test")
        contact = Contact.objects.create(
            name="Other", email="me@ti.example.test", message="x"
        )
        order = OrderFactory(user=None, email="me@ti.example.test")

        exported = compile_user_data(user)
        counts = anonymise_and_delete_user(user)

        assert exported["orders"] == []
        assert exported["product_alerts"] == []
        assert exported["contact_messages"] == []
        assert counts["contact_messages"] == 0
        assert ProductAlert.objects.filter(pk=alert.pk).exists()
        assert Contact.objects.filter(pk=contact.pk).exists()
        order.refresh_from_db()
        assert order.email == "me@ti.example.test"

    def test_the_export_and_the_erasure_find_the_same_rows(self):
        user = UserAccountFactory()
        self._verified(user, "me@example.com")
        self._alert(user=user)
        self._alert(email="me@example.com")
        Contact.objects.create(name="Me", email="me@example.com", message="x")
        exported = compile_user_data(user)

        counts = anonymise_and_delete_user(user)

        assert counts["product_alerts"] == len(exported["product_alerts"])
        assert counts["contact_messages"] == len(exported["contact_messages"])
