"""Retries while binding a task to its store, through Celery's eager tracer."""

from importlib import import_module
from unittest.mock import patch

import psycopg
import pytest
from django.db import OperationalError, connection
from django.utils import timezone
from django_tenants import utils as tenant_utils

from core import celery_app
from core.monitored_task import MonitoredTask
from core.retry import STORE_ENTRY_TRIES
from tenant.models import Tenant, TenantArchive


@pytest.fixture(autouse=True)
def _trace_retries(settings):
    # Signature.apply recurses without the first call's throw option.
    settings.CELERY_TASK_EAGER_PROPAGATES = False


@celery_app.task(
    base=MonitoredTask,
    name="tests.store_entry_probe",
    autoretry_for=(OperationalError,),
    retry_kwargs={"max_retries": 2},
    retry_backoff=3,
    retry_backoff_max=5,
    retry_jitter=False,
)
def entry_probe():
    tenant = connection.tenant
    assert isinstance(tenant, Tenant)
    return connection.schema_name, tenant.pk


@celery_app.task(base=MonitoredTask, name="tests.no_entry_retry")
def no_retry():
    return connection.schema_name


@celery_app.task(
    base=MonitoredTask, name="tests.entry_retry_by_hand", max_retries=2
)
def by_hand():
    return connection.schema_name


@celery_app.task(
    base=MonitoredTask,
    name="tests.entry_retry_of_other_errors",
    autoretry_for=(ConnectionError,),
)
def other_errors():
    return connection.schema_name


@celery_app.task(
    base=MonitoredTask,
    name="tests.no_entry_retry_of_this_error",
    autoretry_for=(Exception,),
    dont_autoretry_for=(OperationalError,),
)
def not_this_error():
    return connection.schema_name


@celery_app.task(
    base=MonitoredTask, name="tests.no_entry_retry_ever", max_retries=0
)
def never_again():
    return connection.schema_name


def _apply(task, schema):
    return task.apply(headers={"_schema_name": schema}, throw=False)


def test_lock_session_recovers(mt_tenant, django_db_blocker):
    connect = psycopg.connect
    sessions = []
    first = True

    def reconnect(**params):
        nonlocal first
        if first:
            first = False
            raise psycopg.OperationalError()
        session = connect(**params)
        sessions.append(session)
        return session

    with (
        django_db_blocker.unblock(),
        patch("tenant.celery.psycopg.connect", side_effect=reconnect) as opened,
    ):
        result = _apply(entry_probe, mt_tenant.schema_name)
    assert result.get() == (mt_tenant.schema_name, mt_tenant.pk)
    assert opened.call_count == 2
    assert sessions[0].closed


@pytest.mark.django_db
def test_lookup_retries_in_the_original_store(mt_tenant, mt_tenant_b):
    with (
        tenant_utils.tenant_context(mt_tenant_b),
        patch.object(
            Tenant.objects, "get", side_effect=[OperationalError(), mt_tenant]
        ) as lookup,
        patch.object(entry_probe, "run", wraps=entry_probe.run) as run,
        patch.object(
            entry_probe,
            "signature_from_request",
            wraps=entry_probe.signature_from_request,
        ) as signature,
    ):
        result = _apply(entry_probe, mt_tenant.schema_name)
        assert connection.schema_name == mt_tenant_b.schema_name
    assert result.get() == (mt_tenant.schema_name, mt_tenant.pk)
    assert lookup.call_count == 2
    run.assert_called_once_with()
    assert signature.call_args.args[0].headers == {
        "_schema_name": mt_tenant.schema_name,
        STORE_ENTRY_TRIES: 1,
    }


@pytest.mark.parametrize("task", [entry_probe, by_hand, other_errors])
@pytest.mark.django_db
def test_it_outlasts_an_outage_whatever_the_body_declares(mt_tenant, task):
    error = OperationalError("offline")
    with (
        patch.object(Tenant.objects, "get", side_effect=error) as lookup,
        patch(
            "tenant.celery.get_exponential_backoff_interval", return_value=7
        ) as wait,
        patch.object(
            task, "signature_from_request", wraps=task.signature_from_request
        ) as signature,
        patch.object(task, "on_failure") as failed,
    ):
        result = _apply(task, mt_tenant.schema_name)
    assert result.result is error
    assert lookup.call_count == 11
    assert [call.kwargs for call in wait.call_args_list] == [
        {"factor": 30, "retries": tried, "maximum": 600, "full_jitter": True}
        for tried in range(11)
    ]
    assert {call.kwargs["countdown"] for call in signature.call_args_list} == {
        7
    }
    failed.assert_called_once()
    assert "override_max_retries" not in vars(task)


@pytest.mark.django_db
def test_the_body_has_all_its_own_tries_left(mt_tenant):
    """What is published is asserted: an eager task counts its own tries, a
    worker takes the message's."""
    seen = []

    def body():
        seen.append(entry_probe.request.retries)
        if len(seen) == 1:
            raise OperationalError("body")
        return "done"

    with (
        patch.object(
            Tenant.objects,
            "get",
            side_effect=[OperationalError()] * 2 + [mt_tenant] * 2,
        ),
        patch.object(entry_probe, "_orig_run", side_effect=body),
        patch.object(
            entry_probe,
            "signature_from_request",
            wraps=entry_probe.signature_from_request,
        ) as signature,
    ):
        assert _apply(entry_probe, mt_tenant.schema_name).get() == "done"
    assert seen[0] == 0
    assert [
        (
            call.kwargs["retries"],
            call.args[0].headers[STORE_ENTRY_TRIES],
        )
        for call in signature.call_args_list
    ] == [(1, 1), (2, 2), (1, 0)]


