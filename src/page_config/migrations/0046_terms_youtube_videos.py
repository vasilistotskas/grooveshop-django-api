"""Bring every terms-of-use page still on the platform's text to revision 12.

It adds one paragraph to the section on the use of the site
(grooveshop-django-api#1265): YouTube's developer policies (III.A.1) ask a
site that shows YouTube videos to link YouTube's Terms of Service and to say
in its own terms that whoever uses them agrees to be bound by those.

The rule 0032, 0042, 0043 and 0045 follow: a merchant's text is never
rewritten. A translation is replaced only when it is the platform's revision 2
text in its language, as rendered for this tenant under any identity the seed
or the admin may have used, compared on the sanitised form of both sides. Any
other translation is the merchant's. The page and its translations are locked
before they are read, so an edit saved meanwhile is the text compared, never
one written over.

A page is stamped 12 only when the platform owns every non-empty translation
of it. Any other page keeps its revision, and the admin shows its merchant
what to add until they mark the update reviewed.

The texts are fixed here, so this migration does not follow ``legal_texts`` as
it changes. Runs once per tenant schema; idempotent, since a stamped page is
skipped and a rewritten body no longer matches the previous text. The reverse
is a no-op, as 0045's: a rewritten page cannot be told from one a merchant
brought to the new text themselves.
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
_COMPLIANCE = importlib.import_module(
    "page_config.migrations.0042_legal_texts_compliance_review"
)

REVISION = 12
SLUG = "terms"

#: The platform's terms of use at revision 2, by language.
PREVIOUS: dict[str, str] = {
    "el": _COMPLIANCE.REWRITES[SLUG][1],
    "en": '\n<section id="seller"><h2>The seller</h2><p>{site_host} is the online store of {store_name}. The seller, with whom you conclude the contract when you place an order, is:</p><div id="store-identity"><p>This box is filled in automatically from the store\'s settings each time the page is shown. Do not remove it.</p></div></section>\n<section id="scope"><h2>Scope</h2><p>These terms govern purchases of products from the store through {site_host}. If you are a consumer, the rules that protect consumers also apply, and they prevail over any term that would be less favourable to you.</p></section>\n<section id="acceptance"><h2>How the contract is made</h2><p>Browsing the site binds you to no term. The contract of sale is made when you place your order, and by placing it you accept these terms as they stand at that moment. Once we receive the order, we send you a confirmation by email, with these terms and the model withdrawal form attached.</p></section>\n<section id="prices"><h2>Prices and payment</h2><p>Product prices include VAT. The shipping cost and any cost of the payment method are shown before you place the order and are included in the total you pay.</p></section>\n<section id="withdrawal"><h2>Right of withdrawal</h2><p>As a consumer, you have the right to withdraw from the purchase without giving any reason, within at least 14 days of receiving the products, except in the cases the law excludes, such as sealed goods that were unsealed after delivery and are not suitable for return for health protection or hygiene reasons. The period that applies to your order, the conditions of withdrawal and the model withdrawal form are sent to you with the order confirmation. You can also withdraw online, with the "Withdraw from contract here" link at the foot of every page of the store.</p></section>\n<section id="guarantee"><h2>Legal guarantee</h2><p>The seller\'s liability for a lack of conformity that the law provides applies to every product. Any commercial guarantee of the manufacturer or the seller applies in addition to it and does not limit it.</p></section>\n<section id="modifications"><h2>Changes to these terms</h2><p>We may change these terms for the future by publishing their new version on this page, with the date it was last updated. A change does not affect orders already placed: each order is governed by the terms in force when you placed it, whose text you received with its confirmation.</p></section>\n<section id="user-obligations"><h2>Use of the site</h2><p>When you use the site you must comply with the law and must not harm the site or other users, for example by attempting unauthorised access or by entering other people\'s details without the right to do so.</p></section>\n<section id="applicable-law"><h2>Applicable law</h2><p>These terms are governed by the law of the country where the seller is established, without prejudice to the mandatory consumer protection rules of the country where the consumer habitually resides (Regulation (EC) No 593/2008, Article 6). If a term is held invalid, the others remain in force.</p></section>\n<section id="jurisdiction"><h2>Resolving disputes</h2><p>For any complaint or dispute you can first contact the store, so that an amicable solution is found. You can also turn to the Hellenic Consumer Ombudsman (www.synigoroskatanaloti.gr), a body for the out-of-court resolution of consumer disputes.</p><p>As to jurisdiction, a consumer may bring proceedings against the seller either in the courts of the Member State where the seller is established or in the courts of the place where the consumer is domiciled. The seller may bring proceedings against the consumer <strong>only</strong> in the courts of the Member State where the consumer is domiciled (Regulation (EU) No 1215/2012, Articles 17 to 19).</p></section>\n',
}

#: What revision 12 adds, and the sentence it follows.
_ADDED_AFTER: dict[str, tuple[str, str]] = {
    "el": (
        'ή με την καταχώριση στοιχείων τρίτων χωρίς δικαίωμα.</p>',
        '<p>Σελίδες του ιστοτόπου μπορεί να δείχνουν βίντεο του YouTube, μέσω των υπηρεσιών YouTube API Services. Χρησιμοποιώντας τα βίντεο αυτά, συμφωνείτε ότι δεσμεύεστε από τους <a href="https://www.youtube.com/t/terms" target="_blank" rel="noopener noreferrer">Όρους Παροχής Υπηρεσιών του YouTube</a>.</p>',
    ),
    "en": (
        "by entering other people's details without the right to do so.</p>",
        '<p>Pages of the site may show YouTube videos, through YouTube API Services. By using these videos, you agree to be bound by the <a href="https://www.youtube.com/t/terms" target="_blank" rel="noopener noreferrer">YouTube Terms of Service</a>.</p>',
    ),
}

#: The platform's terms of use at revision 12, by language.
CURRENT: dict[str, str] = {
    language: PREVIOUS[language].replace(sentence, sentence + added)
    for language, (sentence, added) in _ADDED_AFTER.items()
}


def _same(stored: str, platform: str) -> bool:
    return sanitize_html(stored).strip() == sanitize_html(platform).strip()


def add_youtube_videos(apps, schema_editor):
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
        ("page_config", "0045_privacy_checkout_reminders"),
    ]

    operations = [
        migrations.RunPython(add_youtube_videos, migrations.RunPython.noop),
    ]
