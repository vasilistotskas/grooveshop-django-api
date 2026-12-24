"""Give Greece its English name.

``0012_seed_iso_countries`` named every country it created in Greek and
English and left existing rows alone; Greece already existed, seeded by
``0010_seed_default_country`` with a Greek name only, so every English page
and email printed «Ελλάδα». Only a missing or blank name is written: an
operator's own English name stays.
"""

from __future__ import annotations

from django.db import migrations
from django.db.models import Q


def name_greece_in_english(apps, schema_editor):
    Country = apps.get_model("country", "Country")
    CountryTranslation = apps.get_model("country", "CountryTranslation")
    db_alias = schema_editor.connection.alias
    if not Country.objects.using(db_alias).filter(alpha_2="GR").exists():
        return
    english = CountryTranslation.objects.using(db_alias).filter(
        master_id="GR", language_code="en"
    )
    CountryTranslation.objects.using(db_alias).get_or_create(
        master_id="GR",
        language_code="en",
        defaults={"name": "Greece"},
    )
    # The condition is in the UPDATE itself, so a name an operator saves
    # while the migration runs is not overwritten.
    english.filter(
        Q(name__isnull=True) | Q(name__regex=r"^\s*$")
    ).update(name="Greece")


class Migration(migrations.Migration):
    dependencies = [
        ("country", "0016_unique_upload_names"),
    ]

    operations = [
        migrations.RunPython(
            name_greece_in_english,
            migrations.RunPython.noop,
            elidable=False,
        ),
    ]
