"""Validators for tenant settings (``django-extra-settings``) and the
schema name. The tenant's structured JSON fields validate against JSON
Schemas instead (``tenant.json_schemas``)."""

from __future__ import annotations

import ipaddress
import re
import uuid
from collections.abc import Iterable
from urllib.parse import urlsplit

from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from django.core.exceptions import ValidationError
from django.core.validators import RegexValidator
from django.utils.deconstruct import deconstructible
from django.utils.translation import gettext_lazy as _
from django_tenants.utils import get_public_schema_name
from py_vapid import Vapid02
from py_vapid.utils import b64urlencode

from core.store_setting_shapes import RETURN_FEES_CHOICES, is_valid_structured

# ---------------------------------------------------------------------------
# Web push and IndexNow keys
# ---------------------------------------------------------------------------

#: What the IndexNow protocol allows a key to be: 8 to 128 letters, digits
#: and dashes (https://www.indexnow.org/faq, "How do I generate an IndexNow
#: API key?").
INDEXNOW_KEY_PATTERN = r"^[A-Za-z0-9-]{8,128}$"


def generate_vapid_keys() -> tuple[str, str]:
    """PKCS8 private PEM and the browser's uncompressed P-256 point."""
    signer = Vapid02()
    signer.generate_keys()
    point = signer.public_key.public_bytes(
        Encoding.X962, PublicFormat.UncompressedPoint
    )
    return signer.private_pem().decode("ascii"), b64urlencode(point)


def generate_indexnow_key() -> str:
    """A new IndexNow key: a UUID's 32 hexadecimal characters."""
    return uuid.uuid4().hex


# ---------------------------------------------------------------------------
# Google Ads ids (the Data Manager API's ``accountId`` and
# ``productDestinationId``)
# ---------------------------------------------------------------------------

#: A Google Ads customer ID is ten digits; the Google Ads UI shows it as
#: ``123-456-7890`` and the API takes it without the dashes
#: (https://developers.google.com/data-manager/api/devguides/events/google-ads/online/send-events).
GOOGLE_ADS_CUSTOMER_ID_LENGTH = 10
GOOGLE_ADS_CUSTOMER_ID_PATTERN = r"^[0-9]{10}\Z"

#: A conversion action ID (``productDestinationId``) is the action's numeric
#: ID: digits, never the conversion label. 20 digits is room for a 64-bit
#: integer.
GOOGLE_ADS_CONVERSION_ACTION_ID_MAX_LENGTH = 20
GOOGLE_ADS_CONVERSION_ACTION_ID_PATTERN = r"^[0-9]{1,20}\Z"

validate_google_ads_customer_id = RegexValidator(
    GOOGLE_ADS_CUSTOMER_ID_PATTERN,
    message=_(
        "A Google Ads customer ID is 10 digits without dashes "
        "(123-456-7890 is written 1234567890)."
    ),
)
validate_google_ads_conversion_action_id = RegexValidator(
    GOOGLE_ADS_CONVERSION_ACTION_ID_PATTERN,
    message=_(
        "A conversion action ID is digits only, not the conversion label."
    ),
)


# ---------------------------------------------------------------------------
# Structured JSON settings
# ---------------------------------------------------------------------------
#
# ANNOUNCEMENT_BAR, AUTH_PANEL, FUNDING_BANNER, STORE_OFFICES and
# BUSINESS_HOURS are each a serializer in ``src/core/store_setting_shapes.py``:
# the same class validates the save here and describes the value in the
# OpenAPI schema. These are the dotted paths ``src/settings/store_settings.py``
# names; a validator returns a BOOLEAN (``Setting.validate()`` wraps a
# falsy result in its own ``ValidationError``).


def validate_announcement_bar_setting(value: object) -> bool:
    return is_valid_structured("ANNOUNCEMENT_BAR", value)


def validate_auth_panel_setting(value: object) -> bool:
    return is_valid_structured("AUTH_PANEL", value)


def validate_funding_banner_setting(value: object) -> bool:
    return is_valid_structured("FUNDING_BANNER", value)


def validate_store_offices_setting(value: object) -> bool:
    return is_valid_structured("STORE_OFFICES", value)


