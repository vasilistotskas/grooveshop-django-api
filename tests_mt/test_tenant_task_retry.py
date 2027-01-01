"""Retries while binding a task to its store, through Celery's eager tracer."""

from unittest.mock import patch

import psycopg
import pytest
from django.db import OperationalError, connection
from django.utils import timezone
from django_tenants import utils as tenant_utils

from core import celery_app
from core.monitored_task import MonitoredTask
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
    base=MonitoredTask,
    name="tests.entry_retry_by_hand",
    max_retries=2,
    default_retry_delay=300,
)
def by_hand():
    return connection.schema_name


@celery_app.task(
    base=MonitoredTask,
    name="tests.entry_retry_of_other_errors",
    autoretry_for=(ConnectionError,),
    max_retries=2,
)
def other_errors():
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
        "_schema_name": mt_tenant.schema_name
    }


@pytest.mark.django_db
def test_lookup_exhausts_the_task_budget(mt_tenant):
    error = OperationalError("offline")
    with (
        patch.object(Tenant.objects, "get", side_effect=error) as lookup,
        patch.object(entry_probe, "retry", wraps=entry_probe.retry) as retry,
        patch.object(entry_probe, "on_failure") as failed,
    ):
        result = _apply(entry_probe, mt_tenant.schema_name)
    assert result.result is error
    assert lookup.call_count == 3
    assert [c.kwargs["countdown"] for c in retry.call_args_list] == [3, 5, 5]
    failed.assert_called_once()


@pytest.mark.django_db
def test_no_retry_policy(mt_tenant):
    error = OperationalError("offline")
    with (
        patch.object(Tenant.objects, "get", side_effect=error) as lookup,
        patch.object(no_retry, "retry") as retry,
    ):
        result = _apply(no_retry, mt_tenant.schema_name)
    assert result.result is error
    lookup.assert_called_once_with(schema_name=mt_tenant.schema_name)
    retry.assert_not_called()


@pytest.mark.django_db
def test_a_task_that_declares_its_tries_is_tried_again(mt_tenant):
    with (
        patch.object(
            Tenant.objects,
            "get",
            side_effect=[OperationalError(), OperationalError(), mt_tenant],
        ),
        patch.object(by_hand, "retry", wraps=by_hand.retry) as retry,
        patch.object(by_hand, "run", wraps=by_hand.run) as run,
        patch.object(
            by_hand,
            "signature_from_request",
            wraps=by_hand.signature_from_request,
        ) as signature,
    ):
        result = _apply(by_hand, mt_tenant.schema_name)
    assert result.get() == mt_tenant.schema_name
    run.assert_called_once_with()
    assert retry.call_count == 2
    # The task's own delay, not a backoff.
    assert [c.kwargs["countdown"] for c in signature.call_args_list] == [
        300,
        300,
    ]


@pytest.mark.django_db
def test_a_task_that_names_other_errors_is_not(mt_tenant):
    error = OperationalError("offline")
    with (
        patch.object(Tenant.objects, "get", side_effect=error) as lookup,
        patch.object(other_errors, "retry") as retry,
    ):
        result = _apply(other_errors, mt_tenant.schema_name)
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
        "user.tasks.subscribe_to_newsletter_task",
        "product.tasks.request_guest_product_alert_task",
    ],
)
@pytest.mark.django_db
def test_what_a_customer_waits_for_is_tried_again(mt_tenant, name):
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
def test_public_schema_retries(mt_tenant):
    with (
        tenant_utils.tenant_context(mt_tenant),
        patch.object(
            tenant_utils,
            "schema_context",
            side_effect=[
                OperationalError(),
                tenant_utils.schema_context("public"),
            ],
        ) as enter,
        patch.object(entry_probe, "run", return_value="done") as run,
    ):
        assert _apply(entry_probe, "public").get() == "done"
    assert enter.call_count == 2
    run.assert_called_once_with()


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
