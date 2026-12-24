"""Give Greece its English name.

``0012_seed_iso_countries`` named every country it created in Greek and
English and left existing rows alone; Greece already existed, seeded by
``0010_seed_default_country`` with a Greek name only, so every English page
and email printed «Ελλάδα». Only a missing or blank name is written: an
operator's own English name stays.
"""

from __future__ import annotations

from django.db import migrations


def name_greece_in_english(apps, schema_editor):
    Country = apps.get_model("country", "Country")
    CountryTranslation = apps.get_model("country", "CountryTranslation")
    db_alias = schema_editor.connection.alias
    if not Country.objects.using(db_alias).filter(alpha_2="GR").exists():
        return
    translation, created = CountryTranslation.objects.using(
        db_alias
    ).get_or_create(
        master_id="GR",
        language_code="en",
        defaults={"name": "Greece"},
    )
    if not created and not (translation.name or "").strip():
        translation.name = "Greece"
        translation.save(using=db_alias, update_fields=["name"])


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
