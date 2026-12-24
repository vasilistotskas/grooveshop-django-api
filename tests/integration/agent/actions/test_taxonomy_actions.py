"""Product categories and tags, and review moderation, as an AI app asks
for them: a hidden category at once, everything shoppers would see only
once a person approves it.
"""

from __future__ import annotations

from django.utils import translation
from rest_framework import status
from rest_framework.exceptions import APIException

from agent.actions import proposals
from agent.actions.areas import REGISTRY
from agent.enum import ChangeState, Tier
from agent.models import AgentChange
from agent.proposal_page import read_proposal
from product.enum.review import ReviewStatus
from product.factories.category import ProductCategoryFactory
from product.factories.product import ProductFactory
from product.factories.review import ProductReviewFactory
from product.models.category import ProductCategory
from product.models.review import ProductReview
from tag.factories.tag import TagFactory
from tag.models.tag import Tag
from tests.utils.real_actions import RealActionsTestCase
from tests.utils.store_settings import switch_store_settings
from user.factories.account import UserAccountFactory


class TaxonomyTestCase(RealActionsTestCase):
    def setUp(self) -> None:
        super().setUp()
        switch_store_settings(
            CATALOGUE_ENABLED=True,
            CUSTOMER_ACCOUNTS_ENABLED=True,
            PRODUCT_REVIEWS_ENABLED=True,
        )

    def _assert_stale(self, change: AgentChange) -> None:
        with self.assertRaises(APIException) as raised:
            proposals.apply(change.pk, self.approver)
        self.assertEqual(raised.exception.get_codes(), "proposal_stale")
        change.refresh_from_db()
        self.assertEqual(change.state, ChangeState.PROPOSED)


def _named(category: ProductCategory, language: str = "el") -> str:
    return ProductCategory.objects.get(pk=category.pk).safe_translation_getter(
        "name", language_code=language
    )


class CatalogueTests(TaxonomyTestCase):
    def test_only_a_hidden_category_is_made_without_a_person(self) -> None:
        tiers = {action.name: action.tier for action in REGISTRY}

        self.assertEqual(
            {
                name: tiers[name]
                for name in (
                    "create_category",
                    "update_category_texts",
                    "set_category_active",
                    "create_tag",
                    "rename_tag",
                    "moderate_review",
                )
            },
            {
                "create_category": Tier.A,
                "update_category_texts": Tier.B,
                "set_category_active": Tier.B,
                "create_tag": Tier.B,
                "rename_tag": Tier.B,
                "moderate_review": Tier.B,
            },
        )


