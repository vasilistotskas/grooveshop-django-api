"""``core.db.migration_safety`` on constraints: one on a table the serving
release writes breaks every write it forbids, so it ships a release after the
code that obeys it (``contract_of``, #1109). No database."""

from __future__ import annotations

from uuid import uuid4

import pytest
from django.contrib.postgres.functions import RandomUUID
from django.contrib.postgres.operations import AddConstraintNotValid
from django.db import migrations, models
from django.db.models.functions import Lower, Now

from core.db.migration_operations import AddUniqueConstraintAdaptively
from tests.utils.migration_plans import (
    classify_deploy,
    deploy,
    migration_of,
    reasons_of,
    serving_now,
)

CHECK = models.CheckConstraint(
    condition=models.Q(phone_code__gte=1), name="country_phone_code_gte_1"
)
UNIQUE = models.UniqueConstraint(
    fields=["phone_code"],
    condition=models.Q(phone_code__gte=1),
    name="country_phone_code_once",
)
SERVED = ("country", "0015_image_flag_servable")


def _undeclared(constraint: str) -> str:
    return (
        f"adds constraint {constraint} to country_country, which the "
        "serving release's writes may break; declare contract_of naming a "
        "migration of the release that already obeys it"
    )


CONSTRAINING = [
    pytest.param(
        migrations.AddConstraint("country", CHECK),
        _undeclared("country_phone_code_gte_1"),
        id="check",
    ),
    pytest.param(
        AddConstraintNotValid("country", CHECK),
        _undeclared("country_phone_code_gte_1"),
        id="check not valid",
    ),
    pytest.param(
        migrations.AddConstraint("country", UNIQUE),
        _undeclared("country_phone_code_once"),
        id="unique",
    ),
    pytest.param(
        AddUniqueConstraintAdaptively("Country", UNIQUE),
        _undeclared("country_phone_code_once"),
        id="unique built concurrently",
    ),
    pytest.param(
        migrations.AlterUniqueTogether(
            "country", {("phone_code", "sort_order")}
        ),
        _undeclared("unique (phone_code, sort_order)"),
        id="unique together",
    ),
    pytest.param(
        migrations.AlterField(
            "country",
            "phone_code",
            models.PositiveIntegerField(blank=True, null=True, unique=True),
        ),
        _undeclared("unique (phone_code)"),
        id="unique field",
    ),
    pytest.param(
        migrations.SeparateDatabaseAndState(
            database_operations=[migrations.AddConstraint("country", CHECK)]
        ),
        _undeclared("country_phone_code_gte_1"),
        id="check, database only",
    ),
    *(
        pytest.param(
            migrations.RunSQL(sql),
            (
                "RunSQL adds a constraint to country_country, which the "
                "serving release's writes may break; declare contract_of "
                "naming a migration of the release that already obeys it"
            ),
            id=sql,
        )
        for sql in (
            (
                "ALTER TABLE country_country ADD CONSTRAINT foo "
                "CHECK (phone_code > 0) NOT VALID"
            ),
            'ALTER TABLE ONLY public."country_country" ADD UNIQUE (phone_code)',
            "ALTER TABLE country_country ADD CHECK (phone_code > 0)",
            "ALTER TABLE country_country ADD EXCLUDE (phone_code WITH =)",
            "ALTER TABLE country_country ADD PRIMARY KEY (phone_code)",
            (
                "ALTER TABLE country_country ADD FOREIGN KEY (phone_code) "
                "REFERENCES region_region"
            ),
            "ALTER TABLE country_country ADD NOT NULL phone_code",
            "ALTER TABLE country_country ADD COLUMN marker numeric(8, 2) NOT NULL",
            (
                "ALTER TABLE country_country ADD marker integer DEFAULT 0, "
                "ADD COLUMN other text NOT NULL"
            ),
            (
                "ALTER TABLE country_country ADD marker integer UNIQUE "
                "NULLS NOT DISTINCT"
            ),
            (
                'ALTER TABLE "country_country" ADD COLUMN "marker" integer '
                'DEFAULT 0 NOT NULL; ALTER TABLE "country_country" '
                'ALTER COLUMN "marker" DROP DEFAULT'
            ),
            (
                "ALTER TABLE country_country ADD marker bigint DEFAULT 5 "
                "REFERENCES region_region (id)"
            ),
            (
                "ALTER TABLE country_country ADD COLUMN marker integer "
                "CHECK (phone_code < 100)"
            ),
            (
                "ALTER TABLE country_country ADD IF NOT EXISTS marker integer "
                "DEFAULT 0 UNIQUE"
            ),
            (
                "CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS foo "
                "ON country_country (phone_code)"
            ),
        )
    ),
]


