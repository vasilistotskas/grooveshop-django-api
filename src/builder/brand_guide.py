"""Validation, persistence, history and restore for the store's brand guide.

This module is the only writer of :class:`builder.models.BrandGuide`.
Every write checks:

1. ``require_person(user)`` — an AI app may read the guide, never change
   or restore it (403 ``agent_cannot_publish``).
2. ``require_permission(user, CHANGE_PERMISSION)`` — store ADMIN and OWNER
   change it; STAFF only read it.
3. Optimistic concurrency against ``If-Match`` (409 ``revision_conflict``).
4. Full validation and normalisation before any row is touched.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone
from django.utils.translation import gettext as _
from rest_framework.exceptions import ErrorDetail, ValidationError
from rest_framework.settings import api_settings
from simple_history.utils import get_history_manager_for_model

from builder.errors import NotFoundError, RevisionConflict
from builder.models import BrandGuide, FormOfAddress
from builder.services.access import (
    require_permission,
    require_person,
    staff_summary,
)
from builder.services.drafts import NEW_DOCUMENT_REVISION
from tenant.membership import bound_tenant

VIEW_PERMISSION = "builder.view_brandguide"
CHANGE_PERMISSION = "builder.change_brandguide"

#: Character and item caps for the guide. They also bound the prompt block
#: the agent gateway renders (roughly 4,000 characters per language).
MAX_ABOUT_LENGTH = 600
MAX_TONE_LENGTH = 800
MAX_AVOID_LENGTH = 800
MAX_EXAMPLES = 5
MAX_EXAMPLE_LENGTH = 300
MAX_NEVER_TRANSLATE = 100
MAX_NEVER_TRANSLATE_LENGTH = 64

LIMITS: dict[str, int] = {
    "max_about_length": MAX_ABOUT_LENGTH,
    "max_tone_length": MAX_TONE_LENGTH,
    "max_avoid_length": MAX_AVOID_LENGTH,
    "max_examples": MAX_EXAMPLES,
    "max_example_length": MAX_EXAMPLE_LENGTH,
    "max_never_translate": MAX_NEVER_TRANSLATE,
    "max_never_translate_length": MAX_NEVER_TRANSLATE_LENGTH,
}

_TOP_LEVEL_KEYS = frozenset({"form_of_address", "never_translate", "languages"})
_LANGUAGE_KEYS = frozenset({"about", "tone", "avoid", "examples"})


def _supported_languages() -> frozenset[str]:
    return frozenset(code for code, _name in settings.LANGUAGES)


def _normalise(value: str) -> str:
    return value.replace("\r\n", "\n").replace("\r", "\n").strip()


def _storable(text: str) -> bool:
    """Whether PostgreSQL's ``jsonb`` can hold ``text``: it refuses NUL."""
    return "\x00" not in text


def _error(message: str, code: str) -> ErrorDetail:
    return ErrorDetail(message, code=code)


def _validate_never_translate(raw: Any, errors: dict[str, Any]) -> list[str]:
    if not isinstance(raw, list):
        errors["never_translate"] = [
            _error(
                _("Never-translate terms must be a list of strings."),
                "invalid_never_translate",
            )
        ]
        return []

    term_errors: list[ErrorDetail] = []
    cleaned: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, str):
            term_errors.append(
                _error(
                    _("Each never-translate term must be text."),
                    "invalid_term",
                )
            )
            continue
        term = _normalise(item)
        if not _storable(term):
            term_errors.append(
                _error(
                    _("Each never-translate term must be text."),
                    "invalid_term",
                )
            )
            continue
        if not term:
            term_errors.append(
                _error(
                    _("Never-translate terms may not be empty."),
                    "empty_term",
                )
            )
            continue
        if len(term) > MAX_NEVER_TRANSLATE_LENGTH:
            term_errors.append(
                _error(
                    _(
                        "Each never-translate term may be at most "
                        "%(limit)s characters."
                    )
                    % {"limit": MAX_NEVER_TRANSLATE_LENGTH},
                    "term_too_long",
                )
            )
            continue
        folded = term.casefold()
        if folded in seen:
            term_errors.append(
                _error(
                    _("Duplicate never-translate term."),
                    "duplicate_term",
                )
            )
            continue
        seen.add(folded)
        cleaned.append(term)

    if len(cleaned) > MAX_NEVER_TRANSLATE:
        term_errors.append(
            _error(
                _("You may list at most %(limit)s never-translate terms.")
                % {"limit": MAX_NEVER_TRANSLATE},
                "too_many_terms",
            )
        )

    if term_errors:
        errors["never_translate"] = term_errors
    return cleaned


