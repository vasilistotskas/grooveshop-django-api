from django.conf import settings
from django.contrib.auth import get_user_model
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from pay_way.enum.pay_way import PayWayEnum
from pay_way.factories import PayWayFactory
from pay_way.models import PayWay

languages = [
    lang["code"] for lang in settings.PARLER_LANGUAGES[settings.SITE_ID]
]
default_language = settings.PARLER_DEFAULT_LANGUAGE_CODE


class PayWayViewSetTestCase(APITestCase):
    def setUp(self):
        # Counts or orders every pay-way, so start without the rows
        # ``pay_way/migrations/0019_seed_default_pay_ways`` seeds.
        PayWay.objects.all().delete()

        User = get_user_model()
        # PayWay writes are ``IsPlatformSuperuser``: pay-way config is
        # platform-scoped, and ``is_staff`` on an API session is a flag
        # on a TENANT-schema customer row, not a staff grant. See
        # docs/api-staff-identity.md.
        self.staff_user = User.objects.create_user(
            email="staff@test.com",
            password="testpass123",
            is_staff=True,
            is_superuser=True,
        )
        self.pay_way = PayWayFactory(
            active=True,
            cost=10.00,
            free_threshold=100.00,
        )

    def get_pay_way_detail_url(self, pk):
        return reverse("payway-detail", args=[pk])

    def get_pay_way_list_url(self):
        return reverse("payway-list")

    def test_list(self):
        url = self.get_pay_way_list_url()
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        self.assertGreaterEqual(len(response.data["results"]), 1)

        found = False
        for item in response.data["results"]:
            if item["active"] == self.pay_way.active:
                cost = item["cost"]
                if isinstance(cost, dict):
                    self.assertAlmostEqual(
                        float(cost["amount"]),
                        float(self.pay_way.cost.amount),
                        places=2,
                    )
                    self.assertEqual(
                        cost["currency"], str(self.pay_way.cost.currency)
                    )
                else:
                    self.assertAlmostEqual(
                        float(cost), float(self.pay_way.cost.amount), places=2
                    )
                found = True
                break

        self.assertTrue(found, "Could not find the created pay_way in response")

    def test_create_valid(self):
        self.client.force_authenticate(user=self.staff_user)
        payload = {
            "active": True,
            "cost": 10.00,
            "free_threshold": 100.00,
            "key": PayWayEnum.CREDIT_CARD,
            "translations": {},
        }

        # See the note in the blog-category view tests: indexing a code
        # string yielded its first character, so this posted "e" and "d".
        for language_code in languages:
            payload["translations"][language_code] = {
                "description": "Pay by card",
            }

        url = self.get_pay_way_list_url()
        response = self.client.post(url, data=payload, format="json")

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.data["key"], PayWayEnum.CREDIT_CARD)
        self.assertEqual(
            PayWay.objects.get(pk=response.data["id"]).key,
            PayWayEnum.CREDIT_CARD,
        )

    def test_create_requires_a_key(self):
        """A row without a key renders no label on the storefront."""
        self.client.force_authenticate(user=self.staff_user)
        payload = {"active": True, "cost": 10.00, "translations": {}}

        response = self.client.post(
            self.get_pay_way_list_url(), data=payload, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("key", response.data)

    def test_create_rejects_an_unknown_key(self):
        self.client.force_authenticate(user=self.staff_user)
        payload = {
            "active": True,
            "cost": 10.00,
            "key": "NOT_A_REAL_KEY",
            "translations": {},
        }

        response = self.client.post(
            self.get_pay_way_list_url(), data=payload, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("key", response.data)

    def test_create_invalid(self):
        self.client.force_authenticate(user=self.staff_user)
        payload = {
            "active": "invalid_active",
            "cost": "invalid_cost",
            "free_threshold": "invalid_amount",
            "translations": {
                "invalid_lang_code": {
                    "name": "Translation for invalid language code",
                }
            },
        }

        url = self.get_pay_way_list_url()
        response = self.client.post(url, data=payload, format="json")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_retrieve_valid(self):
        url = self.get_pay_way_detail_url(self.pay_way.pk)
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        self.assertEqual(response.data["active"], self.pay_way.active)

        cost = response.data["cost"]
        if isinstance(cost, dict):
            self.assertAlmostEqual(
                float(cost["amount"]), float(self.pay_way.cost.amount), places=2
            )
            self.assertEqual(cost["currency"], str(self.pay_way.cost.currency))
        else:
            self.assertAlmostEqual(
                float(cost), float(self.pay_way.cost.amount), places=2
            )

        free_amount = response.data["free_threshold"]
        if isinstance(free_amount, dict):
            self.assertAlmostEqual(
                float(free_amount["amount"]),
                float(self.pay_way.free_threshold.amount),
                places=2,
            )
            self.assertEqual(
                free_amount["currency"],
                str(self.pay_way.free_threshold.currency),
            )
        else:
            self.assertAlmostEqual(
                float(free_amount),
                float(self.pay_way.free_threshold.amount),
                places=2,
            )

    def test_retrieve_serves_the_confirmation_note_beside_the_instructions(
        self,
    ):
        self.pay_way.set_current_language(default_language)
        self.pay_way.instructions = "<p>Pay on delivery.</p>"
        self.pay_way.confirmation_note = (
            "<p>The receipt comes with the parcel.</p>"
        )
        self.pay_way.save()

        response = self.client.get(self.get_pay_way_detail_url(self.pay_way.pk))

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        translation = response.data["translations"][default_language]
        self.assertEqual(translation["instructions"], "<p>Pay on delivery.</p>")
        self.assertEqual(
            translation["confirmation_note"],
            "<p>The receipt comes with the parcel.</p>",
        )

    def test_create_stores_the_confirmation_note(self):
        self.client.force_authenticate(user=self.staff_user)
        payload = {
            "active": True,
            "cost": 0,
            "key": PayWayEnum.PAY_ON_DELIVERY,
            "settlement": "courier_cash",
            "translations": {
                default_language: {
                    "confirmation_note": "<p>The receipt comes with the parcel.</p>"
                }
            },
        }

        response = self.client.post(
            self.get_pay_way_list_url(), data=payload, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        created = PayWay.objects.get(pk=response.data["id"])
        created.set_current_language(default_language)
        self.assertEqual(
            created.confirmation_note,
            "<p>The receipt comes with the parcel.</p>",
        )

    def test_retrieve_invalid(self):
        invalid_pay_way_id = 9999
        url = self.get_pay_way_detail_url(invalid_pay_way_id)
        response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_update_valid(self):
        self.client.force_authenticate(user=self.staff_user)
        payload = {
            "active": False,
            "cost": 20.00,
            "free_threshold": 200.00,
            "key": PayWayEnum.PAY_ON_STORE,
            "translations": {},
        }

        for language_code in languages:
            payload["translations"][language_code] = {
                "description": "Pay in store",
            }

        url = self.get_pay_way_detail_url(self.pay_way.pk)
        response = self.client.put(url, data=payload, format="json")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.pay_way.refresh_from_db()
        self.assertEqual(self.pay_way.key, PayWayEnum.PAY_ON_STORE)

    def test_update_invalid(self):
        self.client.force_authenticate(user=self.staff_user)
        payload = {
            "active": "invalid_active",
            "cost": "invalid_cost",
            "free_threshold": "invalid_amount",
            "translations": {
                "invalid_lang_code": {
                    "name": "Translation for invalid language code",
                }
            },
        }

        url = self.get_pay_way_detail_url(self.pay_way.pk)
        response = self.client.put(url, data=payload, format="json")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_partial_update_valid(self):
        self.client.force_authenticate(user=self.staff_user)
        payload = {
            "active": False,
            "key": PayWayEnum.PAY_ON_STORE,
            "translations": {
                default_language: {
                    "description": "Pay in store",
                }
            },
        }

        url = self.get_pay_way_detail_url(self.pay_way.pk)
        response = self.client.patch(url, data=payload, format="json")

        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_partial_update_invalid(self):
        self.client.force_authenticate(user=self.staff_user)
        payload = {
            "cost": "invalid_cost",
            "translations": {
                "invalid_lang_code": {
                    "name": "Translation for invalid language code",
                }
            },
        }

        url = self.get_pay_way_detail_url(self.pay_way.pk)
        response = self.client.patch(url, data=payload, format="json")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_destroy_valid(self):
        self.client.force_authenticate(user=self.staff_user)
        url = self.get_pay_way_detail_url(self.pay_way.pk)
        response = self.client.delete(url)

        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(PayWay.objects.filter(pk=self.pay_way.pk).exists())

    def test_destroy_invalid(self):
        self.client.force_authenticate(user=self.staff_user)
        invalid_pay_way_id = 9999
        url = self.get_pay_way_detail_url(invalid_pay_way_id)
        response = self.client.delete(url)

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
