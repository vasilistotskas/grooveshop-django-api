"""What a campaign still lacks, for the person writing it: shown on its
page."""

from __future__ import annotations

import logging
from dataclasses import dataclass

from django.conf import settings
from django.utils.translation import gettext, ngettext

from core.utils.i18n import store_language
from emails.preview import SAMPLE_RECIPIENT
from emails.recipients import Recipient
from emails.render import render
from emails.sender import own_sender
from emails.types import RenderEnv
from newsletter.emails import CAMPAIGN
from newsletter.mail import has_text
from newsletter.models import NewsletterCampaign
from newsletter.recipients import subscriber_languages
from product.enum.stock import StockState
from tenant import legal_identity

logger = logging.getLogger(__name__)

#: Gmail cuts a message past this many bytes of HTML and hides the rest,
#: the unsubscribe link with it.
CLIPPED_AT_BYTES = 102 * 1024


def _language_name(code: str) -> str:
    return str(dict(settings.LANGUAGES).get(code, code))


def _missing_texts(campaign: NewsletterCampaign) -> list[str]:
    readers = subscriber_languages(campaign.topic)
    default = store_language()
    problems = []
    if not has_text(campaign, default):
        problems.append(
            gettext(
                "There is no subject and body in %(language)s, the store's "
                "main language."
            )
            % {"language": _language_name(default)}
        )
    for language, count in sorted(readers.items()):
        if language != default and not has_text(campaign, language):
            problems.append(
                ngettext(
                    "%(count)d subscriber reads %(language)s, and there is "
                    "no subject and body in it.",
                    "%(count)d subscribers read %(language)s, and there is "
                    "no subject and body in it.",
                    count,
                )
                % {"count": count, "language": _language_name(language)}
            )
    return problems


def _too_long(campaign: NewsletterCampaign) -> list[str]:
    problems = []
    for language, _label in settings.LANGUAGES:
        if not has_text(campaign, language):
            continue
        recipient = Recipient(SAMPLE_RECIPIENT, language)
        try:
            rendered = render(
                CAMPAIGN,
                campaign,
                RenderEnv(
                    language=language, recipient=recipient, is_preview=True
                ),
            )
        except Exception:
            # The page must stay editable, whatever in it cannot be built.
            logger.exception(
                "Campaign %s cannot be built",
                campaign.pk,
                extra={"campaign_id": campaign.pk},
            )
            problems.append(
                gettext(
                    "The message in %(language)s cannot be built. Tell us "
                    "if it stays so."
                )
                % {"language": _language_name(language)}
            )
            continue
        if len(rendered.html.encode()) > CLIPPED_AT_BYTES:
            problems.append(
                gettext(
                    "The message in %(language)s is over 102 KB: Gmail cuts "
                    "it there. Shorten the body."
                )
                % {"language": _language_name(language)}
            )
    return problems


def _product_warnings(campaign: NewsletterCampaign) -> list[str]:
    """The chosen products a reader would not get, or could not buy."""
    warnings = []
    lines = campaign.campaign_products.select_related(
        "product"
    ).prefetch_related("product__translations")
    for line in lines:
        product = line.product
        name = product.safe_translation_getter("name", any_language=True)
        if not product.is_purchasable:
            warnings.append(
                gettext(
                    "%(name)s is not for sale, so the message leaves it out."
                )
                % {"name": name or product.slug}
            )
        elif product.stock_state == StockState.OUT_OF_STOCK:
            warnings.append(
                gettext("%(name)s is sold out, and the message still shows it.")
                % {"name": name or product.slug}
            )
    return warnings


@dataclass(frozen=True, slots=True)
class Readiness:
    #: What must be put right before the campaign can go out.
    blockers: list[str]
    #: What it would go out with, worth a second look.
    warnings: list[str]


def readiness(campaign: NewsletterCampaign) -> Readiness:
    """What the campaign lacks, in the language of the person reading."""
    found = _missing_texts(campaign)
    identity = legal_identity.merchant_legal_identity()
    if missing := legal_identity.missing_disclosure_fields(identity):
        labels = ", ".join(
            str(legal_identity.IDENTITY_FIELD_LABELS[field])
            for field in missing
        )
        found.append(
            gettext(
                "The store's legal details are incomplete (%(fields)s): every "
                "newsletter must name the sender."
            )
            % {"fields": labels}
        )
    if not own_sender():
        found.append(
            gettext(
                "The store has no sending domain of its own yet. You can "
                "write and test the campaign; to send it, ask us to set up "
                "your domain."
            )
        )
    return Readiness(
        blockers=found + _too_long(campaign),
        warnings=_product_warnings(campaign),
    )
