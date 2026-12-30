"""``core.tickets``: single-use tickets, spent atomically, kept apart by
purpose, and never failing open."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

import pytest
from django.core.cache import cache

from core import tickets
from core.cache_backend import STRICT_NAMESPACE, _is_strict


@pytest.mark.parametrize(
    ("purpose", "names"),
    [
        (tickets.WEBSOCKET, "digest"),
        (tickets.BUILDER_EDITOR, tickets.StaffSignIn(42, "hash", "key")),
    ],
)
def test_a_ticket_names_its_holder_once(purpose, names):
    ticket = tickets.mint(purpose, names, 60)

    assert tickets.spend(purpose, ticket) == names
    assert tickets.spend(purpose, ticket) is None


def test_a_ticket_is_long_and_unique():
    first = tickets.mint(tickets.WEBSOCKET, "digest", 60)
    second = tickets.mint(tickets.WEBSOCKET, "digest", 60)

    assert first != second
    assert len(first) >= 40


def test_a_ticket_of_one_purpose_cannot_be_spent_as_another():
    ticket = tickets.mint(tickets.WEBSOCKET, "digest", 60)

    assert tickets.spend(tickets.BUILDER_EDITOR, ticket) is None
    assert tickets.spend(tickets.WEBSOCKET, ticket) == "digest"


@pytest.mark.parametrize("ticket", ["", "never-minted", "x" * 100])
def test_an_unknown_ticket_names_nobody(ticket):
    assert tickets.spend(tickets.WEBSOCKET, ticket) is None


def test_an_unknown_purpose_is_a_bug_not_a_miss():
    with pytest.raises(ValueError, match="purpose"):
        tickets.mint("anything", 1, 60)
    with pytest.raises(ValueError, match="purpose"):
        tickets.spend("anything", "t")


@pytest.mark.parametrize(
    ("purpose", "names"),
    [
        (tickets.WEBSOCKET, tickets.StaffSignIn(42, "hash", "key")),
        (tickets.BUILDER_EDITOR, "digest"),
    ],
)
def test_a_ticket_is_not_minted_for_what_its_purpose_does_not_name(
    purpose, names
):
    with pytest.raises(TypeError, match="does not name"):
        tickets.mint(purpose, names, 60)


def test_the_cache_holds_plain_values():
    """A release without the class still reads what this one stored, as a
    value of another kind."""
    ticket = tickets.mint(
        tickets.BUILDER_EDITOR, tickets.StaffSignIn(42, "hash", "key"), 60
    )

    stored = cache.get(tickets._key(tickets.BUILDER_EDITOR, ticket))

    assert stored == (42, "hash", "key")
    assert type(stored) is tuple


def test_a_sign_in_shows_neither_its_hash_nor_its_session():
    assert "secret" not in repr(tickets.StaffSignIn(42, "secret", "secret"))


def test_a_ticket_expires():
    ticket = tickets.mint(tickets.WEBSOCKET, "digest", 60)
    key = cache.make_and_validate_key(tickets._key(tickets.WEBSOCKET, ticket))

    ttl = cache._cache.get_client(key).ttl(key)

    assert 0 < ttl <= 60


@pytest.mark.parametrize(
    ("purpose", "value"),
    [
        (tickets.WEBSOCKET, 42),
        (tickets.BUILDER_EDITOR, "digest"),
        (tickets.BUILDER_EDITOR, 42),
        (tickets.BUILDER_EDITOR, (42,)),
        (tickets.BUILDER_EDITOR, (True, "hash", "key")),
        (tickets.BUILDER_EDITOR, (42, None, "key")),
        (tickets.BUILDER_EDITOR, (42, "hash")),
    ],
)
def test_a_value_of_another_kind_names_nobody(purpose, value):
    key = tickets._key(purpose, "garbled")
    cache.set(key, value, 60)

    assert tickets.spend(purpose, "garbled") is None
    assert cache.get(key) is None, "a spent ticket is gone either way"


def test_of_many_concurrent_spends_exactly_one_wins():
    ticket = tickets.mint(tickets.WEBSOCKET, "digest", 60)

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(
            pool.map(
                lambda _: tickets.spend(tickets.WEBSOCKET, ticket), range(32)
            )
        )

    assert [r for r in results if r is not None] == ["digest"]


def test_every_ticket_key_is_under_the_namespace_that_never_fails_open():
    for purpose in tickets.PURPOSES:
        assert _is_strict(tickets._key(purpose, "t"))
        assert tickets._key(purpose, "t").startswith(STRICT_NAMESPACE)


def test_a_session_is_followed_from_key_to_key():
    assert tickets.session_now("first") == "first"

    tickets.session_moved("first", "second", 60)
    tickets.session_moved("second", "third", 60)

    assert tickets.session_now("first") == "third"
    assert tickets.session_now("another") == "another"