def validate_business_hours_setting(value: object) -> bool:
    return is_valid_structured("BUSINESS_HOURS", value)


# ---------------------------------------------------------------------------
# DISPATCH_CUTOFF extra_setting
# ---------------------------------------------------------------------------

_TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


def validate_dispatch_cutoff_setting(value: object) -> bool:
    """django-extra-settings validator for ``DISPATCH_CUTOFF``.

    A zero-padded ``HH:MM`` local time, or empty for "no cutoff" (an
    order placed on a business day always dispatches that day).
    """
    if value in (None, ""):
        return True
    return isinstance(value, str) and bool(_TIME_RE.match(value))


# ---------------------------------------------------------------------------
# RETURN_WINDOW_DAYS / RETURN_FEES extra_settings
# ---------------------------------------------------------------------------


#: The longest return window a store can state. A finite window longer than
#: a year is in practice the unlimited policy, which this setting does not
#: express (schema.org ``MerchantReturnUnlimitedWindow``); the bound also
#: keeps the window inside ``Order.withdrawal_period_days``, which copies it.
RETURN_WINDOW_DAYS_MAX = 365


def validate_return_window_days_setting(value: object) -> bool:
    """django-extra-settings validator for ``RETURN_WINDOW_DAYS``.

    A whole number of days from 0 to ``RETURN_WINDOW_DAYS_MAX``, 0 for "not
    stated" (the storefront then states only the link to the return-policy
    page).
    """
    return (
        isinstance(value, int)
        and not isinstance(value, bool)
        and 0 <= value <= RETURN_WINDOW_DAYS_MAX
    )


def validate_return_fees_setting(value: object) -> bool:
    """django-extra-settings validator for ``RETURN_FEES``."""
    return value is None or value in RETURN_FEES_CHOICES


# ---------------------------------------------------------------------------
# BLOG_COVER_CROP_POSITION extra_setting
# ---------------------------------------------------------------------------

#: Crop positions accepted by the media service (``PositionOptions`` in
#: ``grooveshop-media-stream``) that a store may pick for blog cover images.
BLOG_COVER_CROP_POSITIONS = ("attention", "center", "entropy")


def validate_blog_cover_crop_position_setting(value: object) -> bool:
    """django-extra-settings validator for ``BLOG_COVER_CROP_POSITION``."""
    return isinstance(value, str) and value in BLOG_COVER_CROP_POSITIONS


# ---------------------------------------------------------------------------
# SOCIAL_LOGIN_PROVIDERS extra_setting
# ---------------------------------------------------------------------------

_PROVIDER_ID_RE = re.compile(r"^[a-z0-9_-]+$")


def validate_social_login_providers_setting(value: object) -> bool:
    """django-extra-settings validator (boolean contract, like
    ``validate_business_hours_setting``).

    A list of provider ids, each ``"*"`` (= all configured providers)
    or a lowercase slug (``google``, ``facebook``, …). Empty list =
    social login off. Enforced by
    ``TenantSocialAccountAdapter.list_apps``.
    """
    if value in (None, ""):
        return True
    if not isinstance(value, list):
        return False
    return all(
        isinstance(item, str) and (item == "*" or _PROVIDER_ID_RE.match(item))
        for item in value
    )


# ---------------------------------------------------------------------------
# STORE_GEO_LAT / STORE_GEO_LNG extra_settings
# ---------------------------------------------------------------------------

# Decimal degrees: an optional minus sign, digits, an optional fraction,
# and nothing else. Mirrored by the storefront's ``parseDegrees``
# (shared/utils/coordinates.ts), which reads the value the same way.
_DECIMAL_DEGREES_RE = re.compile(r"^-?\d{1,3}(\.\d+)?$")


def _degrees_ok(value: object, limit: int) -> bool:
    # Empty is the documented "no location" (no geo output, no map pin).
    if value in (None, ""):
        return True
    if not isinstance(value, str):
        return False
    text = value.strip()
    return bool(_DECIMAL_DEGREES_RE.match(text)) and abs(float(text)) <= limit


