"""Purge storefront pages from the Cloudflare edge cache.

The storefront lets Cloudflare cache only the pages Nitro serves from its
own page cache, and tags each one (``server/utils/edgeCache.ts`` in the
storefront): ``storefront-html`` on every page, ``storefront-html-<schema>``
on each tenant's. Those tag names are a contract with that file.

A page is purged here after Nitro's copy has been purged, so the edge
refetches the fresh render rather than the entry that was just evicted.

Which zone a tenant's pages live in, and whose token purges them:

* A store on its OWN domain proxied through its OWN Cloudflare account
  (tenant #1's ``webside.gr``) sets ``Tenant.cloudflare_zone_id`` and
  ``Tenant.cloudflare_api_token``. Tenant-only, like every merchant
  credential: nothing else can purge that account.
* A store on a platform hostname (``*.grooveshop.space``) lives in the
  platform's zone, which the platform purges with its own credentials
  (``CLOUDFLARE_PLATFORM_*`` settings).

A store matching neither is not behind a Cloudflare cache of ours, and
there is nothing to purge.

Images are the other kind of edge content: media-stream's processed copies,
cached for a year (``s-maxage``, no tag). A suspended or destroyed tenant's
images would outlive their refusal at media-stream, so they are purged by
URL prefix (``tenant_media_purges``, ``purge_media``), which needs no tag
and also reaches images cached before the purge existed. The static host
serves no original in public (it redirects them to media-stream), so the
only image URLs the edge holds are media-stream's.

Cloudflare's Free plan allows five purge requests a minute per account,
so a merchant's edits are coalesced into one purge per tenant
(``schedule_tenant_purge``) rather than sent one save at a time.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from itertools import chain
from typing import NotRequired, TypedDict
from urllib.parse import quote, urlparse

import requests
from django.conf import settings
from django.core.cache import cache
from django.db import connection

from core.db.encrypted_fields import (
    DecryptionError,
    decrypt_value,
    encrypt_value,
)
from core.utils.tenant_urls import (
    MEDIA_STREAM_IMAGE_PREFIX,
    resolve_tenant_assets_domain,
)
from tenant.celery import dispatch_on_commit
from tenant.membership import bound_tenant
lazy from core import tasks as core_tasks
lazy from tenant.models import Tenant

logger = logging.getLogger(__name__)

EDGE_CACHE_TAG = "storefront-html"

#: media-stream's route under every assets host, ending where the tenant
#: schema starts (``media/:tenantSchema/uploads/…`` below its image prefix).
#: A contract with media-stream's ``IMAGE_SOURCES``.
MEDIA_PATH = f"{MEDIA_STREAM_IMAGE_PREFIX}/media"

#: How long a merchant's edits are gathered before one purge is sent.
PURGE_DELAY_SECONDS = 30

_API = "https://api.cloudflare.com/client/v4/zones/{zone_id}/purge_cache"
_TIMEOUT_SECONDS = 10
#: Cloudflare's cap on the prefixes of one purge request.
_MAX_PREFIXES_PER_PURGE = 100


def tenant_tag(schema_name: str) -> str:
    return f"{EDGE_CACHE_TAG}-{schema_name}"


@dataclass(frozen=True)
class Zone:
    zone_id: str
    api_token: str


class EdgePurgeError(Exception):
    """Cloudflare refused or could not be reached; the caller may retry."""


def is_configured(tenant: Tenant | None) -> bool:
    """Whether Cloudflare is meant to cache for this tenant here: any part of
    the platform's zone, or of the tenant's own, is set. Where none is (a
    development machine, tests, staging) a purge is skipped; where only a
    part is, one that cannot be sent is a fault."""
    return bool(
        settings.CLOUDFLARE_PLATFORM_ZONE_ID
        or settings.CLOUDFLARE_PLATFORM_API_TOKEN
        or settings.CLOUDFLARE_PLATFORM_ZONE_NAME
        or (
            tenant
            and (tenant.cloudflare_zone_id or tenant.cloudflare_api_token)
        )
    )


def platform_zone() -> Zone | None:
    zone_id = settings.CLOUDFLARE_PLATFORM_ZONE_ID
    api_token = settings.CLOUDFLARE_PLATFORM_API_TOKEN
    if not (zone_id and api_token and settings.CLOUDFLARE_PLATFORM_ZONE_NAME):
        return None
    return Zone(zone_id=zone_id, api_token=api_token)


def _on_platform_zone(domain: str) -> bool:
    zone_name = settings.CLOUDFLARE_PLATFORM_ZONE_NAME.lower()
    return domain == zone_name or domain.endswith(f".{zone_name}")


def tenant_zones(tenant) -> list[Zone]:
    """The Cloudflare zones that hold this tenant's storefront pages."""
    zones: list[Zone] = []
    if tenant.cloudflare_zone_id and tenant.cloudflare_api_token:
        zones.append(
            Zone(
                zone_id=tenant.cloudflare_zone_id,
                api_token=tenant.cloudflare_api_token,
            )
        )
    platform = platform_zone()
    if platform and any(
        _on_platform_zone(domain)
        for domain in tenant.domains.values_list("domain", flat=True)
    ):
        zones.append(platform)
    return zones


