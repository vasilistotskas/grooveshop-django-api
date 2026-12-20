from __future__ import annotations

from typing import Any

from django.core.exceptions import ValidationError
from django.db import models
from django.utils.translation import gettext_lazy as _
from tinymce.models import HTMLField

from core.utils.rich_text_images import record_natural_sizes
from core.utils.sanitize import (
    BUILDER_SLOT_ATTR,
    drop_empty_headings,
    empty_builder_slots,
    lost_content,
    sanitize_html,
)

# What TinyMCE's media dialog inserts for a video it cannot turn into an
# allowed player: a file URL, or a host outside EMBED_IFRAME_ORIGINS.
_EMBED_ELEMENTS = ("<iframe", "<video", "<audio", "<source", "<object")
_SLOT_MARKER_KEY = f"<div {BUILDER_SLOT_ATTR}>"


def validate_rich_text(value: Any) -> None:
    """Refuse rich text the policy would lose content from on save.

    Without this the loss was silent: the editor kept showing an
    embedded video, the save stripped it, and the storefront rendered
    an empty paragraph where it had been. Only content counts (see
    ``lost_content``); invisible paste residue is normalised instead.
    Visible content inside a ``data-builder-slot`` marker raises
    ``slot_marker_content`` rather than ``unsupported_markup``.
    """
    if not isinstance(value, str):
        return
    removed = lost_content(value)
    if not removed:
        return
    has_slot_content = _SLOT_MARKER_KEY in removed
    other = [key for key in removed if key != _SLOT_MARKER_KEY]
    errors: list[ValidationError] = []
    if other:
        errors.append(
            ValidationError(
                _(
                    "This content contains markup that cannot be published "
                    "and would be removed: %(markup)s."
                ),
                code="unsupported_markup",
                params={"markup": ", ".join(other)},
            )
        )
        if any(key.startswith(_EMBED_ELEMENTS) for key in other):
            errors.append(
                ValidationError(
                    _("Only YouTube and Vimeo videos can be embedded."),
                    code="unsupported_embed",
                )
            )
    if has_slot_content:
        errors.append(
            ValidationError(
                _(
                    "The place of the inside-the-article section must stay "
                    "empty. Move its text or images out of it."
                ),
                code="slot_marker_content",
            )
        )
    raise ValidationError(errors)


def normalise_rich_text(html: str) -> str:
    """What a save does to sanitised markup, beyond the policy itself."""
    return record_natural_sizes(drop_empty_headings(empty_builder_slots(html)))


def stored_rich_text(html: str) -> str:
    """What a save stores for ``html``: the policy applied, then
    normalised. For markup ``validate_rich_text`` accepts; the save and
    the backfill (``manage.py normalise_rich_text``) both store this."""
    return normalise_rich_text(sanitize_html(html))


class RichTextField(HTMLField):
    """An ``HTMLField`` held to the policy in ``core.utils.sanitize``.

    No write path may drop content silently:

    - ``validate_rich_text`` runs wherever validation does (the admin,
      DRF serializers) and turns any content the policy would drop into
      a form error the editor can act on (``unsupported_markup``,
      ``unsupported_embed``, and ``slot_marker_content`` for visible
      content inside a ``data-builder-slot`` marker).
    - ``pre_save`` runs ``self.run_validators(value)`` on every save,
      including the ones that never validate (a shell session, a
      management command, a seed), so field-specific validators — such
      as ``BlogPostTranslation.body``'s ``validate_blog_slot_marker`` in
      ``src/blog/validators.py`` (``slot_marker_nested``,
      ``slot_marker_repeated``, ``slot_marker_edge``) — hold on every
      write path. Only then does it store ``stored_rich_text(value)``,
      which sanitises, empties builder slot markers, drops empty
      headings and records each uploaded image's real size
      (``record_natural_sizes``). Builder rich text
      (``src/builder/validation.py``) runs ``validate_rich_text``,
      ``sanitize_html`` and ``record_natural_sizes`` without emptying
      markers.

    ``pre_save`` used to strip instead of refuse. That is how 29 embedded
    videos in 20 blog posts disappeared between 2026-08-14 and
    2026-09-27 (they are in that day's database dump and were gone by
    the later date): any later save of a translation row re-sanitised its
    body, and nothing recorded what was dropped.
    """

    default_validators = [validate_rich_text]

    def pre_save(self, model_instance: models.Model, add: bool) -> Any:
        value = getattr(model_instance, self.attname)
        if isinstance(value, str):
            try:
                self.run_validators(value)
            except ValidationError as exc:
                raise ValidationError({self.name: exc.error_list}) from exc
            value = stored_rich_text(value)
            setattr(model_instance, self.attname, value)
        return value
