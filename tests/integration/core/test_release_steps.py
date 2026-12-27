"""``manage.py prepare_release`` and ``manage.py after_release`` run the
deploy's steps in one process each (``core.management.release_steps``): a gate
that fails stops the run, any other step reports and the run goes on, and no
step inherits another's database session, schema or language."""

from __future__ import annotations

from io import StringIO
from types import ModuleType
from typing import Any

import pytest
from django.conf import settings
from django.core import management
from django.core.management.base import CommandError
from django.db import OperationalError, connection
from django.utils import translation

from core.management import release_steps
from core.management.commands import after_release, prepare_release
from core.management.tenant_mixin import NO_ACTIVE_TENANTS_RETURNCODE

STEPS = [
    ("migration_preflight", {}),
    ("migrate_schemas", {}),
    ("check_store_settings", {}),
    ("collectstatic", {"interactive": False}),
    ("meilisearch_apply_settings", {"all_tenants": True}),
    ("backfill_recommendation_slots", {}),
    ("backfill_offered_prices", {"all_tenants": True}),
    ("mark_migrations_may_serve", {}),
]
NAMES = [name for name, _ in STEPS]
OFFERS = "backfill_offered_prices"
GATES = [
    "migration_preflight",
    "migrate_schemas",
    "check_store_settings",
    "collectstatic",
    OFFERS,
    "mark_migrations_may_serve",
]
MEILI = "meilisearch_apply_settings"
BACKFILL = "backfill_recommendation_slots"


class FakeSteps:
    """Stands for the step commands: records each call, raises what a test
    gives a step."""

    def __init__(self) -> None:
        self.ran: list[tuple[str, dict[str, Any]]] = []
        self.failures: dict[str, Exception] = {}

    def __call__(self, name: str, **options: Any) -> None:
        self.ran.append((name, options))
        if name in self.failures:
            raise self.failures[name]

    @property
    def names(self) -> list[str]:
        return [name for name, _ in self.ran]


@pytest.fixture
def steps(monkeypatch) -> FakeSteps:
    fake = FakeSteps()
    monkeypatch.setattr(release_steps.management, "call_command", fake)
    # The fresh start is tested against the database below.
    monkeypatch.setattr(
        release_steps, "_start_as_a_new_process_would", lambda: None
    )
    return fake


def run(module: ModuleType = prepare_release) -> tuple[int, str, str]:
    """The command as ``manage.py`` runs it: its exit status and output."""
    out, err = StringIO(), StringIO()
    command = module.Command(stdout=out, stderr=err)
    name = module.__name__.rpartition(".")[2]
    try:
        command.run_from_argv(["manage.py", name, "--skip-checks"])
    except SystemExit as exit_:
        return int(exit_.code or 0), out.getvalue(), err.getvalue()
    return 0, out.getvalue(), err.getvalue()


def test_every_step_runs_in_order_and_names_itself(steps):
    code, out, err = run()

    assert (code, err) == (0, "")
    assert steps.ran == STEPS
    assert out.splitlines() == [
        "[prepare] step 0/7: migration_preflight (deploy safety)",
        "[prepare] step 1/7: migrate_schemas (tenant-aware)",
        (
            "[prepare] step 2/7: check_store_settings (stored settings pass "
            "their validators)"
        ),
        "[prepare] step 3/7: collectstatic (static files)",
        "[prepare] step 4/7: meilisearch_apply_settings (index settings)",
        (
            "[prepare] step 5/7: backfill_recommendation_slots (missing "
            "recommendation slots)"
        ),
        (
            "[prepare] step 6/7: backfill_offered_prices (offers from before "
            "their record)"
        ),
        (
            "[prepare] step 7/7: mark_migrations_may_serve (this release may "
            "serve from here on)"
        ),
        "[prepare] all steps complete",
    ]


@pytest.mark.parametrize("failing", GATES)
def test_a_failed_gate_stops_the_run_with_its_exit_status(steps, failing):
    steps.failures[failing] = CommandError("refused", returncode=7)

    code, out, err = run()

    assert code == 7
    assert steps.names == NAMES[: NAMES.index(failing) + 1]
    number = NAMES.index(failing)
    assert err.splitlines() == [
        "",
        f"[prepare] step {number}/7 FAILED: {failing}. The deploy stops.",
        "CommandError: refused",
    ]
    assert "all steps complete" not in out