class CreateCategoryTests(TaxonomyTestCase):
    def test_it_is_hidden_and_under_its_parent(self) -> None:
        parent = ProductCategoryFactory()

        result = self._applied(
            "create_category",
            {
                "parentCategory": parent.pk,
                "translations": {
                    "el": {"name": "Φορτιστές", "description": "<p>Α</p>"},
                    "en": {"name": "Chargers"},
                },
            },
        )

        category = ProductCategory.objects.get(pk=result["id"])
        self.assertIs(category.active, False)
        self.assertEqual(category.parent, parent)
        self.assertEqual(_named(category), "Φορτιστές")
        self.assertEqual(_named(category, "en"), "Chargers")
        self.assertTrue(category.slug)
        self.assertEqual(result["parentId"], parent.pk)
        change = AgentChange.objects.get()
        self.assertEqual(change.input_ids, {"parent_category": parent.pk})

    def test_every_language_given_needs_a_name(self) -> None:
        response = self._run(
            "create_category",
            {"translations": {"el": {"name": "Α"}, "en": {"name": " "}}},
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("name", response.json()["fields"]["translations"]["en"])
        self.assertFalse(ProductCategory.objects.exists())


class CategoryChangeTests(TaxonomyTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.category = ProductCategoryFactory(active=True)

    def _rename(self) -> AgentChange:
        return self._proposal(
            "update_category_texts",
            {
                "category": self.category.pk,
                "translations": {"el": {"name": "Νέο όνομα"}},
            },
        )

    def test_texts_change_only_once_approved(self) -> None:
        before = _named(self.category)
        change = self._rename()
        self.assertEqual(_named(self.category), before)

        proposals.apply(change.pk, self.approver)

        self.assertEqual(_named(self.category), "Νέο όνομα")

    def test_texts_edited_since_are_not_overwritten(self) -> None:
        change = self._rename()
        self.category.set_current_language("el")
        self.category.name = "Από το διαχειριστικό"
        self.category.save()

        self._assert_stale(change)
        self.assertEqual(_named(self.category), "Από το διαχειριστικό")

    def test_a_text_the_change_does_not_name_stays_as_stored(self) -> None:
        """Columns saved before the normalisers read otherwise today: a
        change of the name writes the name alone."""
        stored = {
            "description": "<p>Παλιό</p><!-- kept -->",
            "footer_text": "<p>Κάτω</p><!-- kept -->",
            "seo_description": "Tea &lt;green&gt;",
        }
        rows = self.category.translations.filter(language_code="el")
        rows.update(**stored)
        change = self._rename()

        proposals.apply(change.pk, self.approver)

        self.assertEqual(
            rows.values("name", *stored).get(), {"name": "Νέο όνομα", **stored}
        )

    def test_a_language_the_category_lacks_is_added(self) -> None:
        self.category.translations.filter(language_code="en").delete()
        change = self._proposal(
            "update_category_texts",
            {
                "category": self.category.pk,
                "translations": {"en": {"name": "Chargers"}},
            },
        )
        greek = _named(self.category)

        _, _, category = proposals.apply(change.pk, self.approver)

        self.assertEqual(_named(category, "en"), "Chargers")
        self.assertEqual(_named(category), greek)

    def test_hiding_says_what_goes_with_it(self) -> None:
        child = ProductCategoryFactory(parent=self.category)
        for category in (self.category, child, child):
            ProductFactory(
                category=category,
                active=True,
                num_images=0,
                num_reviews=0,
            )
        ProductFactory(
            category=child, active=False, num_images=0, num_reviews=0
        )
        self.category.refresh_from_db()
        change = self._proposal(
            "set_category_active",
            {"category": self.category.pk, "active": False},
        )
        action = REGISTRY.get("set_category_active")

        with translation.override("en"):
            self.assertEqual(
                read_proposal(action, change.input).effects,
                [
                    "1 subcategory is hidden with it.",
                    "3 products on sale are in it or under it.",
                ],
            )
            self.assertEqual(
                read_proposal(action, change.input).rows[-1],
                ("Active", "No", "Yes"),
            )

        proposals.apply(change.pk, self.approver)

        self.category.refresh_from_db()
        self.assertIs(self.category.active, False)

    def test_showing_has_nothing_to_warn_about(self) -> None:
        hidden = ProductCategoryFactory(active=False)
        change = self._proposal(
            "set_category_active", {"category": hidden.pk, "active": True}
        )

        self.assertEqual(
            read_proposal(
                REGISTRY.get("set_category_active"), change.input
            ).effects,
            [],
        )


class TagTests(TaxonomyTestCase):
    def _labels(self, tag: Tag) -> dict[str, str]:
        return {
            row.language_code: row.label
            for row in Tag.objects.get(pk=tag.pk).translations.all()
        }

    def test_a_tag_exists_only_once_approved(self) -> None:
        change = self._proposal(
            "create_tag",
            {"translations": {"el": {"label": "Νέο"}, "en": {"label": "New"}}},
        )
        self.assertFalse(Tag.objects.exists())

        _, _, tag = proposals.apply(change.pk, self.approver)

        self.assertIs(tag.active, True)
        self.assertEqual(self._labels(tag), {"el": "Νέο", "en": "New"})

    def test_a_label_changed_since_is_not_overwritten(self) -> None:
        tag = TagFactory(active=True)
        change = self._proposal(
            "rename_tag",
            {"tag": tag.pk, "translations": {"el": {"label": "Νέο"}}},
        )
        tag.set_current_language("el")
        tag.label = "Άλλο"
        tag.save()

        self._assert_stale(change)
        self.assertEqual(self._labels(tag)["el"], "Άλλο")

    def test_renaming_keeps_the_other_language(self) -> None:
        tag = TagFactory(active=True)
        english = self._labels(tag)["en"]
        change = self._proposal(
            "rename_tag",
            {"tag": tag.pk, "translations": {"el": {"label": "Νέο"}}},
        )

        proposals.apply(change.pk, self.approver)

        self.assertEqual(self._labels(tag), {"el": "Νέο", "en": english})


class ModerateReviewTests(TaxonomyTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.review = ProductReviewFactory(
            product=ProductFactory(num_images=0, num_reviews=0),
            user=UserAccountFactory(),
            status=ReviewStatus.NEW,
            rate=4,
        )
        self.review.translations.all().delete()
        self.review.translations.create(
            language_code="el", comment="<b>Καλό</b>"
        )

    def _decide(self, decision: str) -> AgentChange:
        return self._proposal(
            "moderate_review",
            {"review": self.review.pk, "decision": decision},
        )

    def _stored(self) -> ProductReview:
        return ProductReview.objects.get(pk=self.review.pk)

    def test_an_approved_review_is_published(self) -> None:
        change = self._decide("approve")
        self.assertEqual(self._stored().status, ReviewStatus.NEW)

        proposals.apply(change.pk, self.approver)

        review = self._stored()
        self.assertEqual(review.status, ReviewStatus.TRUE)
        self.assertIs(review.is_published, True)
        self.assertIsNotNone(review.published_at)

    def test_a_rejected_review_is_hidden(self) -> None:
        proposals.apply(self._decide("reject").pk, self.approver)

        review = self._stored()
        self.assertEqual(review.status, ReviewStatus.FALSE)
        self.assertIs(review.is_published, False)

    def test_words_edited_since_are_read_again(self) -> None:
        change = self._decide("approve")
        self.review.translations.update(comment="Άλλαξε")

        self._assert_stale(change)
        self.assertEqual(self._stored().status, ReviewStatus.NEW)

    def test_a_rating_changed_since_is_read_again(self) -> None:
        change = self._decide("approve")
        ProductReview.objects.filter(pk=self.review.pk).update(rate=2)

        self._assert_stale(change)

    def test_the_person_reads_the_review_on_the_page(self) -> None:
        change = self._decide("reject")
        action = REGISTRY.get("moderate_review")

        with translation.override("en"):
            self.assertEqual(
                read_proposal(action, change.input).effects,
                [
                    "Rating: 2/5. Now: Waiting for approval.",
                    "The customer wrote: <b>Καλό</b>",
                ],
            )
            self.assertEqual(
                read_proposal(action, change.input).rows[-1],
                ("Decision", "Reject", "—"),
            )

    def test_a_store_without_reviews_offers_nothing(self) -> None:
        switch_store_settings(PRODUCT_REVIEWS_ENABLED=False)

        response = self._run(
            "moderate_review",
            {"review": self.review.pk, "decision": "approve"},
        )

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.assertFalse(AgentChange.objects.exists())