def _validate_language_entry(
    raw: Any, *, required_tone: bool
) -> tuple[dict[str, Any], dict[str, Any]]:
    if not isinstance(raw, Mapping):
        return {}, {
            "non_field_errors": [
                _error(
                    _("Language guidance must be an object."),
                    "invalid_language_entry",
                )
            ]
        }

    entry_errors: dict[str, Any] = {}
    unknown = sorted(set(raw) - _LANGUAGE_KEYS)
    for key in unknown:
        entry_errors[key] = [_error(_("Unknown field."), "unknown_field")]

    def _check_text(name: str, max_len: int, too_long_code: str) -> str:
        val = raw.get(name, "")
        if not isinstance(val, str):
            entry_errors[name] = [
                _error(_("This field must be text."), "invalid_text")
            ]
            return ""
        text = _normalise(val)
        if not _storable(text):
            entry_errors[name] = [
                _error(_("This field must be text."), "invalid_text")
            ]
            return ""
        if len(text) > max_len:
            entry_errors[name] = [
                _error(
                    _("May be at most %(limit)s characters.")
                    % {"limit": max_len},
                    too_long_code,
                )
            ]
        return text

    about = _check_text("about", MAX_ABOUT_LENGTH, "about_too_long")
    tone = _check_text("tone", MAX_TONE_LENGTH, "tone_too_long")
    avoid = _check_text("avoid", MAX_AVOID_LENGTH, "avoid_too_long")

    if required_tone and not tone and "tone" not in entry_errors:
        entry_errors["tone"] = [
            _error(
                _("Tone is required for every language the store serves."),
                "tone_required",
            )
        ]

    raw_examples = raw.get("examples", [])
    examples: list[str] = []
    if not isinstance(raw_examples, list):
        entry_errors["examples"] = [
            _error(
                _("Examples must be a list of strings."),
                "invalid_examples",
            )
        ]
    else:
        example_errors: list[ErrorDetail] = []
        for item in raw_examples:
            if not isinstance(item, str):
                example_errors.append(
                    _error(_("Each example must be text."), "invalid_example")
                )
                continue
            text = _normalise(item)
            if not _storable(text):
                example_errors.append(
                    _error(_("Each example must be text."), "invalid_example")
                )
                continue
            if not text:
                continue
            if len(text) > MAX_EXAMPLE_LENGTH:
                example_errors.append(
                    _error(
                        _("Each example may be at most %(limit)s characters.")
                        % {"limit": MAX_EXAMPLE_LENGTH},
                        "example_too_long",
                    )
                )
                continue
            examples.append(text)
        if len(examples) > MAX_EXAMPLES:
            example_errors.append(
                _error(
                    _("You may provide at most %(limit)s examples.")
                    % {"limit": MAX_EXAMPLES},
                    "too_many_examples",
                )
            )
        if example_errors:
            entry_errors["examples"] = example_errors

    return {
        "about": about,
        "tone": tone,
        "avoid": avoid,
        "examples": examples,
    }, entry_errors


