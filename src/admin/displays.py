"""Reusable display helpers + the shared status-variant vocabulary.

Every status/state column in the admin renders through unfold's native
``@display(label=...)`` pills — no hand-rolled ``format_html`` badge
markup anywhere outside this module. Variant names are unfold's fixed
palette: ``success`` (green), ``info`` (blue), ``warning`` (orange),
``danger`` (red), ``primary`` (brand), ``default`` (neutral).

Usage in a ModelAdmin::

    from admin.displays import ORDER_STATUS_VARIANT, choice_label

    class OrderAdmin(BaseModelAdmin):
        list_display = ("status_display", ...)
        status_display = choice_label(
            "status",
            variants=ORDER_STATUS_VARIANT,
            description=_("Status"),
        )

The factory's display method returns ``(value, get_FOO_display())`` —
unfold's ``display_for_label`` unpacks the tuple, so the pill colour is
keyed off the stable enum value while the visible text stays
gettext-translated.
"""

from __future__ import annotations

import re
from datetime import datetime
from decimal import Decimal
from typing import Any

from babel.numbers import get_currency_symbol
from django.conf import settings
from django.contrib.admin import AdminSite
from django.db.models import Model
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import formats, timezone
from django.utils.html import format_html
from django.utils.safestring import SafeString
from django.utils.timesince import timesince
from django.utils.translation import (
    get_language,
    ngettext_lazy,
    to_locale,
)
from django.utils.translation import (
    gettext_lazy as _,
)
from django_stubs_ext import StrOrPromise
from unfold.decorators import display

from order.checkout.attribution import source_label
from order.enum.attribution import OrderSourceType
from order.enum.status import OrderStatus, PaymentStatus
from product.enum.review import ReviewStatus
from shipping.interfaces import registered_providers
from tenant.membership import bound_tenant

# ── Shared variant maps (single source of truth) ──────────────────────
# Keyed by the TextChoices *values*; used by order/, shipping_*/ admins
# and the dashboard. Single-app enums (e.g. notification kinds) keep
# their maps local to that app's admin module.

ORDER_STATUS_VARIANT: dict[str, str] = {
    OrderStatus.PENDING: "warning",
    OrderStatus.PROCESSING: "info",
    OrderStatus.SHIPPED: "info",
    OrderStatus.DELIVERED: "success",
    OrderStatus.COMPLETED: "success",
    OrderStatus.CANCELED: "danger",
    OrderStatus.RETURNED: "warning",
    OrderStatus.REFUNDED: "primary",
}

PAYMENT_STATUS_VARIANT: dict[str, str] = {
    PaymentStatus.PENDING: "warning",
    PaymentStatus.PROCESSING: "info",
    PaymentStatus.COMPLETED: "success",
    PaymentStatus.FAILED: "danger",
    PaymentStatus.REFUNDED: "primary",
    PaymentStatus.PARTIALLY_REFUNDED: "primary",
    PaymentStatus.CANCELED: "danger",
}

ORDER_SOURCE_TYPE_VARIANT: dict[str, str] = {
    OrderSourceType.DIRECT: "default",
    OrderSourceType.CAMPAIGN: "primary",
    OrderSourceType.PAID: "warning",
    OrderSourceType.SOCIAL: "info",
    OrderSourceType.SEARCH: "success",
    OrderSourceType.REFERRAL: "default",
    OrderSourceType.AGENT: "primary",
}


def source_badge(source_type: str, source: str) -> tuple[str, StrOrPromise]:
    """The ``(variant key, label)`` pair a ``label=ORDER_SOURCE_TYPE_VARIANT``
    display returns for a stored ``(source_type, source)``."""
    return source_type, source_label(source, source_type)


REVIEW_STATUS_VARIANT: dict[str, str] = {
    ReviewStatus.NEW: "info",
    ReviewStatus.TRUE: "success",
    ReviewStatus.FALSE: "danger",
}


class _ShipmentStateVariants(dict[str, str]):
    """The variant of every shipment state, as the registered carriers
    declare them (``shipment_state_variants``).

    Unfold only accepts a ``dict`` for ``label=``, and the admin classes
    read it when they are defined, before the carrier apps have registered
    their adapters; so the answer is gathered on each read instead. The
    carriers' state values are distinct strings or agree on their
    meaning (terminal-good: success, terminal-bad: danger, in-flight:
    info, needs-attention: warning), so one map serves them all.
    """

    def _gather(self) -> dict[str, str]:
        merged: dict[str, str] = {}
        for carrier in registered_providers():
            merged.update(carrier.shipment_state_variants())
        return merged

    def __getitem__(self, key: str) -> str:
        return self._gather()[key]

    def __contains__(self, key: object) -> bool:
        return key in self._gather()

    def __iter__(self):
        return iter(self._gather())

    def __len__(self) -> int:
        return len(self._gather())

    def get(self, key: object, default: Any = None, /) -> Any:
        return self._gather().get(key, default)

    def keys(self):
        return self._gather().keys()

    def values(self):
        return self._gather().values()

    def items(self):
        return self._gather().items()


SHIPMENT_STATE_VARIANT: dict[str, str] = _ShipmentStateVariants()


def choice_label(
    field: str,
    *,
    variants: dict[str, str],
    description=None,
    ordering: str | None = None,
):
    """Build an unfold label column for a ``TextChoices`` model field.

    Returns a method suitable for direct assignment as a ModelAdmin
    class attribute and reference from ``list_display``. Sorting is
    preserved via ``ordering`` (defaults to the field itself).
    """

    @display(
        description=description or _(field.replace("_", " ").title()),
        ordering=ordering or field,
        label=variants,
    )
    def _col(self, obj):
        value = getattr(obj, field)
        if not value:
            return None
        return value, getattr(obj, f"get_{field}_display")()

    _col.__name__ = f"{field}_label"
    return _col


