"""CSV/XML export actions shared by admin classes across the project.

``ExportActionMixin`` adds ``export_csv``/``export_xml`` admin actions
that walk a model's non-relational fields (plus, for django-parler
``TranslatableModel``s, every translated field per configured
language) and stream the selected queryset to a downloadable file.
Every CSV cell goes through ``csv_cell``.
Mix it in ahead of ``BaseModelAdmin`` and list both names in
``actions``. Exporting reads, so the actions need only ``view`` — which
is what keeps them on read-only ledgers.
"""

import csv
import json
import logging
import re
import traceback
import xml.dom.minidom
import xml.etree.ElementTree as ET
from collections.abc import Callable

from django.conf import settings
from django.contrib import admin, messages
from django.contrib.contenttypes.fields import GenericRelation
from django.db import models
from django.db.models import QuerySet
from django.db.models.options import Options
from django.http import HttpRequest, HttpResponse
from django.utils.http import content_disposition_header
from django.utils.translation import gettext_lazy as _
from djmoney.money import Money
from mptt.fields import TreeForeignKey
from parler.models import TranslatableModel
from unfold.decorators import action

logger = logging.getLogger(__name__)

#: The most rows one export writes.
MAX_EXPORT_ROWS = 10_000

#: What ends a cell or a row for a program that reads the file with its own
#: list separator: ``;`` (a Greek locale) or a tab, where we write ``,``.
_CELL_ENDS = frozenset(";\t\r\n")
#: A character that starts a formula, the full-width forms included, with the
#: spaces, quotes and cell ends before it. The lookbehind keeps a long run of
#: those linear.
_FORMULA_START = re.compile(r'(?<![\s";])[\s";]*+(?=[=+\-@＝＋－＠])')
# A signed number, such as a negative amount or a phone number.
_SIGNED_NUMBER = re.compile(r"[+-]\d+( \d+)*(\.\d+)?")


def csv_cell(value: str) -> str:
    """*value* as a CSV cell whose text stays text: an apostrophe goes before
    a character that starts a formula, at the start of the value and after
    each ``;``, tab or line break in it, where a program with another list
    separator starts a cell. A signed number stays as it is."""
    if _SIGNED_NUMBER.fullmatch(value):
        return value

    def as_text(match: re.Match[str]) -> str:
        before = match.group()
        starts_cell = match.start() == 0 or not _CELL_ENDS.isdisjoint(before)
        return f"{before}'" if starts_cell else before

    return _FORMULA_START.sub(as_text, value)


def over_export_limit(request: HttpRequest, queryset: QuerySet) -> bool:
    """Whether *queryset* has more rows than one export writes; staff are
    told so."""
    if queryset.count() <= MAX_EXPORT_ROWS:
        return False
    messages.error(
        request,
        _("Export capped — refine filter to ≤ %(max)d rows")
        % {"max": MAX_EXPORT_ROWS},
    )
    return True