def validate_guide(
    data: Any, *, served_locales: Iterable[str] | None = None
) -> dict[str, Any]:
    """Validate and normalise a brand guide payload.

    Returns ``{form_of_address, never_translate, languages}`` ready to store,
    or raises :class:`rest_framework.exceptions.ValidationError` with stable
    codes per ``docs/error-contract.md``.
    """
    if not isinstance(data, Mapping):
        raise ValidationError(
            {"detail": _("Brand guide payload must be an object.")},
            code="invalid_payload",
        )

    errors: dict[str, Any] = {}
    unknown = sorted(set(data) - _TOP_LEVEL_KEYS)
    if unknown:
        # Under the non-field key, never the sent key: a key such as
        # ``fields`` would otherwise take the error envelope's own place.
        errors[api_settings.NON_FIELD_ERRORS_KEY] = [
            _error(
                _("Unknown field: %(name)s.") % {"name": name},
                "unknown_field",
            )
            for name in unknown
        ]

    form_of_address = data.get("form_of_address")
    if (
        not isinstance(form_of_address, str)
        or form_of_address not in FormOfAddress.values
    ):
        errors["form_of_address"] = [
            _error(
                _("Form of address must be one of: %(choices)s.")
                % {"choices": ", ".join(FormOfAddress.values)},
                "invalid_form_of_address",
            )
        ]

    never_translate = _validate_never_translate(
        data.get("never_translate", []), errors
    )

    if served_locales is None:
        tenant = bound_tenant()
        assert tenant is not None  # a brand guide is a store's
        served_locales = tenant.served_locales
    served = list(served_locales)
    served_set = set(served)
    supported = _supported_languages()

    raw_languages = data.get("languages")
    cleaned_languages: dict[str, dict[str, Any]] = {}
    if not isinstance(raw_languages, Mapping):
        errors["languages"] = [
            _error(
                _("Languages must be an object keyed by language code."),
                "invalid_languages",
            )
        ]
    else:
        language_errors: dict[str, Any] = {}
        for lang, entry in raw_languages.items():
            if not isinstance(lang, str) or lang not in supported:
                language_errors[str(lang)] = [
                    _error(
                        _("Unsupported language."),
                        "unsupported_language",
                    )
                ]
                continue
            cleaned_entry, entry_err = _validate_language_entry(
                entry, required_tone=lang in served_set
            )
            if entry_err:
                language_errors[lang] = entry_err
            else:
                cleaned_languages[lang] = cleaned_entry

        for lang in served:
            if lang not in raw_languages and lang not in language_errors:
                language_errors[lang] = {
                    "tone": [
                        _error(
                            _(
                                "Tone is required for every language the "
                                "store serves."
                            ),
                            "tone_required",
                        )
                    ]
                }

        if language_errors:
            errors["languages"] = language_errors

    if errors:
        raise ValidationError(errors)

    return {
        "form_of_address": form_of_address,
        "never_translate": never_translate,
        "languages": cleaned_languages,
    }


def _conflict(guide: BrandGuide | None) -> RevisionConflict:
    if guide is None:
        return RevisionConflict(
            _("Someone else changed the brand guide since you opened it."),
            current_revision=NEW_DOCUMENT_REVISION,
            updated_by=None,
            updated_at=timezone.now().isoformat(),
            agent=None,
        )
    return RevisionConflict(
        _("Someone else changed the brand guide since you opened it."),
        current_revision=guide.revision,
        updated_by=staff_summary(guide.updated_by_staff),
        updated_at=guide.updated_at.isoformat(),
        agent=None,
    )


def _current_revision(guide: BrandGuide | None) -> int:
    return NEW_DOCUMENT_REVISION if guide is None else guide.revision


def _write(
    user: Any,
    guide: BrandGuide | None,
    *,
    cleaned: dict[str, Any],
    reason: str,
) -> BrandGuide:
    if guide is None:
        guide = BrandGuide(
            form_of_address=cleaned["form_of_address"],
            never_translate=cleaned["never_translate"],
            languages=cleaned["languages"],
            revision=1,
            updated_by_staff=user,
        )
    else:
        guide.form_of_address = cleaned["form_of_address"]
        guide.never_translate = cleaned["never_translate"]
        guide.languages = cleaned["languages"]
        guide.revision += 1
        guide.updated_by_staff = user
    guide._history_user = user
    guide._change_reason = reason
    try:
        with transaction.atomic():
            guide.save()
    except IntegrityError:
        existing = BrandGuide.objects.select_for_update().first()
        raise _conflict(existing) from None
    return guide


