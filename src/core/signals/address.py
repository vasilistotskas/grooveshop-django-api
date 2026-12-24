"""Every stored address is written in one form
(``core.utils.email.normalise_address``), whoever saves it: an API
request, the admin, a task or allauth. ``queryset.update()`` and
``bulk_create`` send no signal; they only copy or blank addresses."""

from django.db import models
from django.db.models.signals import pre_save
from django.dispatch import receiver

from core.utils.email import normalise_address


@receiver(pre_save)
def normalise_stored_addresses(sender, instance, **kwargs) -> None:
    for field in sender._meta.concrete_fields:
        if not isinstance(field, models.EmailField):
            continue
        # ``__dict__``: a deferred field is not being saved, and reading it
        # would query for it.
        value = instance.__dict__.get(field.attname)
        if isinstance(value, str):
            setattr(instance, field.attname, normalise_address(value))
