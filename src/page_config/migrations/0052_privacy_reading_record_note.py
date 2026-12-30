"""Correct the daily reading box's note in the privacy policy (revision 18).

The section the box marks stays while the store keeps reading records, also
with the reward off (grooveshop-django-api#1538), and the note said it went
with the reward. Shoppers never read the note, so the served text and its
version are the same before and after: the page's "last updated" date stays
and no cache is purged. Freeze both notes here and take revision 17 from
0051 so future seed changes cannot affect this step.
Lock the page before its translations and replace only the platform text.
An edited translation keeps the page pending for review. A reverse cannot
tell a migrated page from one the merchant updated, so it leaves both alone.
"""

from __future__ import annotations

import importlib

from django.db import migrations
from django_tenants.utils import get_public_schema_name

from core.utils.sanitize import sanitize_html

_SERVER_LOGS = importlib.import_module(
    "page_config.migrations.0032_privacy_server_logs_section"
)

REVISION = 18
SLUG = "privacy"

#: The platform's privacy policy at revision 17, by language.
PREVIOUS: dict[str, str] = importlib.import_module(
    "page_config.migrations.0051_privacy_reading_streak"
).CURRENT

_PREVIOUS_NOTE: dict[str, str] = {
    "el": '<div id="reading-streak"><p>Όσο το κατάστημα δίνει πόντους για καθημερινή ανάγνωση, στη θέση αυτού του πλαισίου εμφανίζεται αυτόματα η ενότητα που εξηγεί ποια στοιχεία κρατάμε και πότε εμφανίζεται το Badge στα σχόλια. Όσο δεν δίνει πόντους για ανάγνωση, δεν εμφανίζεται τίποτα. Μην το αφαιρέσετε.</p></div>',
    "en": '<div id="reading-streak"><p>While the store awards points for daily reading, this box automatically shows a section explaining what we keep and when the badge appears beside comments. When the reward is off, nothing appears. Do not remove this box.</p></div>',
}
_NOTE: dict[str, str] = {
    "el": '<div id="reading-streak"><p>Όσο το κατάστημα δίνει πόντους για καθημερινή ανάγνωση ή κρατά ακόμη καταγραφές ανάγνωσης, στη θέση αυτού του πλαισίου εμφανίζεται αυτόματα η ενότητα που εξηγεί ποια στοιχεία κρατάμε, για πόσο και πότε εμφανίζεται το Badge στα σχόλια. Διαφορετικά δεν εμφανίζεται τίποτα. Μην το αφαιρέσετε.</p></div>',
    "en": '<div id="reading-streak"><p>While the store awards points for daily reading, or still keeps reading records, this box automatically shows a section explaining what we keep, for how long and when the badge appears beside comments. Otherwise nothing appears. Do not remove this box.</p></div>',
}

CURRENT: dict[str, str] = {
    language: PREVIOUS[language].replace(_PREVIOUS_NOTE[language], note)
    for language, note in _NOTE.items()
}


def _same(stored: str, platform: str) -> bool:
    return sanitize_html(stored).strip() == sanitize_html(platform).strip()


def correct_reading_note(apps, schema_editor):
    connection = schema_editor.connection
    schema_name = connection.schema_name
    if not schema_name or schema_name == get_public_schema_name():
        return

    ContentPage = apps.get_model("page_config", "ContentPage")
    ContentPageTranslation = apps.get_model(
        "page_config", "ContentPageTranslation"
    )
    # The serving release's admin may be saving the page. The page first, as
    # the admin writes it: a save that adds a language has its row too.
    page = ContentPage.objects.select_for_update().filter(slug=SLUG).first()
    if page is None or (page.legal_text_revision or 0) >= REVISION:
        return

    site_host, store_name = _SERVER_LOGS._tenant_identity(
        connection, schema_name
    )
    fallback_host, fallback_name = _SERVER_LOGS._fallback_identity()
    identities = {
        (host, name)
        for host in (site_host, fallback_host)
        for name in (store_name, fallback_name)
    }
    render = _SERVER_LOGS._render
    platform_owned = merchant_owned = False

    for translation in ContentPageTranslation.objects.select_for_update().filter(
        master=page
    ):
        body = (translation.body or "").strip()
        if not body:
            continue
        current = CURRENT.get(translation.language_code)
        if current is None:
            merchant_owned = True
        elif any(
            _same(body, render(current, host, name))
            for host, name in identities
        ):
            platform_owned = True
        else:
            previous = PREVIOUS[translation.language_code]
            written_for = next(
                (
                    identity
                    for identity in identities
                    if _same(body, render(previous, *identity))
                ),
                None,
            )
            if written_for is None:
                merchant_owned = True
                continue
            # The identity it names stays: this step changes the note alone.
            translation.body = render(current, *written_for)
            translation.save(update_fields=["body"])
            platform_owned = True

    if platform_owned and not merchant_owned:
        page.legal_text_revision = REVISION
        page.save(update_fields=["legal_text_revision"])


class Migration(migrations.Migration):
    dependencies = [
        ("page_config", "0051_privacy_reading_streak"),
    ]

    operations = [
        migrations.RunPython(correct_reading_note, migrations.RunPython.noop),
    ]
