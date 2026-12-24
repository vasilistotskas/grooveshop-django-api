"""No loops and no chains among the active redirects."""

from __future__ import annotations

import pytest
from django.utils import translation

from redirects.services import Plan, plan


@pytest.fixture(autouse=True)
def _english():
    with translation.override("en"):
        yield


def chain(address: str, final: str) -> str:
    return f"{address} is itself redirected, to {final}. Lead there instead."


def loop(source: str) -> str:
    return f"{source} would send visitors round in a loop."


def test_an_unrelated_redirect_is_accepted():
    assert plan({"/a": "/b"}, {"/c": "/d"}) == Plan()


def test_a_target_that_is_redirected_names_the_final_address():
    assert plan({"/b": "/c"}, {"/a": "/B/"}).errors == {"/a": chain("/b", "/c")}


def test_a_target_redirected_only_in_english_is_refused():
    assert plan({"/en/b": "/c"}, {"/a": "/b"}).errors == {
        "/a": chain("/en/b", "/c")
    }


def test_a_target_answered_by_an_unprefixed_source_is_refused():
    assert plan({"/b": "/c"}, {"/a": "/en/b"}).errors == {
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
    assert plan(existing, {source: target}).errors == {source: loop(source)}


def test_dropping_the_language_of_an_address_is_no_loop():
    assert plan({}, {"/en/a": "/a"}) == Plan()


def test_two_new_redirects_that_chain_are_refused_in_either_order():
    for added in ({"/a": "/b", "/b": "/c"}, {"/b": "/c", "/a": "/b"}):
        assert plan({}, added).errors == {"/a": chain("/b", "/c")}


def test_redirects_leading_to_a_new_source_move_to_its_target():
    planned = plan(
        {"/a": "/b?x=1", "/z": "/y", "/e": "/en/b"}, {"/b": "/c?y=2#top"}
    )

    assert planned == Plan(
        moved={"/a": "/c?y=2&x=1#top", "/e": "/en/c?y=2#top"}
    )


def test_a_redirect_that_cannot_follow_refuses_the_new_one():
    # "/a" lands on "/old" in Greek, which the new redirect does not touch,
    # and on "/en/old" in English, which it does.
    planned = plan({"/a": "/old"}, {"/en/old": "/en/new"})

    assert planned.errors == {
        "/en/old": (
            "/a already leads here and cannot follow: "
            + chain("/en/old", "/en/new")
        )
    }
