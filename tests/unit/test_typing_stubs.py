"""The stubs in ``typings/`` that replace a dependency's own stay copies of it.

Such a copy is read instead of the installed file, so a stub package that
moves would be ignored without a word. Each copy may differ from the file it
replaces only in the statements named here.
"""

import ast
from importlib.metadata import distribution
from pathlib import Path

import pytest
from django.conf import settings

TYPINGS = Path(settings.BASE_DIR) / "typings"

#: copy -> (its distribution, statements only upstream has, only the copy has).
#: A statement of a class body is written ``<class>: <statement>``.
COPIES = {
    "django-stubs/db/__init__.pyi": (
        "django-stubs",
        {
            "connections: ConnectionHandler",
            "connection: BaseDatabaseWrapper",
        },
        {
            "from django_tenants.postgresql_backend.base import FakeTenant",
            "from tenant.models import Tenant",
            "connections: TenantConnectionHandler",
            "connection: TenantDatabaseWrapper",
            "TenantDatabaseWrapper: schema_name: str",
            "TenantDatabaseWrapper: tenant: Tenant | FakeTenant",
            (
                "TenantDatabaseWrapper: def set_tenant(self, tenant: Tenant |"
                " FakeTenant, include_public: bool=...) -> None:\n    ..."
            ),
            (
                "TenantDatabaseWrapper: def set_schema(self, schema_name: str,"
                " include_public: bool=..., tenant_type: str | None=...) -> None:"
                "\n    ..."
            ),
            (
                "TenantDatabaseWrapper: def set_schema_to_public(self) -> None:"
                "\n    ..."
            ),
            (
                "TenantConnectionHandler: def __getitem__(self, alias: str) ->"
                " TenantDatabaseWrapper:\n    ..."
            ),
        },
    ),
    "django-stubs/core/cache/__init__.pyi": (
        "django-stubs",
        {"cache: BaseCache"},
        {
            "from core.cache_backend import CustomCache",
            "cache: CustomCache",
        },
    ),
    "django-stubs/contrib/auth/models.pyi": (
        "django-stubs",
        {"_User: TypeAlias = AbstractBaseUser"},
        {
            "from user.models.account import UserAccount",
            "_User: TypeAlias = UserAccount",
        },
    ),
    "rest_framework-stubs/throttling.pyi": (
        "djangorestframework-stubs",
        {
            "from django.core.cache.backends.base import BaseCache",
            "SimpleRateThrottle: cache: BaseCache",
        },
        {
            "from core.cache_backend import CustomCache",
            "SimpleRateThrottle: cache: CustomCache",
        },
    ),
    "celery-stubs/app/__init__.pyi": (
        "celery-stubs",
        {
            (
                "from celery._state import app_or_default as app_or_default,"
                " disable_trace as disable_trace, enable_trace as enable_trace,"
                " pop_current_task as pop_current_task, push_current_task as"
                " push_current_task"
            ),
            "from typing import Any, Optional, TypeVar, Callable, overload",
            "F = TypeVar('F', bound=Callable[..., Any])",
            (
                "@overload\ndef shared_task(__func: F, **kwargs: Any) -> F:\n"
                "    ..."
            ),
            (
                "@overload\ndef shared_task(*args: Any, **kwargs: Any) ->"
                " Callable[[F], F]:\n    ..."
            ),
        },
        {
            "from .task import Task",
            (
                "from typing import Any, Callable, Concatenate, Literal,"
                " Optional, ParamSpec, TypeVar, overload"
            ),
            "P = ParamSpec('P')",
            "R = TypeVar('R')",
            (
                "@overload\ndef shared_task(__func: Callable[P, R]) -> Task[P, R]:"
                "\n    ..."
            ),
            (
                "@overload\ndef shared_task(*, bind: Literal[True], **opts: Any)"
                " -> Callable[[Callable[Concatenate[Task, P], R]], Task[P, R]]:"
                "\n    ..."
            ),
            (
                "@overload\ndef shared_task(*, bind: Literal[False]=...,"
                " **opts: Any) -> Callable[[Callable[P, R]], Task[P, R]]:\n    ..."
            ),
        },
    ),
    "celery-stubs/app/task.pyi": (
        "celery-stubs",
        {
            (
                "from typing import Any, Optional, Tuple, Dict, Mapping, TypeVar,"
                " Callable, Generic, ParamSpec"
            ),
            "Task: def run(self, *args: Any, **kwargs: Any) -> None:\n    ...",
            (
                "Task: def apply_async(self, args: Optional[Tuple[Any, ...]]=...,"
                " kwargs: Optional[Dict[str, Any]]=..., task_id:"
                " Optional[str]=..., producer: Optional[Producer]=..., link:"
                " Optional[Signature]=..., link_error: Optional[Signature]=...,"
                " shadow: Optional[str]=..., **options: Any) ->"
                " result.AsyncResult[R]:\n    ..."
            ),
        },
        {
            (
                "from typing import Any, Optional, Tuple, Dict, Mapping, TypeVar,"
                " Callable, Generic, ParamSpec, Sequence"
            ),
            "Task: run: Callable[P, R]",
            (
                "Task: def apply_async(self, args: Optional[Sequence[Any]]=...,"
                " kwargs: Optional[Dict[str, Any]]=..., task_id:"
                " Optional[str]=..., producer: Optional[Producer]=..., link:"
                " Optional[Signature]=..., link_error: Optional[Signature]=...,"
                " shadow: Optional[str]=..., **options: Any) ->"
                " result.AsyncResult[R]:\n    ..."
            ),
        },
    ),
}


def _statements(path: Path) -> set[str]:
    found = set()
    for node in ast.parse(path.read_text()).body:
        if isinstance(node, ast.ClassDef):
            found |= {
                f"{node.name}: {ast.unparse(child)}" for child in node.body
            }
        else:
            found.add(ast.unparse(node))
    return found


def test_every_copy_is_declared():
    copies = {
        path.relative_to(TYPINGS).as_posix()
        for name in ("django-stubs", "celery-stubs", "rest_framework-stubs")
        for path in (TYPINGS / name).rglob("*.pyi")
    }

    assert copies == set(COPIES)


@pytest.mark.parametrize("copy", sorted(COPIES))
def test_a_copy_differs_from_upstream_only_as_declared(copy):
    name, removed, added = COPIES[copy]
    upstream = _statements(Path(str(distribution(name).locate_file(copy))))
    ours = _statements(TYPINGS / copy)

    assert upstream - ours == removed
    assert ours - upstream == added
