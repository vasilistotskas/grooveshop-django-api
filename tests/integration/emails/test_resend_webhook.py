"""The Resend webhook: verification, the event's effect on its log row and
the suppression list, and what ``send_email`` does with a suppressed address.

HTTP is the real view through the test client; events are applied through
the real task body (``route``), so a signed payload goes the whole way.
"""

from __future__ import annotations

import json
import logging
import time
import uuid
from datetime import UTC, datetime
from unittest import mock

import pytest
from django.core import mail
from django_celery_results.models import TaskResult
from rest_framework.test import APIClient
from standardwebhooks.webhooks import Webhook

from emails import events, optout, suppression
from emails.models import (
    EVERY_MARKETING_TYPE,
    EmailEvent,
    EmailLog,
    EmailOptOut,
    EmailSuppression,
)
from emails.send import Status, send_email
from emails.tasks import apply_suppression_removal, process_provider_event
from emails.types import Kind
from tests.utils.dispatch import trace_attempt
from tests.utils.emails import probe, probe_object

pytestmark = pytest.mark.django_db

SECRET = "whsec_MfKQ9r8GKYqrTwjUPD8ILPZIo2LaLaSw"
OTHER_SECRET = "whsec_" + "QUJD" * 8
URL = "/resend/webhook/"
ADDRESS = "customer@example.test"
EMAIL_ID = "49a3999c-0ce1-4ea6-ab68-afcd6dc2e794"
#: The team an event's endpoint speaks for (``events.endpoint_team``).
TEAM = EmailSuppression.Team.PLATFORM


@pytest.fixture(autouse=True)
def _setup(tenant, settings):
    settings.RESEND_WEBHOOK_SECRET = "platform-secret-is-not-this"
    tenant.resend_webhook_secret = SECRET
    tenant.save()
    mail.outbox.clear()


#: Standard Webhooks' replay window (five minutes), fixed by the library.
TOLERANCE_SECONDS = 300


def sign(secret: str, message_id: str, timestamp: int, body: bytes) -> str:
    """What Resend sends in ``svix-signature``, made by the same library."""
    return Webhook(secret).sign(
        message_id, datetime.fromtimestamp(timestamp, UTC), body.decode()
    )


def _log(**fields) -> EmailLog:
    return EmailLog.objects.create(
        type_key="probe.notice",
        status=Status.SENT,
        provider="resend",
        provider_message_id=fields.pop("provider_message_id", EMAIL_ID),
        recipient_hash=fields.pop(
            "recipient_hash", optout.address_hash(ADDRESS)
        ),
        recipient_masked="c***@e***.test",
        **fields,
    )


def _event(log: EmailLog, kind: str, schema: str, **data) -> dict:
    return {
        "type": kind,
        "created_at": "2026-11-02T10:00:00.000Z",
        "data": {
            "email_id": log.provider_message_id,
            "to": [ADDRESS],
            "tags": {"schema": schema, "log": str(log.uuid)},
            **data,
        },
    }


def _bounce(log: EmailLog, schema: str) -> dict:
    """A hard bounce as Resend sends it, with the address in every field
    that can hold one."""
    payload = _event(
        log,
        "email.bounced",
        schema,
        bounce={
            "type": "Permanent",
            "subType": "General",
            "message": f"550 5.1.1 <{ADDRESS}>: user unknown",
        },
    )
    payload["data"].update(
        {"from": f"Shop <{ADDRESS}>", "subject": f"For {ADDRESS}"}
    )
    return payload


def _post(
    payload, *, secret=SECRET, timestamp=None, message_id="msg_1", body=None
):
    raw = body if body is not None else json.dumps(payload).encode()
    timestamp = int(time.time()) if timestamp is None else timestamp
    return APIClient().post(
        URL,
        data=raw,
        content_type="application/json",
        HTTP_SVIX_ID=message_id,
        HTTP_SVIX_TIMESTAMP=str(timestamp),
        HTTP_SVIX_SIGNATURE=sign(secret, message_id, timestamp, raw),
    )