def _purge(zone: Zone, selector: dict[str, list[str]]) -> None:
    """Send one purge request. Raises ``EdgePurgeError`` on failure."""
    try:
        response = requests.post(
            _API.format(zone_id=zone.zone_id),
            json=selector,
            headers={"Authorization": f"Bearer {zone.api_token}"},
            timeout=_TIMEOUT_SECONDS,
        )
    except requests.RequestException as exc:
        raise EdgePurgeError(f"Cloudflare unreachable: {exc}") from exc
    try:
        body = response.json()
    except ValueError:
        body = {}
    if response.status_code != 200 or not body.get("success"):
        errors = str(body.get("errors") or response.text)
        # Cloudflare can quote what it refused, and the path of an image can
        # hold a person's name.
        for value in chain.from_iterable(selector.values()):
            errors = errors.replace(value, "[address]")
        raise EdgePurgeError(
            f"Cloudflare purge of zone {zone.zone_id} answered "
            f"{response.status_code}: {errors[:200]}"
        )


def purge_tags(zone: Zone, tags: list[str]) -> None:
    """Purge ``tags`` from one zone. Raises ``EdgePurgeError`` on failure."""
    _purge(zone, {"tags": tags})


def purge_prefixes(zone: Zone, prefixes: list[str]) -> None:
    """Purge every cached URL under ``prefixes`` (host and path, no scheme).

    Raises ``EdgePurgeError`` on failure.
    """
    _purge(zone, {"prefixes": prefixes})


class MediaPurge(TypedDict):
    """The prefixes of one tenant's images in one zone.

    JSON-native on purpose: it travels as a Celery argument. The platform
    zone's token is read from settings when the purge runs. A tenant's own
    zone carries its token as ``token_ciphertext``: the token encrypted
    under the same key ring the database uses (``FIELD_ENCRYPTION_KEYS``),
    never the clear value, so a purge planned before a destroy still runs
    after the row is gone.
    """

    zone_id: str
    prefixes: list[str]
    token_ciphertext: NotRequired[str]


def _url_host(url: str) -> str:
    return urlparse(url).hostname or ""


def _media_hosts(tenant) -> tuple[str, str | None]:
    """The platform's shared assets host and the tenant's own, if it has one:
    every host that serves its images."""
    return (
        _url_host(settings.MEDIA_STREAM_BASE_URL),
        resolve_tenant_assets_domain(tenant),
    )


def _purge_hosts(purges: Sequence[MediaPurge]) -> list[str]:
    return sorted(
        {
            prefix.partition("/")[0]
            for purge in purges
            for prefix in purge["prefixes"]
        }
    )


