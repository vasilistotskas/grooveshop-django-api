"""Codes a person reads and types: gift cards, coupons, referral codes."""

from __future__ import annotations

import secrets

CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no 0/O/1/I


def random_code(length: int) -> str:
    """*length* characters nobody can guess."""
    return "".join(secrets.choice(CODE_ALPHABET) for _ in range(length))
