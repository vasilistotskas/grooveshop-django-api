"""Rows of a store that a catalogue file names, by their Greek name."""

from __future__ import annotations

from typing import Any

from product.models import (
    Attribute,
    AttributeValue,
    ProductCategory,
    ProductVariantGroup,
)
from tag.models.tag import Tag


def named[T](row: T, field: str = "name", **texts: str) -> T:
    """*row* saved with *field* in each language of *texts*."""
    some: Any = row
    for language, text in texts.items():
        some.set_current_language(language)
        setattr(some, field, text)
    some.save()
    return row


def category(name: str, parent: ProductCategory | None = None, **more: str):
    return named(ProductCategory(parent=parent), el=name, **more)


def tag(label: str, **more: str) -> Tag:
    return named(Tag(), "label", el=label, **more)


def attribute(name: str, *values: str, **more: str) -> Attribute:
    """The attribute *name* with its *values*."""
    made = named(Attribute(), el=name, **more)
    for text in values:
        value(made, text)
    return made


def value(of: Attribute, text: str, **more: str) -> AttributeValue:
    return named(AttributeValue(attribute=of), "value", el=text, **more)


def group(title: str) -> ProductVariantGroup:
    return named(ProductVariantGroup(), el=title)
