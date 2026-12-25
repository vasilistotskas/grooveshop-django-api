"""What a campaign still lacks, for the person writing it: shown on its
page."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime

from django.conf import settings
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.timezone import localtime
from django.utils.translation import gettext, ngettext

from core.utils.i18n import store_language
from emails.preview import SAMPLE_RECIPIENT
from emails.recipients import Recipient
from emails.render import render
from emails.sender import own_sender
from emails.types import RenderEnv
from newsletter import daily
from newsletter.audience import Audience
from newsletter.blocks import (
    blocks_of,
    gone_pictures,
    lacking,
    products_of,
)
from newsletter.coupons import shown_coupons
from newsletter.emails import CAMPAIGN
from newsletter.mail import has_subject, has_text
from newsletter.models import NewsletterCampaign
from product.enum.stock import StockState
from product.models import Product
from tenant import legal_identity

logger = logging.getLogger(__name__)

#: Gmail cuts a message past this many bytes of HTML and hides the rest,
#: the unsubscribe link with it.
CLIPPED_AT_BYTES = 102 * 1024


def _language_name(code: str) -> str:
    return str(dict(settings.LANGUAGES).get(code, code))


def missing_in(campaign: NewsletterCampaign, language: str) -> list[str]:
    """What is not written in *language*, for a person to read."""
    missing = [] if has_subject(campaign, language) else [gettext("subject")]
    if not campaign.content["blocks"]:
        missing.append(gettext("message"))
    return missing + [
        gettext("block %(position)d (%(title)s)")
        % {"position": position, "title": block.type.title}
        for position, block in lacking(campaign.content, language)
    ]


def _missing_main_text(campaign: NewsletterCampaign) -> list[str]:
    default = store_language()
    if has_text(campaign, default):
        return []
    return [
        gettext(
            "The campaign is not written in %(language)s, the store's main "
            "language: %(missing)s."
        )
        % {
            "language": _language_name(default),
            "missing": ", ".join(missing_in(campaign, default)),
        }
    ]


def _missing_translations(
    campaign: NewsletterCampaign, readers: Mapping[str, int]
) -> list[str]:
    """The languages *readers* read that the campaign is not written in:
    they get the store's main one."""
    default = store_language()
    problems = []
    for language, count in sorted(readers.items()):
        if language != default and not has_text(campaign, language):
            problems.append(
                ngettext(
                    "%(count)d subscriber reads %(language)s, in which "
                    "something is missing (%(missing)s): they get it in "
                    "%(main)s.",
                    "%(count)d subscribers read %(language)s, in which "
                    "something is missing (%(missing)s): they get it in "
                    "%(main)s.",
                    count,
                )
                % {
                    "count": count,
                    "language": _language_name(language),
                    "main": _language_name(default),
                    "missing": ", ".join(missing_in(campaign, language)),
                }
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


def _nobody_meets(audience: Audience) -> list[str]:
    """What is wrong with the conditions the campaign's readers are chosen
    by."""
    if audience.lacks_category:
        return [
            gettext(
                "The campaign is for whoever bought from a category that was "
                "deleted. Choose another category, or none."
            )
        ]
    if not audience.topic_count or not audience.conditions:
        return []
    problems = [
        gettext("Nobody on the topic meets this condition: %(condition)s.")
        % {"condition": condition.words}
        for condition in audience.conditions
        if not condition.count
    ]
    if not problems and not audience.readers:
        problems.append(
            gettext("Nobody on the topic meets all the conditions together.")
        )
    return problems


def _empty_blocks(campaign: NewsletterCampaign) -> list[str]:
    """The blocks whose picture, link, products or coupon is not chosen, or
    whose picture is no longer there."""
    return [
        gettext(
            "Block %(position)d (%(title)s) is empty. Fill it in, or remove it."
        )
        % {"position": position, "title": block.type.title}
        for position, block in enumerate(blocks_of(campaign.content), start=1)
        if block.is_empty
    ] + [
        gettext(
            "The picture of block %(position)d is gone from the store's "
            "files. Upload it again."
        )
        % {"position": position}
        for position in gone_pictures(campaign.content)
    ]


def _coupon_problems(
    campaign: NewsletterCampaign, count: int, starts: datetime
) -> list[str]:
    """The coupons that cannot be used from *starts* until the last of *count*
    mails has gone out."""
    problems = []
    ends = daily.last_batch_at(count, starts)
    for position, coupon in shown_coupons(campaign.content):
        if coupon is None:
            problems.append(
                gettext(
                    "The coupon of block %(position)d is switched off, used "
                    "up or not public. Choose another one."
                )
                % {"position": position}
            )
        elif not coupon.holds(starts, ends):
            problems.append(
                gettext(
                    "The coupon of block %(position)d cannot be used on every "
                    "day the campaign goes out (%(from)s to %(to)s). Change "
                    "its dates, or choose another one."
                )
                % {
                    "position": position,
                    "from": date_format(localtime(starts)),
                    "to": date_format(localtime(ends)),
                }
            )
    return problems


def _product_warnings(campaign: NewsletterCampaign) -> list[str]:
    """The chosen products a reader would not get, or could not buy."""
    warnings = []
    chosen = products_of(campaign.content)
    found = Product.objects.with_translations().in_bulk(chosen)
    for product in (found[pk] for pk in chosen if pk in found):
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


def readiness(campaign: NewsletterCampaign, audience: Audience) -> Readiness:
    """What the campaign, which would go to *audience* now or at the time it
    is scheduled for, lacks, in the language of the person reading."""
    now = timezone.now()
    return Readiness(
        blockers=blockers_of(
            campaign,
            audience,
            starts=max(campaign.scheduled_for or now, now),
        ),
        warnings=warnings_of(campaign, audience.languages()),
    )


def warnings_of(
    campaign: NewsletterCampaign, readers: Mapping[str, int]
) -> list[str]:
    """``Readiness.warnings``, for its *readers* by language
    (``audience.Audience.languages``)."""
    return _missing_translations(campaign, readers) + _product_warnings(
        campaign
    )


def blockers_of(
    campaign: NewsletterCampaign, audience: Audience, *, starts: datetime
) -> list[str]:
    """``Readiness.blockers`` of a campaign that starts at *starts*."""
    found = _missing_main_text(campaign)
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
    return [
        *found,
        *_empty_blocks(campaign),
        *_coupon_problems(campaign, len(audience.readers), starts),
        *_nobody_meets(audience),
        *_too_long(campaign),
    ]