def validate_latitude_setting(value: object) -> bool:
    """django-extra-settings validator for ``STORE_GEO_LAT``.

    The store's latitude is published as its location, on the map and in
    the LocalBusiness structured data, so a value the storefront cannot
    read as decimal degrees within ±90 is refused here rather than
    silently dropped there.
    """
    return _degrees_ok(value, 90)


def validate_longitude_setting(value: object) -> bool:
    """django-extra-settings validator for ``STORE_GEO_LNG`` (±180)."""
    return _degrees_ok(value, 180)


# ---------------------------------------------------------------------------
# Reserved schema names
# ---------------------------------------------------------------------------

# django-tenants' own ``_check_schema_name`` field validator only checks
# that the value is a syntactically valid PostgreSQL identifier — it does
# NOT reject names that collide with special meanings elsewhere in this
# codebase. Layered defense-in-depth on top of that check:
#
# * ``public`` / ``information_schema`` — reserved by Postgres itself
#   (``information_schema``) or by django-tenants (``public`` is the
#   shared schema; ``TenantMixin.save()`` would still create a
#   colliding schema for a tenant literally named "public").
# * ``global`` — special-cased by ``src/tenant/cache.py``'s tenant-scoped
#   cache-key function as the platform-wide cache namespace; a tenant
#   schema named "global" would silently share cache keys with the
#   platform routines instead of getting its own isolated namespace.
# * names starting with ``pg_`` — reserved prefix for PostgreSQL system
#   schemas (``pg_catalog``, ``pg_toast``, …); Postgres itself rejects
#   ``CREATE SCHEMA pg_*`` for a non-superuser, but failing here gives
#   a much clearer error than a raw DB exception mid schema-creation.
# * the media-stream image proxy's historic reserved-word list
#   (``data``, ``file``, ``ftp``, ``about``, ``javascript``,
#   ``vbscript``, ``expression``, ``eval``) — carried over here so a
#   tenant schema name can never collide with a sanitizer edge case on
#   that service.
RESERVED_SCHEMA_NAMES = frozenset(
    {
        "public",
        "global",
        "information_schema",
        # media-stream sanitizer's former reserved words
        "data",
        "file",
        "ftp",
        "about",
        "javascript",
        "vbscript",
        "expression",
        "eval",
    }
)


def validate_reserved_schema_name(value: str) -> None:
    """Field validator for ``Tenant.schema_name`` — reject reserved names.

    Case-insensitive: ``Public`` / ``PUBLIC`` are rejected exactly like
    ``public`` since PostgreSQL schema names are effectively
    case-sensitive but a tenant named for confusion is still a footgun.

    Carve-out: the literal ``get_public_schema_name()`` value (``public``
    by default) is exempt. The framework *requires* exactly one Tenant
    row with that schema_name (see ``bootstrap_platform``) — without
    this carve-out, ``full_clean()``/``ModelForm`` validation (e.g.
    editing that row in ``TenantAdmin`` on the public-schema host) would
    reject the one legitimate use of the name. ``schema_name`` is
    ``unique=True`` so this cannot be abused to create a second row
    claiming the public schema.
    """
    if not value:
        return
    normalized = value.strip().lower()
    if normalized == get_public_schema_name().strip().lower():
        return
    if normalized in RESERVED_SCHEMA_NAMES or normalized.startswith("pg_"):
        raise ValidationError(
            _(
                "'%(value)s' is a reserved schema name and cannot be "
                "used for a tenant."
            ),
            params={"value": value},
        )


# ---------------------------------------------------------------------------
# Social profile URLs (``Tenant.socials_*``)
# ---------------------------------------------------------------------------

#: A country subdomain such as ``gr.pinterest.com`` or ``uk.linkedin.com``.
_COUNTRY_SUBDOMAIN_RE = re.compile(r"^[a-z]{2}$")


