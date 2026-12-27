"""The stubs in ``typings/`` that replace a dependency's own stay copies of it.

Such a copy is read instead of the installed file, so a stub package that
moves would be ignored without a word. Each copy may differ from the file it
replaces only in the statements named here.
"""

import ast
from difflib import SequenceMatcher
from importlib.metadata import distribution
from pathlib import Path

import pytest
from django.conf import settings

TYPINGS = Path(settings.BASE_DIR) / "typings"

#: copy -> (its distribution, statements only upstream has, only the copy has),
#: each list in file order. A class is its header, ``class <name>(...):`` over
#: an ellipsis, then one ``<name>: <statement>`` for each statement of its body.
COPIES = {
    "rest_framework-stubs/request.pyi": (
        "djangorestframework-stubs",
        [],
        ["Request: _full_data: Any"],
    ),
    "django-stubs/utils/translation/trans_real.pyi": (
        "django-stubs",
        [],
        ["DjangoTranslation: _catalog: TranslationCatalog"],
    ),
    "django-stubs/core/cache/backends/redis.pyi": (
        "django-stubs",
        [],
        ["RedisCacheClient: _serializer: RedisSerializer"],
    ),
    "django-stubs/contrib/sessions/backends/cached_db.pyi": (
        "django-stubs",
        [],
        [
            "from django.core.cache.backends.base import BaseCache",
            "SessionStore: _cache: BaseCache",
        ],
    ),
    "django-stubs/contrib/sessions/backends/db.pyi": (
        "django-stubs",
        [],
        [
            "SessionStore: def _get_session_from_db(self) -> _SessionT | None:\n    ..."
        ],
    ),
    "django-stubs/db/migrations/executor.pyi": (
        "django-stubs",
        [],
        [
            "MigrationExecutor: def _create_project_state(self, with_applied_migrations: bool=False) -> ProjectState:\n    ..."
        ],
    ),
    "django-stubs/db/models/fields/related.pyi": (
        "django-stubs",
        [],
        [
            "ForeignKey: db_constraint: bool",
            "ManyToManyField: db_table: str | None",
        ],
    ),
    "django-stubs/db/models/query.pyi": (
        "django-stubs",
        [],
        [
            "QuerySet: _fields: tuple[str, ...] | None",
            "QuerySet: _prefetch_related_lookups: tuple[Any, ...]",
        ],
    ),
    "django-stubs/http/request.pyi": (
        "django-stubs",
        [],
        [
            "HttpRequest: _messages: Any",
            "HttpRequest: tenant: Any",
            "HttpRequest: _dont_enforce_csrf_checks: bool",
        ],
    ),
    "django-stubs/forms/forms.pyi": (
        "django-stubs",
        [],
        ["BaseForm: def _clean_fields(self) -> None:\n    ..."],
    ),
    # DRF's ``ModelSerializer`` has no ``Meta``: each serializer brings its
    # own, which replaced nothing and was refused as an override.
    "rest_framework-stubs/serializers.pyi": (
        "djangorestframework-stubs",
        [
            (
                "ModelSerializer: class Meta:\n"
                "    model: ClassVar[type[_MT]]\n"
                "    fields: ClassVar[Sequence[str] | Literal['__all__']]\n"
                "    read_only_fields: ClassVar[Sequence[str] | None]\n"
                "    exclude: ClassVar[Sequence[str] | None]\n"
                "    depth: ClassVar[int | None]\n"
                "    extra_kwargs: ClassVar[dict[str, dict[str, Any]]]"
            )
        ],
        ["ListSerializer: max_length: int | None"],
    ),
    "rest_framework-stubs/viewsets.pyi": (
        "djangorestframework-stubs",
        ["ViewSetMixin: action: str"],
        ["ViewSetMixin: action: str | None"],
    ),
    "django-stubs/forms/models.pyi": (
        "django-stubs",
        [],
        [
            "ModelForm: def _get_validation_exclusions(self) -> set[str]:\n    ..."
        ],
    ),
    "django-stubs/db/__init__.pyi": (
        "django-stubs",
        [
            "connections: ConnectionHandler",
            "connection: BaseDatabaseWrapper",
        ],
        [
            (
                "from django_tenants.postgresql_backend.base import"
                " DatabaseWrapper, FakeTenant"
            ),
            "from tenant.models import Tenant",
            "connections: TenantConnectionHandler",
            "connection: TenantDatabaseWrapper",
            "class TenantDatabaseWrapper(DatabaseWrapper):\n    ...",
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
            "class TenantConnectionHandler(ConnectionHandler):\n    ...",
            (
                "TenantConnectionHandler: def __getitem__(self, alias: str) ->"
                " TenantDatabaseWrapper:\n    ..."
            ),
        ],
    ),
    "django-stubs/core/cache/__init__.pyi": (
        "django-stubs",
        ["cache: BaseCache"],
        [
            "from core.cache_backend import CustomCache",
            "cache: CustomCache",
        ],
    ),
    "django-stubs/contrib/auth/models.pyi": (
        "django-stubs",
        ["_User: TypeAlias = AbstractBaseUser"],
        [
            "from user.models.account import UserAccount",
            "_User: TypeAlias = UserAccount",
        ],
    ),
    "rest_framework-stubs/throttling.pyi": (
        "djangorestframework-stubs",
        [
            "from django.core.cache.backends.base import BaseCache",
            "SimpleRateThrottle: cache: BaseCache",
        ],
        [
            "from core.cache_backend import CustomCache",
            "SimpleRateThrottle: cache: CustomCache",
        ],
    ),
    "django-stubs/middleware/csrf.pyi": (
        "django-stubs",
        [],
        [
            (
                "CsrfViewMiddleware: def _origin_verified(self, request:"
                " HttpRequest) -> bool:\n    ..."
            )
        ],
    ),
    "django-stubs/db/models/fields/files.pyi": (
        "django-stubs",
        [],
        [
            "FieldFile: _committed: bool",
            "ImageField: width_field: str | None",
            "ImageField: height_field: str | None",
        ],
    ),
    "django-stubs/contrib/admin/utils.pyi": (
        "django-stubs",
        ["NestedObjects: model_objs: defaultdict[str, set[Model]]"],
        ["NestedObjects: model_objs: defaultdict[type[Model], set[Model]]"],
    ),
    "celery-stubs/app/base.pyi": (
        "celery-stubs",
        [
            "Celery: def control(self):\n    ...",
            "Celery: def tasks(self):\n    ...",
        ],
        [
            "from celery.app.control import Control",
            "Celery: @property\ndef control(self) -> Control:\n    ...",
            "Celery: @property\ndef tasks(self) -> dict[str, Task]:\n    ...",
        ],
    ),
    "celery-stubs/app/__init__.pyi": (
        "celery-stubs",
        [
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
        ],
        [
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
        ],
    ),
    "celery-stubs/app/task.pyi": (
        "celery-stubs",
        [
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
        ],
        [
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
        ],
    ),
}


