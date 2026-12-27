# Types for django-simple-history's model descriptor, which ships none.
#
# At run time ``HistoricalRecords.contribute_to_class`` replaces the field with
# a ``HistoryDescriptor`` whose ``__get__`` returns a ``HistoryManager``
# (a ``django.db.models.Manager`` subclass). Without this stub, ty reads
# ``Model.history`` and ``obj.history`` as ``HistoricalRecords`` itself.
# The rest of simple_history is read from its own source: this package is
# partial (PEP 561).
from typing import Any

from django.db import models

registered_models: dict[str, type[models.Model]]

class HistoricalChanges: ...

class HistoricalRecords:
    excluded_fields: list[str]
    def __init__(self, *args: Any, **kwargs: Any) -> None: ...
    def __get__(
        self, instance: Any, owner: Any = None
    ) -> models.Manager[Any]: ...
    def post_save(
        self,
        instance: Any,
        created: bool,
        using: str | None = None,
        **kwargs: Any,
    ) -> None: ...
