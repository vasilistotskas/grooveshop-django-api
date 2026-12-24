"""No loops among the active redirects, and no chain but the one step a
temporary redirect leaves."""

from __future__ import annotations

import pytest
from django.utils import translation

from redirects.models import TO_PATH_MAX_LENGTH
from redirects.services import Plan, plan


@pytest.fixture(autouse=True)
def _english():
    with translation.override("en"):
        yield


def check(
    existing, added, *, temporary=(), served=("/en",), looping=()
) -> Plan:
    return plan(
        existing,
        added,
        temporary=set(temporary),
        served=served,
        looping=looping,
    )


def chain(address: str, final: str) -> str:
    return f"{address} is itself redirected, to {final}. Lead there instead."


def longer(address: str, nearer: str) -> str:
    return (
        f"{address} is redirected through more than one step. Lead to "
        f"{nearer} instead."
    )


def loop(source: str) -> str:
    return f"{source} would send visitors round in a loop."


def follows(source: str, reason: str) -> str:
    return f"{source} already leads here and cannot follow: {reason}"


def test_an_unrelated_redirect_is_accepted():
    assert check({"/a": "/b"}, {"/c": "/d"}) == Plan()


def test_a_target_that_is_redirected_names_the_final_address():
    assert check({"/b": "/c"}, {"/a": "/B/"}).errors == {
        "/a": chain("/b", "/c")
    }


def test_the_final_address_is_the_end_of_the_new_chain():
    planned = check({}, {"/a": "/b", "/b": "/c", "/c": "/d"})

    assert planned.errors == {
        "/a": chain("/b", "/d"),
        "/b": chain("/c", "/d"),
    }


def test_a_target_redirected_only_in_english_is_refused():
    assert check({"/en/b": "/c"}, {"/a": "/b"}).errors == {
        "/a": chain("/en/b", "/c")
    }


def test_a_target_answered_by_an_unprefixed_source_is_refused():
    assert check({"/b": "/c"}, {"/a": "/en/b"}).errors == {
        "/a": chain("/en/b", "/en/c")
    }


@pytest.mark.parametrize(
    ("existing", "source", "target"),
    [
        ({}, "/a", "/a"),
        ({}, "/a", "/A/?page=2"),
        ({}, "/a", "/en/a"),
        ({"/b": "/a"}, "/a", "/b"),
        ({"/b": "/c", "/c": "/a"}, "/a", "/b"),
    ],
)
def test_a_loop_is_refused(existing, source, target):
    assert check(existing, {source: target}).errors == {source: loop(source)}


def test_a_loop_through_a_temporary_redirect_is_refused():
    planned = check({"/b": "/a"}, {"/a": "/b"}, temporary=["/b"])

    assert planned.errors == {"/a": loop("/a")}


def test_dropping_the_language_of_an_address_is_no_loop():
    assert check({}, {"/en/a": "/a"}) == Plan()


def test_two_new_redirects_that_chain_are_refused_in_either_order():
    for added in ({"/a": "/b", "/b": "/c"}, {"/b": "/c", "/a": "/b"}):
        assert check({}, added).errors == {"/a": chain("/b", "/c")}


def test_a_language_with_its_own_redirect_frees_the_others():
    added = {"/old": "/new", "/en/old": "/en/new-en", "/en/new": "/en/new-en"}

    assert check({}, added) == Plan()


def test_a_store_in_one_language_has_no_page_under_the_prefix():
    added = {"/shop": "/products", "/en/products": "/products"}

    assert check({}, added, served=()) == Plan()
    assert check({}, added).errors == {
        "/shop": chain("/en/products", "/products")
    }


def test_redirects_leading_to_a_new_source_move_to_its_target():
    planned = check(
        {"/a": "/b?x=1", "/z": "/y", "/e": "/en/b"}, {"/b": "/c?y=2#top"}
    )

    assert planned == Plan(
        moved={"/a": "/c?y=2&x=1#top", "/e": "/en/c?y=2#top"}
    )


