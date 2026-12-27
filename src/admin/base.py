"""Shared base classes for admin module-admins.

Centralises unfold attribute defaults so every ModelAdmin in the
project inherits a consistent UX without each file having to re-set
the same flags. Every first-party admin extends ``BaseModelAdmin`` (or
``BaseTranslatableAdmin`` for parler models).

Example:

    from admin.base import BaseModelAdmin

    @admin.register(Foo)
    class FooAdmin(BaseModelAdmin):
        list_display = (...)
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator

from django.contrib.admin.options import InlineModelAdmin
from django.contrib.admin.utils import get_fields_from_path
from django.contrib.postgres.fields import ArrayField
from django.core.exceptions import ObjectDoesNotExist
from django.db import models, transaction
from django.forms import MultiWidget
from django.forms.formsets import INITIAL_FORM_COUNT, TOTAL_FORM_COUNT
from django.http import HttpRequest
from djmoney.models.fields import MoneyField
from parler.admin import (
    TranslatableAdmin,
    TranslatableStackedInline,
    TranslatableTabularInline,
)
from parler.forms import TranslatableModelForm
from parler.models import TranslatableModel
from tinymce.models import HTMLField
from tinymce.widgets import AdminTinyMCE
from unfold.admin import ModelAdmin
from unfold.admin.base import BaseInlineMixin
from unfold.admin.mixins import FormFieldModelAdminMixin
from unfold.contrib.filters.admin import (
    AllValuesCheckboxFilter,
    BooleanRadioFilter,
    ChoicesDropdownFilter,
    RangeDateFilter,
    RangeDateTimeFilter,
)
from unfold.contrib.forms.widgets import ArrayWidget
from unfold.fields import UnfoldAdminJSONSchemaField
from unfold.widgets import UnfoldAdminJSONSchemaWidget, UnfoldAdminMoneyWidget

from admin.filters import RelatedDropdownFilter
from admin.gone_sections import read_gone_section
from admin.mixins import (
    FeatureGatedModelAdmin,
    FeatureInline,
    PostOnlyActionsModelAdmin,
    RowLockedOnSaveAdmin,
    WithheldOnTenantHostModelAdmin,
)
from admin.older_page import (
    GoneSection,
    OlderPageForm,
    for_older_pages,
    read_by,
)
from core.fields.measurement import MeasurementField
from core.forms.json_value import (
    KeptJSONField,
    KeptJSONSchemaField,
    keeps_a_value,
)
from core.forms.numbers import (
    DECIMAL_KEYBOARD,
    NumberBox,
    TypedDecimalField,
    TypedFloatField,
    TypedIntegerField,
    TypedMoneyField,
)
from core.json_schema import schema_validator

#: How every number column is typed in, on a page and in a row of an inline:
#: 24,90 and 24.90 are one price, and 1.000 is asked about
#: (``core.utils.numbers``).
NUMBER_OVERRIDES = {
    models.IntegerField: {"form_class": TypedIntegerField},
    models.BigIntegerField: {"form_class": TypedIntegerField},
    models.DecimalField: {
        "form_class": TypedDecimalField,
        "widget": NumberBox,
    },
    models.FloatField: {"form_class": TypedFloatField, "widget": NumberBox},
    # A float column whose own form field pairs the number with its unit, and
    # reads that number the same way.
    MeasurementField: {},
    MoneyField: {
        "form_class": TypedMoneyField,
        "widget": UnfoldAdminMoneyWidget(attrs=DECIMAL_KEYBOARD),
    },
}


def unfold_filter_for(field: models.Field) -> type:
    """The Unfold list filter for a ``list_filter`` entry given by name.

    Django's own filters are links that apply on click, while Unfold's
    are form fields sent together by "Apply" (``list_filter_submit``):
    in one sheet holding both, clicking a link navigated away and lost
    every selection not applied yet. Order matters: a field with
    ``choices`` is a choice whatever its type, and ``DateTimeField``
    subclasses ``DateField``.
    """
    if field.flatchoices:
        return ChoicesDropdownFilter
    if isinstance(field, models.BooleanField):
        return BooleanRadioFilter
    if isinstance(field, models.DateTimeField):
        return RangeDateTimeFilter
    if isinstance(field, models.DateField):
        return RangeDateFilter
    if field.is_relation:
        return RelatedDropdownFilter
    return AllValuesCheckboxFilter


def _came_since(request: HttpRequest, obj: models.Model, prefix: str) -> bool:
    """Whether the section was not on the page that was posted: it has no box
    of it. One posted in part still meets Django's own check."""
    return (
        request.method == "POST"
        and not obj._state.adding
        and not any(
            name.startswith(f"{prefix}-")
            for name in (*request.POST, *request.FILES)
        )
    )


