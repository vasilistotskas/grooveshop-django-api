"""Unit checks for ``builder.document_rewrite``."""

from __future__ import annotations

import uuid

import pytest
from django.core.management import get_commands

from builder.document_rewrite import (
    PERSIST_BLOCK_UPGRADES,
    REWRITE_COMMANDS,
    Run,
)


def test_rewrite_commands_are_installed_management_commands() -> None:
    """Removing a rewrite command must fail until it leaves
    ``REWRITE_COMMANDS``."""
    installed = set(get_commands())

    assert REWRITE_COMMANDS
    assert REWRITE_COMMANDS - installed == set()


def test_run_accepts_a_registered_command() -> None:
    run_id = uuid.uuid4()

    run = Run(run_id, PERSIST_BLOCK_UPGRADES)

    assert run.id == run_id
    assert run.command == PERSIST_BLOCK_UPGRADES


def test_run_refuses_an_unregistered_command() -> None:
    with pytest.raises(ValueError) as exc_info:
        Run(uuid.uuid4(), "not_a_command")

    assert str(exc_info.value) == (
        "unknown rewrite command 'not_a_command'; "
        f"register it in REWRITE_COMMANDS ({PERSIST_BLOCK_UPGRADES})"
    )
