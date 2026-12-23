"""Stop a run at once when its database server does not answer.

Without this every worker waits out its connection attempts and every test
that needs the database errors with a psycopg message that names no way out.
Both conftests import the hook. ``tests/settings.py`` says which server it is.
"""

from __future__ import annotations

import psycopg
import pytest
from django.conf import settings

START_COMMAND = "docker compose -f infra.compose.yml up -d --wait test_db"


def pytest_configure(config: pytest.Config) -> None:
    # Once, before any worker starts; a listing of the tests needs no server.
    if hasattr(config, "workerinput") or config.option.collectonly:
        return
    server = settings.DATABASES["default"]
    try:
        psycopg.connect(
            host=server["HOST"],
            port=server["PORT"],
            user=server["USER"],
            password=server["PASSWORD"],
            sslmode=server["OPTIONS"]["sslmode"],
            # The database every server has, which the test databases are
            # created from.
            dbname="postgres",
            connect_timeout=5,
        ).close()
    except psycopg.OperationalError as exc:
        raise pytest.UsageError(
            "The database server of the tests does not answer at "
            f"{server['HOST']}:{server['PORT']}: {exc}\n"
            f"Start it with: {START_COMMAND}\n"
            "(or set DB_HOST and DB_PORT to the server this run is to use)"
        ) from exc
