"""A row that others are ordered within is held before it is deleted.

Its deletion removes them without their ``delete()``, in whatever order the
database finds them, while the deletion of one of them writes its siblings.
Both therefore take the parent's row before any of theirs
(``core.models.lock_ordering_before``). Django sends ``pre_delete`` for every
row of a deletion before it removes the first.
"""

from django.apps import apps
from django.db.models.signals import pre_delete

from core.models import SortableModel


def hold_before_its_items(sender, instance, **kwargs) -> None:
    sender._base_manager.select_for_update(no_key=True).filter(
        pk=instance.pk
    ).values_list("pk").first()


def connect_parents_of_sortable_rows() -> None:
    parents = {
        parent
        for model in apps.get_models()
        if issubclass(model, SortableModel)
        for parent, _column in model.ordered_within()
    }
    for parent in parents:
        pre_delete.connect(
            hold_before_its_items,
            sender=parent,
            dispatch_uid=f"core.ordering.{parent._meta.label_lower}",
        )