def _statements(source: str) -> list[str]:
    found = []
    for node in ast.parse(source).body:
        if isinstance(node, ast.ClassDef):
            body, node.body = node.body, [ast.Expr(ast.Constant(...))]
            found.append(ast.unparse(node))
            found.extend(f"{node.name}: {ast.unparse(child)}" for child in body)
        else:
            found.append(ast.unparse(node))
    return found


def _difference(upstream: str, ours: str) -> tuple[list[str], list[str]]:
    """The statements only ``upstream`` has and only ``ours`` has, in order.

    A statement moved or repeated is one the other side does not have there.
    """
    before, after = _statements(upstream), _statements(ours)
    removed, added = [], []
    matcher = SequenceMatcher(a=before, b=after, autojunk=False)
    for tag, start, end, new_start, new_end in matcher.get_opcodes():
        if tag != "equal":
            removed += before[start:end]
            added += after[new_start:new_end]
    return removed, added


STUB = """
import a

@final
class Store(Base, metaclass=Meta):
    def get(self) -> int: ...
    def get(self) -> str: ...
"""


@pytest.mark.parametrize(
    ("old", "new", "removed", "added"),
    [
        pytest.param(
            "(Base,",
            "(Other,",
            ["@final\nclass Store(Base, metaclass=Meta):\n    ..."],
            ["@final\nclass Store(Other, metaclass=Meta):\n    ..."],
            id="base",
        ),
        pytest.param(
            "metaclass=Meta",
            "metaclass=Other",
            ["@final\nclass Store(Base, metaclass=Meta):\n    ..."],
            ["@final\nclass Store(Base, metaclass=Other):\n    ..."],
            id="keyword",
        ),
        pytest.param(
            "@final\n",
            "",
            ["@final\nclass Store(Base, metaclass=Meta):\n    ..."],
            ["class Store(Base, metaclass=Meta):\n    ..."],
            id="decorator",
        ),
        pytest.param(
            "-> int: ...\n    def get(self) -> str: ...",
            "-> str: ...\n    def get(self) -> int: ...",
            ["Store: def get(self) -> str:\n    ..."],
            ["Store: def get(self) -> str:\n    ..."],
            id="order",
        ),
        pytest.param(
            "import a\n",
            "import a\nimport a\n",
            [],
            ["import a"],
            id="duplicate",
        ),
    ],
)
def test_a_change_to_a_stub_is_seen(old, new, removed, added):
    assert STUB.count(old) == 1

    assert _difference(STUB, STUB.replace(old, new)) == (removed, added)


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
    upstream = Path(str(distribution(name).locate_file(copy))).read_text()
    ours = (TYPINGS / copy).read_text()

    assert _difference(upstream, ours) == (removed, added)
