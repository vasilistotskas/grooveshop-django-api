"""What holds for every row that knows a person by an email address."""

from __future__ import annotations

from typing import Any

from django.db import models, transaction
from django_stubs_ext.db.models import TypedModelMeta

lazy from user.services.subscription import carry_opt_outs


class AddressOwnerModel(models.Model):
    """A model whose ``email`` is a person's address (an account, an order).

    When the address of a saved row changes, what the person refused goes
    along to the new one (``user.services.subscription.carry_opt_outs``), in
    one transaction with it. In ``save``, which every path shares: allauth's
    correction of a sign-up's address and its change of an account's email,
    the admin forms and the order API. A queryset ``update()`` does not come
    here, which is what the erasure of a person's data relies on.
    """

    email: Any

    class Meta(TypedModelMeta):
        abstract = True

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        # ``__dict__``: reading a deferred field here would query for it.
        self._known_email: str = self.__dict__.get("email") or ""

    def save(self, *args: Any, **kwargs: Any) -> None:
        update_fields = kwargs.get("update_fields")
        if not self.email or (
            update_fields is not None and "email" not in update_fields
        ):
            # An address blanked on the way to the next one, as allauth does
            # when it removes one, leaves the person's last address known.
            super().save(*args, **kwargs)
            return
        previous = "" if self._state.adding else self._known_email
        if previous in ("", self.email):
            super().save(*args, **kwargs)
        else:
            with transaction.atomic():
                super().save(*args, **kwargs)
                carry_opt_outs(previous, self.email)
        self._known_email = self.email

    def refresh_from_db(self, *args: Any, **kwargs: Any) -> None:
        super().refresh_from_db(*args, **kwargs)
        # Another writer's change was carried by that writer's save.
        self._known_email = self.__dict__.get("email") or self._known_email
