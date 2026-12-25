"""The product list's files: the export of the selected products or of all
the list shows, and the import. Each starts a background job and opens its
page."""

from __future__ import annotations

from urllib.parse import urlsplit

from django import forms, urls
from django.conf import settings
from django.contrib import admin, messages
from django.contrib.admin.helpers import ACTION_CHECKBOX_NAME
from django.contrib.admin.options import IncorrectLookupParameters
from django.core.files.uploadedfile import UploadedFile
from django.db import transaction
from django.http import (
    HttpRequest,
    HttpResponse,
    HttpResponseBadRequest,
    HttpResponseRedirect,
    QueryDict,
)
from django.template.defaultfilters import filesizeformat
from django.template.response import TemplateResponse
from django.utils.translation import gettext_lazy as _
from unfold.dataclasses import ActionDialog
from unfold.decorators import action
from unfold.forms import BaseDialogForm
from unfold.widgets import (
    UnfoldAdminFileFieldWidget,
    UnfoldAdminSelectWidget,
    UnfoldBooleanSwitchWidget,
)

from admin.docs import active_language_code
from admin.responses import hx_redirect
from product.catalogue import imports, jobs
from product.catalogue.reading import FileRefused
from product.enum.catalogue import CatalogueFileFormat
from product.managers.product import ProductQuerySet
from product.models.catalogue_job import IMPORT_PERMISSION
from product.models.product import COST_PRICE_PERMISSION
from product.tasks import check_catalogue_import, export_catalogue
from tenant import celery as tenant_celery


class ExportCatalogueForm(BaseDialogForm):
    file_format = forms.ChoiceField(
        label=_("Format"),
        choices=CatalogueFileFormat.choices,
        widget=UnfoldAdminSelectWidget,
        help_text=_(
            "Excel keeps every code as it is and comes with instructions. CSV "
            "is for other programs: a spreadsheet that opens it can shorten "
            "codes or turn them into dates."
        ),
    )
    with_cost_price = forms.BooleanField(
        label=_("With the cost price"),
        required=False,
        widget=UnfoldBooleanSwitchWidget,
        help_text=_("Only an owner can then download the file."),
    )

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        if not self.request.user.has_perm(COST_PRICE_PERMISSION):
            del self.fields["with_cost_price"]


class ImportCatalogueForm(forms.Form):
    file = forms.FileField(
        label=_("File"),
        widget=UnfoldAdminFileFieldWidget(attrs={"accept": ".xlsx,.csv"}),
        help_text=_(
            "Excel (XLSX) or CSV. The first row names the columns, as in an "
            "exported file. Leave out what you do not want to change."
        ),
    )
    create_names = forms.BooleanField(
        label=_("Create new brands, tags and attribute values"),
        required=False,
        initial=True,
        widget=UnfoldBooleanSwitchWidget,
        help_text=_(
            "When the file names one your store does not have. You see each "
            "of them before anything is created."
        ),
    )
    create_structure = forms.BooleanField(
        label=_("Create new categories and attributes"),
        required=False,
        widget=UnfoldBooleanSwitchWidget,
        help_text=_(
            "Otherwise a row that names one your store does not have is an "
            "error."
        ),
    )
    publish_new = forms.BooleanField(
        label=_("Show new products in the store"),
        required=False,
        widget=UnfoldBooleanSwitchWidget,
        help_text=_(
            "Otherwise new products and categories stay hidden until you "
            "show them."
        ),
    )

    replace_pictures = forms.BooleanField(
        label=_("Replace the pictures of a product"),
        required=False,
        widget=UnfoldBooleanSwitchWidget,
        help_text=_(
            "Otherwise the pictures of the file are added to those a product "
            "has. The old ones go only after all the new ones of the product "
            "are stored."
        ),
    )
    refetch_pictures = forms.BooleanField(
        label=_("Fetch the pictures again"),
        required=False,
        widget=UnfoldBooleanSwitchWidget,
        help_text=_(
            "When a picture was changed at its address. Otherwise one that a "
            "product has from the same address is not fetched."
        ),
    )

    def clean_file(self) -> UploadedFile:
        upload = self.cleaned_data["file"]
        if upload.size > settings.CATALOGUE_IMPORT_MAX_BYTES:
            raise forms.ValidationError(
                _("The file is larger than %(limit)s."),
                code="too_large",
                params={
                    "limit": filesizeformat(settings.CATALOGUE_IMPORT_MAX_BYTES)
                },
            )
        return upload


