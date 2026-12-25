"""Transactional ingest for ``PUT /api/v1/internal/releases/sync``.

The deployment recorder sends the full desired state of releases and What's
New entries live in an environment. Every entry is validated against the
generated JSON Schema (``releases.schema.build_entry_schema``) BEFORE any
write; the first invalid entry aborts the batch with 422 and changes nothing.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from django.conf import settings
from django.db import transaction
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.utils import timezone
from jsonschema import Draft202012Validator

from core.utils.translations import parler_options
from releases.enum import Environment, Service
from releases.environment import expected_sync_environment
from releases.models import Release, WhatsNewEntry
from releases.schema import build_entry_schema

INTERNAL_RELEASES_SYNC_PATH = "/api/v1/internal/releases/sync"

_VALID_ENVIRONMENTS = frozenset(Environment.values)
_VALID_SERVICES = frozenset(Service.values)
_TAG_MAX_LENGTH = 64
_ENTRY_ID_MAX_LENGTH = 160


@dataclass(frozen=True)
class SyncValidationError(Exception):
    """First validation failure in a sync batch."""

    detail: str
    entry: str | None = None

    def as_response(self) -> JsonResponse:
        return JsonResponse(
            {
                "detail": self.detail,
                "code": "invalid_entry",
                "entry": self.entry,
            },
            status=422,
        )


def _validate_environment(payload: dict[str, Any]) -> str:
    env = payload.get("environment")
    if not isinstance(env, str) or env not in _VALID_ENVIRONMENTS:
        raise SyncValidationError(
            detail="environment must be 'production' or 'staging'."
        )
    expected = expected_sync_environment()
    if expected is not None and env != expected:
        raise SyncValidationError(
            detail=(
                f"environment '{env}' does not match this server's "
                f"environment '{expected.value}'."
            )
        )
    return env


def _validate_services(
    payload: dict[str, Any],
) -> dict[str, tuple[str, str]]:
    raw_services = payload.get("services")
    if not isinstance(raw_services, dict):
        raise SyncValidationError(detail="services must be an object.")

    validated: dict[str, tuple[str, str]] = {}
    for service, info in raw_services.items():
        if not isinstance(service, str) or service not in _VALID_SERVICES:
            raise SyncValidationError(detail=f"Unknown service '{service}'.")
        if not isinstance(info, dict):
            raise SyncValidationError(
                detail=f"Service '{service}' payload must be an object."
            )
        tag = info.get("tag")
        if (
            not isinstance(tag, str)
            or not tag.strip()
            or len(tag) > _TAG_MAX_LENGTH
        ):
            raise SyncValidationError(
                detail=(
                    f"Service '{service}' tag must be a non-empty string "
                    f"of at most {_TAG_MAX_LENGTH} characters."
                )
            )
        notes = info.get("notes", "")
        if not isinstance(notes, str):
            raise SyncValidationError(
                detail=f"Service '{service}' notes must be a string."
            )
        validated[service] = (tag, notes)
    return validated


def _validate_entries(
    payload: dict[str, Any],
    services: dict[str, tuple[str, str]],
) -> list[dict[str, Any]]:
    raw_entries = payload.get("entries")
    if not isinstance(raw_entries, list):
        raise SyncValidationError(detail="entries must be a list.")

    validator = Draft202012Validator(build_entry_schema())
    seen_ids: set[str] = set()
    validated: list[dict[str, Any]] = []

    for index, item in enumerate(raw_entries):
        if not isinstance(item, dict):
            raise SyncValidationError(
                detail=f"Entry at index {index} must be an object."
            )
        entry_id = item.get("id")
        if (
            not isinstance(entry_id, str)
            or not entry_id.strip()
            or len(entry_id) > _ENTRY_ID_MAX_LENGTH
        ):
            raise SyncValidationError(
                detail=(
                    f"Entry at index {index} must have a non-empty string "
                    f"id of at most {_ENTRY_ID_MAX_LENGTH} characters."
                ),
                entry=entry_id if isinstance(entry_id, str) else None,
            )
        if entry_id in seen_ids:
            raise SyncValidationError(
                detail=f"Duplicate entry id '{entry_id}' in batch.",
                entry=entry_id,
            )
        seen_ids.add(entry_id)

        service = item.get("release")
        if not isinstance(service, str) or service not in services:
            raise SyncValidationError(
                detail=(
                    f"Entry '{entry_id}' references release '{service}' "
                    "which is not present in services."
                ),
                entry=entry_id,
            )
        prefix = f"{service}/"
        if not entry_id.startswith(prefix) or len(entry_id) <= len(prefix):
            raise SyncValidationError(
                detail=(
                    f"Entry id '{entry_id}' must have the form "
                    f"'{service}/<slug>'."
                ),
                entry=entry_id,
            )

        entry_doc = {
            key: value
            for key, value in item.items()
            if key not in ("id", "release")
        }
        error = next(iter(validator.iter_errors(entry_doc)), None)
        if error is not None:
            raise SyncValidationError(detail=error.message, entry=entry_id)

        validated.append(item)

    return validated


def sync_releases_payload(payload: Any) -> None:
    """Validate and apply a full desired-state release sync in one transaction."""
    if not isinstance(payload, dict):
        raise SyncValidationError(detail="Request body must be a JSON object.")

    environment = _validate_environment(payload)
    services = _validate_services(payload)
    entries = _validate_entries(payload, services)

    now = timezone.now()
    translation_model = parler_options(WhatsNewEntry).root_model
    languages = [code for code, _label in settings.LANGUAGES]

    with transaction.atomic():
        releases_by_service: dict[str, Release] = {}
        for service, (tag, notes) in services.items():
            release_obj, created = Release.objects.get_or_create(
                environment=environment,
                service=service,
                tag=tag,
                defaults={"notes": notes, "live_since": now},
            )
            if not created and release_obj.notes != notes:
                release_obj.notes = notes
                release_obj.save(update_fields=["notes", "updated_at"])
            releases_by_service[service] = release_obj

        existing = {
            entry.entry_id: entry
            for entry in WhatsNewEntry.objects.select_for_update()
            .filter(environment=environment)
            .prefetch_related("translations")
        }
        seen_ids: set[str] = set()

        for item in entries:
            entry_id = item["id"]
            seen_ids.add(entry_id)
            feature_value = item["feature"] or ""
            guide_value = item.get("guide") or ""

            if entry_id not in existing:
                entry_obj = WhatsNewEntry.objects.create(
                    environment=environment,
                    entry_id=entry_id,
                    kind=item["kind"],
                    area=item["area"],
                    audience=item["audience"],
                    feature=feature_value,
                    guide=guide_value,
                    release=releases_by_service[item["release"]],
                    published_at=now,
                    withdrawn_at=None,
                )
            else:
                # The recorder sends the full state on every run, so most
                # entries arrive unchanged: write only what differs.
                entry_obj = existing[entry_id]
                wanted = {
                    "kind": item["kind"],
                    "area": item["area"],
                    "audience": item["audience"],
                    "feature": feature_value,
                    "guide": guide_value,
                    "withdrawn_at": None,
                }
                changed = [
                    field
                    for field, value in wanted.items()
                    if getattr(entry_obj, field) != value
                ]
                if changed:
                    for field in changed:
                        setattr(entry_obj, field, wanted[field])
                    entry_obj.save(update_fields=[*changed, "updated_at"])

            stored = {
                row.language_code: (row.title, row.body)
                for row in entry_obj.translations.all()
            }
            for lang_code in languages:
                lang_data = item[lang_code]
                text = (lang_data["title"], lang_data["body"])
                if stored.get(lang_code) == text:
                    continue
                translation_model.objects.update_or_create(
                    master=entry_obj,
                    language_code=lang_code,
                    defaults={"title": text[0], "body": text[1]},
                )

        withdrawn = [
            entry.pk
            for entry_id, entry in existing.items()
            if entry_id not in seen_ids and entry.withdrawn_at is None
        ]
        if withdrawn:
            WhatsNewEntry.objects.filter(pk__in=withdrawn).update(
                withdrawn_at=now, updated_at=now
            )


def handle_sync_request(request: HttpRequest) -> HttpResponse:
    """Parse JSON and apply ``sync_releases_payload``; 204 or 422."""
    try:
        payload = json.loads(request.body.decode("utf-8"))
    except UnicodeDecodeError, json.JSONDecodeError:
        return SyncValidationError(detail="Invalid JSON body.").as_response()

    try:
        sync_releases_payload(payload)
    except SyncValidationError as exc:
        return exc.as_response()

    return HttpResponse(status=204)