class AlreadyGone(Exception):
    """The row to delete is not there. Raised by ``delete_model``, it undoes
    the line about the deletion, which Django writes in the row's history
    before it deletes."""


class BaseModelAdmin(
    PostOnlyActionsModelAdmin,
    FeatureGatedModelAdmin,
    WithheldOnTenantHostModelAdmin,
    RowLockedOnSaveAdmin,
    ModelAdmin,
):
    """Project-wide defaults for unfold ModelAdmin.

    The values below are the consensus defaults seen across the 30+
    admins in this project; every admin had been re-setting them by
    hand. Subclasses can override any flag freely.

    A model that owns an admin page for an optional store feature is
    shown, and refused, by the feature's state (``FeatureGatedModelAdmin``,
    ``admin.features``), and ``feature_gates`` hides the fields and list
    filters of a feature that is off.

    A page opened earlier saves only what was edited on it: the row's form
    and its inlines' go through ``admin.older_page``.

    Attributes
    ----------
    card_columns
        The columns a list's row shows on a phone, where it is a card
        (``admin.cards``): at most four names out of ``list_display``, the
        first of them the card's title. Left empty, they are the first four.
    card_subtitle
        One more column of ``list_display``, under the card's title without
        its name: for what reads by itself, such as a date.
    warn_unsaved_form
        Shows the "you have unsaved changes" prompt before navigating
        away from a dirty form. Catches accidental closes.
    list_fullwidth
        The changelist uses the full content width (sidebar can still
        collapse independently). Most of our list_displays have 6+
        columns and benefit from the extra width.
    list_filter_submit
        Adds an explicit "Apply" button to the filter sheet so multi-
        filter selections only fire one query, not one per click.
    list_filter_sheet
        Renders filters in unfold's slide-out sheet instead of the
        legacy right-rail. Works better with the dense list_displays
        we use.
    list_per_page
        25 is enough to scan a screenful and keeps the changelist
        responsive for very large tables (Order has 600+, Product
        will have 1000s). Override per-admin where needed.
    """

    def __init__(self, model, admin_site):
        super().__init__(model, admin_site)
        self.form = for_older_pages(self.form)

    # Every admin action declares its own permission in its decorator
    # (``permissions=[...]``). Django and Unfold both fail open on one
    # that declares nothing, and Unfold enforces only what the decorator
    # was given: ``tests/unit/admin/test_actions_declare_permissions.py``
    # fails for an action without one.

    # ``StaffActor`` attributes (``tenant.staff_actors``) the changelist and
    # datasets show: resolved for the whole page in one public query.
    staff_actor_fields: tuple[str, ...] = ()

    # Translations of RELATED rows that a column or ``__str__`` reads
    # (``"product__translations"``). The model's own translations are
    # always prefetched. parler's Redis cache is off, so an unfetched
    # translation is one query per row.
    prefetch_translations: tuple[str, ...] = ()

    def get_queryset(self, request):
        queryset = super().get_queryset(request)
        if self.staff_actor_fields:
            queryset = queryset.prefetch_related(*self.staff_actor_fields)
        lookups = list(self.prefetch_translations)
        if issubclass(self.model, TranslatableModel):
            lookups.append("translations")
        if lookups:
            queryset = queryset.prefetch_related(*lookups)
        return queryset

    def serves_changelist(self, request) -> bool:
        """Whether *request* is this model's changelist.

        ``get_queryset`` also loads the object the change form edits and
        saves, so a column subset (``.only()``) chosen for the list
        belongs behind this check: an edited instance with deferred
        columns loads each one with its own query as ``save()`` and its
        signals read it.
        """
        match = getattr(request, "resolver_match", None)
        opts = self.model._meta
        return match is not None and match.url_name == (
            f"{opts.app_label}_{opts.model_name}_changelist"
        )

    def _save_formset(self, request, formset):
        """The rows of a list that someone dragged post their number on the
        page, which may show a part of a list, or of several. Here it becomes
        their place."""
        name = self.ordering_field
        with transaction.atomic():
            if any(name in form.changed_data for form in formset.forms):
                places = self.model.put_in_order(
                    [
                        form.instance.pk
                        for form in sorted(
                            formset.forms,
                            key=lambda form: (
                                form.cleaned_data[name] is None,
                                form.cleaned_data[name],
                            ),
                        )
                    ]
                )
                # One deleted meanwhile is not saved: that would add it again.
                formset.forms = [
                    form for form in formset.forms if form.instance.pk in places
                ]
                for form in formset.forms:
                    form.instance.sort_order = places[form.instance.pk]
            super()._save_formset(request, formset)

    def delete_model(self, request, obj):
        deleted, _each = obj.delete()
        if not deleted:
            raise AlreadyGone

    def delete_view(self, request, object_id, extra_context=None):
        """A row that went, with its parent or by a colleague's hand, after
        Django read it is answered as one that went before. The page may meet
        that earlier than the deletion: a row that names its parent finds none
        (``ObjectDoesNotExist``). For a row that is there the second reading
        raises it again."""
        try:
            return super().delete_view(request, object_id, extra_context)
        except AlreadyGone, ObjectDoesNotExist:
            return super().delete_view(request, object_id, extra_context)

    def possible_inlines(self) -> Iterable[type[InlineModelAdmin]]:
        """Every section a page of this model may show, for one that was
        opened earlier (``admin.gone_sections``). An admin whose
        ``get_inlines`` adds sections to ``inlines`` names them here too."""
        return self.inlines

    def get_form(self, request, obj=None, change=False, **kwargs):
        form = super().get_form(request, obj, change=change, **kwargs)
        if issubclass(form, OlderPageForm):
            # The class is this request's own: Django makes it anew.
            form.person = request.user
            if change and request.method == "POST":
                form.gone_sections = tuple(self._gone_sections(request, obj))
        return form

    def _gone_sections(
        self, request: HttpRequest, obj: models.Model
    ) -> Iterator[GoneSection]:
        shown = {type(i) for i in self.get_inline_instances(request, obj)}
        for candidate in self.possible_inlines():
            if candidate in shown:
                continue
            inline = candidate(self.model, self.admin_site)
            if isinstance(inline, FeatureInline):
                inline.apart_from_its_feature = True
            self._prepare_inline(inline, request)
            formset = inline.get_formset(request, obj)
            prefix = formset.get_default_prefix()
            if f"{prefix}-{TOTAL_FORM_COUNT}" not in request.POST:
                continue
            section = formset(
                **self.get_formset_kwargs(request, obj, inline, prefix)
            )
            if gone := read_gone_section(section, inline, request, obj):
                yield gone

    def get_formset_kwargs(self, request, obj, inline, prefix):
        kwargs = super().get_formset_kwargs(request, obj, inline, prefix)
        if _came_since(request, obj, prefix):
            # The page posted no row of it, so none is judged or saved.
            for count in (TOTAL_FORM_COUNT, INITIAL_FORM_COUNT):
                kwargs["data"][f"{prefix}-{count}"] = "0"
        return kwargs

    def get_inline_instances(self, request, obj=None):
        inlines = super().get_inline_instances(request, obj)
        for inline in inlines:
            self._prepare_inline(inline, request)
        return inlines

    def _prepare_inline(
        self, inline: InlineModelAdmin, request: HttpRequest
    ) -> None:
        """What every section of a page is given, those that left it too."""
        inline.form = read_by(for_older_pages(inline.form), request.user)
        overrides = inline.formfield_overrides
        assert isinstance(overrides, dict)
        for db_field, override in NUMBER_OVERRIDES.items():
            overrides[db_field] = {**overrides.get(db_field, {}), **override}

    def get_inline_formsets(
        self, request, formsets, inline_instances, obj=None
    ):
        """A page that comes back refused shows each row beside itself.
        Django pairs the rows that were posted with those there are now, and
        leaves the last out when a colleague deleted one. A section that came
        since is shown as a page opened now shows it."""
        formsets = [
            type(formset)(
                instance=formset.instance,
                prefix=formset.prefix,
                queryset=formset.queryset,
            )
            if _came_since(request, formset.instance, formset.prefix)
            else formset
            for formset in formsets
        ]
        for formset in formsets:
            if formset.is_bound:
                formset._queryset = [
                    form.instance if form.instance.pk else None
                    for form in formset.initial_forms
                ]
        return super().get_inline_formsets(
            request, formsets, inline_instances, obj
        )

    def get_changelist_formset(self, request, **kwargs):
        """A list posts what its editable cells showed as well, so one that
        nobody touched does not undo a colleague's change."""
        formset = super().get_changelist_formset(request, **kwargs)
        for name in self.list_editable:
            formset.form.base_fields[name].show_hidden_initial = True
        return formset

    card_columns: tuple[str, ...] = ()
    card_subtitle = ""
    warn_unsaved_form = True
    list_fullwidth = True
    list_filter_submit = True
    list_filter_sheet = True
    list_per_page = 25

    # Unfold's FORMFIELD_OVERRIDES maps ``models.TextField`` to
    # ``UnfoldAdminTextareaWidget``. Django admin's MRO-walk in
    # ``formfield_for_dbfield`` matches that override on every
    # ``HTMLField`` (subclass of TextField), wiping the TinyMCE widget
    # that ``HTMLField.formfield()`` would otherwise return — so
    # description fields on Product / BlogPost / Category rendered as
    # plain textareas with no editor, and ``form.media`` never pulled
    # in ``tinymce.min.js``. Putting ``HTMLField`` itself in the
    # overrides dict wins the MRO race (HTMLField is checked before
    # TextField) and restores the rich-text editor across every admin
    # that inherits this base.
    formfield_overrides = {
        HTMLField: {"widget": AdminTinyMCE},
        # One input per item, with add and remove, instead of Django's
        # comma-separated text box (unfold docs, widgets/array).
        ArrayField: {"widget": ArrayWidget},
        **NUMBER_OVERRIDES,
    }

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        """A JSON field with a schema edits through Unfold's schema form.

        Unfold's own ``JSONSchemaField`` model field is not used: it
        resolves its schema once at import, cannot be deconstructed for
        migrations, and skips validation silently without ``jsonschema``.
        The schema lives on the model field's validator instead
        (``core.json_schema``); the validator also runs on save.
        """
        kept = keeps_a_value(db_field)
        if kept:
            kwargs = {"when_empty": db_field.get_default, **kwargs}
        validator = schema_validator(db_field)
        if isinstance(db_field, models.JSONField) and validator is not None:
            return db_field.formfield(
                form_class=(
                    KeptJSONSchemaField if kept else UnfoldAdminJSONSchemaField
                ),
                schema=validator.schema,
                widget=UnfoldAdminJSONSchemaWidget,
                **kwargs,
            )
        if kept:
            kwargs["form_class"] = KeptJSONField
        field = super().formfield_for_dbfield(db_field, request, **kwargs)
        if field is not None and isinstance(field.widget, MultiWidget):
            # Django names the help and the refusal of a price or a date on
            # the fieldset around its boxes. Unfold draws none, so the boxes
            # name them, as one box does.
            field.widget.use_fieldset = False
        return field

    def get_readonly_fields(self, request, obj=None):
        """A key that people type (a country's code) is typed once: a saved
        row given another is not renamed, Django inserts a second one."""
        fields = super().get_readonly_fields(request, obj)
        key = self.opts.pk
        if (
            obj is None
            or not key.editable
            or isinstance(key, models.AutoField)
            or key.name in fields
        ):
            return fields
        return (*fields, key.name)

    def get_list_filter(self, request):
        """Every plain field name in ``list_filter`` as its Unfold filter
        (:meth:`unfold_list_filter`)."""
        return [
            self.unfold_list_filter(entry)
            for entry in super().get_list_filter(request)
        ]

    def unfold_list_filter(self, entry):
        """A plain field name as its Unfold filter (``unfold_filter_for``);
        an explicit ``(field, Filter)`` pair or filter class as declared."""
        if not isinstance(entry, str):
            return entry
        return (
            entry,
            unfold_filter_for(get_fields_from_path(self.model, entry)[-1]),
        )


