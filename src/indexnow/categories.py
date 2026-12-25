"""Queue the category pages whose content or address changed.

A blog category's page exists for as long as the category does. A product
category's exists while the category and every category above it are active
(``CategoryQuerySet.active_branch``), so one save can open or close the pages
of a whole branch. A save therefore compares the pages the store has before and
after it: every page that came, went or moved is queued, a renamed one under
both addresses, and the saved category's own. A delete, of one category with
its branch or of many at once, reads the pages once and queues them together.

A save that changes only the order or the tree's bookkeeping queues nothing.
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass, field
from typing import Any

from django.db.models.signals import (
    post_delete,
    post_save,
    pre_delete,
    pre_save,
)

from blog.models.category import BlogCategory
from core.utils.translations import parler_options
from indexnow.service import is_announced, queue_changed
from product.models.category import ProductCategory

type Category = BlogCategory | ProductCategory
#: Slug of each category that has a page, by primary key.
type Pages = dict[int, str]

#: The store feature that serves each kind of page.
FEATURES: dict[type[Category], str] = {
    ProductCategory: "catalogue",
    BlogCategory: "blog",
}

_BOOKKEEPING_FIELDS = frozenset(
    {"sort_order", "lft", "rght", "tree_id", "level", "updated_at"}
)

#: On the instance, between the signal before a save and the one after it:
#: the pages the store had, or ``None`` for a write that queues nothing.
_PAGES_BEFORE = "_indexnow_pages_before"


@dataclass(slots=True)
class _Deletion:
    """One delete under way. Django sends ``pre_delete`` for every row of it,
    then ``post_delete`` for every row."""

    #: The pages the store had, none when it announces nothing.
    pages: Pages
    #: The rows whose ``post_delete`` is still to come.
    waiting: set[int] = field(default_factory=set)
    gone: list[tuple[int, str]] = field(default_factory=list)


#: On the signals' ``origin`` (the instance or queryset whose ``delete()`` was
#: called), from the first row's ``pre_delete`` to the last ``post_delete``.
_DELETION = "_indexnow_deletion"


def _pages(model: type[Category]) -> Pages:
    """The pages the store has now. The tree is read by its parents, not its
    ``lft``/``rght``, which mptt shifts before the row they describe."""
    if model is BlogCategory:
        return dict(BlogCategory.objects.order_by().values_list("pk", "slug"))
    rows = {
        pk: (parent, active, slug)
        for pk, parent, active, slug in ProductCategory.objects.order_by().values_list(
            "pk", "parent_id", "active", "slug"
        )
    }

    def is_public(pk: int | None) -> bool:
        while pk is not None:
            pk, active, _slug = rows[pk]
            if not active:
                return False
        return True

    return {pk: slug for pk, (_, _, slug) in rows.items() if is_public(pk)}


def _changes_only_bookkeeping(
    category: Category, update_fields: Collection[str] | None
) -> bool:
    if update_fields:
        return set(update_fields) <= _BOOKKEEPING_FIELDS
    stored = (
        type(category)
        .objects.filter(pk=category.pk)
        .order_by()
        .values()
        .first()
    )
    if stored is None:
        return False
    changed = {
        name
        for name, value in stored.items()
        if getattr(category, name) != value
    }
    return bool(changed) and changed <= _BOOKKEEPING_FIELDS


def _queue(model: type[Category], slugs: Collection[tuple[int, str]]) -> None:
    queue_changed(
        *(model(pk=pk, slug=slug).storefront_path for pk, slug in slugs)
    )


def _remember_pages(
    sender: type[Category], instance: Any, update_fields=None, **kwargs
) -> None:
    announced = is_announced(FEATURES[sender]) and (
        instance._state.adding
        or not _changes_only_bookkeeping(instance, update_fields)
    )
    setattr(
        instance,
        _PAGES_BEFORE,
        _pages(sender) if announced else None,
    )


def _queue_saved(sender: type[Category], instance: Any, **kwargs) -> None:
    before: Pages | None = getattr(instance, _PAGES_BEFORE)
    if before is None:
        return
    after = _pages(sender)
    own = {(instance.pk, after[instance.pk])} if instance.pk in after else set()
    _queue(sender, sorted(own | (before.items() ^ after.items())))


def _remember_deletion(
    sender: type[Category], instance: Any, origin: Any, **kwargs
) -> None:
    deletion: _Deletion | None = getattr(origin, _DELETION, None)
    # A row that waits already: the delete before this one failed half way.
    if deletion is None or instance.pk in deletion.waiting:
        announced = is_announced(FEATURES[sender])
        deletion = _Deletion(_pages(sender) if announced else {})
        setattr(origin, _DELETION, deletion)
    deletion.waiting.add(instance.pk)


def _queue_deleted(
    sender: type[Category], instance: Any, origin: Any, **kwargs
) -> None:
    deletion: _Deletion = getattr(origin, _DELETION)
    deletion.waiting.remove(instance.pk)
    if instance.pk in deletion.pages:
        deletion.gone.append((instance.pk, deletion.pages[instance.pk]))
    if not deletion.waiting:
        delattr(origin, _DELETION)
        _queue(sender, sorted(deletion.gone))


def _queue_saved_translation(sender: type, instance: Any, **kwargs) -> None:
    category = instance.master
    model = type(category)
    if is_announced(FEATURES[model]) and category.pk in _pages(model):
        queue_changed(category.storefront_path)


for _model in FEATURES:
    _name = _model._meta.label_lower
    for _signal, _receiver in (
        (pre_save, _remember_pages),
        (post_save, _queue_saved),
        (pre_delete, _remember_deletion),
        (post_delete, _queue_deleted),
    ):
        _signal.connect(
            _receiver,
            sender=_model,
            dispatch_uid=f"indexnow.{_name}.{_receiver.__name__}",
        )
    post_save.connect(
        _queue_saved_translation,
        sender=parler_options(_model).root_model,
        dispatch_uid=f"indexnow.{_name}_translation_saved",
    )
