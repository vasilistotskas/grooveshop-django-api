"""The catalogue files of the store: what was asked for, how far it is, and
its download. An import has a page of its own
(``product.admin.catalogue_import``)."""

from __future__ import annotations

from django import urls
from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied
from django.http import (
    FileResponse,
    Http404,
    HttpRequest,
    HttpResponseRedirect,
)
from django.http.response import HttpResponseBase
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from unfold.decorators import display

from admin.base import BaseModelAdmin
from product.admin.catalogue_import import (
    CONTENT_TYPES,
    CatalogueImportPage,
    is_import,
)
from product.enum.catalogue import CatalogueFileFormat, CatalogueJobStatus
from product.models.catalogue_job import CatalogueJob
from product.models.product import COST_PRICE_PERMISSION

STATUS_VARIANT: dict[str, str] = {
    CatalogueJobStatus.PENDING: "info",
    CatalogueJobStatus.RUNNING: "info",
    CatalogueJobStatus.READY: "success",
    CatalogueJobStatus.FAILED: "danger",
    CatalogueJobStatus.REVIEW: "warning",
    CatalogueJobStatus.ASKING: "warning",
    CatalogueJobStatus.APPLYING: "info",
    CatalogueJobStatus.DONE: "success",
}


def may_download(request: HttpRequest, job: CatalogueJob) -> bool:
    return not job.with_cost_price or request.user.has_perm(
        COST_PRICE_PERMISSION
    )


@admin.register(CatalogueJob)
class CatalogueJobAdmin(CatalogueImportPage, BaseModelAdmin):
    """Read only: ``product.catalogue.jobs`` and ``.imports`` write the rows."""

    list_select_related = ("catalogue_import",)

    list_display = (
        "file_display",
        "status_display",
        "products",
        "with_cost_price",
        "requested_by_display",
        "created_at",
    )
    list_filter = ("status", "file_format")
    ordering = ("-created_at",)
    # Nothing that changes while the job runs: only the card above the
    # fields asks for itself again.
    fields = (
        "file_format",
        "with_cost_price",
        "requested_by_display",
        "created_at",
    )
    readonly_fields = ("requested_by_display",)
    change_form_before_template = "admin/product/catalogue_job.html"

    # Whoever sees the products sees their files.
    def has_view_permission(self, request, obj=None) -> bool:
        return request.user.has_perm("product.view_product")

    def has_module_permission(self, request) -> bool:
        return self.has_view_permission(request)

    def has_add_permission(self, request) -> bool:
        return False

    def has_change_permission(self, request, obj=None) -> bool:
        return False

    def has_delete_permission(self, request, obj=None) -> bool:
        return False

    def get_queryset(self, request):
        return super().get_queryset(request).prefetch_related("requested_by")

    @display(description=_("File"), ordering="pk")
    def file_display(self, obj: CatalogueJob) -> str:
        if not obj.file_format:
            return str(obj)
        return f"{obj} ({obj.get_file_format_display()})"

    @display(description=_("Status"), ordering="status", label=STATUS_VARIANT)
    def status_display(self, obj: CatalogueJob):
        return obj.status, obj.get_status_display()

    @display(description=_("Products"))
    def products(self, obj: CatalogueJob) -> int:
        return obj.total

    @display(description=_("Requested by"))
    def requested_by_display(self, obj: CatalogueJob) -> str:
        user = obj.requested_by
        if user is None:
            return "—"
        return user.get_full_name() or user.get_username() or "—"

    def render_change_form(
        self, request, context, add=False, change=False, form_url="", obj=None
    ):
        if obj is not None:
            context["job"] = obj
            context["percent"] = (
                round(100 * obj.done / obj.total) if obj.total else 0
            )
            context["may_download"] = may_download(request, obj)
        return super().render_change_form(
            request, context, add, change, form_url, obj
        )

    def change_view(self, request, object_id, form_url="", extra_context=None):
        if is_import(object_id):
            return self.import_page(request, int(object_id))
        return super().change_view(request, object_id, form_url, extra_context)

    def get_urls(self):
        return [
            *self.import_urls(),
            urls.path(
                "<uuid:uuid>/download/",
                self.admin_site.admin_view(self.download_view),
                name="product_cataloguejob_download",
            ),
            *super().get_urls(),
        ]

    def download_view(self, request: HttpRequest, uuid) -> HttpResponseBase:
        """The only reader of a catalogue file: no address serves it."""
        if not self.has_view_permission(request):
            raise PermissionDenied
        job = CatalogueJob.objects.filter(uuid=uuid).first()
        if job is None:
            raise Http404
        if not may_download(request, job):
            raise PermissionDenied
        if job.is_downloadable:
            try:
                file = job.file.open("rb")
            except FileNotFoundError:
                # The sweep deletes a file once its week is over, which can
                # be since the check above. Within the week it is a fault.
                if job.is_downloadable:
                    raise
            else:
                made_on = timezone.localtime(job.created_at).date()
                extension = job.file_format.lower()
                content_type = CONTENT_TYPES[
                    CatalogueFileFormat(job.file_format)
                ]
                return FileResponse(
                    file,
                    as_attachment=True,
                    filename=f"catalogue-{made_on.isoformat()}.{extension}",
                    content_type=content_type,
                )
        messages.error(request, _("This file can no longer be downloaded."))
        return HttpResponseRedirect(
            urls.reverse("admin:product_cataloguejob_change", args=[job.pk])
        )
