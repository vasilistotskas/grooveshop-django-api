"""``0013_drop_old_message`` checks that every campaign has its blocks document,
then drops the old message columns, the ``CampaignProduct`` table and its
content type.

Drives the real ``MigrationExecutor`` across the migration in both directions.
PostgreSQL DDL is transactional, so the ``TestCase`` transaction undoes the
schema changes and leaves the worker's database at the latest migration again.
"""

from __future__ import annotations

from typing import Protocol, runtime_checkable

import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase

from tests.utils.migrations import migrate_to


@runtime_checkable
class _ContractMigration(Protocol):
    contract_of: list[tuple[str, str]]


BEFORE = ("newsletter", "0012_old_message_out_of_state")
AFTER = ("newsletter", "0013_drop_old_message")


@pytest.fixture(autouse=True)
def store():
    """Migration tests run on the test database's ``public`` schema, not
    under a bound store tenant."""
    yield


def _settle_deferred_constraints() -> None:
    with connection.cursor() as cursor:
        cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")


def _columns(table: str) -> dict[str, tuple[str, str | None, str | None]]:
    """``table``'s columns: name -> (is_nullable, data_type, column_default)."""
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT column_name, is_nullable, data_type, column_default "
            "FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = %s",
            [table],
        )
        return {
            name: (nullable, data_type, default)
            for name, nullable, data_type, default in cursor
        }


def _table_exists(table: str) -> bool:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT EXISTS ("
            "SELECT 1 FROM information_schema.tables "
            "WHERE table_schema = current_schema() AND table_name = %s"
            ")",
            [table],
        )
        return bool(cursor.fetchone()[0])