@deconstructible
class SocialProfileUrlValidator:
    """A link to a profile on one social network, not the network itself.

    The storefront renders each ``Tenant.socials_*`` value as a footer
    link and as the Organization's schema.org ``sameAs``, so it has to
    name the store's own page: ``https://twitter.com`` is a URL, but it
    identifies nobody. A value passes when it is ``https``, its host is
    one of ``domains`` (with or without ``www.``; a two-letter country
    subdomain too when ``country_subdomains`` is on, for the networks
    that serve profiles from ``gr.pinterest.com``), and its path names a
    profile (anything but ``/``). Blank is the model field's business
    (``blank=True``), never reaching a validator.

    The hosts are exact, so ``twitter.com.evil.example``, userinfo
    (``twitter.com@evil.example``) and ports do not pass.
    """

    code = "invalid_social_profile"

    def __init__(
        self, domains: Iterable[str], *, country_subdomains: bool = False
    ) -> None:
        self.domains = tuple(domains)
        self.country_subdomains = country_subdomains

    def __call__(self, value: str) -> None:
        if not self._is_profile(value):
            raise ValidationError(
                _(
                    "Enter the URL of your profile on %(hosts)s: https://, "
                    "one of those hosts and a path naming the profile, not "
                    "only the home page."
                ),
                code=self.code,
                params={"hosts": ", ".join(self.domains)},
            )

    def _is_profile(self, value: str) -> bool:
        try:
            parts = urlsplit(value)
            port = parts.port
        except ValueError:
            return False
        return (
            parts.scheme == "https"
            and port is None
            and parts.username is None
            and self._host_allowed(parts.hostname)
            and bool(parts.path.strip("/"))
        )

    def _host_allowed(self, host: str | None) -> bool:
        if not host:
            return False
        for domain in self.domains:
            if host in (domain, f"www.{domain}"):
                return True
            label, _dot, rest = host.partition(".")
            if (
                self.country_subdomains
                and rest == domain
                and _COUNTRY_SUBDOMAIN_RE.match(label)
            ):
                return True
        return False

    def __eq__(self, other: object) -> bool:
        return (
            isinstance(other, SocialProfileUrlValidator)
            and other.domains == self.domains
            and other.country_subdomains == self.country_subdomains
        )

    def __hash__(self) -> int:
        return hash((self.domains, self.country_subdomains))


# ---------------------------------------------------------------------------
# TenantDomain.domain
# ---------------------------------------------------------------------------

HOSTNAME_MAX_LENGTH = 253

_HOSTNAME_LABEL_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


def validate_store_hostname(value: str) -> None:
    """Field validator for ``TenantDomain.domain``: a bare lowercase host.

    The storefront lower-cases the Host and strips its port, then both
    sides match a ``TenantDomain`` row EXACTLY, so any other spelling
    saves fine and never resolves. Uppercase is rejected, not lowered,
    so the stored text is what the operator typed. An IDN is stored as
    its ``xn--`` punycode form.
    """
    if not value:
        return
    if len(value) > HOSTNAME_MAX_LENGTH:
        raise ValidationError(
            _("A domain is at most %(max)d characters long."),
            code="domain_too_long",
            params={"max": HOSTNAME_MAX_LENGTH},
        )
    if "://" in value or any(char in value for char in "/?#@"):
        raise ValidationError(
            _("Enter the bare host name, without a scheme or a path."),
            code="domain_has_scheme_or_path",
        )
    try:
        ipaddress.ip_address(value.strip("[]"))
    except ValueError:
        pass
    else:
        raise ValidationError(
            _("An IP address is not a store domain; use a host name."),
            code="domain_is_ip_address",
        )
    if ":" in value:
        raise ValidationError(
            _("Enter the host name without a port."),
            code="domain_has_port",
        )
    if value.endswith("."):
        raise ValidationError(
            _("Enter the host name without a trailing dot."),
            code="domain_trailing_dot",
        )
    if value != value.lower():
        raise ValidationError(
            _("Enter the host name in lowercase."),
            code="domain_not_lowercase",
        )
    labels = value.split(".")
    if len(labels) < 2:
        raise ValidationError(
            _("A domain needs at least two labels, such as shop.example.com."),
            code="domain_single_label",
        )
    if not all(_HOSTNAME_LABEL_RE.fullmatch(label) for label in labels):
        raise ValidationError(
            _(
                "Each part of a domain is 1 to 63 letters, digits or hyphens "
                "and neither starts nor ends with a hyphen."
            ),
            code="domain_invalid_label",
        )
