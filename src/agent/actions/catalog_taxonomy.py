"""Product categories and tags an AI app writes.

A new category is hidden, so creating one is tier A; what shoppers see (a
category's texts or visibility, a tag's label, which is live the moment it
exists) is tier B. Moving a category in the tree and deleting anything stay
in the admin.
"""

from __future__ import annotations

from typing import Any

from django.db import transaction
from django.utils.translation import gettext_lazy as _
from django.utils.translation import ngettext
from django_stubs_ext import StrOrPromise
from rest_framework import serializers
from rest_framework.relations import PrimaryKeyRelatedField

from agent.actions.inputs import (
    locked,
    missing_text,
    save_texts,
    set_texts,
    texts_input,
    texts_now,
    texts_to_publish,
)
from agent.actions.names import translated
from agent.actions.registry import Action
from agent.enum import Tier
from agent.staff import SCOPE_STAFF_CATALOG_WRITE
from core.utils.i18n import active_language_code
from product.models.category import ProductCategory
from product.models.product import Product
from tag.models.tag import Tag
from videos.serializers import EmbeddedVideosMixin

_CATEGORY_TEXTS = (
    "name",
    "description",
    "footer_text",
    "seo_title",
    "seo_description",
    "seo_keywords",
)
_CategoryTexts = texts_input(ProductCategory, _CATEGORY_TEXTS)
_TagTexts = texts_input(Tag, ("label",))

_NAME_REQUIRED = _("A name is required.")

_CATEGORY_TEXTS_HELP = _(
    "The category's texts by language code: name, description (HTML), "
    "footer_text (HTML, shown below its products) and the SEO fields."
)


def _category() -> serializers.Field:
    return PrimaryKeyRelatedField(
        queryset=ProductCategory.objects.all(),
        label=_("Category"),
        help_text=_("The id of the category."),
    )


class CreateCategoryInputSerializer(serializers.Serializer):
    translations = _CategoryTexts(
        label=_("Texts"), help_text=_CATEGORY_TEXTS_HELP
    )
    parent_category = PrimaryKeyRelatedField(
        queryset=ProductCategory.objects.all(),
        required=False,
        label=_("Parent"),
        help_text=_(
            "The id of the category to put it under. Left out, it is a top "
            "category."
        ),
    )

    def validate_translations(
        self, value: dict[str, dict[str, Any]]
    ) -> dict[str, dict[str, Any]]:
        if problem := missing_text(value, "name", _NAME_REQUIRED):
            raise serializers.ValidationError(problem, code="name_required")
        return value


class UpdateCategoryTextsInputSerializer(serializers.Serializer):
    category = _category()
    translations = _CategoryTexts(
        label=_("Texts"),
        help_text=_(
            "The texts to change, by language code. A text left out stays as "
            "it is; a language the category lacks is added."
        ),
    )

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        if problem := missing_text(
            attrs["translations"],
            "name",
            _NAME_REQUIRED,
            has=attrs["category"].get_available_languages(),
        ):
            raise serializers.ValidationError(
                {"translations": problem}, code="name_required"
            )
        return attrs


class SetCategoryActiveInputSerializer(serializers.Serializer):
    category = _category()
    active = serializers.BooleanField(
        label=_("Active"),
        help_text=_("True to show the category, false to hide it."),
    )


class CreateTagInputSerializer(serializers.Serializer):
    translations = _TagTexts(
        label=_("Texts"),
        help_text=_("The tag's label by language code."),
    )

    def validate_translations(
        self, value: dict[str, dict[str, Any]]
    ) -> dict[str, dict[str, Any]]:
        if problem := missing_text(value, "label", _NAME_REQUIRED):
            raise serializers.ValidationError(problem, code="name_required")
        return value


class RenameTagInputSerializer(serializers.Serializer):
    tag = PrimaryKeyRelatedField(
        queryset=Tag.objects.all(),
        label=_("Tag"),
        help_text=_("The id of the tag to rename."),
    )
    translations = _TagTexts(
        label=_("Texts"),
        help_text=_(
            "The labels to change, by language code. A language left out "
            "keeps its label."
        ),
    )

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        if problem := missing_text(
            attrs["translations"],
            "label",
            _NAME_REQUIRED,
            has=attrs["tag"].get_available_languages(),
        ):
            raise serializers.ValidationError(
                {"translations": problem}, code="name_required"
            )
        return attrs