def test_a_gate_that_crashes_keeps_its_own_error(steps):
    steps.failures["migrate_schemas"] = OperationalError(
        "canceling statement due to lock timeout"
    )

    with pytest.raises(OperationalError, match="lock timeout"):
        run()

    assert steps.names == NAMES[:2]


@pytest.mark.parametrize("failing", ["migrate_schemas", BACKFILL])
def test_the_failed_line_starts_its_own_line(monkeypatch, steps, failing):
    out = StringIO()

    def step(name: str, **options: Any) -> None:
        if name == failing:
            out.write("  Applying notification.0021...")
            raise OSError("lock timeout")

    monkeypatch.setattr(release_steps.management, "call_command", step)
    command = prepare_release.Command(stdout=out, stderr=out)

    if failing == BACKFILL:
        command.handle()
    else:
        with pytest.raises(OSError):
            command.handle()

    failed = [line for line in out.getvalue().splitlines() if "FAILED" in line]
    assert [line.startswith("[prepare] step ") for line in failed] == [True]


@pytest.mark.parametrize("failing", ["migrate_schemas", BACKFILL])
def test_a_step_that_exits_0_has_passed(steps, failing):
    steps.failures[failing] = SystemExit(0)

    code, out, err = run()

    assert (code, err) == (0, "")
    assert steps.names == NAMES
    assert out.splitlines()[-1] == "[prepare] all steps complete"


def test_a_gate_that_exits_stops_the_run_with_its_status(steps):
    steps.failures["migrate_schemas"] = SystemExit(2)

    code, out, err = run()

    assert code == 2
    assert steps.names == NAMES[:2]
    assert "step 1/7 FAILED: migrate_schemas. The deploy stops." in err
    assert "all steps complete" not in out


def test_a_report_step_that_exits_is_said_and_the_run_goes_on(steps):
    steps.failures[BACKFILL] = SystemExit(1)

    code, out, err = run()

    assert code == 0
    assert steps.names == NAMES
    assert f"step 5/7 FAILED: {BACKFILL}. The deploy CONTINUES." in err
    assert out.splitlines()[-1] == "[prepare] all steps complete"


@pytest.mark.parametrize(
    "step",
    [*prepare_release.Command.steps, *after_release.Command.steps],
    ids=lambda step: step.command,
)
def test_each_step_s_command_takes_its_options(step, monkeypatch):
    command = management.load_command_class(
        management.get_commands()[step.command], step.command
    )
    ran: list[dict[str, Any]] = []
    monkeypatch.setattr(
        command, "execute", lambda *args, **options: ran.append(options)
    )

    # call_command's own parsing, which refuses an option the command lacks.
    management.call_command(command, **step.options)

    assert step.options.items() <= ran[0].items()


def test_the_job_s_retry_runs_every_step_again(steps):
    steps.failures["migrate_schemas"] = OperationalError("lock timeout")
    with pytest.raises(OperationalError):
        run()

    del steps.failures["migrate_schemas"]
    steps.ran.clear()
    code, _, _ = run()

    assert code == 0
    assert steps.ran == STEPS


@pytest.mark.parametrize(
    ("failing", "advice"),
    [
        (MEILI, "meilisearch_apply_settings --all-tenants"),
        (BACKFILL, "Run manage.py backfill_recommendation_slots again"),
    ],
)
@pytest.mark.parametrize(
    "error",
    [CommandError("Index settings NOT applied"), OSError("connection refused")],
)
def test_a_failed_report_step_is_said_and_the_run_goes_on(
    steps, failing, advice, error
):
    steps.failures[failing] = error

    code, out, err = run()

    assert code == 0
    assert steps.names == NAMES
    assert str(error) in err
    number = NAMES.index(failing)
    assert (
        f"[prepare] step {number}/7 FAILED: {failing}. The deploy CONTINUES."
        in err
    )
    assert advice in err
    assert out.splitlines()[-1] == "[prepare] all steps complete"


