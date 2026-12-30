"""Tests for the tenant fanout pattern.

``tenant.celery.run_for_all_tenants(task_name, **kwargs)`` is the
primitive every scheduled cross-tenant job calls (fanout_auto_cancel_stuck_pending_orders,
fanout_sync_meilisearch_indexes, etc.). It iterates active tenants,
excludes the public schema, and dispatches the underlying task with a
``_schema_name`` header so ``TenantTask.__call__`` can switch into the
right tenant schema.
"""

from __future__ import annotations

import json
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.conf import settings
from django.utils import timezone
from django.utils.module_loading import autodiscover_modules
from kombu.serialization import dumps

from core import celery_app
from product import tasks as product_tasks
from shipping_acs.tasks import fanout as acs_fanout
from tenant import tasks as tenant_tasks
from tenant.celery import run_for_all_tenants
from tenant.enum import SuspendedReason
from tenant.lifecycle import SUSPEND_COOLDOWN, destroy_tenant, suspend_tenant
from tenant.models import Tenant
from tests.utils.staff import store_tenant


def _registered_fanouts() -> list:
    """Every fan-out task the worker registers, by its name
    (``tenant.tasks.fanout_*``): ``tenant.tasks`` holds most, a carrier
    app its own. Every app's ``tasks`` is imported first, as the worker's
    autodiscovery does."""

    autodiscover_modules("tasks")
    return [
        task
        for name, task in sorted(celery_app.tasks.items())
        if name.startswith("tenant.tasks.fanout_")
    ]


class TestRunForAllTenants:
    @pytest.mark.django_db
    def test_dispatches_one_send_per_active_tenant(self, db):
        store_tenant("fanout_active_a")
        store_tenant("fanout_active_b")

        with patch("core.celery_app.send_task") as send:
            run_for_all_tenants("order.tasks.auto_cancel_stuck_pending_orders")

        # At least these two tenants (backfill 0004 also seeds webside)
        schemas = {
            call.kwargs["headers"]["_schema_name"]
            for call in send.call_args_list
        }
        assert "fanout_active_a" in schemas
        assert "fanout_active_b" in schemas

    @pytest.mark.django_db
    def test_skips_inactive_tenants(self, db):
        active = store_tenant("fanout_on")
        inactive = store_tenant("fanout_off")
        inactive.is_active = False
        inactive.save(update_fields=["is_active"])

        with patch("core.celery_app.send_task") as send:
            run_for_all_tenants("order.tasks.auto_cancel_stuck_pending_orders")

        schemas = {
            call.kwargs["headers"]["_schema_name"]
            for call in send.call_args_list
        }
        assert active.schema_name in schemas
        assert inactive.schema_name not in schemas

    @pytest.mark.django_db
    def test_excludes_public_schema(self, db):
        store_tenant("fanout_tenant_x")

        with patch("core.celery_app.send_task") as send:
            run_for_all_tenants("order.tasks.auto_cancel_stuck_pending_orders")

        schemas = {
            call.kwargs["headers"]["_schema_name"]
            for call in send.call_args_list
        }
        assert "public" not in schemas

    @pytest.mark.django_db
    def test_passes_task_name_and_kwargs(self, db):
        store_tenant("fanout_kwargs")

        with patch("core.celery_app.send_task") as send:
            run_for_all_tenants("core.tasks.clear_old_history_task", days=90)

        # Every call must target the requested task and carry the kwargs
        # intact (they're what the underlying task accepts as arguments).
        for call in send.call_args_list:
            args, kwargs = call.args, call.kwargs
            assert args[0] == "core.tasks.clear_old_history_task"
            assert kwargs["kwargs"] == {"days": 90}
            assert "_schema_name" in kwargs["headers"]


