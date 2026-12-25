from typing import Any

from django_tenants.postgresql_backend.base import DatabaseWrapper, FakeTenant
from tenant.models import Tenant

from .backends.base.base import BaseDatabaseWrapper
from .utils import DEFAULT_DB_ALIAS as DEFAULT_DB_ALIAS  # Not exported in __all__
from .utils import DJANGO_VERSION_PICKLE_KEY as DJANGO_VERSION_PICKLE_KEY
from .utils import ConnectionHandler, ConnectionRouter
from .utils import DatabaseError as DatabaseError
from .utils import DataError as DataError
from .utils import Error as Error
from .utils import IntegrityError as IntegrityError
from .utils import InterfaceError as InterfaceError
from .utils import InternalError as InternalError
from .utils import NotSupportedError as NotSupportedError
from .utils import OperationalError as OperationalError
from .utils import ProgrammingError as ProgrammingError

connections: TenantConnectionHandler
router: ConnectionRouter
# Actually ConnectionProxy, but quacks exactly like BaseDatabaseWrapper, it's not worth distinguishing the two.
connection: TenantDatabaseWrapper

class TenantDatabaseWrapper(DatabaseWrapper):
    schema_name: str
    tenant: Tenant | FakeTenant
    def set_tenant(self, tenant: Tenant | FakeTenant, include_public: bool = ...) -> None: ...
    def set_schema(self, schema_name: str, include_public: bool = ..., tenant_type: str | None = ...) -> None: ...
    def set_schema_to_public(self) -> None: ...

class TenantConnectionHandler(ConnectionHandler):
    def __getitem__(self, alias: str) -> TenantDatabaseWrapper: ...

def close_old_connections(**kwargs: Any) -> None: ...
def reset_queries(**kwargs: Any) -> None: ...

__all__ = [
    "DEFAULT_DB_ALIAS",
    "DJANGO_VERSION_PICKLE_KEY",
    "DataError",
    "DatabaseError",
    "Error",
    "IntegrityError",
    "InterfaceError",
    "InternalError",
    "NotSupportedError",
    "OperationalError",
    "ProgrammingError",
    "close_old_connections",
    "connection",
    "connections",
    "reset_queries",
    "router",
]
