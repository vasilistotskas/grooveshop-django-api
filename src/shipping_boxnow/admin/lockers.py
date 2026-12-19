"""The BOX NOW locker admin and its sync."""

import logging

from django import urls
from django.contrib import admin, messages
from django.http import HttpRequest, HttpResponse
from django.utils.translation import gettext_lazy as _
from unfold.contrib.filters.admin import RangeDateTimeFilter
from unfold.dataclasses import ActionDialog
from unfold.decorators import action
from unfold.enums import ActionVariant

from admin.base import BaseModelAdmin
from admin.responses import hx_redirect
from shipping_boxnow.locks import writing_lockers
from shipping_boxnow.models import BoxNowLocker
from shipping_boxnow.services.lockers import BoxNowLockers

logger = logging.getLogger(__name__)


@admin.register(BoxNowLocker)
class BoxNowLockerAdmin(BaseModelAdmin):
    list_display = (
        "external_id",
        "name",
        "postal_code",
        "address_line_1",
        "is_active",
        "last_synced_at",
    )
    list_filter = (
        "is_active",
        "type",
        "country_code",
        ("last_synced_at", RangeDateTimeFilter),
    )
    search_fields = (
        "external_id",
        "name",
        "postal_code",
        "address_line_1",
        "address_line_2",
    )
    readonly_fields = (
        "uuid",
        "last_synced_at",
        "created_at",
        "updated_at",
    )
    fieldsets = (
        (
            _("Identification"),
            {
                "fields": (
                    "uuid",
                    "external_id",
                    "type",
                    "is_active",
                ),
            },
        ),
        (
            _("Location"),
            {
                "fields": (
                    "name",
                    "title",
                    "address_line_1",
                    "address_line_2",
                    "postal_code",
                    "country_code",
                    "lat",
                    "lng",
                    "note",
                ),
            },
        ),
        (
            _("Media & Sync"),
            {
                "fields": (
                    "image_url",
                    "last_synced_at",
                    "created_at",
                    "updated_at",
                ),
            },
        ),
    )
    actions_list = ["sync_from_boxnow"]

    @action(
        description=_("Sync lockers from BoxNow API"),
        permissions=["change"],
        variant=ActionVariant.INFO,
        icon="sync",
        dialog=ActionDialog(
            title=_("Sync lockers from BOX NOW"),
            description=_(
                "Fetches every active locker from BOX NOW and updates the list: "
                "new ones are added and removed ones are deactivated."
            ),
        ),
    )
    def sync_from_boxnow(
        self, request: HttpRequest, form, object_id=None, **kwargs
    ) -> HttpResponse:
        """Fetch and upsert every active APM location from BoxNow's
        destination API — the whole set, never a selection."""
        try:
            result = BoxNowLockers.sync_lockers()
            messages.success(
                request,
                _(
                    "BoxNow locker sync complete: %(created)d created, "
                    "%(updated)d updated, %(deactivated)d deactivated, "
                    "%(skipped_no_country)d skipped (no country)."
                )
                % {
                    "created": result.get("created", 0),
                    "updated": result.get("updated", 0),
                    "deactivated": result.get("deactivated", 0),
                    "skipped_no_country": result.get("skipped_no_country", 0),
                },
            )
        except Exception as exc:
            logger.exception("BoxNow locker sync failed")
            messages.error(
                request,
                _("Locker sync failed: %(err)s") % {"err": str(exc)},
            )
        return hx_redirect(
            urls.reverse(
                f"{self.admin_site.name}:shipping_boxnow_boxnowlocker_changelist"
            )
        )

    def delete_queryset(self, request: HttpRequest, queryset) -> None:
        """A bulk delete writes many lockers in one transaction, like the
        sync and the catalogue, so it takes its turn with them
        (``shipping_boxnow.locks``)."""
        with writing_lockers():
            super().delete_queryset(request, queryset)