class TestSuspendedStores:
    """``include_suspended`` reaches a store suspended through the lifecycle.

    ``suspend_tenant`` sets ``is_active`` false with ``suspended_at``, and the
    fan-out once required ``is_active`` whatever the flag, so no
    ``include_suspended`` job ever reached a suspended store (#753).
    """

    #: The jobs a suspended store still gets: the retention sweeps, the
    #: erasure of carrier data that reached an erased order late, the work
    #: a customer's money or parcel waits on, and the agent outbox sweep,
    #: whose attempts hold a suspended store's events.
    INCLUDE_SUSPENDED = {
        "agent.tasks.deliver_due_agent_order_events",
        "agent.tasks.purge_expired_agent_changes",
        "agent.tasks.purge_expired_agent_order_events",
        "blog.tasks.purge_expired_youtube_videos",
        "builder.tasks.purge_expired_preview_links",
        "cart.tasks.purge_ended_checkout_visits",
        "contact.tasks.purge_expired_attachment_files",
        "contact.tasks.purge_expired_contact_records",
        "contact.tasks.reap_unclaimed_attachments",
        "core.tasks.clear_expired_notifications_task",
        "core.tasks.purge_expired_admin_log_entries",
        "core.tasks.purge_unreferenced_files",
        "emails.tasks.purge_expired_email_logs",
        "forms.tasks.purge_expired_form_answers",
        "loyalty.tasks.purge_expired_reading_streaks",
        "ga4_mp.tasks.purge_expired_ga4_mp_event_logs",
        "google_ads_dm.tasks.purge_expired_google_ads_dm_event_logs",
        "meta_capi.tasks.purge_expired_meta_capi_event_logs",
        "newsletter.tasks.purge_expired_campaign_recipients",
        # Sends nothing for a suspended store: it pauses the campaign.
        "newsletter.tasks.queue_due_campaigns",
        "notification.tasks.purge_stale_push_subscriptions",
        "order.tasks.allocate_credit_sources",
        "order.tasks.finish_pending_shipment_cancels",
        "order.tasks.purge_expired_pending_payment_fees",
        "order.tasks.reconcile_pending_refunds",
        "order.tasks.retry_receipts_with_mydata",
        "product.tasks.cleanup_catalogue_files",
        "product.tasks.purge_unconfirmed_guest_alerts",
        "recommendation.tasks.purge_expired_recommendation_events",
        "shipping_acs.tasks.purge_expired_acs_api_calls",
        "shipping_acs.tasks.purge_expired_acs_tracking_events",
        "shipping_boxnow.tasks.purge_expired_boxnow_parcel_events",
        "shipping_boxnow.tasks.settle_uncertain_boxnow_creations",
        "user.tasks.erase_late_carrier_data",
        "user.tasks.remove_profile_photos",
        "user.tasks.purge_unconfirmed_guest_subscriptions",
    }

    @staticmethod
    def _suspended_store(schema_name: str):

        store = store_tenant(schema_name)
        with patch("tenant.tasks.flush_tenant_media_task.apply_async"):
            assert suspend_tenant(store, reason=SuspendedReason.MANUAL)
        return store

    @staticmethod
    def _run_every_fanout() -> list:
        wrappers = _registered_fanouts()
        with (
            patch("core.celery_app.send_task") as send,
            patch("devtools.tasks.reset_demo_store_task.apply_async"),
        ):
            for wrapper in wrappers:
                wrapper()
        return send.call_args_list

    @pytest.mark.django_db
    def test_it_gets_every_include_suspended_job_and_no_other(self):
        suspended = self._suspended_store("fanout_suspended")
        active = store_tenant("fanout_still_active")

        calls = self._run_every_fanout()

        def reached(store) -> set[str]:
            return {
                call.args[0]
                for call in calls
                if call.kwargs["headers"]["_schema_name"] == store.schema_name
            }

        assert reached(suspended) == self.INCLUDE_SUSPENDED
        assert self.INCLUDE_SUSPENDED < reached(active)

    @pytest.mark.django_db
    def test_active_and_unavailable_split_the_stores(self):

        active = store_tenant("split_active")
        suspended = self._suspended_store("split_suspended")
        switched_off = store_tenant("split_off", is_active=False)
        leftover = store_tenant("split_leftover", suspended_at=timezone.now())
        mine = {active.pk, suspended.pk, switched_off.pk, leftover.pk}

        def picked(queryset) -> set[int]:
            return set(
                queryset.filter(pk__in=mine).values_list("pk", flat=True)
            )

        assert picked(Tenant.objects.active()) == {active.pk}
        assert picked(Tenant.objects.unavailable()) == {
            suspended.pk,
            switched_off.pk,
            leftover.pk,
        }
        assert picked(Tenant.objects.stores()) == mine
        assert not Tenant.objects.stores().filter(schema_name="public").exists()

    @pytest.mark.django_db
    def test_a_destroyed_store_gets_nothing(self):

        store = self._suspended_store("fanout_destroyed")
        Tenant.objects.filter(pk=store.pk).update(
            suspended_at=timezone.now() - SUSPEND_COOLDOWN - timedelta(hours=1)
        )
        with (
            patch("tenant.offboarding.latest_invoice_year", return_value=None),
            patch("tenant.offboarding.purge_search_indexes", return_value=[]),
            patch("tenant.offboarding.purge_tenant_files", return_value={}),
            patch("tenant.tasks.flush_tenant_media_task.apply_async"),
        ):
            destroy_tenant(store)

        calls = self._run_every_fanout()

        assert calls, "nothing was dispatched"
        assert all(
            call.kwargs["headers"]["_schema_name"] != store.schema_name
            for call in calls
        )