def tenant_media_purges(tenant) -> list[MediaPurge]:
    """Where a tenant's images are cached at the Cloudflare edge.

    media-stream's processed images, under an assets host
    (``{host}/media_stream-image/media/{schema}/``). Every tenant uses the
    platform's shared host (``MEDIA_STREAM_BASE_URL``), purged in the
    platform zone. A tenant's own assets host goes to the platform zone when
    it is a platform hostname and to the tenant's own zone otherwise. Read
    from the tenant row, so it must run while the row still exists.
    """
    schema_name = tenant.schema_name
    platform_prefixes: set[str] = set()
    own_prefixes: set[str] = set()
    shared_host, own_host = _media_hosts(tenant)
    if shared_host and _on_platform_zone(shared_host):
        platform_prefixes.add(f"{shared_host}/{MEDIA_PATH}/{schema_name}/")
    if own_host:
        bucket = (
            platform_prefixes if _on_platform_zone(own_host) else own_prefixes
        )
        bucket.add(f"{own_host}/{MEDIA_PATH}/{schema_name}/")

    purges: list[MediaPurge] = []
    platform = platform_zone()
    if platform and platform_prefixes:
        purges.append(
            {"zone_id": platform.zone_id, "prefixes": sorted(platform_prefixes)}
        )
    if (
        own_prefixes
        and tenant.cloudflare_zone_id
        and tenant.cloudflare_api_token
    ):
        purges.append(
            {
                "zone_id": tenant.cloudflare_zone_id,
                "prefixes": sorted(own_prefixes),
                "token_ciphertext": encrypt_value(tenant.cloudflare_api_token),
            }
        )
    return purges


def file_media_purges(tenant, names: Sequence[str]) -> list[MediaPurge]:
    """``tenant_media_purges`` narrowed to the images made from *names*
    (storage names, ``uploads/...``).

    An image's URL goes on past its file's path, so that path is the prefix
    of all its sizes; it is encoded as the storefront writes it
    (``encodeURIComponent``). Each zone takes one request: more files than
    one holds purge all of the store's images there instead.
    """
    paths = [quote(name, safe="/!*'()") for name in names]
    purges = tenant_media_purges(tenant)
    for purge in purges:
        narrowed = [
            f"{store}{path}" for store in purge["prefixes"] for path in paths
        ]
        if len(narrowed) <= _MAX_PREFIXES_PER_PURGE:
            purge["prefixes"] = narrowed
    return purges


def _media_zone(schema_name: str, purge: MediaPurge) -> Zone | None:
    """The credentials for one planned purge, resolved when it runs.

    The tenant's current token while its row exists, so a token rotated
    after the plan was made still works; the planned ciphertext once a
    destroy has removed the row.
    """
    platform = platform_zone()
    if platform and platform.zone_id == purge["zone_id"]:
        return platform
    tenant = Tenant.objects.filter(
        schema_name=schema_name, cloudflare_zone_id=purge["zone_id"]
    ).first()
    if tenant and tenant.cloudflare_api_token:
        return Zone(
            zone_id=purge["zone_id"], api_token=tenant.cloudflare_api_token
        )
    ciphertext = purge.get("token_ciphertext", "")
    if not ciphertext:
        return None
    try:
        return Zone(
            zone_id=purge["zone_id"], api_token=decrypt_value(ciphertext)
        )
    except DecryptionError:
        logger.error(
            "The token planned for Cloudflare zone %s no longer decrypts",
            purge["zone_id"],
        )
        return None


def purge_media(schema_name: str, purges: Sequence[MediaPurge]) -> list[str]:
    """Purge a tenant's images from the edge, after media-stream dropped them.

    Run it after media-stream's own flush, never before: a purge that came
    first would let the edge refetch the images media-stream still holds and
    keep them for another year.

    Every zone is attempted. A zone without usable credentials (no token
    planned, or one that no longer decrypts) is logged and skipped: a retry
    cannot fix it. Returns the hosts skipped that way.
    Raises ``EdgePurgeError`` once the rest are done if any zone failed, and
    the purge is idempotent, so the caller may retry.
    """
    failures: list[str] = []
    skipped: list[str] = []
    for purge in purges:
        zone = _media_zone(schema_name, purge)
        if zone is None:
            hosts = _purge_hosts([purge])
            # The store's folder, never a planned prefix: that can be one
            # image's path, which can hold a person's name.
            logger.error(
                "No usable Cloudflare credentials to purge zone %s for tenant "
                "%s; purge %s by hand",
                purge["zone_id"],
                schema_name,
                ", ".join(
                    f"{host}/{MEDIA_PATH}/{schema_name}/" for host in hosts
                ),
            )
            skipped.extend(hosts)
            continue
        try:
            purge_prefixes(zone, purge["prefixes"])
        except EdgePurgeError as exc:
            failures.append(str(exc))
    if failures:
        raise EdgePurgeError("; ".join(failures))
    return skipped


