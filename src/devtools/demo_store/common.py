"""What every demo-store seeder and the account reset share.

``bump`` counts an action in a step's report, ``translate`` sets the
translated fields of one language, and ``current_tenant_is_demo`` reads
the ``is_demo`` flag of the schema being seeded. Kept apart from the
seeders so ``devtools.demo_account`` can use them without importing a
module that imports it back.
"""

from __future__ import annotations

from django import db
from django_tenants import utils as tenant_utils

from tenant.models import Tenant


def bump(report: dict[str, int], key: str, amount: int = 1) -> None:
    report[key] = report.get(key, 0) + amount


def translate(instance, language_code: str = "el", **fields) -> None:
    """Set translated fields for ``language_code``.

    Works for both parler shapes in this codebase — inline
    ``TranslatedFields`` (ProductCategory, Tag, ProductReview) and an
    explicit ``TranslatedFieldsModel`` (Product) — because the public
    parler API is the same for both.
    """
    instance.set_current_language(language_code)
    for name, value in fields.items():
        setattr(instance, name, value)


def current_tenant_is_demo() -> bool:
    """Is the schema being seeded flagged ``is_demo``?

    Resolved from the schema name rather than ``connection.tenant``:
    ``schema_context`` installs a FakeTenant that carries the schema and
    nothing else, so the flag is not on it.
    """
    schema = db.connection.schema_name
    if schema == tenant_utils.get_public_schema_name():
        return False
    with tenant_utils.schema_context(tenant_utils.get_public_schema_name()):
        return Tenant.objects.filter(schema_name=schema, is_demo=True).exists()
