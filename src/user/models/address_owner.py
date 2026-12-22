"""What holds for every row that knows a person by an email address."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from django.db import models, transaction
from django_stubs_ext.db.models import TypedModelMeta

lazy from emails.models import EmailOptOut
lazy from user.services.subscription import carry_opt_outs, carry_own_refusal


class AddressOwnerModel(models.Model):
    """A model whose ``email`` is a person's address (an account, an order).

    When the address of a saved row changes, what was refused goes along to
    the new one, in one transaction with it: everything when the person
    proved that the new address is theirs (:meth:`has_proven`), and otherwise
    only the refusal this row recorded itself (:meth:`refusal_sources`),
    because an edited address says nothing about whose the two mailboxes are.
    In ``save``, which every path shares: allauth's correction of a sign-up's
    address and its change of an account's email, the admin forms and the
    order API. A queryset ``update()`` does not come here, which is what the
    erasure of a person's data relies on.
    """

    email: Any
    created_at: Any

    class Meta(TypedModelMeta):
        abstract = True

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        # ``__dict__``: reading a deferred field here would query for it.
        self._known_email: str = self.__dict__.get("email") or ""

    def save(self, *args: Any, **kwargs: Any) -> None:
        update_fields = kwargs.get("update_fields")
        address = self.__dict__.get("email")
        if not address or (
            update_fields is not None and "email" not in update_fields
        ):
            # An address blanked on the way to the next one, as allauth does
            # when it removes one, leaves the person's last address known.
            super().save(*args, **kwargs)
            return
        if self._state.adding or address == self._known_email:
            super().save(*args, **kwargs)
        else:
            with transaction.atomic():
                previous = self._address_to_leave()
                super().save(*args, **kwargs)
                if previous not in ("", address):
                    self._carry_refusals(previous)
        self._known_email = address

    def refusal_sources(self) -> frozenset[EmailOptOut.Source]:
        """Where a refusal this row records itself comes from."""
        raise NotImplementedError

    def has_proven(self, address: str) -> bool:
        """Whether the row's owner proved that *address* is theirs."""
        return False

    def _address_to_leave(self) -> str:
        """The address the row has now, its row locked: another save may have
        changed it since this instance was read. The last one known where it
        was blanked, and none where the row is gone."""
        stored = (
            type(self)
            ._base_manager.select_for_update(no_key=True)
            .filter(pk=self.pk)
            .values_list("email", flat=True)
            .first()
        )
        return self._known_email if stored == "" else stored or ""

    def _carry_refusals(self, previous: str) -> None:
        if self.has_proven(self.email):
            carry_opt_outs(previous, self.email)
        else:
            carry_own_refusal(
                previous,
                self.email,
                sources=self.refusal_sources(),
                since=self.created_at,
            )

    def refresh_from_db(
        self,
        using: str | None = None,
        fields: Iterable[str] | None = None,
        from_queryset: models.QuerySet | None = None,
    ) -> None:
        named = None if fields is None else list(fields)
        super().refresh_from_db(using, named, from_queryset)
        # Django loads a deferred field through here as well, by its name: an
        # address set and not saved yet is still to be compared then.
        if named is None or "email" in named:
            self._known_email = self.__dict__.get("email") or self._known_email