class TestAddingConstraints:
    """A constraint the serving release's writes break is an outage of them
    for the length of the rollout, ``NOT VALID`` or not (#1109)."""

    @pytest.mark.parametrize(("operation", "reason"), CONSTRAINING)
    def test_on_a_table_in_use_it_is_blocked(self, operation, reason):
        migration = migration_of("country", "0999_constrain", [operation])

        findings = classify_deploy(*serving_now(), [migration])

        assert [f.reason for f in findings] == [reason]
        assert findings[0].blocking

    @pytest.mark.parametrize(("operation", "_reason"), CONSTRAINING)
    def test_after_the_release_that_obeys_it_it_is_safe(
        self, operation, _reason
    ):
        migration = migration_of(
            "country", "0999_constrain", [operation], contract_of=[SERVED]
        )

        assert classify_deploy(*serving_now(), [migration]) == []

    @pytest.mark.parametrize(("operation", "_reason"), CONSTRAINING)
    def test_in_the_same_deploy_as_that_release_it_is_blocked(
        self, operation, _reason
    ):
        obeying = migration_of("country", "0998_obeys", [])
        migration = migration_of(
            "country",
            "0999_constrain",
            [operation],
            contract_of=[("country", "0998_obeys")],
        )

        findings = classify_deploy(*serving_now(), [obeying, migration])

        assert [f.reason for f in findings] == [
            (
                "contract_of country.0998_obeys is pending in this same "
                "deploy; deploy the release that contains it first"
            )
        ]

    def test_on_a_table_the_same_deploy_creates_it_is_safe(self):
        created = migration_of(
            "country",
            "0999_create",
            [
                migrations.CreateModel(
                    "Brand",
                    [
                        ("id", models.BigAutoField(primary_key=True)),
                        ("code", models.IntegerField()),
                    ],
                ),
                migrations.AddConstraint(
                    "brand",
                    models.UniqueConstraint(
                        fields=["code"], name="brand_code_once"
                    ),
                ),
                migrations.AlterUniqueTogether("brand", {("id", "code")}),
                migrations.RunSQL(
                    "CREATE UNIQUE INDEX foo ON country_brand (code)"
                ),
            ],
        )

        assert classify_deploy(*serving_now(), [created]) == []

    def test_in_a_schema_the_router_keeps_the_app_out_of_it_is_ignored(self):
        migration = migration_of(
            "country",
            "0999_constrain",
            [migrations.AddConstraint("country", CHECK)],
        )

        findings = classify_deploy(
            *serving_now(),
            [migration],
            allow=lambda app_label, **hints: app_label != "country",
        )

        assert findings == []

    def test_what_forbids_nothing_new_needs_no_declaration(self):
        state, applied = serving_now()
        for operation in (
            migrations.AddConstraint("country", CHECK),
            migrations.AlterUniqueTogether(
                "country", {("phone_code", "sort_order")}
            ),
            migrations.AlterField(
                "country", "sort_order", models.IntegerField(unique=True)
            ),
        ):
            operation.state_forwards("country", state)
        relax = migration_of(
            "country",
            "0999_relax",
            [
                migrations.RemoveConstraint(
                    "country", "country_phone_code_gte_1"
                ),
                migrations.AlterUniqueTogether("country", set()),
                migrations.AlterField(
                    "country",
                    "sort_order",
                    models.BigIntegerField(unique=True),
                ),
                migrations.RunSQL(
                    "CREATE INDEX foo ON country_country (phone_code)"
                ),
            ],
        )

        assert classify_deploy(state, applied, [relax]) == []


def _serving_a_thing(*fields: tuple[str, models.Field]):
    """The serving release has a model ``Thing`` with *fields*."""
    state, applied = serving_now()
    migrations.CreateModel(
        "Thing", [("id", models.BigAutoField(primary_key=True)), *fields]
    ).state_forwards("country", state)
    return state, applied


