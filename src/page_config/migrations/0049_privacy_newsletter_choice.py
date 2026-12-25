"""Bring every privacy policy still on the platform's text to revision 15.

It adds a section that says that a newsletter may be sent to some of its
subscribers only, chosen by their language and purchases
(grooveshop-django-api#1247): on which legal basis, and how to object. It ships
in the release that adds the choice, so the text is there before a store can
make one.

The rule 0032, 0042, 0043 and 0045 to 0048 follow: a merchant's text is never
rewritten. A translation is replaced only when it is the platform's revision 14
text in its language, as rendered for this tenant under any identity the seed
or the admin may have used, compared on the sanitised form of both sides. Any
other translation is the merchant's. The page and its translations are locked
before they are read, so an edit saved meanwhile is the text compared, never
one written over.

A page is stamped 15 only when the platform owns every non-empty translation
of it. Any other page keeps its revision, and the admin shows its merchant the
section to add until they mark the update reviewed.

The previous texts are 0048's, which never change; the new section is copied
here, so this migration does not follow ``legal_texts`` as it changes. Runs
once per tenant schema; idempotent, since a stamped page is skipped and a
rewritten body no longer matches the previous text. The reverse is a no-op,
as 0048's: a rewritten page cannot be told from one a merchant brought to the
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

REVISION = 15
SLUG = "privacy"

#: The platform's privacy policy at revision 14, by language.
PREVIOUS: dict[str, str] = importlib.import_module(
    "page_config.migrations.0048_privacy_quiz_rewards"
).CURRENT

#: The section revision 15 adds, and the one it stands before.
_ADDED: dict[str, str] = {
    "el": '<section id="newsletter-choice"><h2>Επιλογή των παραληπτών ενός newsletter</h2><p>Ένα ενημερωτικό μήνυμα (newsletter) μπορεί να στέλνεται μόνο σε μέρος όσων έχουν εγγραφεί, ανάλογα με τη γλώσσα τους και με τις αγορές τους από το κατάστημα: αν έχουν αγοράσει, πότε αγόρασαν τελευταία φορά και από ποια κατηγορία προϊόντων. Έτσι λαμβάνετε λιγότερα μηνύματα που δεν σας αφορούν. Νομική βάση είναι το έννομο συμφέρον μας να απευθύνουμε κάθε μήνυμα σε όσους ενδιαφέρει (άρθρο 6 παρ. 1 στοιχ. στ΄ ΓΚΠΔ). Σε όποιον δεν έχει εγγραφεί δεν στέλνεται.</p><p><strong>Δικαίωμα εναντίωσης.</strong> Μπορείτε να αντιταχθείτε οποτεδήποτε, χωρίς να εξηγήσετε γιατί, στο να σας επιλέγουμε με βάση τις αγορές σας (άρθρο 21 παρ. 2 και 3 ΓΚΠΔ). Αν δηλώσετε, στην παραγγελία ή στη δημιουργία του λογαριασμού σας, ότι δεν θέλετε email για παρόμοια προϊόντα και προσφορές, δεν σας επιλέγουμε πια με βάση τις αγορές σας και λαμβάνετε μόνο τα ενημερωτικά μηνύματα που δεν στηρίζονται σε αυτές. Αν διαγραφείτε από τα ενημερωτικά μηνύματα, δεν λαμβάνετε κανένα. Μπορείτε επίσης να μας γράψετε στα στοιχεία επικοινωνίας του καταστήματος.</p></section>',
    "en": "<section id=\"newsletter-choice\"><h2>Choosing who receives a newsletter</h2><p>A newsletter may be sent to only some of those who subscribed, by their language and by their purchases from the store: whether they have bought, when they last bought and from which product category. This way you receive fewer messages that do not concern you. The legal basis is our legitimate interest in addressing each message to those it interests (Article 6(1)(f) GDPR). It is not sent to anyone who has not subscribed.</p><p><strong>Your right to object.</strong> You can object at any time, without saying why, to being chosen by your purchases (Article 21(2) and (3) GDPR). If you state, with an order or when you create your account, that you do not want emails about similar products and offers, we no longer choose you by your purchases and you receive only the newsletters that do not depend on them. If you unsubscribe from the newsletters, you receive none. You can also write to us at the store's contact details.</p></section>",
}
_BEFORE = '<section id="required-data">'

#: The platform's privacy policy at revision 15, by language.
CURRENT: dict[str, str] = {
    language: PREVIOUS[language].replace(_BEFORE, f"{added}\n{_BEFORE}")
    for language, added in _ADDED.items()
}


def _same(stored: str, platform: str) -> bool:
    return sanitize_html(stored).strip() == sanitize_html(platform).strip()


def add_newsletter_choice(apps, schema_editor):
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
        ("page_config", "0048_privacy_quiz_rewards"),
    ]

    operations = [
        migrations.RunPython(add_newsletter_choice, migrations.RunPython.noop),
    ]