@pytest.mark.parametrize("step", [MEILI, OFFERS])
def test_no_active_tenants_is_not_a_failure(steps, step):
    """A fresh bring-up deploys before its first store is made."""
    steps.failures[step] = CommandError(
        "No stores found", returncode=NO_ACTIVE_TENANTS_RETURNCODE
    )

    code, out, err = run()

    assert (code, err) == (0, "")
    assert steps.names == NAMES
    assert (
        f"[prepare] step {NAMES.index(step)}/7: no active tenants yet - "
        "nothing to converge"
    ) in out.splitlines()


RECORD = "record_serving_migrations"
PAGE_TEXT = "rebuild_page_text"


class TestAfterRelease:
    """The pods already serve: the record that the next deploy is judged by is
    a gate, and nothing after it can fail the deploy."""

    def test_the_record_comes_first_and_then_the_page_texts(self, steps):
        code, out, err = run(after_release)

        assert (code, err) == (0, "")
        assert steps.ran == [
            (RECORD, {}),
            (PAGE_TEXT, {"all_tenants": True, "stale": True}),
        ]
        assert out.splitlines() == [
            f"[after] step 0/1: {RECORD} (what the next deploy is judged by)",
            (
                f"[after] step 1/1: {PAGE_TEXT} (page texts read with an "
                "older block list)"
            ),
            "[after] all steps complete",
        ]

    def test_without_its_record_the_deploy_stops(self, steps):
        steps.failures[RECORD] = OperationalError("lock timeout")

        with pytest.raises(OperationalError, match="lock timeout"):
            run(after_release)

        assert steps.names == [RECORD]

    @pytest.mark.parametrize(
        "error",
        [CommandError("Page text NOT rebuilt: demo"), OSError("no file")],
    )
    def test_page_texts_that_fail_do_not_fail_it(self, steps, error):
        steps.failures[PAGE_TEXT] = error

        code, out, err = run(after_release)

        assert code == 0
        assert str(error) in err
        assert f"step 1/1 FAILED: {PAGE_TEXT}. The deploy CONTINUES." in err
        assert "manage.py rebuild_page_text --all-tenants" in err
        assert out.splitlines()[-1] == "[after] all steps complete"


def _query(sql: str, params: list | None = None) -> Any:
    with connection.cursor() as cursor:
        cursor.execute(sql, params)
        return cursor.fetchone()


@pytest.fixture
def pooled(transactional_db):
    """The connection with a pool, as a deploy has it (the suite runs
    without): a session then outlives ``close()`` unless the pool goes."""
    connection.close()
    # Not the test's ``monkeypatch``: it is undone after the database is
    # flushed, which would open the pool again with nothing to close it.
    with pytest.MonkeyPatch.context() as patch:
        patch.setitem(connection.settings_dict, "CONN_MAX_AGE", 0)
        patch.setitem(
            connection.settings_dict["OPTIONS"],
            "pool",
            {"min_size": 1, "max_size": 2},
        )
        yield
        connection.close()
        connection.close_pool()


def test_no_step_inherits_another_s_session_schema_or_language(
    pooled, monkeypatch
):
    seen: dict[str, Any] = {}

    def step(name: str, **options: Any) -> None:
        if name == "migration_preflight":
            seen["pid"] = _query("SELECT pg_backend_pid()")[0]
            seen["default_timeout"] = _query("SHOW lock_timeout")[0]
            _query("SELECT set_config('lock_timeout', '123ms', false)")
            connection.set_schema("left_behind")
            translation.activate("en")
        elif name == "migrate_schemas":
            seen["schema"] = connection.schema_name
            seen["language"] = translation.get_language()
            seen["timeout"] = _query("SHOW lock_timeout")[0]
            seen["old_session"] = _query(
                "SELECT count(*) FROM pg_stat_activity WHERE pid = %s",
                [seen["pid"]],
            )[0]

    monkeypatch.setattr(release_steps.management, "call_command", step)
    translation.deactivate()

    code, _, _ = run()

    assert code == 0
    assert seen["schema"] == "public"
    assert seen["language"] == settings.LANGUAGE_CODE
    assert seen["timeout"] == seen["default_timeout"] != "123ms"
    assert seen["old_session"] == 0
