"""Deploys of the real migration graph, as the classifier of
``core.db.migration_safety`` sees them, with no database: a deploy is
"everything applied except these migrations and their dependents"."""

from __future__ import annotations

from django.db import migrations
from django.db.migrations.loader import MigrationLoader

from core.db.migration_safety import Finding, classify

MAX_LENGTH = 63


def allow_everything(app_label, **hints):
    return True


def deploy(*first_pending: tuple[str, str]):
    """(applied state, applied keys, pending migrations) for a deploy that
    applies ``first_pending`` and everything depending on them."""
    loader = MigrationLoader(None, ignore_no_migrations=True)
    graph = loader.graph
    pending: set[tuple[str, str]] = set()
    for key in first_pending:
        pending.update(graph.backwards_plan(key))
    order: list[tuple[str, str]] = []
    for leaf in graph.leaf_nodes():
        for key in graph.forwards_plan(leaf):
            if key not in order:
                order.append(key)
    applied = [key for key in order if key not in pending]
    state = graph.make_state(
        nodes=applied, at_end=True, real_apps=loader.unmigrated_apps
    )
    plan = [graph.nodes[key] for key in order if key in pending]
    return state, frozenset(applied), plan


def classify_deploy(
    state, applied, plan, *, allow=allow_everything
) -> list[Finding]:
    return classify(
        plan, state, allow=allow, applied=applied, max_length=MAX_LENGTH
    )


def reasons_of(
    findings: list[Finding], migration: tuple[str, str]
) -> list[str]:
    return [f.reason for f in findings if f.migration == migration]


def migration_of(app_label: str, name: str, operations, **attributes):
    """A migration as a file declares it: attributes on the class."""
    cls = type(
        "Migration",
        (migrations.Migration,),
        {"operations": operations, **attributes},
    )
    return cls(name, app_label)


def serving_now():
    loader = MigrationLoader(None, ignore_no_migrations=True)
    nodes = loader.graph.leaf_nodes()
    return (
        loader.graph.make_state(
            nodes=nodes, at_end=True, real_apps=loader.unmigrated_apps
        ),
        frozenset(loader.graph.nodes),
    )
