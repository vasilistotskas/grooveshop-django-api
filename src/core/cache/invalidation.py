"""Purge a cache surface when the data behind it changes.

Every cached surface was purge-on-demand only: ``CacheService.purge``
had exactly two callers, the admin's Cache Management page and the
``clear_cache`` command. Nothing ran on a write, so an operator editing
a row in Django admin saw no change on the storefront until the TTL ran
out — ``DEFAULT_CACHE_TTL`` is 7200s, and Nitro caches the same payload
again on top.

That is not hypothetical. A corrected PayWay description
(``viva_wallet``, 2026-09-10) kept serving the previous English
bank-transfer placeholder to a Greek storefront from two cache tiers at
once, long after the database was right.

Design notes
------------

* **Opt-in per surface** via ``CacheSurface.invalidated_by``: a surface
  names the merchant-edited models it renders. User-generated rows that
  change constantly (favourites, likes) stay out — social proof, which
  the TTL already bounds. Reviews and comments are in: nothing shows
  until a moderator approves them, and hiding one has to take effect.

* **Writes without a signal** (``bulk_create``, ``bulk_update``, a
  promotion window passing) call ``mark_surface_stale`` and join the
  same batched purge.

* **Batched across transactions, off the request.** ``CacheService.purge``
  SCANs Redis and POSTs to the Nuxt purge endpoint, and a catalogue import
  commits once per product. So a commit only records its stale surfaces in
  a per-schema Redis set and queues ONE ``invalidate_cache_surfaces_task``
  ``PURGE_DELAY_SECONDS`` later; every commit inside that window rides the
  same purge. A thousand-product import costs one purge, not a thousand,
  and a merchant's edit shows within about ten seconds — plus the edge
  purge that follows it (``core.cache.edge``).

* **Translations are separate models.** parler stores every language in
  its own row, so a receiver bound only to ``PayWay`` never fires when
  an operator edits the Greek description — which is precisely the edit
  that goes stale. Surfaces declare the translation model explicitly.

* **A shared row is every store's.** A model whose app is in
  ``SHARED_APPS`` alone (``Country``, ``Region``) has one table, which the
  platform edits in the public schema, while each store caches its own
  responses: such a write queues the purge in every schema.

* **Coalesced, and after commit.** Saving a model plus three
  translations in one transaction is one logical edit; it purges once,
  and only if the transaction actually commits. Purging inside the
  transaction would let a rolled-back edit evict a still-valid cache and
  re-populate it from uncommitted state.

* **Never fatal.** Cache invalidation failing must not fail the write
  that triggered it. ``CacheService.purge`` already isolates per-surface
  failures and logs them; this module additionally swallows anything
  that escapes, because it runs in an ``on_commit`` callback where an
  exception has no caller to handle it.

* **A failed surface is not forgotten.** A purge that Django's cache,
  the storefront or the gateway did not do may be repeated without harm, so
  the surface is purged again, without those that succeeded: it waits in a
  second set until a purge of it succeeds, and the task retries what a
  retry can fix (``run_queued_purge``).
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Iterable
from typing import Any

from django.apps import apps
from django.conf import settings
from django.core.cache import cache
from django.db import connection, transaction
from django.db.models.signals import post_delete, post_save
from django_tenants.utils import get_public_schema_name, schema_context

from core.cache.registry import expand_with_related, iter_surfaces
from core.exceptions import CacheSurfacesPurgeFailed
from tenant.celery import dispatch_on_commit

# Lazy: ``CacheService`` reaches the cache backend and the Nuxt client at
# import time, ``core.tasks`` imports this module, and ``Tenant`` is a
# model while this module is imported during app setup.
lazy from core import tasks as core_tasks
lazy from core.cache.service import CacheService
lazy from tenant.models import Tenant

logger = logging.getLogger(__name__)

# Surfaces marked stale by the current transaction, per schema. Thread-
# local because a transaction belongs to a connection, and a Celery worker
# or an ASGI thread must not coalesce into another's pending set; per
# schema because one transaction can write to two stores, and each store's
# surfaces are purged in that store.
_pending = threading.local()


def _pending_codes(schema_name: str) -> set[str]:
    """The surfaces this transaction made stale in *schema_name*."""
    by_schema = getattr(_pending, "codes", None)
    if by_schema is None:
        by_schema = {}
        _pending.codes = by_schema
    return by_schema.setdefault(schema_name, set())


def _pending_everywhere() -> set[str]:
    """The surfaces this transaction made stale in every store."""
    codes = getattr(_pending, "everywhere", None)
    if codes is None:
        codes = set()
        _pending.everywhere = codes
    return codes


#: How long commits are gathered before one purge runs.
PURGE_DELAY_SECONDS = 10

#: The first wait before failed surfaces are purged again; each later one
#: is twice as long.
PURGE_RETRY_BACKOFF_SECONDS = 15

# The keys go through the cache's ``make_key``, so they are per schema.
_PENDING_KEY = "cache-invalidate:pending"
_SCHEDULED_KEY = "cache-invalidate:scheduled"
_FAILED_KEY = "cache-invalidate:failed"


def _flush(schema_name: str) -> None:
    """Hand everything this transaction marked stale in *schema_name* to
    the batched purge.

    Runs after the commit, on whatever schema the connection is on then:
    the block that chose the store may have ended. The pending set and the
    scheduled flag are keys of the store's own cache (``make_key`` names
    the active schema), and the purge task claims them in the store, so
    they are written inside it.
    """

    codes = _pending_codes(schema_name)
    if not codes:
        return
    # Clear BEFORE queueing: a failure must not leave codes pending for
    # the next transaction on this thread to retry forever.
    ordered = sorted(codes)
    codes.clear()
    with schema_context(schema_name):
        _queue(ordered, schema_name)


def _flush_everywhere() -> None:
    """:func:`_flush` in every schema, for a row every store reads: the
    Django caches are per schema, so a purge in ``public`` alone would
    clear the storefront's copy of them and leave Django's."""
    codes = _pending_everywhere()
    if not codes:
        return
    ordered = sorted(codes)
    codes.clear()
    for schema_name in (
        get_public_schema_name(),
        *Tenant.objects.stores().values_list("schema_name", flat=True),
    ):
        with schema_context(schema_name):
            _queue(ordered, schema_name)


def _queue(ordered: list[str], schema_name: str) -> None:
    try:
        cache.add_to_set(
            _PENDING_KEY,
            ordered,
            timeout=settings.DEFERRED_WORK_SET_TTL_SECONDS,
        )
        # The flag outlives the delay so a slow worker is not raced by a
        # second task; it is cleared the moment the task starts.
        if cache.add(_SCHEDULED_KEY, True, timeout=PURGE_DELAY_SECONDS * 6):
            # The schema is the one registered with the write, not
            # whatever this hook finds on the connection when it fires.
            dispatch_on_commit(
                core_tasks.invalidate_cache_surfaces_task,
                countdown=PURGE_DELAY_SECONDS,
                schema_name=schema_name,
            )
    except Exception:
        logger.exception(
            "Cache auto-invalidation could not be queued for surfaces=%s "
            "schema=%s; the write succeeded and these surfaces stay stale "
            "until their TTL expires or an operator purges them",
            ordered,
            schema_name,
        )


def run_queued_purge(
    retrying: Iterable[str] = (), *, last_try: bool = False
) -> list[str]:
    """Purge every surface queued for the current schema, and every one an
    earlier purge could not; the task body. Returns the surface codes it
    handed to the purge.

    The flag is cleared BEFORE the set is claimed, so a commit landing in
    between queues another task rather than being missed — at worst that
    task finds an empty set. The claimed surfaces stay in an in-flight set
    until the purge returns: a task cancelled or killed in between (a lost
    broker connection, the pod's grace period ending) leaves them for its
    redelivery, or the next run, to purge.

    A surface some backend could not purge moves to the failed set and
    stays there until a purge of it succeeds; every run takes that set
    along, so a surface queued again meanwhile is purged once. A backend
    that is not configured is none to purge, and keeps nothing waiting.

    Raises ``CacheSurfacesPurgeFailed`` with what the caller should retry:
    the failures a retry can fix among the surfaces this run answers for,
    which are those failing for the first time and ``retrying``, the ones
    it was queued for. So a surface that already waits starts no second
    series of retries. ``last_try`` ends a series: what still fails then,
    like what no retry can fix, is logged once at ERROR and after that only
    attempted along with later purges.
    """
    cache.delete(_SCHEDULED_KEY)
    queued = cache.claim_set(
        _PENDING_KEY, timeout=settings.DEFERRED_WORK_SET_TTL_SECONDS
    )
    waiting = cache.set_members(_FAILED_KEY)
    # Expanded here and not by the purge: a failed surface's related ones
    # were purged with it, or wait in the failed set on their own.
    ordered = sorted(waiting.union(expand_with_related(queued)))
    if not ordered:
        return []
    schema_name = connection.schema_name
    report = CacheService.purge(ordered, include_related=False)
    failures = {s.code: s for s in report.failed_surfaces}
    failed = {code for code, result in failures.items() if result.is_owed}

    # Kept before the claim is settled, so a run cut short here loses
    # nothing.
    if failed:
        cache.add_to_set(
            _FAILED_KEY,
            sorted(failed),
            timeout=settings.DEFERRED_WORK_SET_TTL_SECONDS,
        )
    # Only what waited before this purge began: it covers those failures,
    # not one another run added since.
    cache.remove_from_set(_FAILED_KEY, sorted(waiting - failed))
    cache.settle_claim(_PENDING_KEY, queued)

    log = logger.warning if failures else logger.info
    log(
        "Cache auto-invalidated surfaces=%s schema=%s django=%s nuxt=%s "
        "failed=%s",
        ordered,
        schema_name,
        report.django_headline,
        report.nuxt_headline,
        sorted(failures),
    )

    ours = (failed - waiting) | failed.intersection(retrying)
    retry = set() if last_try else {c for c in ours if failures[c].is_transient}
    if given_up := ours - retry:
        logger.error(
            "Cache surfaces=%s schema=%s could not be purged and are not "
            "retried; they stay stale until a later purge or their TTL",
            sorted(given_up),
            schema_name,
        )
    if retry:
        raise CacheSurfacesPurgeFailed(sorted(retry))
    return ordered


def _mark_stale(code: str) -> None:
    schema_name = connection.schema_name
    _pending_codes(schema_name).add(code)

    # Schedule on EVERY write rather than only the first. Using "the
    # set is non-empty" as a proxy for "a callback is already queued"
    # was wrong: Django discards on_commit callbacks when a transaction
    # rolls back, but nothing clears this set, so a rolled-back edit
    # left a code pending and made the NEXT transaction believe it was
    # already covered — that commit then purged nothing at all.
    #
    # Queueing one callback per write is cheap because ``_flush``
    # drains the set and returns immediately when it is empty, so only
    # the first callback of a transaction does any work. The residue
    # from a rolled-back transaction is drained by the next commit on
    # this thread, which at worst purges one surface that did not need
    # it — over-purging is safe, under-purging is the bug.
    transaction.on_commit(lambda: _flush(schema_name))


def _mark_stale_everywhere(code: str) -> None:
    """:func:`_mark_stale` for every store: a shared row changed."""
    _pending_everywhere().add(code)
    transaction.on_commit(_flush_everywhere)


def mark_surface_stale(code: str) -> None:
    """Queue a purge of surface ``code`` for a change no signal reports.

    For the writes ``post_save`` never sees: a ``bulk_create``, a
    ``bulk_update``, or a change of time (a promotion window opening).
    Rides the same batched, after-commit purge as a model write, and is
    skipped when caching is disabled, like the receivers.
    """
    if getattr(settings, "DISABLE_CACHE", False):
        return
    _mark_stale(code)


def mark_model_stale(model) -> None:
    """:func:`mark_surface_stale` for every surface that declares
    ``model`` in ``invalidated_by``: a write to it that no signal reports
    (a queryset ``update``, a ``bulk_create``, raw SQL) purges what a save
    would, in every schema for a row every store reads."""

    mark = (
        _mark_shared_surface_stale if _is_shared(model) else mark_surface_stale
    )
    for code in surfaces_invalidated_by(model):
        mark(code)


def _mark_shared_surface_stale(code: str) -> None:
    """:func:`mark_surface_stale` for a row every store reads."""
    if getattr(settings, "DISABLE_CACHE", False):
        return
    _mark_stale_everywhere(code)


def _make_receiver(
    code: str,
    ignored_update_fields: frozenset[str],
    *,
    platform_rows_in_public: bool,
    shared: bool = False,
):
    def receiver(sender, **kwargs):
        # ``raw`` is a loaddata/fixture load. The cache is irrelevant
        # mid-fixture and the surrounding transaction is not a real edit.
        if kwargs.get("raw"):
            return
        # A model of an app that is both shared and per store also has a
        # table in the public schema, whose rows are the platform's own
        # (its settings, its staff), never a store's. A write there
        # changes no storefront, and a public purge would reach every
        # store.
        if platform_rows_in_public and _in_public_schema():
            return
        update_fields = kwargs.get("update_fields")
        if (
            update_fields
            and set(update_fields) <= ignored_update_fields
            and not _is_significant(sender, kwargs.get("instance"))
        ):
            return
        if "created" in kwargs and _names_its_pages(
            code, sender, kwargs["instance"]
        ):
            return
        if shared:
            _mark_stale_everywhere(code)
        else:
            _mark_stale(code)

    return receiver


# Keeping strong references is load-bearing: Django's signal registry
# holds receivers weakly, so a closure that nothing else references is
# garbage collected and the signal silently stops firing.
_receivers: list[object] = []

# Saves that touch only an ignored field (a sale's ``stock``) are not edits,
# except the few a model's app can tell apart: ``label -> predicates(instance)``.
# A predicate says the save changes what the surface shows after all.
_significant_saves: dict[str, list[Callable[[Any], bool]]] = {}


def register_significant_save(
    label: str, predicate: Callable[[Any], bool]
) -> None:
    """Make a save of ``label`` (``"app.Model"``) that only touches ignored
    fields invalidate its surfaces anyway when ``predicate(instance)`` holds.

    The predicate runs in ``post_save`` and must not query: whatever it needs
    from before the save is kept by a ``pre_save`` of the model's app.
    """
    predicates = _significant_saves.setdefault(label, [])
    if predicate not in predicates:
        predicates.append(predicate)


def _is_significant(sender, instance) -> bool:
    label = getattr(getattr(sender, "_meta", None), "label", None)
    return instance is not None and any(
        predicate(instance) for predicate in _significant_saves.get(label, ())
    )


# Saves whose reach an app knows: ``(surface, label) -> queue(instance)``.
_exact_saves: dict[tuple[str, str], Callable[[Any], bool]] = {}


def register_exact_save(
    code: str, label: str, queue_pages: Callable[[Any], bool]
) -> None:
    """Let the app of ``label`` (``"app.Model"``) answer a save of it by
    queueing exactly the pages it shows on, where surface ``code`` would purge
    every page it covers.

    ``queue_pages(instance)`` says whether it did; ``False`` leaves the save to
    the whole surface. So does every write no save reports, a delete and
    anything :func:`mark_model_stale` stands for: what nobody named is purged
    whole."""
    _exact_saves[code, label] = queue_pages


def _names_its_pages(code: str, sender, instance) -> bool:
    label = getattr(getattr(sender, "_meta", None), "label", None)
    queue_pages = _exact_saves.get((code, label))
    return queue_pages is not None and queue_pages(instance)


def _in_public_schema() -> bool:
    return connection.schema_name == get_public_schema_name()


def _in_apps(model, installed: Iterable[str]) -> bool:
    app_config = model._meta.app_config
    return not {
        app_config.name,
        f"{type(app_config).__module__}.{type(app_config).__name__}",
    }.isdisjoint(installed)


def _has_platform_rows(model) -> bool:
    """Whether ``model``'s app is both shared and per store: it then has a
    table in the public schema too, holding the platform's own rows."""

    return _in_apps(model, settings.SHARED_APPS) and _in_apps(
        model, settings.TENANT_APPS
    )


def _is_shared(model) -> bool:
    """Whether ``model`` has one table, in the public schema, that every
    store reads (``Country``, ``Region``)."""

    return _in_apps(model, settings.SHARED_APPS) and not _in_apps(
        model, settings.TENANT_APPS
    )


def _dispatch_uid(code: str, label: str) -> str:
    """Stable id so connecting twice is a no-op and disconnect finds it."""

    return f"cache-invalidate:{code}:{label}"


def _iter_declared_models():
    """Yield ``(surface, model_label, model)`` for every declared
    model, skipping — loudly — any label that does not resolve."""

    for surface in iter_surfaces():
        for label in surface.invalidated_by:
            # Only the lookup belongs in the ``try``. With the ``yield``
            # inside it, a LookupError raised by the CONSUMER while this
            # generator is suspended would be caught here and reported
            # as an unresolvable model — hiding a real error behind a
            # misleading warning.
            try:
                model = apps.get_model(label)
            except LookupError, ValueError:
                # A surface naming a model that does not exist is a
                # configuration bug, but it must not stop the app from
                # booting — and it must not pass silently either.
                logger.warning(
                    "Cache surface %r declares unknown model %r in "
                    "invalidated_by; that surface will not "
                    "auto-invalidate",
                    surface.code,
                    label,
                )
                continue

            yield surface, label, model


def surfaces_invalidated_by(model) -> list[str]:
    """The codes of the surfaces that declare ``model`` in ``invalidated_by``:
    what a write to it would have made stale."""

    return [
        surface.code
        for surface, _label, declared in _iter_declared_models()
        if declared is model
    ]


def connect_surface_invalidation(*, force: bool = False) -> None:
    """Wire ``post_save``/``post_delete`` for every declared model.

    Idempotent — ``dispatch_uid`` makes a second call a no-op, which
    matters because ``AppConfig.ready()`` can run more than once (the
    autoreloader, and some management commands).

    Skipped when caching is disabled, matching ``core.utils.views
    .cache_methods``: nothing is cached, so there is nothing to
    invalidate, and connecting anyway would make every factory-built
    row in the test suite reach for a Redis client that is not there.
    ``force=True`` is for the tests that exercise this module itself.
    """

    if getattr(settings, "DISABLE_CACHE", False) and not force:
        return

    for surface, label, model in _iter_declared_models():
        receiver = _make_receiver(
            surface.code,
            surface.ignored_update_fields,
            platform_rows_in_public=_has_platform_rows(model),
            shared=_is_shared(model),
        )
        _receivers.append(receiver)
        uid = _dispatch_uid(surface.code, label)
        post_save.connect(receiver, sender=model, dispatch_uid=uid, weak=False)
        post_delete.connect(
            receiver, sender=model, dispatch_uid=uid, weak=False
        )


def disconnect_surface_invalidation() -> None:
    """Undo ``connect_surface_invalidation``.

    Exists for the tests that connect explicitly with ``force=True``:
    leaving the receivers attached would make every later PayWay write
    in the same worker reach for a Redis client that tests do not have.
    """

    for surface, label, model in _iter_declared_models():
        uid = _dispatch_uid(surface.code, label)
        post_save.disconnect(sender=model, dispatch_uid=uid)
        post_delete.disconnect(sender=model, dispatch_uid=uid)
    _receivers.clear()