def save_guide(user: Any, *, data: Any, expected_revision: int) -> BrandGuide:
    """Save the store's brand guide.

    Checks personhood, permission, revision concurrency and validation
    before writing inside a single transaction.
    """
    require_person(user)
    require_permission(user, CHANGE_PERMISSION)
    with transaction.atomic():
        guide = BrandGuide.objects.select_for_update().first()
        if _current_revision(guide) != expected_revision:
            raise _conflict(guide)
        cleaned = validate_guide(data)
        reason = _("Updated") if guide is not None else _("Created")
        return _write(user, guide, cleaned=cleaned, reason=reason)


def restore_guide(
    user: Any, *, history_id: int, expected_revision: int
) -> BrandGuide:
    """Restore the brand guide from history entry *history_id*.

    Re-validates the snapshot against today's served languages and writes a
    new revision (never rewinding the revision counter).
    """
    require_person(user)
    require_permission(user, CHANGE_PERMISSION)
    with transaction.atomic():
        guide = BrandGuide.objects.select_for_update().first()
        if _current_revision(guide) != expected_revision:
            raise _conflict(guide)
        entry = (
            get_history_manager_for_model(BrandGuide)
            .filter(history_id=history_id)
            .first()
        )
        if entry is None:
            raise NotFoundError(_("There is no such brand guide version."))
        snapshot = {
            "form_of_address": entry.form_of_address,
            "never_translate": entry.never_translate,
            "languages": entry.languages,
        }
        cleaned = validate_guide(snapshot)
        reason = _("Restored from revision %(revision)s") % {
            "revision": entry.revision
        }
        return _write(user, guide, cleaned=cleaned, reason=reason)


def serialize_guide(guide: BrandGuide | None) -> dict[str, Any]:
    """The GET / PUT response payload for the current guide (or empty rev 0)."""
    tenant = bound_tenant()
    assert tenant is not None
    served = tenant.served_locales
    if guide is None:
        return {
            "revision": NEW_DOCUMENT_REVISION,
            "form_of_address": FormOfAddress.FORMAL,
            "never_translate": [],
            "languages": {},
            "served_languages": served,
            "limits": dict(LIMITS),
            "updated_at": None,
            "updated_by": None,
        }
    return {
        "revision": guide.revision,
        "form_of_address": guide.form_of_address,
        "never_translate": guide.never_translate,
        "languages": guide.languages,
        "served_languages": served,
        "limits": dict(LIMITS),
        "updated_at": guide.updated_at,
        "updated_by": staff_summary(guide.updated_by_staff),
    }


def serialize_history_snapshot(
    entry: Any, *, actor: Any = None
) -> dict[str, Any]:
    """The GET history/<id> snapshot payload in the same shape as GET guide."""
    resolved = actor if actor is not None else entry.history_user
    tenant = bound_tenant()
    assert tenant is not None
    return {
        "revision": entry.revision,
        "form_of_address": entry.form_of_address,
        "never_translate": entry.never_translate,
        "languages": entry.languages,
        "served_languages": tenant.served_locales,
        "limits": dict(LIMITS),
        "updated_at": entry.history_date,
        "updated_by": staff_summary(resolved),
    }


def serialize_chat_guide(guide: BrandGuide | None) -> dict[str, Any]:
    """The shoppers' chat payload for the agent gateway.

    Returns ``{"enabled": False}`` with nothing of the guide when ``guide``
    is ``None`` (the store setting is off or no guide is saved). Otherwise
    returns ``revision``, ``form_of_address``, ``never_translate`` and, in
    ``Tenant.served_locales`` order for each served language present in the
    guide, ``about``, ``tone`` and ``examples`` — never ``avoid``, never
    unserved languages, never staff metadata.
    """
    if guide is None:
        return {"enabled": False}
    tenant = bound_tenant()
    assert tenant is not None
    languages: dict[str, dict[str, Any]] = {}
    for lang in tenant.served_locales:
        entry = guide.languages.get(lang)
        if entry is None:
            continue
        languages[lang] = {
            "about": entry["about"],
            "tone": entry["tone"],
            "examples": list(entry["examples"]),
        }
    return {
        "enabled": True,
        "revision": guide.revision,
        "form_of_address": guide.form_of_address,
        "never_translate": list(guide.never_translate),
        "languages": languages,
    }
