"""Unit checks for ``builder.document_rewrite``."""

from __future__ import annotations

from django.core.management import get_commands

from builder.document_rewrite import RESTORABLE_COMMANDS


def test_restorable_commands_are_installed_management_commands() -> None:
    """Removing a rewrite command must fail until it leaves
    ``RESTORABLE_COMMANDS``."""
    installed = set(get_commands())

    assert RESTORABLE_COMMANDS
    assert RESTORABLE_COMMANDS - installed == set()
