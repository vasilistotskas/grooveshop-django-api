"""Bring every privacy policy still on the platform's text to revision 14.

It adds a section on the points for the quizzes of the store's Blog
(grooveshop-django-api#1087): what is kept, on which legal basis and for how
long. It ships in the release that adds the setting, which is off by default,
so the text is there before a store can turn the points on.

The rule 0032, 0042, 0043, 0045, 0046 and 0047 follow: a merchant's text is
never rewritten. A translation is replaced only when it is the platform's
revision 11 text in its language, as rendered for this tenant under any
identity the seed or the admin may have used, compared on the sanitised form
of both sides. Any other translation is the merchant's. The page and its
translations are locked before they are read, so an edit saved meanwhile is
the text compared, never one written over.

A page is stamped 14 only when the platform owns every non-empty translation
of it. Any other page keeps its revision, and the admin shows its merchant
the section to add until they mark the update reviewed.

The previous texts are 0045's, which never change; the new section is copied
here, so this migration does not follow ``legal_texts`` as it changes. Runs
once per tenant schema; idempotent, since a stamped page is skipped and a
rewritten body no longer matches the previous text. The reverse is a no-op,
as 0047's: a rewritten page cannot be told from one a merchant brought to the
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

REVISION = 14
SLUG = "privacy"

#: The platform's privacy policy at revision 11, by language.
PREVIOUS: dict[str, str] = importlib.import_module(
    "page_config.migrations.0045_privacy_checkout_reminders"
).CURRENT

#: The section revision 14 adds, and the one it stands before.
_ADDED: dict[str, str] = {
    "el": '<section id="quiz-rewards"><h2>Πόντοι για τα κουίζ του Blog</h2><p>Όταν το κατάστημα δίνει πόντους επιβράβευσης για τα κουίζ του Blog του, μπορείτε να κερδίσετε πόντους ολοκληρώνοντας το κουίζ ενός άρθρου ενώ είστε συνδεδεμένοι στον λογαριασμό σας, μία φορά για κάθε άρθρο. Νομική βάση είναι η εκτέλεση της σύμβασης, δηλαδή του προγράμματος επιβράβευσης στο οποίο συμμετέχετε (άρθρο 6 παρ. 1 στοιχ. β΄ ΓΚΠΔ).</p><p><strong>Τι τηρείται.</strong> Για κάθε κουίζ για το οποίο πήρατε πόντους, το κατάστημα καταγράφει το άρθρο, την ημέρα και ώρα και τους πόντους. Οι απαντήσεις σας δεν στέλνονται στο κατάστημα.</p><p><strong>Για πόσο τηρείται.</strong> Αν διαγραφεί ο λογαριασμός σας, η καταγραφή αυτή και οι πόντοι σας διαγράφονται μαζί του. Αν το κατάστημα διαγράψει το άρθρο, διαγράφεται η καταγραφή αυτή, ενώ οι πόντοι μένουν στο ιστορικό της επιβράβευσής σας.</p></section>',
    "en": '<section id="quiz-rewards"><h2>Points for Blog quizzes</h2><p>When the store gives loyalty points for the quizzes of its Blog, you can earn points by finishing the quiz of a post while signed in to your account, once for each post. The legal basis is the performance of the contract, that is of the loyalty programme you take part in (Article 6(1)(b) GDPR).</p><p><strong>What is kept.</strong> For each quiz you were given points for, the store records the post, the day and time and the points. Your answers are not sent to the store.</p><p><strong>How long it is kept.</strong> If your account is deleted, this record and your points are deleted with it. If the store deletes the post, this record is deleted, while the points stay in your loyalty history.</p></section>',
}
_BEFORE = '<section id="required-data">'

#: The platform's privacy policy at revision 14, by language.
CURRENT: dict[str, str] = {
    language: PREVIOUS[language].replace(_BEFORE, f"{added}\n{_BEFORE}")
    for language, added in _ADDED.items()
}


def _same(stored: str, platform: str) -> bool:
    return sanitize_html(stored).strip() == sanitize_html(platform).strip()


def add_quiz_rewards(apps, schema_editor):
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
        ("page_config", "0047_terms_guarantee_period"),
    ]

    operations = [
        migrations.RunPython(add_quiz_rewards, migrations.RunPython.noop),
    ]
