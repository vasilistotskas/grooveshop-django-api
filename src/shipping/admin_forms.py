"""The dialog of a button that requests a courier's voucher or parcel."""

from __future__ import annotations

from typing import Any, ClassVar

from django import forms
from django.db.models import Model
from django.http import HttpRequest
from django.utils.translation import gettext_lazy as _
from unfold.forms import BaseDialogForm
from unfold.widgets import UnfoldBooleanSwitchWidget

from shipping.voucher_requests import asks_if_the_parcel_is_here


class VoucherRequestForm(BaseDialogForm):
    """Asks whether the parcel is still here where only staff can say so: the
    order is SHIPPED and has no number to follow (``shipping.voucher_requests``).
    The field is absent for any other order."""

    #: The carrier's shipment, which the button is on.
    shipment_model: ClassVar[type[Model]]

    parcel_here = forms.BooleanField(
        label=_("The parcel is still here"),
        widget=UnfoldBooleanSwitchWidget,
        help_text=_(
            "The order is marked as shipped and has no tracking number to "
            "follow. Confirm only if no courier has taken its parcel: the "
            "number of the new voucher then goes on the order."
        ),
    )

    def __init__(
        self,
        request: HttpRequest,
        object_id: int | str | None = None,
        *args: Any,
        **kwargs: Any,
    ) -> None:
        super().__init__(request, object_id, *args, **kwargs)
        shipment: Any = (
            self.shipment_model._default_manager.select_related("order")
            .filter(pk=object_id)
            .first()
        )
        if shipment is None or not asks_if_the_parcel_is_here(shipment.order):
            del self.fields["parcel_here"]

    def says_parcel_here(self) -> bool:
        """Whether staff said so; the order is judged again under its lock
        (``voucher_requests.refuse_or_stamp``)."""
        return self.cleaned_data.get("parcel_here", False)