# ── Money + date formatting ───────────────────────────────────────────
# Everything follows the ACTIVE locale (Greek grouping "1.234,56" under
# el, "1,234.56" under en) and the current timezone - these used to be
# hard-coded to Greek separators and to strftime on UTC datetimes.


def store_currency() -> str:
    """The ISO code of the store's currency: the bound store's own, the
    platform default on a page that belongs to no store."""
    return (
        getattr(bound_tenant(), "default_currency", None)
        or settings.DEFAULT_CURRENCY
    )


def store_currency_symbol() -> str:
    """The symbol of the store's currency in the active locale."""
    return get_currency_symbol(
        store_currency(), locale=to_locale(get_language())
    )


def money(amount: Decimal | float | None) -> str:
    """A money amount in the store's currency and the active locale;
    ``None`` reads as zero."""
    return store_currency_symbol() + formats.number_format(
        amount or 0, decimal_pos=2, use_l10n=True, force_grouping=True
    )


def format_dt(
    dt: datetime | None,
    *,
    fmt: str = "SHORT_DATETIME_FORMAT",
    placeholder: str = "—",
) -> str:
    """A datetime in the current timezone and the active locale.

    ``fmt`` is a Django format name (``SHORT_DATE_FORMAT``) or a Django
    date-format string (``"d/m H:i"``), not an ``strftime`` pattern.
    """
    if dt is None:
        return placeholder
    return formats.date_format(timezone.localtime(dt), fmt)


# Django's own catalogue leaves these empty in Greek, so ``timesince``
# would answer in English under the Greek admin; ours are translated.
TIME_STRINGS = {
    "year": ngettext_lazy("%(num)d year", "%(num)d years", "num"),
    "month": ngettext_lazy("%(num)d month", "%(num)d months", "num"),
    "week": ngettext_lazy("%(num)d week", "%(num)d weeks", "num"),
    "day": ngettext_lazy("%(num)d day", "%(num)d days", "num"),
    "hour": ngettext_lazy("%(num)d hour", "%(num)d hours", "num"),
    "minute": ngettext_lazy("%(num)d minute", "%(num)d minutes", "num"),
}


def relative_time(dt: datetime | None, now: datetime | None = None) -> str:
    """How long ago, in the active language ("3 hours")."""
    if dt is None:
        return "—"
    return timesince(dt, now, time_strings=TIME_STRINGS, depth=1)


# ── Links ─────────────────────────────────────────────────────────────


def change_link(
    admin_site: AdminSite, model: type[Model], pk: Any, text: Any
) -> SafeString:
    """A link to a row's change page on the site serving this admin.

    Takes the model and primary key rather than the row, so a list
    column can link through a foreign key's id without loading the
    related row. Resolved on ``admin_site``'s own namespace: a
    hard-coded ``/admin/...`` path broke on the control plane and under
    a translated admin prefix.
    """
    opts = model._meta
    url = reverse(
        f"{admin_site.name}:{opts.app_label}_{opts.model_name}_change",
        args=[pk],
    )
    return format_html('<a href="{}">{}</a>', url, text)


# ── Table cells (Unfold's table.html escapes plain content) ─────────────


def link_cell(href: str, text: Any) -> SafeString:
    """A table cell holding Unfold's link component.

    Unfold's ``table.html`` escapes plain cell content, so markup must
    arrive already rendered (and ``text`` is escaped here).
    """
    return render_to_string(
        "unfold/components/link.html",
        {
            "href": href,
            "children": format_html("{}", text),
            "class": "font-medium text-primary-600 dark:text-primary-500",
        },
    )


def label_cell(text: Any, variant: str) -> SafeString:
    return render_to_string(
        "unfold/helpers/label.html",
        {"text": text, "variant": variant, "size": "md"},
    )


# ── Two-line "header" helpers (for @display(header=True)) ─────────────


def header_two_line(
    primary: Any,
    secondary: Any | None = None,
    initials: str | None = None,
    *,
    image_path: str | None = None,
    squared: bool = False,
    contained: bool = False,
) -> list[Any]:
    """Build the list that ``@display(header=True)`` expects.

    Unfold's ``display_header.html`` contract is positional:
    ``[title, subtitle, initials, image_dict]`` — the image dict MUST
    sit at index 3 (index 2 is the initials circle, rendered as raw
    text). Placing the dict at index 2 prints ``{'path': ...}`` inside
    the avatar circle — the "broken product images" bug on the prod
    changelist, 2026-07-12. Initials are always included as the
    template-level fallback when the image is absent.

    ``contained`` shows the whole image uncropped in a wider box
    (Unfold's ``as_background``): for logos, flags and icons, which the
    default round avatar would crop.
    """

    row = [primary, secondary or "", initials or _initials_from(primary)]
    if image_path:
        row.append(
            {"path": image_path, "squared": squared, "as_background": contained}
        )
    return row


def _initials_from(name: str | None) -> str:
    """Two-letter initials from a name's words ("Public (Platform)" → "PP")."""

    words = [
        word
        for word in (re.sub(r"\W", "", part) for part in (name or "").split())
        if word
    ]
    if not words:
        return "?"
    if len(words) == 1:
        return words[0][:2].upper()
    return (words[0][0] + words[-1][0]).upper()
