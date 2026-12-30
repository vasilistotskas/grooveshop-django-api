# Types for django-simple-history's model descriptor, which ships none.
#
# At run time ``HistoricalRecords.contribute_to_class`` replaces the field with
# a ``HistoryDescriptor`` whose ``__get__`` returns a ``HistoryManager``
# (a ``django.db.models.Manager`` subclass). Without this stub, ty reads
# ``Model.history`` and ``obj.history`` as ``HistoricalRecords`` itself.
# This file is read instead of ``simple_history/models.py``, whose parameters
# it repeats (``tests/unit/test_typing_stubs.py``); the package's other modules
# are read from their own source: this package is partial (PEP 561).
from collections.abc import Callable, Iterable
from typing import Any

from django.db import models
from simple_history.manager import HistoricalQuerySet, HistoryManager

registered_models: dict[str, type[models.Model]]

class ModelDelta: ...

class HistoricalChanges:
    def diff_against(
        self,
        old_history: HistoricalChanges,
        excluded_fields: Iterable[str] | None = None,
        included_fields: Iterable[str] | None = None,
        *,
        foreign_keys_are_objs: bool = False,
    ) -> ModelDelta: ...

class HistoricalRecords:
    excluded_fields: Iterable[str]
    def __init__(
        self,
        verbose_name: Any = None,
        verbose_name_plural: Any = None,
        bases: Iterable[type[models.Model]] = ...,
        user_related_name: str | None = "+",
        table_name: str | None = None,
        inherit: bool = False,
        excluded_fields: Iterable[str] | None = None,
        history_id_field: models.Field[Any, Any] | None = None,
        history_change_reason_field: models.Field[Any, Any] | None = None,
        user_model: Any = None,
        get_user: Callable[..., Any] = ...,
        cascade_delete_history: bool = False,
        custom_model_name: str | Callable[[str], str] | None = None,
        app: str | None = None,
        history_user_id_field: models.Field[Any, Any] | None = None,
        history_user_getter: Callable[..., Any] = ...,
        history_user_setter: Callable[..., Any] = ...,
        related_name: str | None = None,
        use_base_model_db: bool = False,
        user_db_constraint: bool = True,
        no_db_index: str | Iterable[str] = ...,
        excluded_field_kwargs: dict[str, Any] | None = None,
        history_manager: type[HistoryManager] = ...,
        historical_queryset: type[HistoricalQuerySet] = ...,
        m2m_fields: Iterable[Any] = ...,
        m2m_fields_model_field_name: str = "_history_m2m_fields",
        m2m_bases: Iterable[type[models.Model]] = ...,
    ) -> None: ...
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
