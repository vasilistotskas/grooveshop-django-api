"""``country.0017`` gives Greece its English name where it has none, and
leaves a name an operator wrote.
"""

from __future__ import annotations

import importlib
from unittest.mock import patch

import pytest
from django.apps import apps
from django.db.models import QuerySet

from country.models import Country
from shipping.models import ShippingZone

MIGRATION = "country.migrations.0017_greece_english_name"

pytestmark = pytest.mark.django_db


def _run() -> None:
    class _SchemaEditor:
        class connection:
            alias = "default"

    importlib.import_module(MIGRATION).name_greece_in_english(
        apps, _SchemaEditor
    )


def _english_name(value: str | None) -> None:
    """Greece's English row holds *value*, or is absent when None."""
    translations = Country.objects.get(alpha_2="GR").translations
    translations.filter(language_code="en").delete()
    if value is not None:
        translations.create(language_code="en", name=value)


@pytest.mark.parametrize(
    ("before", "after"),
    [(None, "Greece"), ("", "Greece"), ("Hellas", "Hellas")],
    ids=["missing", "blank", "the operator's own"],
)
def test_greece_gets_an_english_name_where_it_has_none(before, after):
    _english_name(before)

    _run()

    [row] = Country.objects.get(alpha_2="GR").translations.filter(
        language_code="en"
    )
    assert row.name == after


def test_a_name_saved_while_the_migration_runs_is_kept():
    _english_name("")
    get_or_create = QuerySet.get_or_create

    def saved_by_an_operator(queryset, *args, **kwargs):
        found = get_or_create(queryset, *args, **kwargs)
        # Commits between the migration's read and its write.
        found[0].__class__.objects.filter(pk=found[0].pk).update(name="Hellas")
        return found

    with patch.object(QuerySet, "get_or_create", saved_by_an_operator):
        _run()

    [row] = Country.objects.get(alpha_2="GR").translations.filter(
        language_code="en"
    )
    assert row.name == "Hellas"


def test_a_store_without_greece_gets_nothing():
    ShippingZone.objects.all().delete()
    Country.objects.filter(alpha_2="GR").delete()

    _run()

    assert not Country.objects.filter(alpha_2="GR").exists()
