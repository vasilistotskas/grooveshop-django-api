"""The page of one import, or of the undo of one: what it would change, and
the buttons that let it. Mixed into ``CatalogueJobAdmin``."""

from __future__ import annotations

import tempfile
from collections import defaultdict
from collections.abc import Iterator, Mapping
from decimal import Decimal
from itertools import takewhile
from typing import IO, Any

from django import urls
from django.conf import settings
from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Case, Q, QuerySet, Value, When
from django.http import (
    FileResponse,
    Http404,
    HttpRequest,
    HttpResponse,
    HttpResponseRedirect,
)
from django.http.response import HttpResponseBase
from django.template.response import TemplateResponse
from django.utils.formats import number_format
from django.utils.translation import get_language, gettext
from django.utils.translation import gettext_lazy as _
from django.views.decorators.http import require_POST

from core.utils.i18n import store_language
from product.admin.catalogue_questions import CatalogueQuestionsForm
from product.catalogue import cells, given_back, imports
from product.catalogue.cells import Stored
from product.catalogue.changes import STOCK
from product.catalogue.checking import COST, GROSS, KINDS
from product.catalogue.columns import COLUMNS
from product.catalogue.relations import GROUP
from product.enum.catalogue import (
    CatalogueFileFormat,
    CatalogueJobKind,
    CatalogueJobStatus,
    CatalogueNameKind,
    CataloguePictureState,
    CatalogueRowAction,
    CatalogueRowState,
)
from product.models.catalogue_import import (
    CatalogueImport,
    CatalogueImportName,
    CatalogueImportPicture,
    CatalogueImportRow,
)
from product.models.catalogue_job import IMPORT_PERMISSION, CatalogueJob
from product.models.product import COST_PRICE_PERMISSION, Product
from product.models.variant_group import ProductVariantGroup
from product.tasks import apply_catalogue_import, check_catalogue_import
from tenant import celery as tenant_celery

#: The type a download of each format is served as.
CONTENT_TYPES = {
    CatalogueFileFormat.XLSX: (
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    ),
    CatalogueFileFormat.CSV: "text/csv; charset=utf-8",
}

ROWS_PER_PAGE = 50
NAMES_PER_PAGE = 50
#: Of a long text, how much is shown and how much before the first change.
_EXCERPT, _LEAD = 160, 30

_HEADINGS = {column.key: column.heading for column in COLUMNS}

#: The rows a tab shows, and its label.
SHOWN = {
    "errors": (Q(action=CatalogueRowAction.ERROR), _("Errors")),
    "warnings": (
        ~Q(problems=[])
        & ~Q(
            action__in=(CatalogueRowAction.ERROR, CatalogueRowAction.LEFT_OUT)
        ),
        _("Warnings"),
    ),
    "new": (Q(action=CatalogueRowAction.CREATE), _("New products")),
    "changes": (Q(action=CatalogueRowAction.UPDATE), _("Changes")),
    "removed": (Q(action=CatalogueRowAction.DELETE), _("Removed products")),
    "left_out": (
        Q(action=CatalogueRowAction.LEFT_OUT),
        _("Not imported"),
    ),
    "left": (
        Q(state__in=(CatalogueRowState.PARTLY, CatalogueRowState.FAILED)),
        _("Not applied in full"),
    ),
    "pictures": (
        Q(
            pk__in=CatalogueImportPicture.objects.filter(
                state=CataloguePictureState.FAILED
            ).values("row_id")
        ),
        _("Pictures that failed"),
    ),
    "all": (Q(), _("All rows")),
}


def _shown_value(key: str, value: Stored) -> str:
    if value is None or value == "":
        return gettext("empty")
    kind = KINDS[key]
    if kind is cells.FLAG:
        return gettext("Yes") if value else gettext("No")
    if kind is cells.MONEY:
        return number_format(Decimal(value), 2)
    if kind in (cells.NUMBER, cells.QUANTITY, cells.MEASURE):
        return number_format(Decimal(value))
    return str(value)


def _excerpts(before: str, after: str) -> tuple[str, str]:
    """Two long texts from shortly before where they part."""
    if max(len(before), len(after)) <= _EXCERPT:
        return before, after
    same = sum(
        1
        for _pair in takewhile(
            lambda pair: pair[0] == pair[1], zip(before, after, strict=False)
        )
    )
    start = max(0, same - _LEAD)

    def excerpt(text: str) -> str:
        shown = text[start : start + _EXCERPT]
        return (
            f"{'…' if start else ''}{shown}"
            f"{'…' if start + _EXCERPT < len(text) else ''}"
        )

    return excerpt(before), excerpt(after)


