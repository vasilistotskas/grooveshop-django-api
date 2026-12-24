"""What holds for every row that knows a person by an email address."""

from __future__ import annotations

from collections.abc import Iterable
from functools import partial
from typing import Any

from django.db import models, transaction
from django.utils.translation import gettext_lazy as _
from django_stubs_ext.db.models import TypedModelMeta

lazy from user.services.subscription import carry_opt_outs, carry_refusal


class AddressOwnerModel(models.Model):
    """A model whose ``email`` is a person's address (an account, an order).

    When the address of a saved row changes, what was refused goes along to
    the new one, in one transaction with it: everything when the person
    proved that the new address is theirs (:meth:`has_proven`), and otherwise
    only the refusal this row recorded itself
    (``recorded_marketing_refusal``), because an edited address says nothing
    about whose the two mailboxes are.
    In ``save``, which every path shares: allauth's correction of a sign-up's
    address and its change of an account's email, the admin forms and the
    order API. A queryset ``update()`` does not come here, which is what the
    erasure of a person's data relies on.
    """

    email: Any

    #: Written by ``user.services.subscription.refuse_marketing_without_consent``
    #: alone, never lifted: what of the refusal still stands is asked of the
    #: address, when it changes. ``db_default``: the release before this column
    #: inserts rows without it.
    recorded_marketing_refusal = models.BooleanField(
        _("Marketing refused here"),
        default=False,
        db_default=False,
        editable=False,
        help_text=_(
            "The person refused marketing email where the store took this "
            "address: at this order's checkout, or at this account's sign-up "
            "or a checkout made with it. If the address is corrected, the "
            "refusal goes along."
        ),
    )

    class Meta(TypedModelMeta):
        abstract = True

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._known_email = ""
        self._note_stored_address()

    def save(self, *args: Any, **kwargs: Any) -> None:
        update_fields = kwargs.get("update_fields")
        if self._state.adding:
            super().save(*args, **kwargs)
            self._note_stored_address()
            return
        if update_fields is None:
            # The refusal has a writer of its own, which this copy may have
            # been read before: a save of the whole row leaves it as it is.
            self.recorded_marketing_refusal = models.F(
                "recorded_marketing_refusal"
            )
            # A row deleted meanwhile is ``NotUpdated``, never inserted again.
            kwargs["force_update"] = True
        # A save that names the address is compared with the row even when
        # this instance did not change it: the row may hold a later one.
        if (
            not self._address_changed()
            if update_fields is None
            else "email" not in update_fields
        ):
            super().save(*args, **kwargs)
            return
        address = self.email
        with transaction.atomic():
            if address:
                previous, refused_here = self._address_to_leave()
            super().save(*args, **kwargs)
            if address and previous not in ("", address):
                self._carry_refusals(previous, refused_here=refused_here)
            self._note_once_committed(address)
        self._known_email = address or self._known_email

    def _note_stored_address(self) -> None:
        """Remember the address the row was read or written with. A deferred
        one is noted when it loads (``refresh_from_db``).

        After a save not known to have committed, what a reload reads may be
        that save's own write, so it counts as stored only once the current
        transaction commits.
        """
        # ``__dict__``: reading a deferred field here would query for it.
        if "email" not in self.__dict__:
            return
        address = self.__dict__["email"]
        # An address blanked on the way to the next one, as allauth does when
        # it removes one, leaves the person's last address known.
        self._known_email = address or self._known_email
        if self.__dict__.get("_stored_email", "") is None:
            self._note_once_committed(address)
        else:
            self._stored_email = address

    def _note_once_committed(self, address: str) -> None:
        """Until the transaction commits, what the row holds is not known: a
        rollback would put the earlier address back."""
        self._stored_email = None
        transaction.on_commit(partial(setattr, self, "_stored_email", address))

    def _address_changed(self) -> bool:
        """Whether this instance was given another address than the one its
        row is known to hold."""
        return "email" in self.__dict__ and (
            self.__dict__.get("_stored_email") != self.__dict__["email"]
        )

    def has_proven(self, address: str) -> bool:
        """Whether the row's owner proved that *address* is theirs."""
        return False

    def _address_to_leave(self) -> tuple[str, bool]:
        """The address the row has now and whether it recorded a refusal
        itself, its row locked: another save or checkout may have changed them
        since this instance was read. The last address known where it was
        blanked, and none where the row is gone."""
        stored = (
            type(self)
            ._base_manager.select_for_update(no_key=True)
            .filter(pk=self.pk)
            .values_list("email", "recorded_marketing_refusal")
            .first()
        )
        if stored is None:
            return "", False
        address, refused_here = stored
        return address or self._known_email, refused_here

    def moved_unproven(self, previous: str) -> None:
        """The address changed from *previous* to one nobody proved: what the
        row's own consents do about it. Nothing for most rows."""

    def _carry_refusals(self, previous: str, *, refused_here: bool) -> None:
        if self.has_proven(self.email):
            carry_opt_outs(previous, self.email)
            return
        if refused_here:
            carry_refusal(previous, self.email)
        self.moved_unproven(previous)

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
            self._note_stored_address()
