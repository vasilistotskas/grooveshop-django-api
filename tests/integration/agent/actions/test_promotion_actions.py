"""Promotions an AI app writes: made and changed while off at once,
switched on or off only once a person approves it, and never switched on
while it lacks what it needs.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any
from unittest import mock

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone, translation
from rest_framework import status
from rest_framework.exceptions import APIException, ValidationError

from agent.actions import proposals
from agent.actions.areas import REGISTRY
from agent.enum import Tier
from agent.models import AgentChange
from agent.proposal_page import read_proposal
from product.factories.product import ProductFactory
from product.models.product import Product
from promotion.activation import problems_of
from promotion.enum import BenefitType, PromotionTrigger, TargetScope
from promotion.factories.promotion import (
    PromotionCodeFactory,
    PromotionFactory,
)
from promotion.models import Promotion, PromotionCode
from tests.utils.real_actions import RealActionsTestCase
from tests.utils.store_settings import switch_store_settings


class PromotionActionTestCase(RealActionsTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.tenant.promotions_enabled = True
        self.tenant.save()
        switch_store_settings(PROMOTIONS_ENABLED=True)

    def _create_body(self, **fields: Any) -> dict[str, Any]:
        return {
            "translations": {"el": {"name": "Χειμώνας"}},
            "trigger": "CODE",
            "benefitType": "PERCENTAGE",
            "benefitValue": 10,
            **fields,
        }

    def _draft(self, **fields: Any) -> Any:
        return PromotionFactory(is_active=False, **fields)

    def _refused(self, name: str, body: dict[str, Any]) -> dict[str, Any]:
        response = self._run(name, body)
        self.assertEqual(
            response.status_code,
            status.HTTP_400_BAD_REQUEST,
            response.content,
        )
        return response.json()["fields"]


class TierTests(PromotionActionTestCase):
    def test_only_switching_it_is_proposed(self) -> None:
        tiers = {action.name: action.tier for action in REGISTRY}

        self.assertEqual(
            (
                tiers["create_promotion"],
                tiers["update_inactive_promotion"],
                tiers["set_promotion_active"],
            ),
            (Tier.A, Tier.A, Tier.B),
        )


class CreateTests(PromotionActionTestCase):
    def test_it_is_made_switched_off_with_its_code(self) -> None:
        product = ProductFactory(num_images=0, num_reviews=0)

        result = self._applied(
            "create_promotion",
            self._create_body(
                targetScope="PRODUCTS",
                products=[product.pk],
                minSubtotal=20,
                code="winter10",
            ),
        )

        promotion = Promotion.objects.get(pk=result["id"])
        self.assertIs(promotion.is_active, False)
        self.assertEqual(list(promotion.products.all()), [product])
        self.assertEqual(promotion.min_subtotal.amount, 20)
        self.assertEqual(
            [code.code for code in promotion.codes.all()], ["WINTER10"]
        )
        self.assertEqual(problems_of(promotion), {})

    def test_a_draft_may_lack_what_switching_it_on_needs(self) -> None:
        result = self._applied(
            "create_promotion", self._create_body(targetScope="PRODUCTS")
        )

        promotion = Promotion.objects.get(pk=result["id"])
        self.assertEqual(
            sorted(problems_of(promotion)), ["products", "trigger"]
        )

    def test_the_models_own_rules_hold(self) -> None:
        fields = self._refused(
            "create_promotion", self._create_body(benefitValue=150)
        )

        self.assertIn("benefitValue", fields)
        self.assertFalse(Promotion.objects.exists())

    def test_a_taken_code_is_refused(self) -> None:
        PromotionCodeFactory(code="WINTER10")

        fields = self._refused(
            "create_promotion", self._create_body(code="Winter10")
        )

        self.assertIn("code", fields)

    def test_a_role_that_may_not_add_codes_adds_none(self) -> None:
        def holds(user: Any, permission: str) -> bool:
            return permission != "promotion.add_promotioncode"

        with mock.patch("agent.actions.promotions.role_has_permission", holds):
            response = self._run(
                "create_promotion", self._create_body(code="X10")
            )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertFalse(Promotion.objects.exists())
        self.assertFalse(PromotionCode.objects.exists())


class UpdateTests(PromotionActionTestCase):
    def test_a_switched_off_one_changes_at_once(self) -> None:
        promotion = self._draft()

        self._applied(
            "update_inactive_promotion",
            {"promotion": promotion.pk, "benefitValue": 25, "code": "new25"},
        )

        promotion.refresh_from_db()
        self.assertEqual(promotion.benefit_value, 25)
        self.assertTrue(promotion.codes.filter(code="NEW25").exists())

    def test_a_text_the_change_does_not_name_is_not_written(self) -> None:
        promotion = self._draft()
        promotion.translations.all().delete()
        row = promotion.translations.create(
            language_code="el", name="Παλιό", description=" Όροι &amp; τέλος "
        )

        with CaptureQueriesContext(connection) as queries:
            result = self._applied(
                "update_inactive_promotion",
                {
                    "promotion": promotion.pk,
                    "translations": {
                        "el": {"name": "Νέο"},
                        "en": {"name": "New"},
                    },
                },
            )

        row.refresh_from_db()
        self.assertEqual(
            (row.name, row.description), ("Νέο", " Όροι &amp; τέλος ")
        )
        written = [
            query["sql"].partition(" SET ")[2].partition(" WHERE ")[0]
            for query in queries
            if query["sql"].startswith('UPDATE "promotion_translation"')
        ]
        self.assertEqual(written, ["\"name\" = 'Νέο'"])
        self.assertEqual(result["translations"]["en"]["name"], "New")

    def test_one_that_is_on_is_refused(self) -> None:
        promotion = PromotionFactory(is_active=True)

        response = self._run(
            "update_inactive_promotion",
            {"promotion": promotion.pk, "benefitValue": 25},
        )

        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(response.json()["code"], "promotion_is_active")


class SwitchTests(PromotionActionTestCase):
    def _on(self, promotion: Promotion) -> AgentChange:
        return self._proposal(
            "set_promotion_active",
            {"promotion": promotion.pk, "active": True},
        )

    def test_it_is_on_only_once_approved(self) -> None:
        promotion = self._draft()
        PromotionCodeFactory(promotion=promotion)
        change = self._on(promotion)
        self.assertIs(Promotion.objects.get(pk=promotion.pk).is_active, False)

        proposals.apply(change.pk, self.approver)

        self.assertIs(Promotion.objects.get(pk=promotion.pk).is_active, True)

    def test_each_missing_thing_refuses_it(self) -> None:
        for fields, code_needed in (
            ({"trigger": PromotionTrigger.CODE}, False),
            (
                {
                    "trigger": PromotionTrigger.AUTOMATIC,
                    "target_scope": TargetScope.PRODUCTS,
                },
                False,
            ),
            (
                {
                    "trigger": PromotionTrigger.AUTOMATIC,
                    "target_scope": TargetScope.CATEGORIES,
                },
                False,
            ),
            (
                {
                    "trigger": PromotionTrigger.AUTOMATIC,
                    "benefit_type": BenefitType.FREE_GIFT,
                    "get_quantity": 1,
                },
                False,
            ),
        ):
            with self.subTest(fields=fields):
                promotion = self._draft(**fields)

                self._refused(
                    "set_promotion_active",
                    {"promotion": promotion.pk, "active": True},
                )
        self.assertFalse(AgentChange.objects.exists())

    def test_the_page_shows_everything_it_publishes(self) -> None:
        product = ProductFactory(num_images=0, num_reviews=0)
        result = self._applied(
            "create_promotion",
            self._create_body(
                translations={
                    "el": {
                        "name": "Χειμώνας",
                        "description": "https://evil.example/",
                    }
                },
                benefitValue=90,
                targetScope="PRODUCTS",
                products=[product.pk],
                minSubtotal=20,
                stackable=True,
                startsAt="2030-01-01T10:00:00+02:00",
                code="winter90",
            ),
        )
        change = self._on(Promotion.objects.get(pk=result["id"]))

        with translation.override("en"):
            rows = read_proposal(
                REGISTRY.get("set_promotion_active"), change.input
            ).rows[2:]
            named = f"{Product.objects.get(pk=product.pk)} ({product.pk})"

        self.assertEqual(
            {now for _label, _value, now in rows}, {"Not shown to shoppers now"}
        )
        shown = {label: value for label, value, _now in rows}
        self.assertIn("https://evil.example/", shown.pop("Greek / Description"))
        self.assertIn("20.00", shown.pop("Minimum Subtotal"))
        self.assertEqual(
            shown,
            {
                "Greek / Name": "Χειμώνας",
                "Trigger": "Coupon code",
                "Benefit Type": "Percentage off",
                "Benefit Value": "90.00",
                "Target Scope": "Specific products",
                "Get Discount Percent": "100.00",
                "Stackable": "Yes",
                "Priority": "0",
                "Starts At": "2030-01-01 10:00:00+02:00",
                "Total Usage Limit": "No limit",
                "Per-customer Usage Limit": "No limit",
                "Products": named,
                "Codes": "WINTER90",
            },
        )

    def test_what_the_app_changes_since_is_not_switched_on(self) -> None:
        product = ProductFactory(num_images=0, num_reviews=0)
        for body in (
            {"benefitValue": 95},
            {"translations": {"el": {"description": "Άλλο"}}},
            {"excludedProducts": [product.pk]},
            {"code": "extra"},
        ):
            with self.subTest(body=list(body)):
                promotion = self._draft()
                PromotionCodeFactory(promotion=promotion)
                change = self._on(promotion)

                self._applied(
                    "update_inactive_promotion",
                    {"promotion": promotion.pk, **body},
                )

                with self.assertRaises(APIException) as raised:
                    proposals.apply(change.pk, self.approver)
                self.assertEqual(raised.exception.get_codes(), "proposal_stale")
                self.assertIs(
                    Promotion.objects.get(pk=promotion.pk).is_active, False
                )

    def test_a_code_switched_off_since_refuses_the_approval(self) -> None:
        promotion = self._draft()
        code = PromotionCodeFactory(promotion=promotion)
        change = self._on(promotion)
        code.is_active = False
        code.save()

        with self.assertRaises(ValidationError):
            proposals.apply(change.pk, self.approver)

        self.assertIs(Promotion.objects.get(pk=promotion.pk).is_active, False)

    def test_switched_on_meanwhile_is_stale(self) -> None:
        promotion = self._draft()
        PromotionCodeFactory(promotion=promotion)
        change = self._on(promotion)
        Promotion.objects.filter(pk=promotion.pk).update(is_active=True)

        with self.assertRaises(APIException) as raised:
            proposals.apply(change.pk, self.approver)

        self.assertEqual(raised.exception.get_codes(), "proposal_stale")

    def test_one_already_on_says_nothing_follows(self) -> None:
        PromotionFactory(is_active=True)
        promotion = self._draft(trigger=PromotionTrigger.AUTOMATIC)
        change = self._on(promotion)
        Promotion.objects.filter(pk=promotion.pk).update(is_active=True)

        self.assertEqual(
            read_proposal(
                REGISTRY.get("set_promotion_active"), change.input
            ).effects,
            [],
        )

    def test_the_page_names_the_promotions_of_the_same_period(self) -> None:
        now = timezone.now()
        other = PromotionFactory(is_active=True)
        ended = PromotionFactory(
            is_active=True, ends_at=now - timedelta(days=1)
        )
        product = ProductFactory(num_images=0, num_reviews=0)
        promotion = self._draft(
            trigger=PromotionTrigger.AUTOMATIC,
            target_scope=TargetScope.PRODUCTS,
        )
        promotion.products.add(product)
        change = self._on(promotion)

        with translation.override("en"):
            effects = read_proposal(
                REGISTRY.get("set_promotion_active"), change.input
            ).effects
            names = [str(p) for p in Promotion.objects.filter(pk=other.pk)]

        self.assertEqual(
            effects,
            [
                "It changes the prices shoppers see.",
                f"Also switched on in this period: {names[0]}.",
            ],
        )
        self.assertNotIn(str(ended.pk), " ".join(effects[1:]))

    def _effects(self, promotion: Promotion) -> list[str]:
        change = self._on(promotion)
        with translation.override("en"):
            return read_proposal(
                REGISTRY.get("set_promotion_active"), change.input
            ).effects

    def test_only_one_that_lowers_a_price_says_so(self) -> None:
        product = ProductFactory(num_images=0, num_reviews=0)
        on_products = {"target_scope": TargetScope.PRODUCTS}
        for fields, says in (
            (on_products, True),
            ({"target_scope": TargetScope.ORDER}, True),
            (
                {
                    "target_scope": TargetScope.ORDER,
                    "benefit_type": BenefitType.FIXED_AMOUNT,
                },
                False,
            ),
            ({**on_products, "min_quantity": 2}, False),
            ({"benefit_type": BenefitType.FREE_SHIPPING}, False),
        ):
            with self.subTest(fields=fields):
                promotion = self._draft(
                    trigger=PromotionTrigger.AUTOMATIC, **fields
                )
                promotion.products.add(product)

                self.assertEqual(
                    self._effects(promotion),
                    ["It changes the prices shoppers see."] if says else [],
                )

    def test_one_that_displaces_an_order_wide_price_says_so(self) -> None:
        PromotionFactory(
            trigger=PromotionTrigger.AUTOMATIC,
            target_scope=TargetScope.ORDER,
            stackable=True,
            is_active=True,
        )
        for stackable, says in ((False, True), (True, False)):
            with self.subTest(stackable=stackable):
                promotion = self._draft(
                    trigger=PromotionTrigger.AUTOMATIC,
                    target_scope=TargetScope.PRODUCTS,
                    min_quantity=2,
                    stackable=stackable,
                )
                promotion.products.add(
                    ProductFactory(num_images=0, num_reviews=0)
                )

                self.assertEqual(
                    "It changes the prices shoppers see."
                    in self._effects(promotion),
                    says,
                )

    def test_the_page_says_a_code_is_public(self) -> None:
        public = (
            "A code of it is shown to every shopper, on the offers page and "
            "at checkout: it is not a secret."
        )
        for fields, says in (
            ({}, True),
            ({"usage_limit": 1}, False),
            ({"assigned_to_email": "one@example.com"}, False),
        ):
            with self.subTest(fields=fields):
                promotion = self._draft()
                PromotionCodeFactory(promotion=promotion, **fields)

                self.assertEqual(
                    self._effects(promotion), [public] if says else []
                )

    def test_the_offers_page_shows_the_code_as_the_page_said(self) -> None:
        result = self._applied(
            "create_promotion", self._create_body(code="VIP-SECRET")
        )
        change = self._on(Promotion.objects.get(pk=result["id"]))
        proposals.apply(change.pk, self.approver)
        self.client.credentials()

        offers = self.client.get(
            reverse("promotion:promotion-public-list")
        ).json()

        self.assertEqual([row["code"] for row in offers], ["VIP-SECRET"])

    def test_every_code_an_app_wrote_is_on_the_page(self) -> None:
        promotion = self._draft()
        wrote = [f"APP-{number}" for number in range(20)]
        for code in wrote:
            self._applied(
                "update_inactive_promotion",
                {"promotion": promotion.pk, "code": code},
            )
        body = {"promotion": promotion.pk, "code": "UNREAD"}
        fields = self._refused("update_inactive_promotion", body)
        self.assertIn("code", fields)
        # Staff make more, which must not push the app's off the page.
        PromotionCodeFactory.create_batch(3, promotion=promotion)
        self._refused("update_inactive_promotion", body)

        change = self._on(promotion)
        with translation.override("en"):
            rows = {
                label: value
                for label, value, _now in read_proposal(
                    REGISTRY.get("set_promotion_active"), change.input
                ).rows
            }

        self.assertEqual(rows["Codes"], ", ".join([*wrote, "and 3 more"]))