def test_nothing_moves_onto_a_temporary_target():
    planned = check(
        {"/old-sale": "/sale"}, {"/sale": "/soon"}, temporary=["/sale"]
    )

    assert planned == Plan()


def test_a_redirect_may_lead_to_a_temporary_one():
    existing = {"/sale": "/soon"}

    assert check(existing, {"/old": "/sale"}, temporary=["/sale"]) == Plan()


def test_the_final_address_named_stops_before_a_temporary_redirect():
    planned = check(
        {"/old": "/sale", "/sale": "/soon"},
        {"/x": "/old"},
        temporary=["/sale"],
    )

    assert planned.errors == {"/x": chain("/old", "/sale")}


def test_two_extra_steps_are_refused():
    planned = check(
        {"/b": "/c", "/c": "/d"}, {"/a": "/b"}, temporary=["/b", "/c"]
    )

    assert planned.errors == {"/a": longer("/b", "/c")}


def test_a_temporary_redirect_that_would_add_a_second_step_is_refused():
    # "/a" leads to the temporary "/b" already; a temporary "/c" behind it
    # would be a second extra step.
    planned = check(
        {"/a": "/b", "/b": "/c"}, {"/c": "/d"}, temporary=["/b", "/c"]
    )

    assert planned.errors == {"/c": follows("/a", longer("/b", "/c"))}


def test_a_redirect_that_cannot_follow_refuses_the_new_one():
    # "/a" lands on "/old" in Greek, which the new redirect does not touch,
    # and on "/en/old" in English, which it does.
    planned = check({"/a": "/old"}, {"/en/old": "/en/new"})

    assert planned.errors == {
        "/en/old": follows("/a", chain("/en/old", "/en/new"))
    }


def test_a_move_that_would_be_too_long_refuses_the_new_redirect():
    planned = check(
        {"/a": "/b?q=" + "x" * (TO_PATH_MAX_LENGTH - 10)},
        {"/b": "/c?y=" + "z" * 20},
    )

    assert planned.errors == {"/b": "The new address of /a would be too long."}


def test_a_move_that_adds_a_second_step_is_refused():
    # "/soon -> /new" moves "/sale" onto "/new", a temporary redirect, and
    # "/old" already leads to "/sale".
    planned = check(
        {"/sale": "/soon", "/new": "/x", "/old": "/sale"},
        {"/soon": "/new"},
        temporary=["/sale", "/new"],
    )

    assert planned.errors == {"/soon": follows("/old", longer("/sale", "/new"))}


def test_a_move_that_closes_a_loop_is_refused():
    # "/en/faq -> /guide" moves "/help" onto "/guide", which in English leads
    # to "/en/help" and so back.
    planned = check(
        {"/en/guide": "/en/help", "/help": "/en/faq"},
        {"/en/faq": "/guide"},
        temporary=["/help"],
    )

    assert planned.errors == {
        "/en/faq": follows("/en/guide", loop("/en/guide"))
    }


def test_a_removal_that_leaves_a_loop_is_refused():
    # Without "/en/about", "/about" answers it too and leads to itself.
    planned = check({"/about": "/en/about"}, {}, temporary=["/about"])

    assert planned.errors == {
        "/about": (
            "/about would then send visitors round in a loop. Change or "
            "switch off /about first."
        )
    }


def test_a_loop_that_was_there_before_refuses_no_other_write():
    existing = {"/x": "/y", "/en/y": "/en/x"}

    assert check(existing, {}, looping=["/x", "/en/y"]) == Plan()
    assert check(existing, {"/a": "/b"}, looping=["/x", "/en/y"]) == Plan()
    assert check(existing, {}, looping=["/x"]).errors == {
        "/en/y": (
            "/en/y would then send visitors round in a loop. Change or "
            "switch off /en/y first."
        )
    }
