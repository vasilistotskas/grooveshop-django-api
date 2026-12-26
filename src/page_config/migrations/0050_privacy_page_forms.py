"""Bring every privacy policy still on the platform's text to revision 16.

It adds a section on the forms of the store's pages
(grooveshop-storefront-ui-node-nuxt#897): what is kept of an answer, on which
legal basis and for how long. It ships in the release that keeps the first
answers, and before the storefront's that lets a store make a form, so the text
is there before a visitor can send one.

The rule 0032, 0042, 0043 and 0045 to 0049 follow: a merchant's text is never
rewritten. A translation is replaced only when it is the platform's revision 15
text in its language, as rendered for this tenant under any identity the seed
or the admin may have used, compared on the sanitised form of both sides. Any
other translation is the merchant's. The page and its translations are locked
before they are read, so an edit saved meanwhile is the text compared, never
one written over.

A page is stamped 16 only when the platform owns every non-empty translation
of it. Any other page keeps its revision, and the admin shows its merchant the
section to add until they mark the update reviewed.

The previous texts are 0049's, which never change; the new section is copied
here, so this migration does not follow ``legal_texts`` as it changes. Runs
once per tenant schema; idempotent, since a stamped page is skipped and a
rewritten body no longer matches the previous text. The reverse is a no-op,
as 0049's: a rewritten page cannot be told from one a merchant brought to the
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

REVISION = 16
SLUG = "privacy"

#: The platform's privacy policy at revision 15, by language.
PREVIOUS: dict[str, str] = importlib.import_module(
    "page_config.migrations.0049_privacy_newsletter_choice"
).CURRENT

#: The section revision 16 adds, and the one it stands before.
_ADDED: dict[str, str] = {
    "el": "<section id=\"page-forms\"><h2>Οι φόρμες στις σελίδες του καταστήματος</h2><p>Εκτός από τη φόρμα επικοινωνίας, την εγγραφή στο newsletter και την παραγγελία, κάποιες σελίδες μπορεί να έχουν και δική τους φόρμα, για παράδειγμα για να ζητήσετε μια προσφορά. Για αυτές τις φόρμες ισχύουν τα παρακάτω. Κάθε μία γράφει για ποιον σκοπό ζητά τα στοιχεία. Δεν είστε υποχρεωμένοι να τη συμπληρώσετε· χωρίς όσα σημειώνει ως υποχρεωτικά δεν μπορεί να σταλεί.</p><p><strong>Τι κρατάμε.</strong> Τις ερωτήσεις της φόρμας και τις απαντήσεις σας, τον σκοπό που γράφει, τη σελίδα και τη γλώσσα της, πότε τη στείλατε και, αν έχετε συνδεθεί, τον λογαριασμό σας. Μαζί με τις απαντήσεις σε αυτές τις φόρμες δεν κρατάμε τη διεύθυνση IP σας ούτε την ταυτότητα του προγράμματος περιήγησής σας. Οι απαντήσεις μπορεί να σταλούν και με email στο κατάστημα.</p><p><strong>Νομική βάση.</strong> Η εκτέλεση της σύμβασης, ή τα μέτρα που ζητάτε πριν από αυτήν, όταν η φόρμα αφορά παραγγελία ή προσφορά (άρθρο 6 παρ. 1 στοιχ. β΄ ΓΚΠΔ), αλλιώς το έννομο συμφέρον μας να ανταποκριθούμε στο αίτημά σας (άρθρο 6 παρ. 1 στοιχ. στ΄ ΓΚΠΔ).</p><div id=\"form-answers\">Για πόσες ημέρες κρατιούνται οι απαντήσεις, όπως ορίζουν οι ρυθμίσεις του καταστήματος. Ο αριθμός τους συμπληρώνεται εδώ αυτόματα.</div><p>Αν το κατάστημα έλαβε και email με τις απαντήσεις, το κρατά για όσο χρειάζεται για να εξυπηρετηθεί το αίτημά σας και η τυχόν συνέχειά του.</p></section>",
    "en": "<section id=\"page-forms\"><h2>The forms on the store's pages</h2><p>Apart from the contact form, the newsletter sign-up and the order, some pages may have a form of their own, for example to ask for an offer. The following is about these forms. Each one says for what purpose it asks for your details. You do not have to fill it in; without what it marks as required it cannot be sent.</p><p><strong>What we keep.</strong> The questions of the form and your answers, the purpose it states, the page and its language, when you sent it and, if you are signed in, your account. With the answers to these forms we keep neither your IP address nor the identification of your browser. The answers may also be sent to the store by email.</p><p><strong>Legal basis.</strong> Performance of the contract, or the steps you ask for before it, when the form concerns an order or an offer (Article 6(1)(b) GDPR), otherwise our legitimate interest in responding to your request (Article 6(1)(f) GDPR).</p><div id=\"form-answers\">For how many days the answers are kept, as the store's settings say. Their number is filled in here automatically.</div><p>If the store also received an email with your answers, it keeps it for as long as needed to deal with your request and any follow-up.</p></section>",
}
_BEFORE = '<section id="required-data">'

#: The platform's privacy policy at revision 16, by language.
CURRENT: dict[str, str] = {
    language: PREVIOUS[language].replace(_BEFORE, f"{added}\n{_BEFORE}")
    for language, added in _ADDED.items()
}


def _same(stored: str, platform: str) -> bool:
    return sanitize_html(stored).strip() == sanitize_html(platform).strip()


def add_page_forms(apps, schema_editor):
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
        ("page_config", "0049_privacy_newsletter_choice"),
    ]

    operations = [
        migrations.RunPython(add_page_forms, migrations.RunPython.noop),
    ]
