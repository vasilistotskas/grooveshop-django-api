"""What a visitor's browser sent, and the store's access token, stay out of
the logs, the event log row and the task events (django #1076).

The real client and SDK post to a local server, so the exceptions are the
SDK's and the transport's own: their text quotes the whole request.
"""

from __future__ import annotations

import logging
import socket
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from typing import override
from unittest import mock

import pytest
from celery import states
from django_celery_results.models import TaskResult
from facebook_business.session import FacebookSession

from core.logging import JsonFormatter
from meta_capi import tasks
from meta_capi.models import MetaCapiEventLog, MetaCapiEventStatus
from meta_capi.tasks import (
    dispatch_browse_event,
    dispatch_complete_registration_event,
)
from product.factories.product import ProductFactory
from tests.utils.dispatch import trace_attempt
from user.factories.account import UserAccountFactory

pytestmark = pytest.mark.django_db

VISITOR = {
    "fbp": "fb.1.1700000000.123456",
    "fbc": "fb.1.1700000000.AbCdEf",
    "client_ip_address": "203.0.113.7",
    "client_user_agent": "TestBrowser/1.0",
}
# The capi_store fixture's token is the last one.
SECRETS = (*VISITOR.values(), "EAA-test-token")

OUTAGE = (
    503,
    b'{"error": {"message": "Temporarily down", "fbtrace_id": "T1"}}',
)
# A gateway in front of Meta answers with nothing.
GATEWAY_TIMEOUT = (504, b"")
REFUSED_EVENT = (
    400,
    b'{"error": {"message": "Invalid parameter", "fbtrace_id": "T2"}}',
)

ANSWERS = pytest.mark.parametrize(
    "answer, stored",
    [
        (OUTAGE, "Meta CAPI 503: Temporarily down (fbtrace=T1)"),
        (GATEWAY_TIMEOUT, "Meta CAPI 504: no error message (fbtrace=)"),
        (None, "Meta CAPI request failed (ConnectionError)"),
    ],
    ids=["outage", "gateway-timeout", "no-connection"],
)


@pytest.fixture
def meta(monkeypatch):
    """Meta's Graph API on a local port, answering ``meta.answer``; with
    ``None`` nothing listens."""
    server_state = mock.Mock(answer=OUTAGE, requests=0)

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            server_state.requests += 1
            status, body = server_state.answer
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        @override
        def log_message(self, format, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()

    def answer_with(answer):
        if answer is None:
            with socket.socket() as closed:
                closed.bind(("127.0.0.1", 0))
                port = closed.getsockname()[1]
        else:
            server_state.answer = answer
            port = server.server_port
        monkeypatch.setattr(
            FacebookSession, "GRAPH", f"http://127.0.0.1:{port}"
        )

    server_state.answer_with = answer_with
    yield server_state
    server.shutdown()
    thread.join(timeout=5)
    server.server_close()


@pytest.fixture(autouse=True)
def fresh_burst(monkeypatch):
    monkeypatch.setattr(tasks._browse_failures, "_last_logged", float("-inf"))


def written(caplog) -> str:
    """Every captured record as the production handler writes it."""
    formatter = JsonFormatter()
    return "\n".join(formatter.format(record) for record in caplog.records)


def browse_kwargs(product_id, event_id):
    return {
        "event_name": "ViewContent",
        "product_id": product_id,
        "quantity": 1,
        "language": "el",
        "event_id": event_id,
        "event_time": 1_700_000_000,
        **VISITOR,
    }


def browse(store, product, event_id, *, retries):
    """One attempt as a worker traces it."""
    return trace_attempt(
        store,
        dispatch_browse_event,
        (),
        browse_kwargs(product.pk, event_id),
        retries=retries,
    )


def product_on_sale():
    return ProductFactory(active=True, num_images=0, num_reviews=0)


@ANSWERS
def test_a_browse_event_that_fails_warns_without_the_request(
    capi_store, meta, caplog, answer, stored
):
    meta.answer_with(answer)
    caplog.set_level(logging.INFO)

    # The last attempt: it must not fail the task.
    result = browse(
        capi_store,
        product_on_sale(),
        "a" * 32,
        retries=dispatch_browse_event.max_retries,
    )

    # No failure for the tracer to report.
    assert result.info is None
    row = MetaCapiEventLog.objects.get(event_id="a" * 32)
    assert (row.status, row.error_message) == (
        MetaCapiEventStatus.FAILED,
        stored,
    )
    assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []
    [warning] = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert stored in warning.getMessage()
    log = written(caplog)
    assert [secret for secret in SECRETS if secret in log] == []


@ANSWERS
def test_a_failed_task_logs_its_traceback_without_the_request(
    capi_store, meta, caplog, answer, stored
):
    meta.answer_with(answer)
    caplog.set_level(logging.INFO)
    user = UserAccountFactory()

    result = trace_attempt(
        capi_store,
        dispatch_complete_registration_event,
        [user.pk],
        {"event_id": "a" * 32, **VISITOR},
        retries=dispatch_complete_registration_event.max_retries,
    )

    assert result.info.state == states.FAILURE
    assert not TaskResult.objects.exists()
    row = MetaCapiEventLog.objects.get()
    assert row.error_message == stored
    log = written(caplog)
    assert "Traceback" in log
    assert [secret for secret in SECRETS if secret in log] == []


def test_a_browse_event_is_tried_three_times_and_warns_once_per_burst(
    capi_store, meta, caplog
):
    meta.answer_with(OUTAGE)
    caplog.set_level(logging.INFO)
    product = product_on_sale()

    with mock.patch.object(dispatch_browse_event, "apply_async") as retry:
        for event_id in ("a" * 32, "b" * 32):
            for retries in range(3):
                browse(capi_store, product, event_id, retries=retries)

    assert (meta.requests, retry.call_count) == (6, 4)
    [warning] = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert warning.levelno == logging.WARNING


def test_a_browse_event_meta_refuses_is_a_warning_not_an_error(
    capi_store, meta, caplog
):
    meta.answer_with(REFUSED_EVENT)
    caplog.set_level(logging.INFO)

    result = browse(capi_store, product_on_sale(), "a" * 32, retries=0)

    # No failure for the tracer to report.
    assert result.info is None
    assert meta.requests == 1
    [record] = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert record.levelno == logging.WARNING
    assert "Meta CAPI 400: Invalid parameter" in record.getMessage()


@pytest.fixture
def publishing():
    """Publish instead of running in place."""
    conf = dispatch_browse_event.app.conf
    eager, conf.task_always_eager = conf.task_always_eager, False
    yield
    conf.task_always_eager = eager


@pytest.mark.parametrize(
    "task, args, kwargs",
    [
        (dispatch_browse_event, (), browse_kwargs(3, "a" * 32)),
        (
            dispatch_complete_registration_event,
            (7,),
            {"event_id": "a" * 32, **VISITOR},
        ),
    ],
    ids=["browse", "registration"],
)
def test_the_published_message_masks_what_the_events_show(
    publishing, task, args, kwargs
):
    # The task events Flower keeps carry the message's kwargsrepr.
    with mock.patch.object(task.app.amqp, "send_task_message") as send:
        task.apply_async(args, kwargs, producer=mock.MagicMock())

    message = send.call_args.args[2]
    shown = message.headers["kwargsrepr"]
    assert [value for value in VISITOR.values() if value in shown] == []
    assert "'client_ip_address': ***" in shown
    assert message.sent_event["kwargs"] == shown
    # The worker still gets the values.
    assert message.body[1] == kwargs