class TestVerification:
    def test_a_signed_delivery_is_queued_and_answered_200(self, tenant):
        log = _log()
        payload = _event(log, "email.delivered", tenant.schema_name)

        with mock.patch.object(process_provider_event, "delay") as delay:
            response = _post(payload)

        assert response.status_code == 200
        delay.assert_called_once_with(
            "msg_1",
            {
                "type": "email.delivered",
                "created_at": "2026-11-02T10:00:00.000Z",
                "data": {
                    "email_id": log.provider_message_id,
                    "tags": {
                        "schema": tenant.schema_name,
                        "log": str(log.uuid),
                    },
                },
            },
        )

    def test_a_bounce_is_queued_without_any_address(self, tenant):
        """Only what ``events.process`` reads is queued: the recipients,
        the sender, the subject and the provider's message stay out of the
        task's arguments."""
        log = _log()
        payload = _bounce(log, tenant.schema_name)

        with mock.patch.object(process_provider_event, "delay") as delay:
            assert _post(payload).status_code == 200

        delay.assert_called_once_with(
            "msg_1",
            {
                "type": "email.bounced",
                "created_at": "2026-11-02T10:00:00.000Z",
                "data": {
                    "email_id": log.provider_message_id,
                    "tags": {
                        "schema": tenant.schema_name,
                        "log": str(log.uuid),
                    },
                    "bounce": {"type": "Permanent", "subType": "General"},
                },
            },
        )

    @pytest.mark.parametrize(
        ("change", "value"),
        [
            ("type", "contact.created"),
            ("type", "email.received"),
            ("type", ["email.delivered"]),
            ("type", None),
            ("created_at", "yesterday"),
            ("created_at", "2026-02-31T12:00:00Z"),
            ("created_at", "2026-11-02T10:00:00"),
            ("created_at", "2026-11-02"),
            ("created_at", None),
            ("data", [{"email_id": "x"}]),
            ("email_id", ADDRESS),
            ("email_id", None),
            ("log", ADDRESS),
            ("log", None),
            ("schema", ADDRESS),
            ("schema", "x" * 64),
            ("schema", None),
            ("tags", [{"name": "log", "value": "x"}]),
        ],
        ids=lambda value: str(value)[:24],
    )
    def test_an_event_not_ours_or_of_another_shape_is_not_queued(
        self, tenant, caplog, change, value
    ):
        """Only an event about a message we sent, with a time that names a
        real moment, uuids for the provider's id and our log tag and a
        schema name for our schema tag, is queued: no value of another
        shape (an address where an id belongs) reaches a task's arguments.
        Answered 200, as a retry would bring the same."""
        payload = _event(_log(), "email.delivered", tenant.schema_name)
        data = payload["data"]
        target = (
            payload
            if change in ("type", "created_at", "data")
            else data
            if change in ("email_id", "tags")
            else data["tags"]
        )
        if value is None:
            del target[change]
        else:
            target[change] = value

        with mock.patch.object(process_provider_event, "apply_async") as queued:
            response = _post(payload)

        assert response.status_code == 200
        queued.assert_not_called()
        assert ADDRESS not in caplog.text

    def test_a_failed_event_task_logs_and_stores_no_address(
        self, tenant, caplog
    ):
        """Run as a worker runs its last attempt, for an event whose row is
        not there: ``MonitoredTask.on_failure`` logs the arguments and the
        result backend stores them."""
        log = _log()
        payload = _bounce(log, tenant.schema_name)
        payload["data"]["email_id"] = str(uuid.uuid4())
        with mock.patch.object(process_provider_event, "delay") as delay:
            _post(payload)
        [queued] = delay.call_args_list

        with caplog.at_level(logging.DEBUG):
            trace_attempt(
                tenant,
                process_provider_event,
                queued.args,
                retries=process_provider_event.max_retries,
            )

        row = TaskResult.objects.get(task_id="attempt-id")
        assert row.status == "FAILURE"
        assert "EmailLogNotFound" in row.traceback
        stored = " ".join(str(value) for value in vars(row).values())
        assert ADDRESS not in stored
        failed = [r for r in caplog.records if r.name == "core.monitored_task"]
        assert [r.levelname for r in failed] == ["ERROR"]
        assert ADDRESS not in caplog.text

    def test_a_removal_is_queued_as_the_hash_and_the_time(self, tenant):
        """A task's arguments reach its failure log and stored row, so the
        receiver queues the address's hash, never the address."""
        payload = {
            "type": "suppression.removed",
            "created_at": "2026-11-17T19:32:00.000Z",
            "data": {"id": "s_1", "email": ADDRESS, "origin": "bounce"},
        }

        with (
            mock.patch.object(process_provider_event, "apply_async") as routed,
            mock.patch.object(
                apply_suppression_removal, "apply_async"
            ) as removal,
        ):
            response = _post(payload)

        assert response.status_code == 200
        routed.assert_not_called()
        removal.assert_called_once_with(
            (optout.address_hash(ADDRESS), "2026-11-17T19:32:00+00:00"), {}
        )

    def test_a_removal_without_an_address_queues_nothing(self, tenant):
        payload = {"type": "suppression.removed", "created_at": "2026-11-17"}

        with (
            mock.patch.object(process_provider_event, "apply_async") as routed,
            mock.patch.object(
                apply_suppression_removal, "apply_async"
            ) as removal,
        ):
            response = _post(payload)

        assert response.status_code == 200
        routed.assert_not_called()
        removal.assert_not_called()

    def test_one_changed_byte_is_a_400_and_queues_nothing(self, tenant):
        payload = _event(_log(), "email.delivered", tenant.schema_name)
        raw = json.dumps(payload).encode()
        timestamp = int(time.time())
        signature = sign(SECRET, "msg_1", timestamp, raw)

        with mock.patch.object(process_provider_event, "apply_async") as queued:
            response = APIClient().post(
                URL,
                data=raw.replace(b"delivered", b"delivereD"),
                content_type="application/json",
                HTTP_SVIX_ID="msg_1",
                HTTP_SVIX_TIMESTAMP=str(timestamp),
                HTTP_SVIX_SIGNATURE=signature,
            )

        assert response.status_code == 400
        queued.assert_not_called()

    def test_a_stale_timestamp_is_a_400(self, tenant):
        payload = _event(_log(), "email.delivered", tenant.schema_name)

        with mock.patch.object(process_provider_event, "apply_async") as queued:
            response = _post(
                payload,
                timestamp=int(time.time()) - TOLERANCE_SECONDS - 60,
            )

        assert response.status_code == 400
        queued.assert_not_called()

    def test_another_secret_is_a_400(self, tenant):
        payload = _event(_log(), "email.delivered", tenant.schema_name)

        with mock.patch.object(process_provider_event, "apply_async") as queued:
            response = _post(payload, secret=OTHER_SECRET)

        assert response.status_code == 400
        queued.assert_not_called()

    def test_a_store_host_never_accepts_the_platforms_secret(
        self, tenant, settings
    ):
        """No fallback between the two secrets."""
        settings.RESEND_WEBHOOK_SECRET = OTHER_SECRET
        payload = _event(_log(), "email.delivered", tenant.schema_name)

        with mock.patch.object(process_provider_event, "apply_async") as queued:
            response = _post(payload, secret=OTHER_SECRET)

        assert response.status_code == 400
        queued.assert_not_called()

    def test_the_platform_host_uses_the_platform_secret(self, tenant, settings):
        settings.RESEND_WEBHOOK_SECRET = OTHER_SECRET
        payload = _event(_log(), "email.delivered", tenant.schema_name)

        with (
            mock.patch("emails.webhooks.in_tenant_schema", return_value=False),
            mock.patch.object(process_provider_event, "apply_async") as queued,
        ):
            ok = _post(payload, secret=OTHER_SECRET)
            store_secret = _post(payload, secret=SECRET)

        assert ok.status_code == 200
        assert store_secret.status_code == 400
        queued.assert_called_once()

    def test_a_host_without_a_secret_is_a_503(self, tenant):
        tenant.resend_webhook_secret = ""
        tenant.save()

        with mock.patch.object(process_provider_event, "apply_async") as queued:
            response = _post(_event(_log(), "email.delivered", "x"))

        assert response.status_code == 503
        queued.assert_not_called()

    def test_a_body_over_the_cap_is_a_413(self, tenant, settings):
        settings.RESEND_WEBHOOK_MAX_BODY_BYTES = 100
        payload = _event(_log(), "email.delivered", tenant.schema_name)

        assert _post(payload).status_code == 413

    @pytest.mark.parametrize("body", [b"not json", b"[1, 2]", b'"text"'])
    def test_a_signed_body_that_is_not_a_json_object_is_a_400(
        self, tenant, body
    ):
        assert _post(None, body=body).status_code == 400

    @pytest.mark.parametrize(
        "signature",
        ["garbage", "v1", "v1,", "v1,!!!not-base64", "v2,AAAA", ",,,", " "],
    )
    def test_a_malformed_signature_header_is_a_400_never_a_500(
        self, tenant, signature
    ):
        payload = _event(_log(), "email.delivered", tenant.schema_name)
        raw = json.dumps(payload).encode()

        with mock.patch.object(process_provider_event, "apply_async") as queued:
            response = APIClient().post(
                URL,
                data=raw,
                content_type="application/json",
                HTTP_SVIX_ID="msg_1",
                HTTP_SVIX_TIMESTAMP=str(int(time.time())),
                HTTP_SVIX_SIGNATURE=signature,
            )

        assert response.status_code == 400
        queued.assert_not_called()

    def test_a_missing_header_is_a_400(self, tenant):
        with mock.patch.object(process_provider_event, "apply_async") as queued:
            response = APIClient().post(
                URL, data=b"{}", content_type="application/json"
            )

        assert response.status_code == 400
        queued.assert_not_called()

    def test_a_body_that_is_not_utf8_is_a_400_never_a_500(self, tenant):
        # It cannot be signed (a signature covers text), so the signature is
        # another body's: the point is that it is refused, not that it crashes.
        timestamp = int(time.time())
        with mock.patch.object(process_provider_event, "apply_async") as queued:
            response = APIClient().post(
                URL,
                data=b"\xff\xfe{}",
                content_type="application/json",
                HTTP_SVIX_ID="msg_1",
                HTTP_SVIX_TIMESTAMP=str(timestamp),
                HTTP_SVIX_SIGNATURE=sign(SECRET, "msg_1", timestamp, b"{}"),
            )

        assert response.status_code == 400
        queued.assert_not_called()

    def test_a_malformed_stored_secret_is_a_400_not_a_500(self, tenant):
        tenant.resend_webhook_secret = "whsec_not base64!"
        tenant.save()

        with mock.patch.object(process_provider_event, "apply_async") as queued:
            response = _post(_event(_log(), "email.delivered", "x"))

        assert response.status_code == 400
        queued.assert_not_called()

    def test_only_post_is_allowed(self):
        assert APIClient().get(URL).status_code == 405

    def test_a_signed_delivery_goes_the_whole_way(self, tenant):
        """The view queues, the task (run eagerly here) moves the row."""
        log = _log()
        payload = _event(log, "email.delivered", tenant.schema_name)

        with mock.patch.object(
            process_provider_event,
            "delay",
            side_effect=lambda *a: events.route(*a),
        ):
            assert _post(payload).status_code == 200

        log.refresh_from_db()
        assert log.status == Status.DELIVERED