class TranslatableAdminMixin(TranslatableAdmin):
    """Project-wide ``parler.admin.TranslatableAdmin`` behaviour.

    Extended by ``BaseTranslatableAdmin`` and directly by ``ProductAdmin``
    (which places ``SimpleHistoryAdmin`` between parler and
    ``BaseModelAdmin``).
    """

    def get_form(self, request, obj=None, change=False, **kwargs):
        # Django's signature, which parler's leaves ``change`` out of.
        return super().get_form(request, obj, change=change, **kwargs)

    def get_language_tabs(
        self, request, obj, available_languages, css_class=None
    ):
        tabs = super().get_language_tabs(
            request, obj, available_languages, css_class=css_class
        )
        if tabs.allow_deletion and not self.has_delete_permission(request, obj):
            tabs.allow_deletion = False
        return tabs


class BaseTranslatableAdmin(TranslatableAdminMixin, BaseModelAdmin):
    """Canonical base for django-parler translated admins.

    MRO puts parler FIRST: parler owns the view/URL/form machinery
    (``get_urls``, ``get_form``, language tabs, delete-translation
    views) while unfold only contributes ``formfield_for_dbfield`` and
    templates — which parler does not define, so both cooperate
    cleanly. Every translated admin in the project must extend this
    class instead of hand-mixing the two bases (the codebase previously
    carried three different orderings).
    """