class CatalogueFilesMixin(admin.ModelAdmin):
    """The product admin's exports and its import."""

    #: Its page is read with GET; its POST only uploads.
    read_actions = frozenset({"import_file"})

    def has_import_catalogue_permission(self, request: HttpRequest) -> bool:
        return request.user.has_perm(IMPORT_PERMISSION)

    @action(
        description=_("Import from file"),
        url_path="import-file",
        icon="upload",
        # By its name in the database, Unfold's check would look for it there
        # before the migration that brings it has run, and stop the release.
        permissions=["import_catalogue"],
    )
    def import_file(self, request: HttpRequest) -> HttpResponse:
        """Upload a file. Its check opens next; it changes nothing by
        itself."""
        form = ImportCatalogueForm(request.POST or None, request.FILES or None)
        if form.is_valid():
            try:
                with transaction.atomic():
                    job = imports.request_import(
                        request.user,
                        form.cleaned_data["file"],
                        may_set_cost=request.user.has_perm(
                            COST_PRICE_PERMISSION
                        ),
                        language=active_language_code(),
                        publish_new=form.cleaned_data["publish_new"],
                        create_names=form.cleaned_data["create_names"],
                        create_structure=form.cleaned_data["create_structure"],
                        replace_pictures=form.cleaned_data["replace_pictures"],
                        refetch_pictures=form.cleaned_data["refetch_pictures"],
                    )
                    tenant_celery.dispatch_on_commit(
                        check_catalogue_import, [job.pk]
                    )
            except (FileRefused, imports.NotNow) as refused:
                form.add_error("file", refused.why)
            else:
                return HttpResponseRedirect(
                    urls.reverse(
                        "admin:product_cataloguejob_change", args=[job.pk]
                    )
                )
        return TemplateResponse(
            request,
            "admin/product/import_catalogue.html",
            {
                **self.admin_site.each_context(request),
                "title": _("Import products from a file"),
                "opts": self.model._meta,
                "form": form,
                "max_rows": settings.CATALOGUE_IMPORT_MAX_ROWS,
            },
        )

    def _start_export(
        self, request: HttpRequest, products: ProductQuerySet, form
    ) -> str | None:
        """Start the export of *products* and return its page's address;
        ``None``, and staff are told, when there are none."""
        ids = list(
            products.exclude_deleted()
            .order_by("pk")
            .values_list("pk", flat=True)
            .distinct()
        )
        if not ids:
            messages.error(request, _("There are no products to export."))
            return None
        with transaction.atomic():
            job = jobs.request_export(
                request.user,
                ids,
                file_format=form.cleaned_data["file_format"],
                with_cost_price=form.cleaned_data.get("with_cost_price", False),
                language=active_language_code(),
            )
            tenant_celery.dispatch_on_commit(export_catalogue, [job.pk])
        return urls.reverse("admin:product_cataloguejob_change", args=[job.pk])

    @action(
        description=_("Export the selected products"),
        icon="download",
        permissions=["view"],
    )
    def export_selected(
        self, request: HttpRequest, queryset: ProductQuerySet
    ) -> HttpResponse | None:
        """Ask for the format, then export the selection. A page of its own,
        as ``apply_custom_discount``: Unfold has no dialog for an action over
        a selection."""
        form = ExportCatalogueForm(
            request=request,
            data=request.POST if "_form_submitted" in request.POST else None,
        )
        if form.is_valid():
            page = self._start_export(request, queryset, form)
            return HttpResponseRedirect(page) if page else None
        across = request.POST.get("select_across") == "1"
        selected = request.POST.getlist(ACTION_CHECKBOX_NAME)
        return TemplateResponse(
            request,
            "admin/product/export_catalogue.html",
            {
                **self.admin_site.each_context(request),
                "title": _("Export the selected products"),
                "opts": self.model._meta,
                "form": form,
                "count": queryset.count(),
                "select_across": across,
                # With all of them selected, one stands for the rest.
                "selected": selected[:1] if across else selected,
            },
        )

    @action(
        description=_("Export the list"),
        url_path="export-list",
        icon="download",
        permissions=["view"],
        dialog=ActionDialog(
            title=_("Export the list"),
            description=_(
                "All the products the list shows with its present search and "
                "filters, on every page."
            ),
            form_class=ExportCatalogueForm,
            form_submit_text=_("Export"),
        ),
    )
    def export_list(self, request: HttpRequest, form) -> HttpResponse:
        # The dialog is posted to an address of its own; htmx names the page
        # it was opened on, with the list's search and filters.
        opened_on = request.headers.get("HX-Current-URL")
        if opened_on is None:
            return HttpResponseBadRequest()
        query = urlsplit(opened_on).query
        request.GET = QueryDict(query)
        try:
            listed = self.get_changelist_instance(request).queryset
        except IncorrectLookupParameters:
            return HttpResponseBadRequest()
        page = self._start_export(request, listed, form)
        the_list = urls.reverse("admin:product_product_changelist")
        return hx_redirect(page or f"{the_list}?{query}")