class TestStatusMapping:
    @pytest.mark.parametrize(
        ("kind", "data", "status"),
        [
            ("email.sent", {}, Status.SENT),
            ("email.delivered", {}, Status.DELIVERED),
            ("email.delivery_delayed", {}, Status.DELAYED),
            (
                "email.bounced",
                {"bounce": {"type": "Permanent", "subType": "General"}},
                Status.BOUNCED,
            ),
            (
                "email.bounced",
                {"bounce": {"type": "Transient", "subType": "MailboxFull"}},
                Status.DELAYED,
            ),
            ("email.complained", {}, Status.COMPLAINED),
            (
                "email.failed",
                {"failed": {"reason": "reached_daily_quota"}},
                Status.FAILED,
            ),
            (
                "email.suppressed",
                {"suppressed": {"type": "OnAccountSuppressionList"}},
                Status.PROVIDER_SUPPRESSED,
            ),
        ],
    )
    def test_each_subscribed_event(self, kind, data, status):
        log = _log()

        assert events.process(
            "msg_x", _event(log, kind, "s", **data), team=TEAM
        )

        log.refresh_from_db()
        assert log.status == status
        [event] = log.events.all()
        assert event.type == kind
        assert event.provider_event_id == "msg_x"
        assert log.last_event_at is not None

    def test_an_event_nothing_acts_on_is_still_recorded(self):
        log = _log()

        events.process("msg_x", _event(log, "email.opened", "s"), team=TEAM)

        log.refresh_from_db()
        assert log.status == Status.SENT
        assert log.events.count() == 1

    def test_the_detail_holds_tokens_never_an_address_or_a_message(self):
        log = _log()
        payload = _event(
            log,
            "email.bounced",
            "s",
            bounce={
                "type": "Permanent",
                "subType": "General",
                "message": f"550 {ADDRESS} does not exist",
                "diagnosticCode": [f"smtp; 550 {ADDRESS}"],
            },
        )

        events.process("msg_x", payload, team=TEAM)

        [event] = log.events.all()
        assert event.detail == {"type": "Permanent", "subType": "General"}
        assert ADDRESS not in json.dumps(event.detail)

    def test_a_failure_keeps_only_the_reason_token(self):
        log = _log()

        events.process(
            "msg_x",
            _event(
                log,
                "email.failed",
                "s",
                failed={"reason": f"quota hit for {ADDRESS}"},
            ),
            team=TEAM,
        )

        log.refresh_from_db()
        assert log.status == Status.FAILED
        assert log.error == ""

    def test_the_status_only_moves_forward(self):
        log = _log()
        events.process("m1", _event(log, "email.delivered", "s"), team=TEAM)

        events.process(
            "m2", _event(log, "email.delivery_delayed", "s"), team=TEAM
        )
        log.refresh_from_db()
        assert log.status == Status.DELIVERED

        events.process("m3", _event(log, "email.complained", "s"), team=TEAM)
        log.refresh_from_db()
        assert log.status == Status.COMPLAINED

        events.process("m4", _event(log, "email.delivered", "s"), team=TEAM)
        log.refresh_from_db()
        assert log.status == Status.COMPLAINED
        assert log.events.count() == 4

    def test_an_event_reads_its_row_again_under_the_lock(self):
        """Two events of one message race: the delivery reads the row, then
        the complaint commits before the delivery takes the address's lock.
        The delivery is applied to the row as the complaint left it."""
        log = _log()
        raced = []
        take = suppression.lock

        def complaint_first(key):
            if not raced:
                raced.append(key)
                events.process(
                    "m_a", _event(log, "email.complained", "s"), team=TEAM
                )
            return take(key)

        with mock.patch.object(
            suppression, "lock", side_effect=complaint_first
        ):
            events.process(
                "m_b", _event(log, "email.delivered", "s"), team=TEAM
            )

        log.refresh_from_db()
        assert raced == [log.recipient_hash]
        assert log.status == Status.COMPLAINED
        assert sorted(log.events.values_list("provider_event_id", "type")) == [
            ("m_a", "email.complained"),
            ("m_b", "email.delivered"),
        ]