class ExportActionMixin(admin.ModelAdmin):
    # Field names never written to CSV/XML exports: secrets and private data
    # that must not leak into a downloadable file (e.g. the User password
    # hash, ``private_metadata`` from MetaDataModel). Subclasses may extend
    # this to redact model-specific sensitive fields.
    export_exclude_fields: frozenset[str] = frozenset(
        {"password", "private_metadata"}
    )

    def export_extra_columns(
        self, queryset: QuerySet
    ) -> list[tuple[str, Callable[[models.Model], str]]]:
        """More columns of the CSV, after the model's own: each a header and
        what a row holds there."""
        return []

    def _get_exportable_fields(self, opts: Options) -> list:
        excluded = set(self.export_exclude_fields)
        return [
            field
            for field in opts.get_fields()
            if not field.many_to_many
            and not field.one_to_many
            and not field.one_to_one
            and field.name not in excluded
        ]

    def _export_queryset(self, queryset: QuerySet, fields: list) -> QuerySet:
        """The rows an export writes, read in a fixed number of queries.

        A changelist may load only the columns it lists (``.only()``), and
        an export writes every field, the related rows behind its foreign
        keys and every language's translation. Read per row, that was one
        query per deferred column, per foreign key and per language.
        """
        relations = [f for f in fields if f.many_to_one and f.concrete]
        lookups = [
            f"{f.name}__translations"
            for f in relations
            if issubclass(f.related_model, TranslatableModel)
        ]
        if issubclass(self.model, TranslatableModel):
            lookups.append("translations")
        queryset = queryset.defer(None).prefetch_related(*lookups)
        if relations:
            queryset = queryset.select_related(*(f.name for f in relations))
        return queryset

    @action(description=_("Export selected to CSV"), permissions=["view"])
    def export_csv(self, request: HttpRequest, queryset: QuerySet):
        if over_export_limit(request, queryset):
            return
        opts = self.model._meta
        model_verbose_name_str = str(opts.verbose_name)
        response = HttpResponse(content_type="text/csv; charset=utf-8")
        response["Content-Disposition"] = content_disposition_header(
            True, f"{model_verbose_name_str}.csv"
        )
        writer = csv.writer(response, quoting=csv.QUOTE_ALL)

        base_fields = self._get_exportable_fields(opts)
        queryset = self._export_queryset(queryset, base_fields)
        header = [str(field.verbose_name) for field in base_fields]

        translated_field_names = []
        is_translatable = (
            self.model is not None
            and issubclass(self.model, TranslatableModel)
            and hasattr(self.model, "_parler_meta")
        )
        if is_translatable:
            translated_field_names = list(
                self.model._parler_meta.get_translated_fields()
            )
            for lang_code, _lang_name in settings.LANGUAGES:
                for field_name in translated_field_names:
                    header.append(f"{field_name}_{lang_code}")

        extra_columns = self.export_extra_columns(queryset)
        header += [name for name, _value_of in extra_columns]

        writer.writerow([csv_cell(name) for name in header])

        for obj in queryset:
            data_row = []
            for field in base_fields:
                value = getattr(obj, field.name, None)
                if isinstance(value, Money):
                    value = value.amount
                elif isinstance(value, models.Model):
                    value = str(value)
                elif isinstance(value, dict | list):
                    value = json.dumps(value)
                elif value is None:
                    value = ""
                data_row.append(str(value))

            if is_translatable and translated_field_names:
                for lang_code, _lang_name in settings.LANGUAGES:
                    try:
                        translation = obj.get_translation(lang_code)
                    except models.ObjectDoesNotExist:
                        translation = None

                    for field_name in translated_field_names:
                        value = (
                            getattr(translation, field_name, "")
                            if translation
                            else ""
                        )
                        data_row.append(str(value) if value is not None else "")

            data_row += [value_of(obj) for _name, value_of in extra_columns]
            writer.writerow([csv_cell(cell) for cell in data_row])

        messages.success(request, _("CSV export successful."))
        return response

    def _add_base_fields_to_xml(
        self, obj: models.Model, obj_element: ET.Element, base_fields: list
    ):
        for field in base_fields:
            field_tag_name = str(field.name)
            field_element = ET.SubElement(obj_element, field_tag_name)
            value = getattr(obj, field.name, None)

            if value is None:
                field_element.text = ""
            elif isinstance(
                field, models.ForeignKey | models.OneToOneField | TreeForeignKey
            ):
                field_element.text = str(value) if value else ""
            elif isinstance(value, Money):
                field_element.text = str(value.amount)
            elif isinstance(field, models.JSONField):
                field_element.text = json.dumps(value) if value else ""
            elif isinstance(field, GenericRelation):
                field_element.text = f"[GenericRelation: {field.name}]"
            elif hasattr(value, "__str__"):
                field_element.text = str(value)
            else:
                try:
                    field_element.text = str(value)
                except Exception as e:
                    logger.error(
                        f"Error converting base field {field.name} to string: {e}"
                    )
                    field_element.text = (
                        f"[Unsupported type: {type(value).__name__}]"
                    )

    def _add_translated_fields_to_xml(
        self,
        obj: models.Model,
        obj_element: ET.Element,
        translated_field_names: list,
    ):
        assert isinstance(obj, TranslatableModel)
        translations_element = ET.SubElement(obj_element, "translations")
        for lang_code, _lang_name in settings.LANGUAGES:
            try:
                translation_obj = obj.get_translation(lang_code)
                if not translation_obj:
                    continue

                translation_element = ET.SubElement(
                    translations_element,
                    "translation",
                    attrib={"lang": lang_code},
                )
                for t_field_name in translated_field_names:
                    t_value = getattr(translation_obj, t_field_name, None)
                    t_field_element = ET.SubElement(
                        translation_element, t_field_name
                    )

                    t_field_element.text = (
                        str(t_value) if t_value is not None else ""
                    )

            except models.ObjectDoesNotExist:
                continue
            except AttributeError as e:
                logger.error(
                    f"AttributeError getting translation for {obj}: {e}"
                )
                break

    def _generate_xml_response(self, root, filename_base):
        xml_declaration = '<?xml version="1.0" encoding="UTF-8"?>\n'
        try:
            rough_string = ET.tostring(root, "utf-8")
            reparsed = xml.dom.minidom.parseString(rough_string)
            pretty_xml_string = reparsed.toprettyxml(
                indent="  ", encoding="utf-8"
            ).decode("utf-8")

            if pretty_xml_string.strip().startswith("<?xml"):
                pretty_xml_string = pretty_xml_string.split("\n", 1)[1]

            final_xml_string = "\n".join(
                line for line in pretty_xml_string.split("\n") if line.strip()
            )
            final_xml_string = xml_declaration + final_xml_string

            response = HttpResponse(
                final_xml_string, content_type="application/xml; charset=utf-8"
            )

        except Exception as pretty_print_err:
            logger.warning(
                f"Could not pretty-print XML, falling back to raw string: {pretty_print_err}"
            )
            try:
                xml_string = ET.tostring(
                    root, encoding="utf-8", method="xml"
                ).decode("utf-8")
                response = HttpResponse(
                    xml_declaration + xml_string,
                    content_type="application/xml; charset=utf-8",
                )
            except Exception as raw_xml_err:
                logger.error(
                    f"Failed even generating raw XML string: {raw_xml_err}"
                )
                raise

        response["Content-Disposition"] = content_disposition_header(
            True, f"{filename_base}.xml"
        )
        return response

    @action(description=_("Export selected to XML"), permissions=["view"])
    def export_xml(self, request: HttpRequest, queryset: QuerySet):
        if over_export_limit(request, queryset):
            return
        try:
            opts = self.model._meta
            # Never the display name: an element name holds no space.
            element_name = opts.model_name

            base_fields = self._get_exportable_fields(opts)
            queryset = self._export_queryset(queryset, base_fields)

            translated_field_names = []
            is_translatable = (
                self.model is not None
                and issubclass(self.model, TranslatableModel)
                and hasattr(self.model, "_parler_meta")
            )
            if is_translatable:
                translated_field_names = list(
                    self.model._parler_meta.get_translated_fields()
                )

            if not queryset:
                messages.warning(request, _("No items selected for export."))
                return HttpResponse(status=400)

            root = ET.Element(f"{element_name}s")

            for obj in queryset:
                obj_element = ET.SubElement(root, element_name)
                self._add_base_fields_to_xml(obj, obj_element, base_fields)
                if is_translatable and translated_field_names:
                    self._add_translated_fields_to_xml(
                        obj, obj_element, translated_field_names
                    )

            response = self._generate_xml_response(root, str(opts.verbose_name))

            messages.success(request, _("XML export successful."))
            return response

        except Exception as e:
            error_details = traceback.format_exc()
            error_message = _(
                "An unexpected error occurred during XML export: %s"
            ) % str(e)
            messages.error(request, error_message)
            logger.error(f"XML Export Error: {e}\n{error_details}")
            return HttpResponse(
                "Error generating XML file. Please contact support.",
                status=500,
                content_type="text/plain",
            )