class TestFanoutTaskWrappers:
    """The ``tenant.tasks.fanout_*`` wrappers delegate to run_for_all_tenants."""

    @pytest.mark.django_db
    def test_fanout_auto_cancel_stuck_pending_orders(self):

        with patch("tenant.tasks.run_for_all_tenants") as run:
            tenant_tasks.fanout_auto_cancel_stuck_pending_orders()

        run.assert_called_once_with(
            "order.tasks.auto_cancel_stuck_pending_orders"
        )

    @pytest.mark.django_db
    def test_fanout_finish_pending_shipment_cancels(self):
        """Suspended stores too: a canceled order's voucher may be live
        at the courier whatever the store's status."""

        with patch("tenant.tasks.run_for_all_tenants") as run:
            tenant_tasks.fanout_finish_pending_shipment_cancels()

        run.assert_called_once_with(
            "order.tasks.finish_pending_shipment_cancels",
            include_suspended=True,
        )

    @pytest.mark.django_db
    def test_fanout_complete_paid_delivered_orders(self):

        with patch("tenant.tasks.run_for_all_tenants") as run:
            tenant_tasks.fanout_complete_paid_delivered_orders()

        run.assert_called_once_with(
            "order.tasks.complete_paid_delivered_orders"
        )

    @pytest.mark.django_db
    def test_fanout_reconcile_pending_refunds(self):

        with patch("tenant.tasks.run_for_all_tenants") as run:
            tenant_tasks.fanout_reconcile_pending_refunds()

        run.assert_called_once_with(
            "order.tasks.reconcile_pending_refunds", include_suspended=True
        )

    @pytest.mark.django_db
    def test_fanout_allocate_credit_sources(self):

        with patch("tenant.tasks.run_for_all_tenants") as run:
            tenant_tasks.fanout_allocate_credit_sources()

        run.assert_called_once_with(
            "order.tasks.allocate_credit_sources", include_suspended=True
        )

    @pytest.mark.django_db
    def test_fanout_deliver_due_agent_order_events(self):

        with patch("tenant.tasks.run_for_all_tenants") as run:
            tenant_tasks.fanout_deliver_due_agent_order_events()

        run.assert_called_once_with(
            "agent.tasks.deliver_due_agent_order_events", include_suspended=True
        )

    @pytest.mark.django_db
    def test_fanout_expire_agent_proposals(self):

        with patch("tenant.tasks.run_for_all_tenants") as run:
            tenant_tasks.fanout_expire_agent_proposals()

        run.assert_called_once_with("agent.tasks.expire_agent_proposals")

    @pytest.mark.django_db
    def test_fanout_send_checkout_abandonment_emails(self):

        with patch("tenant.tasks.run_for_all_tenants") as run:
            tenant_tasks.fanout_send_checkout_abandonment_emails()

        run.assert_called_once_with(
            "order.tasks.send_checkout_abandonment_emails"
        )

    @pytest.mark.django_db
    def test_fanout_check_low_stock_products(self):

        with patch("tenant.tasks.run_for_all_tenants") as run:
            tenant_tasks.fanout_check_low_stock_products()

        run.assert_called_once_with("product.tasks.check_low_stock_products")

    @pytest.mark.django_db
    def test_fanout_anonymize_old_search_queries(self):

        with patch("tenant.tasks.run_for_all_tenants") as run:
            tenant_tasks.fanout_anonymize_old_search_queries()

        run.assert_called_once_with(
            "search.tasks.anonymize_old_search_queries", days=90
        )

    @pytest.mark.django_db
    def test_fanout_resume_catalogue_imports(self):
        with patch.object(product_tasks, "run_for_all_tenants") as run:
            product_tasks.fanout_resume_catalogue_imports()

        run.assert_called_once_with("product.tasks.resume_catalogue_imports")

    def test_fanout_cleanup_expired_data_exports(self):

        with patch("tenant.tasks.run_for_all_tenants") as run:
            tenant_tasks.fanout_cleanup_expired_data_exports()

        run.assert_called_once_with("user.tasks.cleanup_expired_data_exports")

    @pytest.mark.django_db
    def test_fanout_check_stale_acs_shipments(self):

        with patch("shipping_acs.tasks.fanout.run_for_all_tenants") as run:
            acs_fanout.fanout_check_stale_acs_shipments()

        run.assert_called_once_with(
            "shipping_acs.tasks.check_stale_acs_shipments"
        )

    @pytest.mark.django_db
    def test_fanout_purge_expired_contact_records(self):
        """A retention sweep: it must reach suspended stores too."""

        with patch("tenant.tasks.run_for_all_tenants") as run:
            tenant_tasks.fanout_purge_expired_contact_records()

        run.assert_called_once_with(
            "contact.tasks.purge_expired_contact_records",
            include_suspended=True,
        )
        assert (
            settings.CELERY_BEAT_SCHEDULE["purge-expired-contact-records"][
                "task"
            ]
            == "tenant.tasks.fanout_purge_expired_contact_records"
        )

    @pytest.mark.django_db
    def test_fanout_clear_expired_sessions(self):

        with patch("tenant.tasks.run_for_all_tenants") as run:
            tenant_tasks.fanout_clear_expired_sessions()

        run.assert_called_once_with("core.tasks.clear_expired_sessions_task")