class TestDedupe:
    def test_the_same_svix_id_is_processed_once(self):
        log = _log()
        payload = _event(
            log,
            "email.bounced",
            "s",
            bounce={"type": "Permanent", "subType": "General"},
        )

        assert events.process("msg_same", payload, team=TEAM) is True
        assert events.process("msg_same", payload, team=TEAM) is False

        assert EmailEvent.objects.count() == 1
        assert EmailSuppression.objects.count() == 1


class TestMatching:
    def test_another_rows_provider_id_updates_nothing(self):
        log = _log()
        payload = _event(log, "email.delivered", "s")
        payload["data"]["email_id"] = str(uuid.uuid4())

        with pytest.raises(events.EmailLogNotFound):
            events.process("msg_x", payload, team=TEAM)

        log.refresh_from_db()
        assert log.status == Status.SENT
        assert not EmailEvent.objects.exists()

    def test_a_sent_row_with_no_id_takes_the_events(self):
        """The attempt Resend accepted never got its answer, so its id is
        known from its events: a complaint must not be lost."""
        log = _log(provider_message_id=None)
        payload = _event(log, "email.delivered", "s", email_id=EMAIL_ID)

        assert events.process("msg_x", payload, team=TEAM) is True

        log.refresh_from_db()
        assert log.status == Status.DELIVERED
        assert log.provider_message_id == EMAIL_ID

    def test_a_row_still_being_sent_waits_for_its_answer(self):
        log = _log(provider_message_id=None)
        EmailLog.objects.update(status=Status.QUEUED)
        payload = _event(log, "email.delivered", "s", email_id=EMAIL_ID)

        with pytest.raises(events.EmailLogNotFound):
            events.process("msg_x", payload, team=TEAM)

    def test_another_rows_uuid_updates_nothing(self):
        log = _log()
        payload = _event(log, "email.delivered", "s")
        payload["data"]["tags"]["log"] = str(uuid.uuid4())

        with pytest.raises(events.EmailLogNotFound):
            events.process("msg_x", payload, team=TEAM)

    @pytest.mark.parametrize(
        "tags", [{}, {"log": "not-a-uuid"}, {"schema": "s"}]
    )
    def test_missing_or_malformed_tags_find_nothing(self, tags):
        log = _log()
        payload = _event(log, "email.delivered", "s")
        payload["data"]["tags"] = tags

        with pytest.raises(events.EmailLogNotFound):
            events.process("msg_x", payload, team=TEAM)

    def test_a_row_that_is_not_there_yet_is_a_retry_not_a_loss(self):
        """A fast event can beat the send's write of the provider id."""
        log = _log()
        payload = _event(log, "email.delivered", "s")
        payload["data"]["email_id"] = str(uuid.uuid4())

        with pytest.raises(events.EmailLogNotFound):
            events.process("msg_x", payload, team=TEAM)

        assert events.EmailLogNotFound in process_provider_event.autoretry_for


