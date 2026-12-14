from __future__ import annotations

from disposable_email_domains import blocklist as DISPOSABLE_BLOCKLIST


def is_same_mailbox(given: object, address: str) -> bool:
    """Whether *given*, as a caller typed it, is *address*: surrounding
    space and case aside, as mailboxes are compared. A missing or empty
    value is no mailbox."""
    if not isinstance(given, str):
        return False
    typed = given.strip()
    return bool(typed) and typed.casefold() == address.casefold()


def is_disposable_domain(domain: str) -> bool:
    domain = domain.lower()
    if domain in DISPOSABLE_BLOCKLIST:
        return True
    parts = domain.split(".")
    for i in range(1, len(parts) - 1):
        if ".".join(parts[i:]) in DISPOSABLE_BLOCKLIST:
            return True
    return False