def _change(name: str, field: models.Field):
    return migrations.AlterField("thing", name, field)


def _on_thing(constraint: str) -> str:
    return (
        f"adds constraint {constraint} to country_thing, which the serving "
        "release's writes may break; declare contract_of naming a migration "
        "of the release that already obeys it"
    )


class TestAFieldThatBringsItsConstraint:
    """``AlterField`` and ``AddField`` make constraints too, with no
    constraint operation to see (#1109)."""

    @pytest.mark.parametrize(
        ("before", "after", "constraint"),
        [
            pytest.param(
                models.IntegerField(),
                models.PositiveIntegerField(),
                "check (held)",
                id="a check on the value",
            ),
            pytest.param(
                models.ForeignKey(
                    "country.Country",
                    models.CASCADE,
                    db_constraint=False,
                    db_column="held",
                ),
                models.ForeignKey(
                    "country.Country", models.CASCADE, db_column="held"
                ),
                "foreign key (held)",
                id="a foreign key the database did not hold",
            ),
            pytest.param(
                models.ForeignKey(
                    "region.Region", models.CASCADE, db_column="held"
                ),
                models.ForeignKey(
                    "country.Country", models.CASCADE, db_column="held"
                ),
                "foreign key (held)",
                id="a foreign key to another table",
            ),
        ],
    )
    def test_a_changed_field_is_blocked(self, before, after, constraint):
        migration = migration_of(
            "country", "0999_tighten", [_change("held", after)]
        )

        findings = classify_deploy(
            *_serving_a_thing(("held", before)), [migration]
        )

        assert [f.reason for f in findings] == [_on_thing(constraint)]

    @pytest.mark.parametrize(
        ("before", "after"),
        [
            (models.PositiveIntegerField(), models.IntegerField()),
            (models.PositiveIntegerField(), models.PositiveBigIntegerField()),
            (
                models.ForeignKey("country.Country", models.CASCADE),
                models.ForeignKey("country.Country", models.PROTECT),
            ),
            (
                models.ForeignKey("country.Country", models.CASCADE),
                models.ForeignKey(
                    "country.Country", models.CASCADE, db_constraint=False
                ),
            ),
        ],
    )
    def test_a_field_that_holds_no_more_than_before_is_safe(
        self, before, after
    ):
        migration = migration_of(
            "country", "0999_change", [_change("held", after)]
        )

        findings = classify_deploy(
            *_serving_a_thing(("held", before)), [migration]
        )

        assert findings == []

    @pytest.mark.parametrize(
        "operations",
        [
            [
                migrations.AddField(
                    "thing",
                    "code",
                    models.IntegerField(unique=True, db_default=0),
                )
            ],
            [
                migrations.AddField(
                    "thing",
                    "code",
                    models.DateTimeField(unique=True, db_default=Now()),
                )
            ],
            [
                migrations.AddField(
                    "thing",
                    "code",
                    models.GeneratedField(
                        expression=Lower("name"),
                        output_field=models.TextField(),
                        db_persist=True,
                        unique=True,
                    ),
                )
            ],
            [
                migrations.AddField(
                    "thing", "code", models.IntegerField(db_default=0)
                ),
                _change("code", models.IntegerField(unique=True, db_default=0)),
            ],
        ],
        ids=["added unique", "the time", "generated", "made unique after"],
    )
    def test_a_unique_column_two_rows_can_fill_alike_is_blocked(
        self, operations
    ):
        migration = migration_of("country", "0999_code", operations)

        findings = classify_deploy(*_serving_a_thing(), [migration])

        assert [f.reason for f in findings] == [_on_thing("unique (code)")]

    def test_a_unique_column_whose_default_differs_by_row_is_safe(self):
        migration = migration_of(
            "country",
            "0999_code",
            [
                migrations.AddField(
                    "thing",
                    "code",
                    models.UUIDField(unique=True, db_default=RandomUUID()),
                )
            ],
        )

        assert classify_deploy(*_serving_a_thing(), [migration]) == []


