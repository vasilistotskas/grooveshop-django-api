"""Bring every terms-of-use page still on the platform's text to revision 13.

The section on the legal guarantee says how long it lasts, at least two
years, and what may be shorter for second-hand goods
(grooveshop-django-api#1302): the seller reminds the shopper of it before the
order (art. 6(1)(l) of Directive 2011/83/EU).

The rule 0032, 0042, 0043, 0045 and 0046 follow: a merchant's text is never
rewritten. A translation is replaced only when it is the platform's revision
12 text in its language, as rendered for this tenant under any identity the
seed or the admin may have used, compared on the sanitised form of both
sides. Any other translation is the merchant's. The page and its
translations are locked before they are read, so an edit saved meanwhile is
the text compared, never one written over.

A page is stamped 13 only when the platform owns every non-empty translation
of it. Any other page keeps its revision, and the admin shows its merchant
what to change until they mark the update reviewed.

The previous texts are 0046's, which never change; the new paragraph is
copied here, so this migration does not follow ``legal_texts`` as it changes.
Runs once per tenant schema; idempotent, since a stamped page is skipped and
a rewritten body no longer matches the previous text. The reverse is a no-op,
as 0046's: a rewritten page cannot be told from one a merchant brought to the
new text themselves.
"""

from __future__ import annotations

import importlib

from django.apps import apps as live_apps
from django.conf import settings
from django.db import migrations

from core.cache.invalidation import mark_model_stale
from core.utils.sanitize import sanitize_html

_SERVER_LOGS = importlib.import_module(
    "page_config.migrations.0032_privacy_server_logs_section"
)

REVISION = 13
SLUG = "terms"

#: The platform's terms of use at revision 12, by language.
PREVIOUS: dict[str, str] = importlib.import_module(
    "page_config.migrations.0046_terms_youtube_videos"
).CURRENT

#: The paragraph of the guarantee section, before and after.
_REPLACED: dict[str, tuple[str, str]] = {
    "el": (
        "<p>Για όλα τα προϊόντα ισχύει η ευθύνη του πωλητή για έλλειψη συμμόρφωσης που προβλέπει ο νόμος. Τυχόν εμπορική εγγύηση του κατασκευαστή ή του πωλητή ισχύει επιπλέον αυτής και δεν την περιορίζει.</p>",
        "<p>Για όλα τα προϊόντα ισχύει η νόμιμη εγγύηση συμμόρφωσης: ο πωλητής ευθύνεται για κάθε έλλειψη συμμόρφωσης που υπάρχει κατά την παράδοση και εμφανίζεται μέσα σε τουλάχιστον δύο χρόνια από αυτήν. Για τα μεταχειρισμένα προϊόντα μπορεί να προβλέπεται συντομότερη προθεσμία, όχι όμως μικρότερη του ενός έτους. Τυχόν εμπορική εγγύηση του κατασκευαστή ή του πωλητή ισχύει επιπλέον αυτής και δεν την περιορίζει.</p>",
    ),
    "en": (
        "<p>The seller's liability for a lack of conformity that the law provides applies to every product. Any commercial guarantee of the manufacturer or the seller applies in addition to it and does not limit it.</p>",
        "<p>The legal guarantee of conformity applies to every product: the seller is liable for any lack of conformity that exists at delivery and shows within at least two years of it. For second-hand goods a shorter period may apply, but not less than one year. Any commercial guarantee of the manufacturer or the seller applies in addition to it and does not limit it.</p>",
    ),
}

#: The platform's terms of use at revision 13, by language.
CURRENT: dict[str, str] = {
    language: PREVIOUS[language].replace(old, new)
    for language, (old, new) in _REPLACED.items()
}


def _same(stored: str, platform: str) -> bool:
    return sanitize_html(stored).strip() == sanitize_html(platform).strip()


def state_guarantee_period(apps, schema_editor):
    connection = schema_editor.connection
    schema_name = getattr(connection, "schema_name", "")
    if not schema_name or schema_name == getattr(
        settings, "PUBLIC_SCHEMA_NAME", "public"
    ):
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
        ("page_config", "0046_terms_youtube_videos"),
    ]

    operations = [
        migrations.RunPython(state_guarantee_period, migrations.RunPython.noop),
    ]