class TranslatableRowForm(TranslatableModelForm):
    """A row of a translated inline, in the language of the page's tab.

    A row written in another language may have no text in this one: with
    every translated field left empty, none is required and no translation
    is stored. Else a row written only in Greek would refuse the save of the
    whole page in English. A row that is new, or whose text in this language
    was emptied, still needs its required fields.
    """

    def _clean_fields(self):
        self.left_untranslated = self._is_left_untranslated()
        if self.left_untranslated:
            for name in self._translated_fields:
                self.fields[name].required = False
        super()._clean_fields()

    def _is_left_untranslated(self) -> bool:
        if self.instance.pk is None or any(
            str(self[name].data or "").strip()
            for name in self._translated_fields
        ):
            return False
        written = set(self.instance.get_available_languages())
        return bool(written) and self.language_code not in written

    def save_translated_fields(self):
        if not self.left_untranslated:
            super().save_translated_fields()


class BaseTranslatableTabularInline(
    BaseInlineMixin, FormFieldModelAdminMixin, TranslatableTabularInline
):
    """Unfold-styled tabular inline for parler-translated child rows.

    Mirrors ``unfold.admin.TabularInline``'s composition
    (``BaseInlineMixin`` for the unfold inline options such as
    ``per_page``/``collapsible``/``show_count``, plus
    ``FormFieldModelAdminMixin`` for unfold form widgets) on top of
    parler's ``TranslatableTabularInline`` so translated inlines render
    with the same chrome as every other inline.
    """

    form = TranslatableRowForm


class BaseTranslatableStackedInline(
    BaseInlineMixin, FormFieldModelAdminMixin, TranslatableStackedInline
):
    """``BaseTranslatableTabularInline`` for rows with too many fields to
    stand side by side."""

    form = TranslatableRowForm