class TestAUniqueConstraintOverANewColumn:
    """The serving release leaves a new nullable column NULL, and NULLs do
    not collide: ``order`` 0107 and 0108, the pattern docs/migrations.md
    asks for."""

    @staticmethod
    def _deploy_with(code: models.Field, *operations):
        return [
            migration_of(
                "country",
                "0998_code",
                [migrations.AddField("thing", "code", code)],
            ),
            migration_of("country", "0999_once", list(operations)),
        ]

    ONCE = models.UniqueConstraint(fields=["code", "id"], name="code_once")

    @pytest.mark.parametrize(
        "operation",
        [
            migrations.AddConstraint("thing", ONCE),
            migrations.AlterUniqueTogether("thing", {("code", "id")}),
            _change("code", models.IntegerField(null=True, unique=True)),
            migrations.RunSQL(
                "ALTER TABLE country_thing ADD COLUMN n varchar(3) NULL UNIQUE"
            ),
            migrations.RunSQL(
                'ALTER TABLE country_thing ADD COLUMN "unique" boolean NULL'
            ),
        ],
    )
    def test_is_safe_while_the_column_stays_null(self, operation):
        plan = self._deploy_with(models.IntegerField(null=True), operation)

        assert classify_deploy(*_serving_a_thing(), plan) == []

    @pytest.mark.parametrize(
        ("code", "constraint"),
        [
            (models.IntegerField(null=True, db_default=0), ONCE),
            (models.IntegerField(db_default=0), ONCE),
            (
                models.IntegerField(null=True),
                models.UniqueConstraint(
                    fields=["code"], name="code_once", nulls_distinct=False
                ),
            ),
        ],
        ids=["nullable with a default", "with a default", "nulls collide"],
    )
    def test_is_blocked_when_rows_can_share_a_value(self, code, constraint):
        plan = self._deploy_with(
            code, migrations.AddConstraint("thing", constraint)
        )

        findings = classify_deploy(*_serving_a_thing(), plan)

        assert [f.reason for f in findings] == [_on_thing("code_once")]

    @pytest.mark.parametrize(
        ("tightened", "reason"),
        [
            (
                models.IntegerField(),
                (
                    "leaves NOT NULL column country_thing.code without "
                    "db_default; the serving release's INSERTs do not name it"
                ),
            ),
            (
                models.IntegerField(null=True, db_default=0),
                _on_thing("code_once"),
            ),
        ],
        ids=["not null", "a default"],
    )
    def test_is_blocked_when_the_column_is_filled_later(
        self, tightened, reason
    ):
        plan = self._deploy_with(
            models.IntegerField(null=True),
            migrations.AddConstraint(
                "thing",
                models.UniqueConstraint(fields=["code"], name="code_once"),
            ),
            migrations.RunPython(migrations.RunPython.noop),
            _change("code", tightened),
        )

        findings = classify_deploy(*_serving_a_thing(), plan)

        assert [f.reason for f in findings] == [reason]

    def test_djangos_recipe_for_a_unique_field_is_blocked(self):
        """Add it nullable, fill it, make it unique and NOT NULL: in one
        deploy, every INSERT of the serving release then fails."""
        plan = self._deploy_with(
            models.UUIDField(null=True, default=uuid4),
            migrations.RunPython(migrations.RunPython.noop),
            _change("code", models.UUIDField(default=uuid4, unique=True)),
        )

        findings = classify_deploy(*_serving_a_thing(), plan)

        assert [f.reason for f in findings] == [
            (
                "leaves NOT NULL column country_thing.code without "
                "db_default; the serving release's INSERTs do not name it"
            )
        ]

    def test_is_blocked_over_a_generated_column(self):
        plan = self._deploy_with(
            models.GeneratedField(
                expression=Lower("name"),
                output_field=models.TextField(null=True),
                db_persist=True,
                null=True,
            ),
            migrations.AddConstraint("thing", self.ONCE),
        )

        findings = classify_deploy(*_serving_a_thing(), plan)

        assert [f.reason for f in findings] == [_on_thing("code_once")]

    def test_the_orders_own_agent_checkout_key_is_safe(self):
        release = deploy(("order", "0107_order_agent_checkout"))

        assert (
            reasons_of(
                classify_deploy(*release),
                ("order", "0108_order_agent_checkout_unique"),
            )
            == []
        )
