"""A provider event reaches only the schema its endpoint may speak for.

The main suite has one physical schema, so the isolation of the webhook is
proved here, with real schemas: a store's endpoint cannot write into another
store, the platform's endpoint routes by the signed ``schema`` tag, and an
event whose tag names a store that does not exist is dropped. A suppression
records the team whose endpoint reported it, and a ``suppression.removed``,
which carries no tag, lifts that team's holds of the address wherever they
are, and no other.
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from unittest import mock

import pytest
from celery.exceptions import Retry
from django.db import OperationalError, connection
from django.utils import timezone
from django_tenants.utils import get_public_schema_name, schema_context

from cart.models import Cart, CheckoutVisit
from emails import events, optout
from emails import tasks as email_tasks
from emails.models import (
    EVERY_MARKETING_TYPE,
    EmailEvent,
    EmailLog,
    EmailOptOut,
    EmailSuppression,
    EmailSuppressionRemoval,
)
from emails.status import Status
from tenant.models import Tenant

PUBLIC = get_public_schema_name()
PLATFORM = EmailSuppression.Team.PLATFORM
OWN = EmailSuppression.Team.OWN
EMAIL_ID = "49a3999c-0ce1-4ea6-ab68-afcd6dc2e794"
ADDRESS = "orders@store.test"


@pytest.fixture(autouse=True)
def _cleanup(mt_tenant, mt_tenant_b):
    yield
    for schema in (mt_tenant.schema_name, mt_tenant_b.schema_name, PUBLIC):
        with schema_context(schema):
            EmailSuppression.objects.all().delete()
            EmailSuppressionRemoval.objects.all().delete()
            EmailEvent.objects.all().delete()
            EmailOptOut.objects.all().delete()
            EmailLog.objects.all().delete()


def _log(schema: str, *, email_id: str = EMAIL_ID) -> EmailLog:
    with schema_context(schema):
        return EmailLog.objects.create(
            type_key="probe.notice",
            status=Status.SENT,
            provider="resend",
            provider_message_id=email_id,
            recipient_hash="h" * 64,
            recipient_masked="c***@e***.test",
        )


def _event(log: EmailLog, tag_schema: str, kind="email.delivered") -> dict:
    return {
        "type": kind,
        "created_at": "2026-11-02T10:00:00.000Z",
        "data": {
            "email_id": log.provider_message_id,
            "tags": {"schema": tag_schema, "log": str(log.uuid)},
        },
    }


def _status(schema: str, log: EmailLog) -> str:
    with schema_context(schema):
        return EmailLog.objects.get(pk=log.pk).status


@pytest.mark.django_db
def test_a_store_endpoint_updates_its_own_row(mt_tenant):
    log = _log(mt_tenant.schema_name)

    with schema_context(mt_tenant.schema_name):
        assert events.route("m1", _event(log, mt_tenant.schema_name))

    assert _status(mt_tenant.schema_name, log) == Status.DELIVERED


@pytest.mark.django_db
def test_a_store_endpoint_drops_an_event_tagged_for_another_store(
    mt_tenant, mt_tenant_b
):
    """Store A's secret signed it, the tag names B: B's data stays as it
    was, even though B has a row with that uuid and provider id."""
    victim = _log(mt_tenant_b.schema_name)

    with schema_context(mt_tenant.schema_name):
        assert not events.route("m1", _event(victim, mt_tenant_b.schema_name))

    assert _status(mt_tenant_b.schema_name, victim) == Status.SENT
    with schema_context(mt_tenant_b.schema_name):
        assert not EmailEvent.objects.exists()


@pytest.mark.django_db
def test_a_store_tag_with_another_stores_provider_id_updates_nothing(
    mt_tenant, mt_tenant_b
):
    """A's schema tag with B's email_id: both must match one row."""
    own = _log(mt_tenant.schema_name, email_id=str(uuid.uuid4()))
    foreign = _log(mt_tenant_b.schema_name, email_id=str(uuid.uuid4()))
    payload = _event(own, mt_tenant.schema_name)
    payload["data"]["email_id"] = foreign.provider_message_id

    with schema_context(mt_tenant.schema_name):
        with pytest.raises(events.EmailLogNotFound):
            events.route("m1", payload)

    assert _status(mt_tenant.schema_name, own) == Status.SENT
    assert _status(mt_tenant_b.schema_name, foreign) == Status.SENT


@pytest.mark.django_db
def test_the_platform_endpoint_routes_by_tag_to_the_store(
    mt_tenant, mt_tenant_b
):
    log = _log(mt_tenant.schema_name)

    with schema_context(PUBLIC):
        assert events.route(
            "m1", _event(log, mt_tenant.schema_name, "email.complained")
        )

    assert _status(mt_tenant.schema_name, log) == Status.COMPLAINED
    with schema_context(mt_tenant.schema_name):
        [row] = EmailSuppression.objects.all()
        assert row.team == PLATFORM
    with schema_context(mt_tenant_b.schema_name):
        assert not EmailSuppression.objects.exists()
    with schema_context(PUBLIC):
        assert not EmailSuppression.objects.exists()


@pytest.mark.django_db
def test_a_store_endpoints_suppression_is_its_own_teams(mt_tenant):
    log = _log(mt_tenant.schema_name)

    with schema_context(mt_tenant.schema_name):
        assert events.route(
            "m1", _event(log, mt_tenant.schema_name, "email.complained")
        )
        [row] = EmailSuppression.objects.all()

    assert row.team == OWN


@pytest.mark.django_db
def test_the_platform_endpoint_handles_a_platform_types_own_row():
    log = _log(PUBLIC)

    with schema_context(PUBLIC):
        assert events.route("m1", _event(log, PUBLIC))

    assert _status(PUBLIC, log) == Status.DELIVERED


@pytest.mark.django_db
def test_a_complaint_about_a_platform_email_is_kept():
    """``public`` has opt-outs but no carts: what a store does with one (a
    guest's address leaves the cart) must not undo the platform's."""
    log = _log(PUBLIC)

    with schema_context(PUBLIC):
        assert events.route("m1", _event(log, PUBLIC, "email.complained"))

        assert EmailEvent.objects.get().log_id == log.pk
        assert EmailSuppression.objects.get().address_hash == log.recipient_hash
        [opt_out] = EmailOptOut.objects.all()
        assert (opt_out.address_hash, opt_out.type_key) == (
            log.recipient_hash,
            EVERY_MARKETING_TYPE,
        )
    assert _status(PUBLIC, log) == Status.COMPLAINED


@pytest.mark.django_db
def test_a_complaint_in_a_store_deletes_a_guests_address_there_only(
    mt_tenant, mt_tenant_b
):
    log = _log(mt_tenant.schema_name)
    for schema in (mt_tenant.schema_name, mt_tenant_b.schema_name):
        with schema_context(schema):
            CheckoutVisit.objects.create(
                cart=Cart.objects.create(),
                checkout_at=timezone.now(),
                email=ADDRESS,
                address_hash=log.recipient_hash,
            )

    with schema_context(PUBLIC):
        assert events.route(
            "m1", _event(log, mt_tenant.schema_name, "email.complained")
        )

    with schema_context(mt_tenant.schema_name):
        assert not CheckoutVisit.objects.exists()
        assert Cart.objects.exists()
    with schema_context(mt_tenant_b.schema_name):
        assert CheckoutVisit.objects.exists()
    for schema in (mt_tenant.schema_name, mt_tenant_b.schema_name):
        with schema_context(schema):
            Cart.objects.all().delete()


@pytest.mark.django_db
@pytest.mark.parametrize("tag", ["no_such_store", None, "", 42])
def test_an_event_for_a_store_that_does_not_exist_is_dropped(tag, mt_tenant):
    log = _log(mt_tenant.schema_name)
    payload = _event(log, "x")
    payload["data"]["tags"]["schema"] = tag

    with schema_context(PUBLIC):
        assert events.route("m1", payload) is False

    assert _status(mt_tenant.schema_name, log) == Status.SENT


@pytest.mark.django_db
def test_the_same_svix_id_in_two_stores_is_two_events(mt_tenant, mt_tenant_b):
    """Dedupe is per schema: one store's event can never swallow another's."""
    first = _log(mt_tenant.schema_name)
    second = _log(mt_tenant_b.schema_name)

    with schema_context(PUBLIC):
        assert events.route("same", _event(first, mt_tenant.schema_name))
        assert events.route("same", _event(second, mt_tenant_b.schema_name))

    assert _status(mt_tenant.schema_name, first) == Status.DELIVERED
    assert _status(mt_tenant_b.schema_name, second) == Status.DELIVERED


def _suppressed(schema: str, address_hash: str, team: str = PLATFORM) -> None:
    """A row as an event of *team*'s writes it, held from now."""
    with schema_context(schema):
        EmailSuppression.objects.create(
            address_hash=address_hash,
            recipient_masked="o***@s***.test",
            reason=EmailSuppression.Reason.PROVIDER,
            scope=EmailSuppression.Scope.ALL,
            team=team,
            held_since=timezone.now(),
        )


def _still_suppressed(schema: str, address_hash: str) -> bool:
    with schema_context(schema):
        return EmailSuppression.objects.filter(
            address_hash=address_hash
        ).exists()


def _remove(schema: str, address: str) -> None:
    """Deliver a ``suppression.removed`` to *schema*'s endpoint: the
    receiver queues the hash and the time, run here in that schema."""
    removal = events.removal_of(_removed(address))
    assert removal is not None
    with schema_context(schema):
        email_tasks.apply_suppression_removal.run(*removal)


def _removed(address: str) -> dict:
    return {
        "type": "suppression.removed",
        "created_at": (timezone.now() + timedelta(seconds=1)).isoformat(),
        "data": {
            "id": "e169aa45-1ecf-4183-9955-b1499d5701d3",
            "email": address,
            "origin": "bounce",
            "source_id": None,
            "created_at": "2026-11-15T08:12:45.120Z",
        },
    }


@pytest.fixture
def b_on_its_own_team(mt_tenant_b):
    """Store B sends from its own verified domain, so its Resend team, and
    that team's suppression list, are its own."""
    Tenant.objects.filter(pk=mt_tenant_b.pk).update(
        from_email="orders@brand-b.test", from_email_verified=True
    )
    yield
    Tenant.objects.filter(pk=mt_tenant_b.pk).update(
        from_email="", from_email_verified=False
    )


@pytest.mark.django_db
def test_a_removal_on_the_platform_team_clears_that_teams_holds_only(
    mt_tenant, mt_tenant_b, b_on_its_own_team
):
    key = optout.address_hash(ADDRESS)
    _suppressed(PUBLIC, key)
    _suppressed(mt_tenant.schema_name, key)
    _suppressed(mt_tenant_b.schema_name, key, OWN)

    _remove(PUBLIC, ADDRESS)

    assert not _still_suppressed(PUBLIC, key)
    assert not _still_suppressed(mt_tenant.schema_name, key)
    assert _still_suppressed(mt_tenant_b.schema_name, key)


@pytest.mark.django_db
def test_a_platform_hold_in_a_store_that_moved_to_its_own_sender_is_cleared(
    mt_tenant_b, b_on_its_own_team
):
    """B sent through the platform's team when the address bounced, and
    has its own sender now: the hold is still the platform team's, and the
    platform team's removal lifts it. Who sends through which team today
    does not decide it."""
    key = optout.address_hash(ADDRESS)
    _suppressed(mt_tenant_b.schema_name, key)

    _remove(PUBLIC, ADDRESS)

    assert not _still_suppressed(mt_tenant_b.schema_name, key)


@pytest.mark.django_db
def test_a_removal_on_a_stores_own_team_clears_that_store_only(
    mt_tenant, mt_tenant_b
):
    key = optout.address_hash(ADDRESS)
    _suppressed(PUBLIC, key)
    _suppressed(mt_tenant.schema_name, key, OWN)
    _suppressed(mt_tenant_b.schema_name, key, OWN)

    _remove(mt_tenant_b.schema_name, ADDRESS)

    assert _still_suppressed(PUBLIC, key)
    assert _still_suppressed(mt_tenant.schema_name, key)
    assert not _still_suppressed(mt_tenant_b.schema_name, key)


@pytest.mark.django_db
def test_the_platform_teams_removal_time_is_kept_once_in_public(mt_tenant):
    """The platform's team has one list, so its removals are kept in
    ``public``, where an event routed to any store reads them."""
    key = optout.address_hash(ADDRESS)

    _remove(PUBLIC, ADDRESS)
    _remove(mt_tenant.schema_name, ADDRESS)

    with schema_context(PUBLIC):
        assert list(
            EmailSuppressionRemoval.objects.values_list("address_hash", "team")
        ) == [(key, PLATFORM)]
    with schema_context(mt_tenant.schema_name):
        assert list(
            EmailSuppressionRemoval.objects.values_list("address_hash", "team")
        ) == [(key, OWN)]


@pytest.fixture
def a_failing_schema(mt_tenant):
    """Store A's schema refuses the delete; every other schema runs it."""
    clear = events._clear

    def clear_unless_a(address_hash, team, removed_at):
        if connection.schema_name == mt_tenant.schema_name:
            raise OperationalError("could not obtain lock on row")
        clear(address_hash, team, removed_at)

    with mock.patch("emails.events._clear", side_effect=clear_unless_a):
        yield


@pytest.mark.django_db
def test_a_schema_that_fails_does_not_stop_the_others(
    mt_tenant, mt_tenant_b, a_failing_schema, caplog
):
    key = optout.address_hash(ADDRESS)
    for schema in (PUBLIC, mt_tenant.schema_name, mt_tenant_b.schema_name):
        _suppressed(schema, key)

    with pytest.raises(events.RemovalIncomplete) as raised:
        _remove(PUBLIC, ADDRESS)

    assert raised.value.schemas == [mt_tenant.schema_name]
    assert not _still_suppressed(PUBLIC, key)
    assert _still_suppressed(mt_tenant.schema_name, key)
    assert not _still_suppressed(mt_tenant_b.schema_name, key)
    expected = (
        "Suppression removal not applied in schema "
        f"{mt_tenant.schema_name}: OperationalError"
    )
    assert [
        r.getMessage() for r in caplog.records if r.name == "emails.events"
    ] == [expected]
    assert ADDRESS not in caplog.text


@pytest.mark.django_db
def test_the_task_retries_a_removal_some_schemas_missed(
    mt_tenant, a_failing_schema
):
    removal = events.removal_of(_removed(ADDRESS))
    assert removal is not None
    with schema_context(PUBLIC), pytest.raises(Retry):
        email_tasks.apply_suppression_removal.delay(*removal)