@pytest.mark.django_db
def test_an_entry_between_two_tries_of_the_body_waits_as_long(mt_tenant):
    """What the body spent is not taken from what entering has."""
    offline, body = OperationalError("offline"), OperationalError("body")
    with (
        patch.object(
            Tenant.objects, "get", side_effect=[mt_tenant] + [offline] * 11
        ) as lookup,
        patch.object(entry_probe, "_orig_run", side_effect=body) as run,
        patch(
            "tenant.celery.get_exponential_backoff_interval", return_value=7
        ) as wait,
    ):
        result = _apply(entry_probe, mt_tenant.schema_name)
    assert result.result is offline
    run.assert_called_once_with()
    assert lookup.call_count == 12
    assert [call.kwargs["retries"] for call in wait.call_args_list] == list(
        range(11)
    )


@pytest.mark.parametrize("task", [no_retry, not_this_error, never_again])
@pytest.mark.django_db
def test_no_retry_policy(mt_tenant, task):
    error = OperationalError("offline")
    with (
        patch.object(Tenant.objects, "get", side_effect=error) as lookup,
        patch.object(task, "retry") as retry,
    ):
        result = _apply(task, mt_tenant.schema_name)
    assert result.result is error
    lookup.assert_called_once_with(schema_name=mt_tenant.schema_name)
    retry.assert_not_called()


@pytest.mark.parametrize(
    "name",
    [
        "order.tasks.send_order_confirmation_email",
        "order.tasks.send_order_status_update_email",
        "order.tasks.send_shipping_notification_email",
        "order.tasks.send_refund_confirmation_email",
        "order.tasks.send_invoice_email",
        "order.tasks.generate_order_invoice",
        "shipping_acs.tasks.create_acs_voucher_for_order",
        "shipping_boxnow.tasks.create_boxnow_shipment_for_order",
        "shipping_boxnow.tasks.process_boxnow_webhook_event",
        "page_config.tasks.purge_legal_disclosures",
        "pay_way.tasks.purge_payment_gate_surfaces",
        "shipping.tasks.purge_carrier_gate_surfaces",
        "user.tasks.subscribe_to_newsletter_task",
        "product.tasks.request_guest_product_alert_task",
    ],
)
@pytest.mark.django_db
def test_what_nothing_else_repeats_is_tried_again(mt_tenant, name):
    import_module(name.rpartition(".")[0])
    task = celery_app.tasks[name]
    with (
        patch.object(
            Tenant.objects, "get", side_effect=[OperationalError(), mt_tenant]
        ),
        patch.object(task, "run", return_value="done") as run,
    ):
        assert _apply(task, mt_tenant.schema_name).get() == "done"
    run.assert_called_once_with()


@pytest.mark.django_db
def test_run_uses_only_celerys_wrapper(mt_tenant):
    error = OperationalError("body")
    with (
        patch.object(entry_probe, "_orig_run", side_effect=error) as body,
        patch.object(entry_probe, "retry", wraps=entry_probe.retry) as retry,
    ):
        result = _apply(entry_probe, mt_tenant.schema_name)
    assert result.result is error
    assert body.call_count == retry.call_count == 3


@pytest.mark.django_db
def test_archive_lookup_retries_then_skips(caplog):
    schema = "gone_store"
    TenantArchive.objects.create(
        schema_name=schema, tenant_name="Gone", destroyed_at=timezone.now()
    )
    with (
        patch.object(
            TenantArchive.objects,
            "filter",
            side_effect=[
                OperationalError(),
                TenantArchive.objects.filter(schema_name=schema),
            ],
        ),
        patch.object(entry_probe, "run") as run,
    ):
        assert _apply(entry_probe, schema).get() is None
    run.assert_not_called()
    assert (
        f"TenantTask: the store of schema={schema} was destroyed; {entry_probe.name} not run"
        in caplog.messages
    )


@pytest.mark.django_db
def test_suspended_store_still_runs(mt_tenant):
    Tenant.objects.filter(pk=mt_tenant.pk).update(
        is_active=False, suspended_at=timezone.now()
    )
    assert _apply(entry_probe, mt_tenant.schema_name).get() == (
        mt_tenant.schema_name,
        mt_tenant.pk,
    )


def test_lookup_releases_session_before_retry(mt_tenant, django_db_blocker):
    connect = psycopg.connect
    sessions = []

    def open_session(**params):
        session = connect(**params)
        sessions.append(session)
        return session

    def retry(**options):
        assert len(sessions) == 1
        assert sessions[0].closed
        return original_retry(**options)

    original_retry = entry_probe.retry
    with (
        django_db_blocker.unblock(),
        patch("tenant.celery.psycopg.connect", side_effect=open_session),
        patch.object(
            Tenant.objects, "get", side_effect=[OperationalError(), mt_tenant]
        ),
        patch.object(entry_probe, "retry", side_effect=retry),
    ):
        result = _apply(entry_probe, mt_tenant.schema_name)
    assert result.get() == (mt_tenant.schema_name, mt_tenant.pk)
    assert len(sessions) == 2
    assert sessions[1].closed