class TestBeatScheduleTenantCoverage:
    """Every beat entry whose task touches TENANT_APPS-scoped tables must
    dispatch through a ``tenant.tasks.fanout_*`` wrapper — a direct beat
    call fires once in the public schema and silently processes zero rows
    per tenant.

    This is the self-enforcing version of the recurring merge-gap
    checklist: merging a new beat entry from main without a fanout
    wrapper (or without an explicit public-schema allowlist decision
    here) fails this test instead of silently no-opping in production.
    """

    # Tasks that legitimately run ONCE in the public schema — platform
    # infrastructure with no tenant-scoped table access. Adding a task
    # here is an explicit reviewed decision, not a default.
    PUBLIC_SCHEMA_TASKS = {
        "core.tasks.monitor_system_health",
        "core.tasks.scheduled_database_backup",
        "core.tasks.cleanup_old_backups",
        "core.tasks.clear_expired_sessions_task",
        "core.tasks.clear_all_cache_task",
        "core.tasks.clear_development_log_files_task",
        # The platform staff's own audit trail lives in public (the
        # stores' are reached through their own fanout entry), and
        # CachePurgeLog exists only there.
        "core.tasks.purge_expired_admin_log_entries",
        "core.tasks.purge_expired_cache_purge_logs",
        # The platform types' EmailLog lives in public; the stores' are
        # reached through their own fanout entry.
        "emails.tasks.purge_expired_email_logs",
        # The platform accounts' photos; each store's are reached through
        # their own fanout entry.
        "user.tasks.remove_profile_photos",
        # Billing terms + dunning bookkeeping are public-schema Tenant
        # rows; the cycle never enters a tenant schema (src/tenant/billing.py).
        "tenant.tasks.process_tenant_billing",
        # TenantArchive rows live in the public schema BECAUSE the
        # schemas they describe have been dropped — there is no tenant
        # left to fan out into.
        "tenant.tasks.purge_expired_tenant_archives",
        # DeferredDispatch rows (a publish that failed after its change
        # committed) live in public whatever the store; each row carries
        # its own schema header.
        "tenant.tasks.redispatch_deferred_tasks",
        # BOX NOW's public locker catalogue is one file for every store:
        # fetched once in public, then handed to each store's own task
        # (``apply_boxnow_locker_catalogue``) through ``run_for_all_tenants``.
        "shipping_boxnow.tasks.sync_boxnow_locker_catalogue",
    }

    def test_every_tenant_scoped_beat_entry_uses_fanout(self):

        offenders = [
            f"{name} -> {entry['task']}"
            for name, entry in settings.CELERY_BEAT_SCHEDULE.items()
            if entry["task"] not in self.PUBLIC_SCHEMA_TASKS
            and not entry["task"].startswith("tenant.tasks.fanout_")
        ]
        assert not offenders, (
            "Beat entries dispatch tenant-scoped tasks directly — add a "
            "fanout_* wrapper in src/tenant/tasks.py (or allowlist a genuinely "
            f"public-schema task above): {offenders}"
        )

    def test_fanout_beat_entries_carry_no_kwargs(self):

        offenders = [
            name
            for name, entry in settings.CELERY_BEAT_SCHEDULE.items()
            if entry["task"].startswith("tenant.tasks.fanout_")
            and "kwargs" in entry
        ]
        assert not offenders, (
            "fanout_* wrappers take no arguments — kwargs belong in the "
            "wrapper body, or beat raises TypeError every tick: "
            f"{offenders}"
        )

    def test_every_fanout_beat_target_exists(self):

        registered = {task.name for task in _registered_fanouts()}
        missing = [
            entry["task"]
            for entry in settings.CELERY_BEAT_SCHEDULE.values()
            if entry["task"].startswith("tenant.tasks.fanout_")
            and entry["task"] not in registered
        ]
        assert not missing, f"Beat points at missing fanout tasks: {missing}"