class TestSuppression:
    def _bounce(self, log, kind="Permanent"):
        return _event(
            log,
            "email.bounced",
            "s",
            bounce={"type": kind, "subType": "General"},
        )

    def test_a_hard_bounce_suppresses_every_email(self):
        log = _log()

        events.process("m1", self._bounce(log), team=TEAM)

        row = EmailSuppression.objects.get()
        assert row.address_hash == optout.address_hash(ADDRESS)
        assert row.scope == EmailSuppression.Scope.ALL
        assert row.reason == EmailSuppression.Reason.HARD_BOUNCE
        assert row.recipient_masked == "c***@e***.test"
        assert row.source_log == log

    def test_a_soft_bounce_suppresses_nothing(self):
        events.process("m1", self._bounce(_log(), "Transient"), team=TEAM)

        assert not EmailSuppression.objects.exists()

    def test_a_complaint_suppresses_marketing_only_and_opts_out(self):
        log = _log()

        events.process("m1", _event(log, "email.complained", "s"), team=TEAM)

        row = EmailSuppression.objects.get()
        assert row.scope == EmailSuppression.Scope.MARKETING
        assert row.reason == EmailSuppression.Reason.COMPLAINT
        opt_out = EmailOptOut.objects.get()
        assert opt_out.type_key == EVERY_MARKETING_TYPE
        assert opt_out.source == EmailOptOut.Source.COMPLAINT
        assert opt_out.address_hash == optout.address_hash(ADDRESS)

    def test_a_bounce_and_a_complaint_are_two_holds(self):
        """Each is lifted on its own (``suppression``), so a complaint
        after a bounce never narrows it, and a bounce after a complaint
        blocks every email."""
        log = _log()
        events.process("m1", _event(log, "email.complained", "s"), team=TEAM)
        events.process("m2", self._bounce(log), team=TEAM)
        events.process("m3", _event(log, "email.complained", "s"), team=TEAM)

        assert sorted(
            EmailSuppression.objects.values_list("scope", "reason", "team")
        ) == [
            (
                EmailSuppression.Scope.ALL,
                EmailSuppression.Reason.HARD_BOUNCE,
                TEAM,
            ),
            (
                EmailSuppression.Scope.MARKETING,
                EmailSuppression.Reason.COMPLAINT,
                TEAM,
            ),
        ]

    def test_a_provider_suppression_is_mirrored_for_every_email(self):
        events.process(
            "m1",
            _event(
                _log(),
                "email.suppressed",
                "s",
                suppressed={"type": "OnAccountSuppressionList"},
            ),
            team=TEAM,
        )

        row = EmailSuppression.objects.get()
        assert row.scope == EmailSuppression.Scope.ALL
        assert row.reason == EmailSuppression.Reason.PROVIDER

    def test_a_row_without_a_recipient_suppresses_nobody(self):
        log = _log(recipient_hash="")

        events.process("m1", self._bounce(log), team=TEAM)

        assert not EmailSuppression.objects.exists()