class CategoryOutputSerializer(EmbeddedVideosMixin, serializers.Serializer):
    id = serializers.IntegerField()
    parent_id = serializers.IntegerField(allow_null=True)
    active = serializers.BooleanField()
    translations = translated(ProductCategory, _CATEGORY_TEXTS)


class TagOutputSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    active = serializers.BooleanField()
    translations = translated(Tag, ("label",))


def _first_language(translations: dict[str, dict[str, Any]]) -> str:
    """The language the slug is made from: the active one if given."""
    active = active_language_code()
    return active if active in translations else next(iter(translations))


def create_category(user: Any, data: dict[str, Any]) -> ProductCategory:
    category = ProductCategory(parent=data.get("parent_category"), active=False)
    set_texts(category, data["translations"])
    category.set_current_language(_first_language(data["translations"]))
    category.save()
    return category


def _locked_category(category: ProductCategory) -> ProductCategory:
    return locked(ProductCategory.objects.all(), category, "category")


def category_texts_now(data: dict[str, Any]) -> dict[str, Any]:
    category = _locked_category(data["category"])
    return {"translations": texts_now(category, data["translations"])}


def update_category_texts(user: Any, data: dict[str, Any]) -> ProductCategory:
    with transaction.atomic():
        category = _locked_category(data["category"])
        category.save()
        save_texts(category, data["translations"])
    return category


def category_visibility_now(data: dict[str, Any]) -> dict[str, Any]:
    return {"active": _locked_category(data["category"]).active}


def set_category_active(user: Any, data: dict[str, Any]) -> ProductCategory:
    with transaction.atomic():
        category = _locked_category(data["category"])
        category.active = data["active"]
        category.save()
    return category


def category_to_publish(data: dict[str, Any]) -> list[tuple[str, str]]:
    """The texts showing a hidden category shows, and its address, made from
    the first name it had: an AI app may have written them without approval
    while it was hidden."""
    category = _locked_category(data["category"])
    if not data["active"] or category.active:
        return []
    return [
        *texts_to_publish(category, _CATEGORY_TEXTS),
        (str(_("Address")), category.slug),
    ]


def _shown_under(category: ProductCategory) -> int:
    """How many subcategories shoppers see while they see *category*: the
    active ones with nothing inactive between (as
    ``CategoryQuerySet.active_branch``)."""
    shown = 0
    hidden_until = 0
    for right, active in (
        category.get_descendants().order_by("lft").values_list("rght", "active")
    ):
        if right < hidden_until:
            continue
        if active:
            shown += 1
        else:
            hidden_until = right
    return shown


def category_visibility_effects(data: dict[str, Any]) -> list[StrOrPromise]:
    """What showing or hiding a category does beside the category itself. Its
    products are found by their own switch, whatever the category's. Nothing,
    once the category is as asked."""
    category = data["category"]
    if category.active == data["active"]:
        return []
    if category.get_ancestors().filter(active=False).exists():
        # Shoppers see neither it nor what is under it, before and after.
        return (
            [_("It stays hidden while a category above it is hidden.")]
            if data["active"]
            else []
        )
    subcategories = _shown_under(category)
    if data["active"]:
        return (
            [
                ngettext(
                    "%(count)d subcategory is shown with it.",
                    "%(count)d subcategories are shown with it.",
                    subcategories,
                )
                % {"count": subcategories}
            ]
            if subcategories
            else []
        )
    products = (
        Product.objects.active()
        .filter(category__in=category.get_descendants(include_self=True))
        .count()
    )
    effects: list[StrOrPromise] = []
    if subcategories:
        effects.append(
            ngettext(
                "%(count)d subcategory is hidden with it.",
                "%(count)d subcategories are hidden with it.",
                subcategories,
            )
            % {"count": subcategories}
        )
    if products:
        effects.append(
            ngettext(
                "%(count)d product in it or under it stays on sale and can "
                "still be found.",
                "%(count)d products in it or under it stay on sale and can "
                "still be found.",
                products,
            )
            % {"count": products}
        )
    return effects


def _locked_tag(tag: Tag) -> Tag:
    return locked(Tag.objects.all(), tag, "tag")


def nothing_overwritten(data: dict[str, Any]) -> dict[str, Any]:
    return {}