class TestFanoutReturnIsSerializable:
    """The fan-out return value must survive Celery's result encoder.

    Celery encodes a task's return value into the result backend with
    the configured serializer (JSON). Returning ``AsyncResult`` objects
    raised ``EncodeError`` *after* every subtask had already been
    dispatched: the scheduled work ran, but the fanout task itself was
    recorded FAILED on every beat tick, so genuine failures were
    indistinguishable from the constant noise. Observed in production
    2026-08-21 across all six beat-driven fanouts.
    """

    @pytest.mark.django_db
    def test_return_value_is_json_serializable(self, db):

        store_tenant("fanout_json_a")

        with patch("core.celery_app.send_task") as send:
            send.return_value.id = "00000000-0000-0000-0000-000000000001"
            result = run_for_all_tenants(
                "order.tasks.auto_cancel_stuck_pending_orders"
            )

        # Plain json first — the readable assertion.
        json.dumps(result)
        # Then the encoder Celery actually uses for the result backend.
        dumps(result, serializer="json")

        assert result, "expected at least one dispatch record"
        for record in result:
            assert set(record) == {"schema_name", "task_id"}
            assert isinstance(record["schema_name"], str)
            assert isinstance(record["task_id"], str)


class TestFanoutHonoursIgnoreResult:
    """A fan-out must not store what a direct dispatch would not.

    ``Task.apply_async`` does ``options.setdefault('ignore_result',
    self.ignore_result)``; ``Celery.send_task`` — which the fan-out uses,
    because it is handed a task NAME — defaults it to ``False`` and never
    consults the task. The message then carried an explicit ``False``,
    which the worker honours over the task's own setting, so every
    fanned-out task wrote a SUCCESS row nothing reads. Caught in
    production the hour CELERY_TASK_IGNORE_RESULT landed: 12 rows in ten
    minutes, every one a fan-out subtask.
    """

    @pytest.mark.django_db
    def test_every_dispatch_carries_the_tasks_own_ignore_result(self, db):

        store_tenant("fanout_ignore")
        task_name = "order.tasks.auto_cancel_stuck_pending_orders"
        expected = celery_app.tasks[task_name].ignore_result

        with patch("core.celery_app.send_task") as send:
            run_for_all_tenants(task_name)

        assert send.call_args_list, "nothing was dispatched"
        for call in send.call_args_list:
            assert call.kwargs["ignore_result"] == expected, (
                "fan-out dispatched with an explicit ignore_result that "
                "does not match the task's own — the worker honours the "
                "header, so the task's setting is silently overridden"
            )

    @pytest.mark.django_db
    def test_a_task_that_opts_out_is_respected(self, db):
        """A future chord/group member sets ``ignore_result=False`` on
        itself; the fan-out must carry that, not the global default."""

        store_tenant("fanout_opt_out")
        task_name = "order.tasks.auto_cancel_stuck_pending_orders"
        task = celery_app.tasks[task_name]
        original = task.ignore_result
        task.ignore_result = False
        try:
            with patch("core.celery_app.send_task") as send:
                run_for_all_tenants(task_name)
        finally:
            task.ignore_result = original

        assert all(
            call.kwargs["ignore_result"] is False
            for call in send.call_args_list
        )