class TestDropOldMessageContract(TestCase):
    @classmethod
    def setUpTestData(cls):
        migrate_to(BEFORE)

    def _topic(self, apps):
        Topic = apps.get_model("user", "SubscriptionTopic")
        topic, _ = Topic.objects.get_or_create(
            slug="news", defaults={"category": "NEWSLETTER", "is_active": True}
        )
        return topic

    def _campaign(
        self,
        apps,
        *,
        name: str = "Spring",
        content: dict | None = None,
        button_url: str = "",
        body: str = "",
        button_label: str = "",
        product_id: int | None = None,
    ) -> int:
        Campaign = apps.get_model("newsletter", "NewsletterCampaign")
        Translation = apps.get_model(
            "newsletter", "NewsletterCampaignTranslation"
        )
        campaign = Campaign.objects.create(
            name=name,
            topic=self._topic(apps),
            content=content if content is not None else {"blocks": []},
        )
        Translation.objects.create(
            master_id=campaign.pk,
            language_code="el",
            subject="Θέμα",
        )
        _settle_deferred_constraints()
        with connection.cursor() as cursor:
            if button_url:
                cursor.execute(
                    "UPDATE newsletter_newslettercampaign "
                    "SET button_url = %s WHERE id = %s",
                    [button_url, campaign.pk],
                )
            if body or button_label:
                cursor.execute(
                    "UPDATE newsletter_newslettercampaign_translation "
                    "SET body = %s, button_label = %s "
                    "WHERE master_id = %s AND language_code = 'el'",
                    [body, button_label, campaign.pk],
                )
            if product_id is not None:
                cursor.execute(
                    "INSERT INTO newsletter_campaignproduct "
                    "(campaign_id, product_id, sort_order) "
                    "VALUES (%s, %s, 0)",
                    [campaign.pk, product_id],
                )
        return campaign.pk

    def test_it_is_a_contract_of_the_expand_migration(self):
        executor = MigrationExecutor(connection)
        migration = executor.loader.get_migration(*AFTER)
        assert isinstance(migration, _ContractMigration)

        self.assertEqual(migration.contract_of, [BEFORE])

    def test_drops_the_old_columns_table_and_content_type_and_keeps_the_blocks(
        self,
    ):
        apps = migrate_to(BEFORE)
        ContentType = apps.get_model("contenttypes", "ContentType")
        ContentType.objects.get_or_create(
            app_label="newsletter", model="campaignproduct"
        )
        blocks = {
            "blocks": [
                {
                    "id": "part1",
                    "type": "text@1",
                    "settings": {},
                    "texts": {"el": {"body": "<p>Γεια</p>"}},
                }
            ]
        }
        # A migrated campaign still carries its old columns until this drop.
        migrated_pk = self._campaign(
            apps,
            name="Migrated",
            content=blocks,
            button_url="https://shop.example/offers",
            body="<p>Γεια</p>",
            button_label="Δείτε",
            product_id=1,
        )
        # An empty draft, and old drafts that 0011 turned into no block.
        self._campaign(apps, name="Empty draft")
        self._campaign(
            apps, name="Url only", button_url="https://shop.example/offers"
        )
        self._campaign(apps, name="Label only", button_label="Δείτε")

        self.assertTrue(_table_exists("newsletter_campaignproduct"))
        self.assertIn("button_url", _columns("newsletter_newslettercampaign"))
        self.assertIn(
            "button_url", _columns("newsletter_historicalnewslettercampaign")
        )
        translation_before = _columns(
            "newsletter_newslettercampaign_translation"
        )
        self.assertIn("body", translation_before)
        self.assertIn("button_label", translation_before)

        after_apps = migrate_to(AFTER)

        self.assertFalse(_table_exists("newsletter_campaignproduct"))
        campaign_cols = _columns("newsletter_newslettercampaign")
        self.assertNotIn("button_url", campaign_cols)
        self.assertIn("content", campaign_cols)
        self.assertNotIn(
            "button_url", _columns("newsletter_historicalnewslettercampaign")
        )
        translation_after = _columns(
            "newsletter_newslettercampaign_translation"
        )
        self.assertNotIn("body", translation_after)
        self.assertNotIn("button_label", translation_after)
        self.assertIn("subject", translation_after)

        Campaign = after_apps.get_model("newsletter", "NewsletterCampaign")
        self.assertEqual(Campaign.objects.get(pk=migrated_pk).content, blocks)
        self.assertFalse(
            after_apps.get_model("contenttypes", "ContentType")
            .objects.filter(app_label="newsletter", model="campaignproduct")
            .exists()
        )

    def test_refuses_when_a_campaign_has_old_body_and_empty_blocks(self):
        apps = migrate_to(BEFORE)
        pk = self._campaign(apps, name="Old body", body="<p>Still here</p>")

        with self.assertRaises(RuntimeError) as refused:
            migrate_to(AFTER)

        message = str(refused.exception)
        self.assertIn("1 newsletter campaign(s) without", message)
        self.assertIn(f"{pk} (Old body)", message)
        self.assertIn("Nothing was changed", message)
        self.assertTrue(_table_exists("newsletter_campaignproduct"))
        self.assertIn(
            "body", _columns("newsletter_newslettercampaign_translation")
        )

    def test_refuses_when_a_campaign_has_old_products_and_empty_blocks(self):
        apps = migrate_to(BEFORE)
        pk = self._campaign(apps, name="Old products", product_id=42)

        with self.assertRaises(RuntimeError) as refused:
            migrate_to(AFTER)

        self.assertIn(f"{pk} (Old products)", str(refused.exception))
        self.assertTrue(_table_exists("newsletter_campaignproduct"))

    def test_refuses_when_a_campaign_has_old_button_and_empty_blocks(self):
        apps = migrate_to(BEFORE)
        pk = self._campaign(
            apps,
            name="Old button",
            button_url="https://shop.example/sale",
            button_label="Δείτε",
        )

        with self.assertRaises(RuntimeError) as refused:
            migrate_to(AFTER)

        self.assertIn(f"{pk} (Old button)", str(refused.exception))
        self.assertIn("button_url", _columns("newsletter_newslettercampaign"))

    def test_refuses_when_a_campaign_has_a_malformed_document(self):
        apps = migrate_to(BEFORE)
        pk = self._campaign(apps, name="Broken json")
        with connection.cursor() as cursor:
            cursor.execute(
                "UPDATE newsletter_newslettercampaign "
                "SET content = '{}'::jsonb WHERE id = %s",
                [pk],
            )

        with self.assertRaises(RuntimeError) as refused:
            migrate_to(AFTER)

        self.assertIn(f"{pk} (Broken json)", str(refused.exception))
        self.assertTrue(_table_exists("newsletter_campaignproduct"))

    def test_reverse_restores_the_columns_and_table_as_0012_left_them(self):
        migrate_to(AFTER)
        self.assertFalse(_table_exists("newsletter_campaignproduct"))

        migrate_to(BEFORE)

        self.assertTrue(_table_exists("newsletter_campaignproduct"))
        for table in (
            "newsletter_newslettercampaign",
            "newsletter_historicalnewslettercampaign",
        ):
            nullable, data_type, default = _columns(table)["button_url"]
            self.assertEqual((nullable, data_type), ("NO", "character varying"))
            self.assertIn("''", default or "")
        translation = _columns("newsletter_newslettercampaign_translation")
        self.assertEqual(translation["body"][:2], ("NO", "text"))
        self.assertIn("''", translation["body"][2] or "")
        self.assertEqual(
            translation["button_label"][:2], ("NO", "character varying")
        )
        self.assertIn("''", translation["button_label"][2] or "")
