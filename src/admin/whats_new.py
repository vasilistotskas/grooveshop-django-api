"""The admin's What's New page and header badge, shared by both admin sites.

Both ``MyAdminSite`` (store admin) and ``PlatformAdminSite`` (control plane)
inherit ``AdminWhatsNewMixin``, which adds:

- ``/admin/whats-new/`` (``admin:whats-new`` / ``platform_admin:whats-new``),
  mounted behind ``admin_view`` so only signed-in staff of that site reach it;
- ``whats_new_url`` and ``whats_new_unread`` in ``each_context`` (one query
  via ``releases.visibility.unread_count``, skipped on popups and for
  non-staff callers).

All visibility, role, audience, environment and feature gating lives in
``releases.visibility.visible_entries`` / ``unread_count`` — never duplicated
here.
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
from typing import Any

from django import urls
from django.conf import settings
from django.contrib.admin.options import IS_POPUP_VAR
from django.utils import timezone, translation
from django.utils.formats import date_format
from django.utils.translation import gettext_lazy as _
from django.views.generic import TemplateView
from django_tenants import utils as tenant_utils
from unfold.views import UnfoldSiteViewMixin

from releases.enum import Area, Kind
from releases.models import WhatsNewEntry
from releases.visibility import unread_count, visible_entries
from user.models import UserAccount

KIND_BADGE_VARIANTS: dict[str, str] = {
    Kind.NEW: "primary",
    Kind.IMPROVED: "info",
    Kind.FIXED: "warning",
    Kind.REMOVED: "danger",
}

_AREA_ORDER: tuple[str, ...] = tuple(Area.values)


def _active_language_code() -> str:
    """Reader's active admin language code (e.g. ``"el"`` or ``"en"``)."""
    lang = translation.get_language() or settings.LANGUAGE_CODE
    return lang.split("-")[0]


def _guide_url(guide: str, lang_code: str) -> str:
    """Build the admin-guide link for *guide* in *lang_code*, or ``""``."""
    docs_base = settings.ADMIN_DOCS_URL.rstrip("/")
    if not docs_base or not guide:
        return ""
    prefix = "/el" if lang_code == "el" else ""
    guide_path = guide if guide.startswith("/") else f"/{guide}"
    return f"{docs_base}{prefix}{guide_path}"


@dataclass(frozen=True, slots=True)
class RenderedEntry:
    entry_id: str
    kind: str
    kind_label: str
    kind_variant: str
    area: str
    area_label: str
    title: str
    body: str
    guide_url: str
    published_date: str


def _render_entry(entry: WhatsNewEntry, lang_code: str) -> RenderedEntry:
    local_published = timezone.localtime(entry.published_at)
    return RenderedEntry(
        entry_id=entry.entry_id,
        kind=entry.kind,
        kind_label=str(entry.get_kind_display()),
        kind_variant=KIND_BADGE_VARIANTS.get(entry.kind, "default"),
        area=entry.area,
        area_label=str(entry.get_area_display()),
        title=entry.safe_translation_getter(
            "title", language_code=lang_code, any_language=True
        )
        or "",
        body=entry.safe_translation_getter(
            "body", language_code=lang_code, any_language=True
        )
        or "",
        guide_url=_guide_url(entry.guide, lang_code),
        published_date=date_format(local_published, "DATE_FORMAT"),
    )


def _group_by_area(
    entries: list[WhatsNewEntry], lang_code: str
) -> list[dict[str, Any]]:
    buckets: dict[str, list[RenderedEntry]] = {}
    for entry in entries:
        buckets.setdefault(entry.area, []).append(
            _render_entry(entry, lang_code)
        )

    area_labels = {choice.value: str(choice.label) for choice in Area}
    ordered_areas = [a for a in _AREA_ORDER if a in buckets]
    ordered_areas.extend(a for a in buckets if a not in area_labels)
    return [
        {
            "area": area,
            "label": area_labels.get(area, area),
            "entries": buckets[area],
        }
        for area in ordered_areas
    ]


def _group_by_month(
    entries: list[WhatsNewEntry], lang_code: str
) -> list[dict[str, Any]]:
    buckets: OrderedDict[tuple[int, int], dict[str, Any]] = OrderedDict()
    for entry in entries:
        local_dt = timezone.localtime(entry.published_at)
        key = (local_dt.year, local_dt.month)
        group = buckets.get(key)
        if group is None:
            group = {
                "label": date_format(local_dt, "F Y"),
                "entries": [],
            }
            buckets[key] = group
        group["entries"].append(_render_entry(entry, lang_code))
    return list(buckets.values())


class WhatsNewView(UnfoldSiteViewMixin, TemplateView):
    """Admin What's New & Changelog page (store admin and control plane)."""

    title = _("What's new")
    permission_required = ()
    template_name = "admin/whats_new.html"

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        request = self.request
        user = request.user
        seen_at = getattr(user, "whats_new_seen_at", None)

        entries = list(
            visible_entries(request).order_by("-published_at", "-pk")
        )
        unread_entries = [
            entry
            for entry in entries
            if seen_at is not None and entry.published_at > seen_at
        ]

        # Advance ONLY the caller's own watermark in the public schema,
        # AFTER reading the unread list so this page still shows what was new.
        now = timezone.now()
        with tenant_utils.schema_context(tenant_utils.get_public_schema_name()):
            UserAccount.objects.filter(pk=user.pk).update(whats_new_seen_at=now)
        user.whats_new_seen_at = now

        context = super().get_context_data(**kwargs)

        lang_code = _active_language_code()
        active_tab = (
            "changelog" if request.GET.get("tab") == "changelog" else "new"
        )
        assert self.admin_site is not None
        base_url = urls.reverse(
            f"{self.admin_site.name}:whats-new",
            urlconf=getattr(request, "urlconf", None),
            current_app=self.admin_site.name,
        )
        tabs = [
            {
                "title": _("What's new"),
                "link": base_url,
                "active": active_tab == "new",
            },
            {
                "title": _("Changelog"),
                "link": f"{base_url}?tab=changelog",
                "active": active_tab == "changelog",
            },
        ]

        context.update(
            {
                "active_tab": active_tab,
                "tabs": tabs,
                "unread_groups": _group_by_area(unread_entries, lang_code),
                "changelog_groups": _group_by_month(entries, lang_code),
            }
        )
        return context


class AdminWhatsNewMixin:
    """Header button, unread badge and ``whats-new/`` page for both sites."""

    def each_context(self, request):
        context = super().each_context(request)
        is_popup = IS_POPUP_VAR in request.GET or IS_POPUP_VAR in request.POST
        if not is_popup and context.get("has_permission"):
            context["whats_new_url"] = urls.reverse(
                f"{self.name}:whats-new",
                urlconf=getattr(request, "urlconf", None),
                current_app=self.name,
            )
            context["whats_new_unread"] = unread_count(request)
        else:
            context["whats_new_url"] = ""
            context["whats_new_unread"] = 0
        return context

    def get_urls(self):
        return [
            urls.path(
                "whats-new/",
                self.admin_view(WhatsNewView.as_view(admin_site=self)),
                name="whats-new",
            ),
            *super().get_urls(),
        ]
