"""What a carrier shipment's admin shares with the order's: the order row
lock a save holds, and the delivery lock on the shipment's destination.

The rules are ``order.edit_rules``; this module only wires them into the
admin forms that can write a placed order's delivery (the order's change
form, a shipment's change form and the shipment inline on the order's).
"""

from __future__ import annotations

from typing import Any

from django import forms
from django.contrib import admin
from django.contrib.admin.utils import unquote
from django.core.exceptions import ValidationError
from django.db import transaction

from order import edit_rules
from order.models.order import Order


class OrderRowLockedAdmin(admin.ModelAdmin):
    """The admin of the order or of a record that belongs to one (a carrier
    shipment): a save holds the order's row lock from before the object is read
    until the commit, as the API's ``PUT``/``PATCH`` does
    (``LockObjectForUpdateMixin``).

    The edit rules read the courier's voucher, which the carrier paths write
    under the same lock (``shipping.locks``): without it a voucher saved
    after the form was judged and before it was written would carry the old
    address. The lock is taken inside the transaction that wraps the whole
    change view, ahead of Django's own, which nests in it, so it is held
    through validation, the parent's save, the inlines' and the commit.
    """

    #: The field of the edited model that leads to its order; ``None`` when
    #: the edited object is the order. A record's order is fixed when it is
    #: created: the field is read-only after, so a booked shipment cannot be
    #: moved off the order whose delivery it locks.
    order_field: str | None = None

    def get_readonly_fields(self, request: Any, obj: Any = None):
        fields = super().get_readonly_fields(request, obj)
        if obj is None or self.order_field is None:
            return fields
        return (*fields, self.order_field)

    def changeform_view(
        self,
        request: Any,
        object_id: str | None = None,
        form_url: str = "",
        extra_context: dict[str, Any] | None = None,
    ):
        if request.method != "POST" or object_id is None:
            return super().changeform_view(
                request, object_id, form_url, extra_context
            )
        with transaction.atomic():
            try:
                list(
                    Order._base_manager.select_for_update(no_key=True)
                    .filter(pk=self._order_pk(object_id))
                    .values_list("pk", flat=True)
                )
            except ValueError, TypeError, ValidationError:
                pass  # a malformed key: ``get_object`` answers "not found"
            return super().changeform_view(
                request, object_id, form_url, extra_context
            )

    def _order_pk(self, object_id: str) -> Any:
        pk = unquote(object_id)
        if self.order_field is None:
            return pk
        return (
            self.model._base_manager.filter(pk=pk)
            .values_list(self.order_field, flat=True)
            .first()
        )


class DestinationLockedForm(forms.ModelForm):
    """A carrier shipment's form (its own page or its inline on the order's)
    refuses a change to the fields that say where it delivers to
    (``DESTINATION_FIELDS`` of its model) while the order has a live
    voucher, with the order's own reason and code."""

    def clean(self):
        cleaned = super().clean()
        if self.instance.pk is None:
            return cleaned
        changed = [
            field
            for field in self.changed_data
            if field in type(self.instance).DESTINATION_FIELDS
        ]
        locked = edit_rules.shipment_destination_errors(
            self.instance.order, changed
        )
        for field, messages in locked.items():
            self.add_error(
                field,
                [
                    ValidationError(message, code=edit_rules.ORDER_FIELD_LOCKED)
                    for message in messages
                ],
            )
        return cleaned