def purge_media_files(tenant: Tenant, names: Sequence[str]) -> list[str]:
    """Purge the images made from *names* from the edge, once media-stream no
    longer hands them out (``purge_media``, whose errors it raises).

    Returns the hosts that serve the tenant's images and could not be asked:
    no zone holds the shared one, or a zone's credentials are not complete.
    Each may still serve its copies. A host of the store's own, outside the
    platform's zone, is behind no Cloudflare of ours when the store sets no
    zone (``validate_cloudflare_credentials``: both or neither), so it has
    nothing to purge.
    """
    purges = file_media_purges(tenant, names)
    skipped = purge_media(tenant.schema_name, purges)
    shared_host, own_host = _media_hosts(tenant)
    expected = {shared_host}
    if own_host and (
        _on_platform_zone(own_host)
        or tenant.cloudflare_zone_id
        or tenant.cloudflare_api_token
    ):
        expected.add(own_host)
    unplanned = expected - {"", *_purge_hosts(purges)}
    return sorted({*unplanned, *skipped})


def purge_tenant(tenant) -> int:
    """Purge one tenant's pages from every zone that holds them.

    Returns the number of zones purged.
    """
    zones = tenant_zones(tenant)
    for zone in zones:
        purge_tags(zone, [tenant_tag(tenant.schema_name)])
    return len(zones)


def purge_all_storefronts() -> int:
    """Purge every storefront page from every zone (after a deploy).

    One request per zone: the platform zone, and each store's own. Returns
    the number of zones purged.
    """
    zones: dict[str, Zone] = {}
    platform = platform_zone()
    if platform:
        zones[platform.zone_id] = platform
    # The token is encrypted at rest, so SQL can only narrow on the zone
    # id; "has a token" is decided on the decrypted value.
    own = Tenant.objects.exclude(cloudflare_zone_id="").values_list(
        "cloudflare_zone_id", "cloudflare_api_token"
    )
    for zone_id, api_token in own:
        if api_token:
            zones.setdefault(
                zone_id, Zone(zone_id=zone_id, api_token=api_token)
            )
    for zone in zones.values():
        purge_tags(zone, [EDGE_CACHE_TAG])
    return len(zones)


def _pending_key(schema_name: str) -> str:
    return f"edge-cache-purge-pending:{schema_name}"


def schedule_purge() -> bool:
    """Queue one edge purge for the current schema, coalescing repeats.

    In a tenant's schema it purges that store's pages; on the public
    schema (a platform-wide Nitro purge) it purges every storefront. Every
    change inside ``PURGE_DELAY_SECONDS`` rides the purge already queued:
    the flag is cleared when the task STARTS, so an edit made while it
    runs queues the next one. Returns whether a task was queued.
    """
    schema_name = connection.schema_name
    if not cache.add(
        _pending_key(schema_name), True, timeout=PURGE_DELAY_SECONDS * 4
    ):
        return False
    dispatch_on_commit(
        core_tasks.purge_edge_cache_task, countdown=PURGE_DELAY_SECONDS
    )
    return True


def run_scheduled_purge() -> int:
    """The queued purge, run in the schema that queued it."""
    cache.delete(_pending_key(connection.schema_name))
    if connection.schema_name == "public":
        return purge_all_storefronts()
    return purge_tenant(bound_tenant())
