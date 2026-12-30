"""A worker warms itself up before it takes requests, and starts whatever
becomes of that (``asgi.warm_up``). The reads against a real store are in
``tests_mt/test_worker_warm_up.py``."""

from __future__ import annotations

import json
import logging
import threading
from unittest import mock

import pytest

from asgi import warm_up
from core.db import pool_watch
from tests.utils.gunicorn_config import ConfigOnly

#: Long enough for any run here; a test that reaches it fails.
PLENTY = 30
LOGGER = "asgi.warm_up"

ALL_ON = dict.fromkeys(
    ("catalogue", "product_reviews", "blog", "blog_comments"), True
)

BODIES = {
    "/api/v1/settings/public": {},
    "/api/v1/product": {"results": [{"id": 7}, {"id": 8}]},
    "/api/v1/blog/post": {"results": [{"id": 3}]},
    "/api/v1/builder/published": {"pages": [{"key": "home"}]},
}


class App:
    """Records the requests and answers what ``bodies`` holds, else 404."""

    def __init__(self, bodies) -> None:
        self.bodies = bodies
        self.scopes = []

    @property
    def paths(self) -> list[str]:
        return [scope["path"] for scope in self.scopes]

    async def __call__(self, scope, receive, send) -> None:
        self.scopes.append(scope)
        assert await receive() == {
            "type": "http.request",
            "body": b"",
            "more_body": False,
        }
        body = self.bodies.get(scope["path"])
        status = 404 if body is None else 200
        await send({"type": "http.response.start", "status": status})
        encoded = json.dumps(body).encode()
        # In two parts, as a server may send it.
        await send(
            {
                "type": "http.response.body",
                "body": encoded[:1],
                "more_body": True,
            }
        )
        await send({"type": "http.response.body", "body": encoded[1:]})


@pytest.fixture(autouse=True)
def both_url_configurations(settings):
    """``tests/conftest.py`` takes multi-tenancy out of the settings."""
    settings.PUBLIC_SCHEMA_URLCONF = "tenant.urls_public"


@pytest.fixture
def store():
    with mock.patch.object(
        warm_up, "_store", return_value=("store.test", ALL_ON)
    ) as store:
        yield store


def messages(caplog) -> list[tuple[str, str]]:
    return [
        (record.levelname, record.getMessage())
        for record in caplog.records
        if record.name == LOGGER
    ]


def done_line(caplog) -> str:
    ((level, message),) = messages(caplog)
    assert level == "INFO"
    start, counts = message.split(" s: ")
    assert start.startswith("Warm-up done in ")
    return counts


def test_it_reads_the_lists_and_the_first_of_each(store):
    app = App(BODIES)

    warm_up.warm_up(app, PLENTY)

    assert app.paths == [
        "/api/v1/settings/public",
        "/api/v1/product",
        "/api/v1/product/7",
        "/api/v1/product/7/reviews",
        "/api/v1/blog/post",
        "/api/v1/blog/post/3",
        "/api/v1/blog/post/3/related_posts",
        "/api/v1/blog/post/3/comments",
        "/api/v1/builder/published",
        "/api/v1/builder/published/home",
    ]
    assert app.scopes[0]["headers"] == [
        (b"host", b"store.test"),
        (b"x-forwarded-proto", b"https"),
        (b"x-correlation-id", b"warm-up"),
    ]


def test_a_new_store_is_read_without_details(store, caplog):
    app = App(
        {
            "/api/v1/settings/public": {},
            "/api/v1/product": {"results": []},
            "/api/v1/blog/post": {"results": []},
            "/api/v1/builder/published": {"pages": []},
        }
    )

    with caplog.at_level(logging.INFO, LOGGER):
        warm_up.warm_up(app, PLENTY)

    assert app.paths == list(BODIES)
    assert done_line(caplog) == "4 reads, 0 not answered 200."


def test_an_answer_that_is_no_200_is_counted_and_the_reads_go_on(store, caplog):
    app = App({path: BODIES[path] for path in BODIES if "blog" not in path})

    with caplog.at_level(logging.INFO, LOGGER):
        warm_up.warm_up(app, PLENTY)

    # The details of the product and of the page are 404s of this app too.
    assert done_line(caplog) == "7 reads, 4 not answered 200."
    assert app.paths[-1] == "/api/v1/builder/published/home"


def test_without_a_store_it_still_loads_both_url_configurations(
    store, settings
):
    store.return_value = None
    app = App(BODIES)

    with mock.patch.object(warm_up, "get_resolver") as get_resolver:
        warm_up.warm_up(app, PLENTY)

    assert get_resolver.call_args_list == [
        mock.call(settings.ROOT_URLCONF),
        mock.call(settings.PUBLIC_SCHEMA_URLCONF),
    ]
    assert app.scopes == []


def test_a_failure_is_logged_and_the_worker_starts(store, caplog):
    store.side_effect = RuntimeError("no database")

    with caplog.at_level(logging.INFO, LOGGER):
        warm_up.warm_up(App(BODIES), PLENTY)

    assert messages(caplog) == [
        (
            "WARNING",
            "The warm-up failed; this worker starts without the rest of it.",
        )
    ]


def test_out_of_time_the_worker_starts_and_the_reads_stop(store, caplog):
    caplog.set_level(logging.INFO, LOGGER)
    answering = threading.Event()
    may_answer = threading.Event()

    class SlowApp(App):
        async def __call__(self, scope, receive, send) -> None:
            answering.set()
            # Blocks the warm-up's own thread, as a query would.
            assert may_answer.wait(PLENTY)
            await super().__call__(scope, receive, send)

    app = SlowApp(BODIES)
    # The URL configurations take their time on a first run; the limit
    # here is for the read.
    with mock.patch.object(warm_up, "get_resolver"):
        warm_up.warm_up(app, 0.5)

    assert answering.is_set()
    assert messages(caplog) == [
        (
            "WARNING",
            (
                "The warm-up ran out of its 0.5 s; this worker starts without "
                "the rest of it."
            ),
        )
    ]
    (thread,) = [t for t in threading.enumerate() if t.name == "warm-up"]
    caplog.clear()
    may_answer.set()
    thread.join(PLENTY)
    assert not thread.is_alive()
    # Nothing says "done" after "ran out".
    assert messages(caplog) == []
    assert app.paths == ["/api/v1/settings/public"]


def test_gunicorn_warms_each_worker_after_a_heartbeat_and_within_its_timeout():
    cfg = ConfigOnly().cfg
    assert cfg is not None
    worker = mock.Mock()
    with (
        mock.patch.object(pool_watch, "watch"),
        mock.patch.object(warm_up, "warm_up") as warm,
    ):
        worker.attach_mock(warm, "warm_up")
        cfg.post_worker_init(worker)

    assert worker.mock_calls == [
        mock.call.notify(),
        mock.call.warm_up(worker.wsgi, 30),
    ]
    assert cfg.timeout > 30