def create_tag(user: Any, data: dict[str, Any]) -> Tag:
    tag = Tag(active=True)
    set_texts(tag, data["translations"])
    tag.save()
    return tag


def tag_labels_now(data: dict[str, Any]) -> dict[str, Any]:
    tag = _locked_tag(data["tag"])
    return {"translations": texts_now(tag, data["translations"])}


def rename_tag(user: Any, data: dict[str, Any]) -> Tag:
    with transaction.atomic():
        tag = _locked_tag(data["tag"])
        tag.save()
        save_texts(tag, data["translations"])
    return tag


CREATE_CATEGORY = Action(
    name="create_category",
    title=_("Create a hidden product category"),
    description=_(
        "Creates a product category, hidden from shoppers, optionally under "
        "a parent. Show it with set_category_active, which a person "
        "approves. Call it once per category."
    ),
    scope=SCOPE_STAFF_CATALOG_WRITE,
    permission="product.add_productcategory",
    tier=Tier.A,
    input_serializer=CreateCategoryInputSerializer,
    output_serializer=CategoryOutputSerializer,
    run=create_category,
    features=("catalogue",),
    destructive_hint=False,
    idempotent_hint=False,
    audit_fields=("parent_category",),
)

UPDATE_CATEGORY_TEXTS = Action(
    name="update_category_texts",
    title=_("Change a product category's texts"),
    description=_(
        "Asks to change a product category's name, description, footer text "
        "or SEO texts. Shoppers see nothing new until a person approves it "
        "in the store admin (the answer gives the page, adminUrl)."
    ),
    scope=SCOPE_STAFF_CATALOG_WRITE,
    permission="product.change_productcategory",
    tier=Tier.B,
    input_serializer=UpdateCategoryTextsInputSerializer,
    output_serializer=CategoryOutputSerializer,
    run=update_category_texts,
    current_state=category_texts_now,
    features=("catalogue",),
    destructive_hint=True,
    idempotent_hint=True,
    audit_fields=("category",),
)

SET_CATEGORY_ACTIVE = Action(
    name="set_category_active",
    title=_("Show or hide a product category"),
    description=_(
        "Asks to show or hide a product category. Hiding it hides its "
        "subcategories too, but no product: the products stay on sale and "
        "can still be found. Nothing changes until a person approves it in "
        "the store admin."
    ),
    scope=SCOPE_STAFF_CATALOG_WRITE,
    permission="product.change_productcategory",
    tier=Tier.B,
    input_serializer=SetCategoryActiveInputSerializer,
    output_serializer=CategoryOutputSerializer,
    run=set_category_active,
    current_state=category_visibility_now,
    effects=category_visibility_effects,
    publishes=category_to_publish,
    features=("catalogue",),
    destructive_hint=True,
    idempotent_hint=True,
    audit_fields=("category",),
)

CREATE_TAG = Action(
    name="create_tag",
    title=_("Create a product tag"),
    description=_(
        "Asks to create a product tag. A tag is live once it exists, so a "
        "person approves it in the store admin first. Look at "
        "list_product_tags before creating one."
    ),
    scope=SCOPE_STAFF_CATALOG_WRITE,
    permission="tag.add_tag",
    tier=Tier.B,
    input_serializer=CreateTagInputSerializer,
    output_serializer=TagOutputSerializer,
    run=create_tag,
    current_state=nothing_overwritten,
    features=("catalogue",),
    destructive_hint=False,
    idempotent_hint=False,
)

RENAME_TAG = Action(
    name="rename_tag",
    title=_("Rename a product tag"),
    description=_(
        "Asks to change a product tag's labels. Nothing changes until a "
        "person approves it in the store admin."
    ),
    scope=SCOPE_STAFF_CATALOG_WRITE,
    permission="tag.change_tag",
    tier=Tier.B,
    input_serializer=RenameTagInputSerializer,
    output_serializer=TagOutputSerializer,
    run=rename_tag,
    current_state=tag_labels_now,
    features=("catalogue",),
    destructive_hint=True,
    idempotent_hint=True,
    audit_fields=("tag",),
)

ACTIONS: tuple[Action, ...] = (
    CREATE_CATEGORY,
    UPDATE_CATEGORY_TEXTS,
    SET_CATEGORY_ACTIVE,
    CREATE_TAG,
    RENAME_TAG,
)
