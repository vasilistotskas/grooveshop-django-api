"""Re-encrypt every stored secret under the current primary key.

The last step of a key rotation (``docs/secret-encryption.md``): once the
new key leads ``FIELD_ENCRYPTION_KEYS`` everywhere, this rewrites each
stored token that an older key encrypted: the secrets on the ``Tenant`` rows,
and the authenticator secrets of ``public`` (staff) and of every store's
schema, suspended stores included (their customers). Afterwards the old key
can be removed from the setting.

An authenticator secret that is not encrypted yet is encrypted, and counted
apart.

Idempotent: a token the primary key already opens is left alone, so a
second run rewrites nothing. The tenant tokens are rewritten as they are, in
SQL, never through the model (which would encrypt a token again), and
only counts are printed — never a value. A token no configured key opens
aborts the run before anything is written, naming the tenant and the field, or
the schema and the authenticator's id.
"""

from __future__ import annotations

from collections import Counter

from allauth.mfa.models import Authenticator
from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction
from django_tenants import utils as tenant_utils

from core.authenticator_secrets import (
    Rewrite,
    rewrite,
    rows_with_secrets,
    under_primary_key,
    with_secrets,
)
from core.db.encrypted_fields import (
    DecryptionError,
    EncryptedCharField,
    rotate_value,
)
from core.db.serving_migrations import schema_names
from tenant.models import Tenant


class Command(BaseCommand):
    help = (
        "Re-encrypt every tenant secret and every authenticator secret under "
        "the primary key in FIELD_ENCRYPTION_KEYS (idempotent)."
    )

    def handle(self, *args, **options):
        schemas = self._schemas_with_authenticators()
        for schema in schemas:
            self._refuse_unreadable_authenticators(schema)
        self._rotate_tenants()
        self._rotate_authenticators(schemas)

    @staticmethod
    def _schemas_with_authenticators() -> list[str]:
        """``public`` and every store whose schema has the table. Without one
        (a store being made or removed) the rows of ``public``, always on the
        search path, would be read in its place."""
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT schemaname FROM pg_tables WHERE tablename = %s",
                [Authenticator._meta.db_table],
            )
            having = {name for (name,) in cursor.fetchall()}
        return [name for name in schema_names(connection) if name in having]

    def _rotate_tenants(self) -> None:
        table = connection.ops.quote_name(Tenant._meta.db_table)
        columns = [
            field
            for field in Tenant._meta.get_fields()
            if isinstance(field, EncryptedCharField)
        ]
        rotated = unchanged = 0
        touched: set[int] = set()
        with transaction.atomic(), connection.cursor() as cursor:
            for field in columns:
                column = connection.ops.quote_name(str(field.column))
                cursor.execute(
                    f"SELECT id, {column} FROM {table} WHERE {column} <> ''"
                )
                for pk, token in cursor.fetchall():
                    try:
                        fresh = rotate_value(token)
                    except DecryptionError as exc:
                        raise CommandError(
                            f"Tenant {pk}, field {field.name}: {exc}"
                        ) from exc
                    if fresh == token:
                        unchanged += 1
                        continue
                    cursor.execute(
                        f"UPDATE {table} SET {column} = %s WHERE id = %s",
                        [fresh, pk],
                    )
                    rotated += 1
                    touched.add(pk)
        self.stdout.write(
            f"Re-encrypted {rotated} value(s) across {len(touched)} "
            f"tenant(s); {unchanged} already under the primary key."
        )

    def _refuse_unreadable_authenticators(self, schema: str) -> None:
        with tenant_utils.schema_context(schema):
            for pk, data in rows_with_secrets(Authenticator).values_list(
                "pk", "data"
            ):
                try:
                    with_secrets(data, under_primary_key)
                except DecryptionError as exc:
                    raise self._unreadable(schema, pk, exc) from exc

    def _rotate_authenticators(self, schemas: list[str]) -> None:
        done: Counter[Rewrite] = Counter()
        for schema in schemas:
            with tenant_utils.schema_context(schema):
                for pk in list(
                    rows_with_secrets(Authenticator)
                    .order_by("pk")
                    .values_list("pk", flat=True)
                ):
                    try:
                        done[rewrite(Authenticator, pk, under_primary_key)] += 1
                    except DecryptionError as exc:
                        raise self._unreadable(schema, pk, exc) from exc
        self.stdout.write(
            f"Authenticators in {len(schemas)} schema(s): re-encrypted "
            f"{done[Rewrite.ROTATED]}, encrypted {done[Rewrite.ENCRYPTED]} "
            f"that were not yet; {done[Rewrite.UNCHANGED]} already under the "
            "primary key."
        )

    @staticmethod
    def _unreadable(schema: str, pk: int, exc: DecryptionError) -> CommandError:
        return CommandError(f"Schema {schema}, authenticator {pk}: {exc}")