class TestSendEmailHonoursTheList:
    def _suppress(self, scope):
        EmailSuppression.objects.create(
            address_hash=optout.address_hash(ADDRESS),
            recipient_masked="c***@e***.test",
            reason=EmailSuppression.Reason.HARD_BOUNCE,
            scope=scope,
        )

    def test_an_all_suppression_skips_a_transactional_mail_with_a_row(
        self, catalogue, caplog
    ):
        catalogue(probe("order.shipped"))
        self._suppress(EmailSuppression.Scope.ALL)

        with caplog.at_level("WARNING", logger="emails.send"):
            [delivery] = send_email("order.shipped", probe_object())

        assert delivery.status is Status.SKIPPED_SUPPRESSED
        assert mail.outbox == []
        row = EmailLog.objects.get(type_key="order.shipped")
        assert row.status == Status.SKIPPED_SUPPRESSED
        assert row.recipient_hash == optout.address_hash(ADDRESS)
        assert "order.shipped" in caplog.text
        assert ADDRESS not in caplog.text

    def test_a_marketing_scope_lets_a_transactional_mail_through(
        self, catalogue
    ):
        catalogue(probe("order.shipped"))
        self._suppress(EmailSuppression.Scope.MARKETING)

        [delivery] = send_email("order.shipped", probe_object())

        assert delivery.status is Status.SENT
        assert len(mail.outbox) == 1

    def test_a_marketing_scope_blocks_a_marketing_mail(self, catalogue):
        catalogue(probe("cart.abandoned", kind=Kind.MARKETING))
        self._suppress(EmailSuppression.Scope.MARKETING)

        [delivery] = send_email("cart.abandoned", probe_object())

        assert delivery.status is Status.SKIPPED_SUPPRESSED
        assert mail.outbox == []

    def test_another_address_is_not_affected(self, catalogue):
        catalogue(probe())
        self._suppress(EmailSuppression.Scope.ALL)

        [delivery] = send_email(
            "probe.notice",
            probe_object(email="someone.else@example.test"),
        )

        assert delivery.status is Status.SENT
