"""What a campaign's body may hold beyond the rich-text policy: it is read in
a mail program, not in a browser."""

from __future__ import annotations

from html.parser import HTMLParser

from django.core.exceptions import ValidationError
from django.utils.translation import gettext_lazy as _

#: Elements no mail program plays.
_PLAYERS = frozenset({"audio", "embed", "iframe", "object", "video"})


class _Body(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.plays = False
        self.unnamed_image = False

    def handle_starttag(self, tag, attrs):
        if tag in _PLAYERS:
            self.plays = True
        elif tag == "img" and not (dict(attrs).get("alt") or "").strip():
            self.unnamed_image = True

    handle_startendtag = handle_starttag


def validate_campaign_body(value: str) -> None:
    """Refuse an embedded player, and an image with no alternative text (a
    mail program that blocks images then shows nothing in its place)."""
    body = _Body()
    body.feed(value or "")
    body.close()
    errors = []
    if body.plays:
        errors.append(
            ValidationError(
                _(
                    "An email cannot play an embedded video or sound. Add a "
                    "link to it instead."
                ),
                code="campaign_embed",
            )
        )
    if body.unnamed_image:
        errors.append(
            ValidationError(
                _("Every image needs alternative text."),
                code="campaign_image_alt",
            )
        )
    if errors:
        raise ValidationError(errors)