class CatalogueImportPage(admin.ModelAdmin):
    """What ``CatalogueJobAdmin`` shows and does for an import."""

    def _import_or_404(self, request: HttpRequest, pk: int) -> CatalogueImport:
        if not request.user.has_perm(IMPORT_PERMISSION):
            raise PermissionDenied
        this = (
            CatalogueImport.objects.select_related("job").filter(job=pk).first()
        )
        if this is None:
            raise Http404
        return this

    def _may_see_cost(self, request: HttpRequest) -> bool:
        return request.user.has_perm(COST_PRICE_PERMISSION)

    def import_urls(self) -> list[Any]:
        view = self.admin_site.admin_view
        return [
            urls.path(
                f"<int:pk>/{name}/",
                view(method),
                name=f"product_cataloguejob_{name}",
            )
            for name, method in (
                ("answer", require_POST(self.answer_view)),
                ("apply", require_POST(self.apply_view)),
                ("stop", require_POST(self.stop_view)),
                ("undo", require_POST(self.undo_view)),
                ("pictures", require_POST(self.pictures_view)),
                ("report", self.report_view),
                ("before", self.before_view),
                ("not_applied", self.not_applied_view),
            )
        ]

    def _page(self, pk: int) -> HttpResponseRedirect:
        return HttpResponseRedirect(
            urls.reverse("admin:product_cataloguejob_change", args=[pk])
        )

    def answer_view(self, request: HttpRequest, pk: int) -> HttpResponse:
        """Let the check go on with what the file does not say."""
        this = self._import_or_404(request, pk)
        if this.questions is None:
            raise Http404
        form = CatalogueQuestionsForm(this, request.POST)
        if not form.is_valid():
            return self.import_page(request, pk, form)
        try:
            with transaction.atomic():
                imports.answer(
                    pk,
                    form.answers(),
                    create_structure=form.cleaned_data["create_structure"],
                )
                tenant_celery.dispatch_on_commit(check_catalogue_import, [pk])
        except imports.NotNow as refused:
            messages.error(request, refused.why)
        return self._page(pk)

    def apply_view(self, request: HttpRequest, pk: int) -> HttpResponse:
        self._import_or_404(request, pk)
        try:
            with transaction.atomic():
                imports.start_applying(
                    pk,
                    request.user,
                    skip_errors=request.POST.get("skip_errors") == "on",
                    may_set_cost=self._may_see_cost(request),
                )
                tenant_celery.dispatch_on_commit(apply_catalogue_import, [pk])
        except imports.NotNow as refused:
            messages.error(request, refused.why)
        return self._page(pk)

    def stop_view(self, request: HttpRequest, pk: int) -> HttpResponse:
        self._import_or_404(request, pk)
        try:
            imports.stop(pk)
        except imports.NotNow as refused:
            messages.error(request, refused.why)
        return self._page(pk)

    def pictures_view(self, request: HttpRequest, pk: int) -> HttpResponse:
        """Fetch the pictures that are left once more."""
        self._import_or_404(request, pk)
        try:
            with transaction.atomic():
                imports.go_on_with_pictures(pk)
                tenant_celery.dispatch_on_commit(apply_catalogue_import, [pk])
        except imports.NotNow as refused:
            messages.error(request, refused.why)
        return self._page(pk)

    def undo_view(self, request: HttpRequest, pk: int) -> HttpResponse:
        """Work out what the undo of an import would change, and show it."""
        self._import_or_404(request, pk)
        try:
            with transaction.atomic():
                job = imports.request_undo(
                    pk,
                    request.user,
                    language=get_language() or store_language(),
                )
                tenant_celery.dispatch_on_commit(
                    check_catalogue_import, [job.pk]
                )
        except imports.NotNow as refused:
            messages.error(request, refused.why)
            return self._page(pk)
        return self._page(job.pk)

    def _to_download(self, request: HttpRequest, pk: int) -> CatalogueImport:
        """The import whose values are to leave in a file."""
        this = self._import_or_404(request, pk)
        if this.job.with_cost_price and not self._may_see_cost(request):
            raise PermissionDenied
        return this

    @staticmethod
    def _xlsx(file: IO[bytes], name: str) -> FileResponse:
        return FileResponse(
            file,
            as_attachment=True,
            filename=f"catalogue-import-{name}.xlsx",
            content_type=CONTENT_TYPES[CatalogueFileFormat.XLSX],
        )

    def report_view(self, request: HttpRequest, pk: int) -> HttpResponseBase:
        this = self._to_download(request, pk)
        if not this.has_report:
            raise Http404
        return self._xlsx(this.report.open("rb"), f"{pk}-errors")

    def before_view(self, request: HttpRequest, pk: int) -> HttpResponseBase:
        this = self._to_download(request, pk)
        if not this.can_give_back or not this.rows.all().written().exists():
            raise Http404
        file = tempfile.TemporaryFile()  # noqa: SIM115
        given_back.write_before(this, file)
        file.seek(0)
        return self._xlsx(file, f"{pk}-before")

    def not_applied_view(
        self, request: HttpRequest, pk: int
    ) -> HttpResponseBase:
        this = self._to_download(request, pk)
        if not this.can_give_back or not this.rows.all().not_written().exists():
            raise Http404
        file = tempfile.TemporaryFile()  # noqa: SIM115
        given_back.write_not_applied(this, file)
        file.seek(0)
        return self._xlsx(file, f"{pk}-not-applied")

    def import_page(
        self,
        request: HttpRequest,
        pk: int,
        questions: CatalogueQuestionsForm | None = None,
    ) -> HttpResponse:
        this = self._import_or_404(request, pk)
        job = this.job
        if job.status != CatalogueJobStatus.ASKING:
            questions = None
        elif questions is None:
            questions = CatalogueQuestionsForm(this)
        may_see_cost = self._may_see_cost(request)
        tabs = self._tabs(this)
        shown = request.GET.get("show")
        if shown not in tabs:
            # What went wrong in an import that ran, else every row: the
            # errors, then the changes that Apply would make.
            shown = "left" if "left" in tabs else "all"
        page = Paginator(self._rows(this, shown), ROWS_PER_PAGE).get_page(
            request.GET.get("page")
        )
        names = Paginator(self._names(this), NAMES_PER_PAGE).get_page(
            request.GET.get("names")
        )
        return TemplateResponse(
            request,
            "admin/product/catalogue_undo.html"
            if this.is_undo
            else "admin/product/catalogue_import.html",
            {
                **self.admin_site.each_context(request),
                "title": str(job),
                "opts": self.opts,
                "original": job,
                "job": job,
                "this": this,
                "questions": questions,
                "percent": self._percent(this),
                "counts": self._counts(this),
                "tabs": tabs,
                "shown": shown,
                "page": page,
                "rows": list(
                    self._shown(
                        page.object_list,
                        may_see_cost,
                        is_over=job.status != CatalogueJobStatus.REVIEW,
                        called=this.called,
                    )
                ),
                "names": names,
                "named": [self._shown_name(name) for name in names],
                "sets_stock": this.rows.filter(
                    action=CatalogueRowAction.UPDATE, sets_stock=True
                ).count(),
                # A group only has the titles that the file gives it.
                "new_names": this.names.exclude(
                    kind=CatalogueNameKind.GROUP
                ).exists(),
                "names_language": dict(settings.LANGUAGES)[store_language()],
                "new_categories": this.names.filter(
                    kind=CatalogueNameKind.CATEGORY
                ).exists(),
                "changes_something": this.to_apply > 0
                or (
                    this.names.all().waiting().exists()
                    if this.is_undo
                    else names.paginator.count > 0
                ),
                "names_to_remove": this.names.all()
                .waiting()
                .filter(titles={})
                .count()
                if this.is_undo
                else 0,
                "has_failed": this.failed > 0
                or (this.is_undo and this.names.all().failed().exists()),
                "can_be_undone": this.can_be_undone,
                "pictures": self._pictures(this),
                "undos": CatalogueImport.objects.filter(undoes=this)
                .select_related("job")
                .order_by("-pk"),
                "may_apply": may_see_cost or not job.with_cost_price,
                "has_before": this.can_give_back
                and this.rows.all().written().exists(),
                "not_applied": this.to_apply - this.created - this.applied
                if this.can_give_back
                else 0,
                "needs_owner": job.with_cost_price and not may_see_cost,
            },
        )

    @staticmethod
    def _percent(this: CatalogueImport) -> int:
        if this.job.status != CatalogueJobStatus.APPLYING or not this.to_apply:
            return 0
        return round(100 * this.job.done / this.to_apply)

    @staticmethod
    def _pictures(this: CatalogueImport) -> dict[str, Any]:
        """How far the pictures are, once the rows are applied."""
        left = this.pictures.all().waiting().count()
        done = this.pictures_total - left
        return {
            "left": left,
            "done": done,
            "percent": round(100 * done / this.pictures_total)
            if this.pictures_total
            else 0,
            "are_next": this.job.status == CatalogueJobStatus.APPLYING
            and left > 0
            and not this.rows.all().waiting().exists(),
            "can_go_on": this.can_go_on_with_pictures,
        }

    @staticmethod
    def _names(this: CatalogueImport) -> QuerySet[CatalogueImportName]:
        """What else the import would make; first what is most likely a typing
        error, then what is hardest to undo."""
        kinds = (
            CatalogueNameKind.CATEGORY,
            CatalogueNameKind.ATTRIBUTE,
            CatalogueNameKind.GROUP,
            CatalogueNameKind.BRAND,
            CatalogueNameKind.TAG,
            CatalogueNameKind.VALUE,
        )
        return this.names.annotate(
            place=Case(
                When(~Q(near=""), then=Value(-1)),
                *(
                    When(kind=kind, then=Value(place))
                    for place, kind in enumerate(kinds)
                ),
            )
        ).order_by("place", "pk")

    @staticmethod
    def _shown_name(name: CatalogueImportName) -> dict[str, Any]:
        return {
            "entry": name,
            "titles": [
                {
                    "heading": _HEADINGS[f"variant_group_name_{language}"](),
                    "is_new": before is None,
                    "before": before or gettext("empty"),
                    "after": after or gettext("empty"),
                }
                for language, (before, after) in name.titles.items()
            ],
            "without_title": name.kind == CatalogueNameKind.GROUP
            and not name.titles,
        }

    @staticmethod
    def _counts(this: CatalogueImport) -> list[tuple[Any, int, str]]:
        """(label, count, tone) of each figure worth showing."""
        checked = [
            (_("New products"), this.to_create, "primary"),
            (_("To change"), this.to_update, "primary"),
            (_("Without a change"), this.unchanged, "info"),
            (_("With warnings"), this.with_warnings, "warning"),
            (_("With errors"), this.with_errors, "danger"),
            *(
                [(_("Not imported"), this.left_out, "info")]
                if this.left_out
                else []
            ),
        ]
        if this.is_undo:
            checked = [
                (_("To change"), this.to_update, "primary"),
                (_("To remove"), this.to_delete, "primary"),
                (_("Without a change"), this.unchanged, "info"),
                (_("With warnings"), this.with_warnings, "warning"),
            ]
        if this.applied_at is None:
            return checked
        return [
            *checked,
            (_("Removed"), this.deleted, "success")
            if this.is_undo
            else (_("Created"), this.created, "success"),
            (_("Applied"), this.applied, "success"),
            (_("Changed meanwhile"), this.partly, "warning"),
            (_("Failed"), this.failed, "danger"),
            *(
                [
                    (_("Pictures added"), this.pictures_added, "success"),
                    (_("Pictures that failed"), this.pictures_failed, "danger"),
                ]
                if this.pictures_total
                else []
            ),
        ]

    @staticmethod
    def _tabs(this: CatalogueImport) -> dict[str, tuple[Any, int]]:
        """The tabs that have rows."""
        counts = {
            "left": this.partly + this.failed,
            "all": this.rows_total,
            "errors": this.with_errors,
            "warnings": this.with_warnings,
            "new": this.to_create,
            "changes": this.to_update,
            "removed": this.to_delete,
            "left_out": this.left_out,
            "pictures": this.pictures_failed
            if this.applied_at is not None
            else 0,
        }
        return {
            name: (SHOWN[name][1], count)
            for name, count in counts.items()
            if count
        }

    @staticmethod
    def _rows(
        this: CatalogueImport, shown: str
    ) -> QuerySet[CatalogueImportRow]:
        return (
            this.rows.filter(SHOWN[shown][0])
            .annotate(
                first=Case(
                    When(action=CatalogueRowAction.ERROR, then=Value(0)),
                    When(action=CatalogueRowAction.CREATE, then=Value(1)),
                    When(action=CatalogueRowAction.UPDATE, then=Value(2)),
                    When(action=CatalogueRowAction.DELETE, then=Value(2)),
                    default=Value(3),
                )
            )
            .order_by("first", "number")
        )

    def _shown(
        self,
        rows: Any,
        may_see_cost: bool,
        *,
        is_over: bool,
        called: Mapping[str, str],
    ) -> Iterator[dict[str, Any]]:
        """What the page shows of *rows*; *is_over* once there is nothing to
        decide on any more. *called* is ``CatalogueImport.called``."""
        rows = list(rows)
        failed = defaultdict(list)
        for picture in CatalogueImportPicture.objects.filter(
            row__in=rows, state=CataloguePictureState.FAILED
        ):
            failed[picture.row_id].append(picture)
        products = {
            product.pk: product
            for product in Product.objects.filter(
                pk__in=[row.product_id for row in rows if row.product_id]
            )
            .only("id", "stock")
            .prefetch_related("translations")
        }
        titles = self._group_titles(rows)
        for row in rows:
            product = products.get(row.product_id)
            yield {
                "row": row,
                "name": product
                and product.safe_translation_getter("name", any_language=True),
                "url": product
                and urls.reverse(
                    "admin:product_product_change", args=[product.pk]
                ),
                "changes": [
                    self._shown_change(
                        key,
                        [titles.get(value, value) for value in change]
                        if key == GROUP
                        else change,
                        may_see_cost,
                    )
                    | {
                        "is_new": row.action == CatalogueRowAction.CREATE,
                        "stock_today": product.stock
                        if product
                        and key == STOCK
                        and row.action == CatalogueRowAction.UPDATE
                        and not is_over
                        else None,
                    }
                    for key, change in self._with_gross(row)
                ],
                "pictures": failed[row.pk] if is_over else [],
                "problems": [
                    {
                        "column": called.get(problem["column"])
                        or self._heading(problem["column"]),
                        # It can quote the price.
                        "text": problem["text"]
                        if may_see_cost or problem["column"] != COST
                        else gettext("Only an owner sees the cost price."),
                        "blocks": problem["blocks"],
                    }
                    for problem in row.problems
                ],
            }

    @staticmethod
    def _group_titles(rows: list[CatalogueImportRow]) -> dict[Stored, str]:
        """The cell of each group the *rows* name by its number, with its
        title beside it: a file of another store can mean another one."""
        named = {
            cell: name.id
            for row in rows
            for cell in row.changes.get(GROUP, ())
            if isinstance(name := cells.NAME_OR_NUMBER.read(cell), cells.Ref)
        }
        groups = ProductVariantGroup.objects.prefetch_related(
            "translations"
        ).in_bulk(named.values())
        return {
            cell: f"{cell} ({title})"
            for cell, pk in named.items()
            if pk in groups
            and (
                title := groups[pk].safe_translation_getter(
                    "name", any_language=True
                )
            )
        }

    @staticmethod
    def _with_gross(
        row: CatalogueImportRow,
    ) -> Iterator[tuple[str, list[Stored]]]:
        """The row's changes, and after those of a price what shoppers pay
        for it: the price itself is without VAT."""
        changes = list(row.changes.items())
        last = max(
            (
                place
                for place, (key, _change) in enumerate(changes)
                if key in ("price", "vat")
            ),
            default=None,
        )
        for place, change in enumerate(changes):
            yield change
            if place == last and row.with_vat:
                yield GROSS, row.with_vat

    @staticmethod
    def _heading(key: str) -> str:
        return _HEADINGS[key]() if key in _HEADINGS else key

    def _shown_change(
        self, key: str, change: list[Stored], may_see_cost: bool
    ) -> dict[str, Any]:
        if key == COST and not may_see_cost:
            hidden = gettext("Only an owner sees the cost price.")
            return {"heading": self._heading(key), "hidden": hidden}
        before, after = _excerpts(
            *(_shown_value(key, value) for value in change)
        )
        return {
            "heading": self._heading(key),
            "before": before,
            "after": after,
        }


def is_import(pk: str) -> bool:
    return (
        pk.isascii()
        and pk.isdigit()
        and CatalogueJob.objects.filter(
            pk=pk,
            kind__in=(CatalogueJobKind.IMPORT, CatalogueJobKind.UNDO),
        ).exists()
    )
