"""Add the daily reading marker to platform privacy policies (revision 17).

The serving release already expands the marker. Freeze the notes here and
take revision 16 from 0050 so future seed changes cannot affect this step.
Lock the page before its translations and replace only the platform text.
An edited translation keeps the page pending for review. A reverse cannot
tell a migrated page from one the merchant updated, so it leaves both alone.
"""

from __future__ import annotations

import importlib

from django.apps import apps as live_apps
from django.db import migrations
from django_tenants.utils import get_public_schema_name

from core.cache.invalidation import mark_model_stale
from core.utils.sanitize import sanitize_html

_SERVER_LOGS = importlib.import_module(
    "page_config.migrations.0032_privacy_server_logs_section"
)

REVISION = 17
SLUG = "privacy"

#: The platform's privacy policy at revision 16, by language.
PREVIOUS: dict[str, str] = importlib.import_module(
    "page_config.migrations.0050_privacy_page_forms"
).CURRENT

_ADDED: dict[str, str] = {
    "el": '<div id="reading-streak"><p>Όσο το κατάστημα δίνει πόντους για καθημερινή ανάγνωση, στη θέση αυτού του πλαισίου εμφανίζεται αυτόματα η ενότητα που εξηγεί ποια στοιχεία κρατάμε και πότε εμφανίζεται το Badge στα σχόλια. Όσο δεν δίνει πόντους για ανάγνωση, δεν εμφανίζεται τίποτα. Μην το αφαιρέσετε.</p></div>',
    "en": '<div id="reading-streak"><p>While the store awards points for daily reading, this box automatically shows a section explaining what we keep and when the badge appears beside comments. When the reward is off, nothing appears. Do not remove this box.</p></div>',
}
_BEFORE = '<section id="newsletter-choice">'

# No extra newline: when the block is empty the checkout hash stays the same.
CURRENT: dict[str, str] = {
    language: PREVIOUS[language].replace(_BEFORE, f"{added}{_BEFORE}")
    for language, added in _ADDED.items()
}


def _same(stored: str, platform: str) -> bool:
    return sanitize_html(stored).strip() == sanitize_html(platform).strip()


def add_reading_streak(apps, schema_editor):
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
    platform_owned = merchant_owned = rewritten = False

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
        elif any(
            _same(
                body,
                render(PREVIOUS[translation.language_code], host, name),
            )
            for host, name in identities
        ):
            translation.body = render(current, site_host, store_name)
            translation.save(update_fields=["body"])
            platform_owned = rewritten = True
        else:
            merchant_owned = True

    update_fields = []
    if platform_owned and not merchant_owned:
        page.legal_text_revision = REVISION
        update_fields.append("legal_text_revision")
    if rewritten:
        # The document changed, so its "last updated" date must too.
        update_fields.append("updated_at")
    if not update_fields:
        return
    page.save(update_fields=update_fields)
    # Saved through the historical models, which no cache receiver hears:
    # without this the storefront keeps serving the previous text until its
    # caches expire, while checkout already records the new version.
    mark_model_stale(live_apps.get_model("page_config", "ContentPage"))


class Migration(migrations.Migration):
    dependencies = [
        ("page_config", "0050_privacy_page_forms"),
    ]

    operations = [
        migrations.RunPython(add_reading_streak, migrations.RunPython.noop),
    ]
