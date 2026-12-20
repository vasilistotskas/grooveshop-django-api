"""Whose hold a suppression row is (django#1130): each team's hold of each
scope is a row of its own, ``suppression.removed`` lifts only its own
team's older holds (and older holds of unknown team), a late older event
writes nothing, a newer hold survives a delayed removal, and every writer
of an address's rows takes its lock."""

from __future__ import annotations

from datetime import timedelta
from unittest import mock

import pytest
from django.contrib import admin
from django.test import RequestFactory
from django.utils import timezone
from django_tenants.utils import get_public_schema_name

from core.db.locks import LockWaitRanOut
from emails import events, optout, suppression
from emails import tasks as email_tasks
from emails.admin import EmailSuppressionAdmin
from emails.models import (
    EmailEvent,
    EmailSuppression,
    EmailSuppressionRemoval,
)
from emails.status import Status
from tests.integration.emails.conftest import STORE_INBOX
from tests.utils.concurrency import lock_held_elsewhere
from tests.utils.store_inboxes import (
    SHOPPER,
    TEAM,
    alert_log,
    hold_now,
    provider_event,
    suppressed_row,
    unknown_hold,
)

pytestmark = pytest.mark.django_db


class TestSuppressionRemoved:
    def _removed(self, address: str, at: str) -> dict:
        return {
            "type": "suppression.removed",
            "created_at": at,
            "data": {
                "id": "e169aa45-1ecf-4183-9955-b1499d5701d3",
                "email": address,
                "origin": "bounce",
                "source_id": None,
                "created_at": "2026-11-15T08:12:45.120Z",
            },
        }

    def _apply(self, payload: dict) -> bool:
        """What the receiver and the task do: ``False`` when dropped."""
        removal = events.removal_of(payload)
        if removal is None:
            return False
        email_tasks.apply_suppression_removal.run(*removal)
        return True

    def test_a_removal_at_resend_clears_our_row(self):
        row = suppressed_row()
        later = (row.held_since + timedelta(seconds=1)).isoformat()

        assert self._apply(self._removed(STORE_INBOX, later)) is True

        assert not EmailSuppression.objects.exists()

    def test_a_row_written_after_the_removal_is_kept(self):
        """The address bounced again after Resend let it go (a store's own
        test): a late delivery of the removal must not undo it."""
        row = suppressed_row()
        earlier = (row.held_since - timedelta(seconds=1)).isoformat()

        assert self._apply(self._removed(STORE_INBOX, earlier)) is True

        assert EmailSuppression.objects.filter(pk=row.pk).exists()

    def test_another_address_is_untouched(self):
        row = suppressed_row()
        later = (row.held_since + timedelta(seconds=1)).isoformat()

        self._apply(self._removed(SHOPPER, later))

        assert EmailSuppression.objects.filter(pk=row.pk).exists()

    @pytest.mark.parametrize(
        "team",
        [EmailSuppression.Team.OWN, EmailSuppression.Team.NONE],
        ids=["another-team", "no-provider"],
    )
    def test_only_the_endpoints_teams_holds_are_lifted(self, team):
        """This suite runs in ``public``: the removal came through the
        platform's endpoint, so a store's own team's hold, or one no
        provider holds, is not its to lift."""
        row = suppressed_row(team=team)
        later = (row.held_since + timedelta(seconds=1)).isoformat()

        assert self._apply(self._removed(STORE_INBOX, later)) is True

        assert EmailSuppression.objects.filter(pk=row.pk).exists()

    @pytest.mark.parametrize(
        "team",
        [EmailSuppression.Team.PLATFORM, EmailSuppression.Team.OWN],
        ids=["platform", "own"],
    )
    def test_either_teams_removal_lifts_a_hold_of_unknown_team(self, team):
        """It came from the provider before holds had teams, so a removal
        there by either team is the best evidence there is; a team that
        still holds the address reports it again on the next send."""
        row = unknown_hold()
        later = (row.created_at + timedelta(seconds=1)).isoformat()

        with mock.patch.object(events, "endpoint_team", return_value=team):
            assert self._apply(self._removed(STORE_INBOX, later)) is True

        assert not EmailSuppression.objects.exists()

    def test_a_removal_older_than_a_hold_of_unknown_team_leaves_it(self):
        row = unknown_hold()
        earlier = (row.created_at - timedelta(seconds=1)).isoformat()

        assert self._apply(self._removed(STORE_INBOX, earlier)) is True

        assert list(EmailSuppression.objects.values_list("pk", flat=True)) == [
            row.pk
        ]

    def test_an_event_older_than_the_removal_does_not_suppress_again(self):
        """A bounce delivered late, after Resend let the address go: its
        hold is gone, so it must not write one here."""
        removed_at = timezone.now()
        self._apply(self._removed(STORE_INBOX, removed_at.isoformat()))
        log = alert_log()
        bounce = {
            "reason": suppression.Reason.HARD_BOUNCE,
            "scope": suppression.Scope.ALL,
            "team": TEAM,
        }

        suppression.suppress(
            log, occurred_at=removed_at - timedelta(seconds=1), **bounce
        )
        assert not EmailSuppression.objects.exists()

        after = removed_at + timedelta(seconds=1)
        suppression.suppress(log, occurred_at=after, **bounce)
        row = EmailSuppression.objects.get()
        assert (row.team, row.scope, row.held_since) == (
            TEAM,
            suppression.Scope.ALL,
            after,
        )

    @pytest.mark.parametrize(
        "removals", [(3, 1), (1, 3)], ids=["later-first", "earlier-first"]
    )
    def test_the_later_of_two_removals_is_kept(self, removals):
        """Two removals of the address delivered in either order: the later
        one is kept, so an event from between the two writes nothing."""
        start = timezone.now()
        for second in removals:
            self._apply(
                self._removed(
                    STORE_INBOX, (start + timedelta(seconds=second)).isoformat()
                )
            )

        suppression.suppress(
            alert_log(),
            reason=suppression.Reason.HARD_BOUNCE,
            scope=suppression.Scope.ALL,
            team=TEAM,
            occurred_at=start + timedelta(seconds=2),
        )

        assert not EmailSuppression.objects.exists()
        assert list(
            EmailSuppressionRemoval.objects.values_list(
                "address_hash", "team", "removed_at"
            )
        ) == [
            (
                optout.address_hash(STORE_INBOX),
                TEAM,
                start + timedelta(seconds=3),
            )
        ]

    def test_a_newer_event_keeps_the_hold_from_a_delayed_removal(self):
        """Bounced, removed at Resend, bounced again; the removal arrives
        after the second bounce. The second hold is Resend's now."""
        row = suppressed_row()
        bounced_again = row.held_since + timedelta(seconds=2)
        suppression.suppress(
            alert_log(),
            reason=suppression.Reason.HARD_BOUNCE,
            scope=suppression.Scope.ALL,
            team=TEAM,
            occurred_at=bounced_again,
        )
        in_between = (row.held_since + timedelta(seconds=1)).isoformat()

        self._apply(self._removed(STORE_INBOX, in_between))

        row.refresh_from_db()
        assert (row.team, row.held_since) == (TEAM, bounced_again)

    def test_an_older_event_leaves_the_hold_as_it_is(self):
        row = suppressed_row()
        held = (row.reason, row.held_since)

        suppression.suppress(
            alert_log(),
            reason=suppression.Reason.HARD_BOUNCE,
            scope=suppression.Scope.ALL,
            team=TEAM,
            occurred_at=row.held_since - timedelta(seconds=1),
        )

        row.refresh_from_db()
        assert (row.reason, row.held_since) == held
        assert EmailSuppression.objects.count() == 1

    def test_another_teams_hold_outlives_this_teams_removal(self):
        """The store's own team bounced the address; later, sending through
        the platform's team, it complained. The platform's removal lifts
        the complaint only: the bounce is the other team's to lift."""
        own = suppressed_row(team=EmailSuppression.Team.OWN)
        complained = own.held_since + timedelta(seconds=1)
        suppression.suppress(
            alert_log(),
            reason=suppression.Reason.COMPLAINT,
            scope=suppression.Scope.MARKETING,
            team=TEAM,
            occurred_at=complained,
        )
        assert self._holds() == [
            (EmailSuppression.Team.OWN, suppression.Scope.ALL),
            (TEAM, suppression.Scope.MARKETING),
        ]

        removed_at = complained + timedelta(seconds=1)
        self._apply(self._removed(STORE_INBOX, removed_at.isoformat()))

        assert self._holds() == [
            (EmailSuppression.Team.OWN, suppression.Scope.ALL)
        ]

    @pytest.mark.parametrize(
        "order",
        [
            ("complaint", "removal", "bounce"),
            ("complaint", "bounce", "removal"),
            ("bounce", "removal", "complaint"),
            ("removal", "bounce", "complaint"),
        ],
        ids="-".join,
    )
    def test_a_complaint_removed_before_a_bounce(self, order):
        """Complained at T1, removed at Resend at T2, bounced at T3, the
        three delivered in any order: only the bounce holds the address,
        for every email."""
        self._replay(order, complaint=1, removal=2, bounce=3)

        assert self._holds() == [(TEAM, suppression.Scope.ALL)]

    @pytest.mark.parametrize(
        "order",
        [
            ("bounce", "complaint", "removal"),
            ("complaint", "bounce", "removal"),
            ("removal", "complaint", "bounce"),
        ],
        ids="-".join,
    )
    def test_a_bounce_removed_before_a_complaint(self, order):
        """Bounced at T1, removed at T2, complained at T3: only the
        complaint holds the address, for marketing only, however late the
        removal arrives."""
        self._replay(order, bounce=1, removal=2, complaint=3)

        assert self._holds() == [(TEAM, suppression.Scope.MARKETING)]

    def _replay(self, order, **seconds) -> None:
        start = timezone.now()
        at = {name: start + timedelta(seconds=s) for name, s in seconds.items()}
        log = alert_log()
        for step in order:
            if step == "removal":
                self._apply(self._removed(STORE_INBOX, at[step].isoformat()))
                continue
            reason, scope = {
                "bounce": (
                    suppression.Reason.HARD_BOUNCE,
                    suppression.Scope.ALL,
                ),
                "complaint": (
                    suppression.Reason.COMPLAINT,
                    suppression.Scope.MARKETING,
                ),
            }[step]
            suppression.suppress(
                log, reason=reason, scope=scope, team=TEAM, occurred_at=at[step]
            )

    def _holds(self) -> list[tuple[str, str]]:
        return list(
            EmailSuppression.objects.order_by("created_at", "pk").values_list(
                "team", "scope"
            )
        )

    @pytest.mark.parametrize(
        "payload",
        [
            {"type": "suppression.removed", "created_at": "2026-11-17T19:32Z"},
            {
                "type": "suppression.removed",
                "data": {"email": STORE_INBOX},
            },
            {
                "type": "suppression.removed",
                "created_at": "2026-11-17T19:32Z",
                "data": [{"email": STORE_INBOX}],
            },
            {
                "type": "suppression.removed",
                "created_at": "2026-02-31T12:00:00Z",
                "data": {"email": STORE_INBOX},
            },
            {
                "type": "suppression.removed",
                "created_at": "2026-11-17T19:32:00",
                "data": {"email": STORE_INBOX},
            },
        ],
        ids=[
            "no-address",
            "no-time",
            "data-not-an-object",
            "impossible-time",
            "time-without-a-zone",
        ],
    )
    def test_an_event_without_an_address_or_a_time_is_dropped(self, payload):
        row = suppressed_row()

        assert self._apply(payload) is False

        assert EmailSuppression.objects.filter(pk=row.pk).exists()


class TestAHoldOfUnknownTeam:
    """A hold written before holds had teams (``""``): the next event of a
    team about the address of the same scope makes it that team's hold, so
    that team's removal lifts it; before that, a removal by either team
    lifts it (``TestSuppressionRemoved``). An event of another scope writes
    a hold of its own."""

    def _suppress(self, scope, team, occurred_at):
        log = alert_log()
        suppression.suppress(
            log,
            reason=(
                suppression.Reason.HARD_BOUNCE
                if scope == suppression.Scope.ALL
                else suppression.Reason.COMPLAINT
            ),
            scope=scope,
            team=team,
            occurred_at=occurred_at,
        )
        return log

    def _holds(self) -> list[tuple]:
        return list(
            EmailSuppression.objects.order_by("pk").values_list(
                "team", "scope", "held_since"
            )
        )

    @pytest.mark.parametrize(
        ("held", "event"),
        [
            (suppression.Scope.ALL, suppression.Scope.ALL),
            (suppression.Scope.MARKETING, suppression.Scope.MARKETING),
        ],
        ids=["all-by-all", "marketing-by-marketing"],
    )
    def test_it_becomes_the_hold_of_a_team_whose_event_is_of_its_scope(
        self, held, event
    ):
        row = unknown_hold(held)
        at = timezone.now()

        log = self._suppress(event, TEAM, at)

        assert list(
            EmailSuppression.objects.values_list(
                "pk", "scope", "reason", "team", "held_since", "source_log"
            )
        ) == [
            (
                row.pk,
                event,
                (
                    suppression.Reason.HARD_BOUNCE
                    if event == suppression.Scope.ALL
                    else suppression.Reason.COMPLAINT
                ),
                TEAM,
                at,
                log.pk,
            )
        ]

    def test_an_event_for_every_email_leaves_a_marketing_one(self):
        """The address's alerts stop now, not when the marketing hold was
        written: the hold for every email is a row of its own, dated from
        now."""
        unknown_hold(suppression.Scope.MARKETING)
        at = timezone.now()

        self._suppress(suppression.Scope.ALL, TEAM, at)

        assert self._holds() == [
            ("", suppression.Scope.MARKETING, None),
            (TEAM, suppression.Scope.ALL, at),
        ]

    def test_a_marketing_event_leaves_one_for_every_email(self):
        """A complaint says nothing about every email: it writes its own."""
        unknown_hold(suppression.Scope.ALL)
        at = timezone.now()

        self._suppress(suppression.Scope.MARKETING, TEAM, at)

        assert self._holds() == [
            ("", suppression.Scope.ALL, None),
            (TEAM, suppression.Scope.MARKETING, at),
        ]

    def test_another_teams_hold_is_not_taken(self):
        row = suppressed_row()
        at = row.held_since + timedelta(seconds=1)

        self._suppress(suppression.Scope.ALL, EmailSuppression.Team.OWN, at)

        assert self._holds() == [
            (TEAM, suppression.Scope.ALL, row.held_since),
            (EmailSuppression.Team.OWN, suppression.Scope.ALL, at),
        ]

    def test_a_hold_of_no_provider_is_not_taken(self):
        """The mail server's refusal is the platform's alone: the
        provider's event writes its own hold, and the provider's removal
        leaves the platform's."""
        row = suppressed_row(team=EmailSuppression.Team.NONE)
        at = row.held_since + timedelta(seconds=1)

        self._suppress(suppression.Scope.ALL, TEAM, at)

        assert self._holds() == [
            (EmailSuppression.Team.NONE, suppression.Scope.ALL, row.held_since),
            (TEAM, suppression.Scope.ALL, at),
        ]

    def test_the_teams_removal_lifts_it_once_taken(self):
        row = unknown_hold(suppression.Scope.ALL)
        at = timezone.now()
        self._suppress(suppression.Scope.ALL, TEAM, at)

        events.removed(row.address_hash, at + timedelta(seconds=1))

        assert not EmailSuppression.objects.exists()

    def test_a_hold_is_never_written_without_a_team(self):
        with pytest.raises(ValueError):
            self._suppress(suppression.Scope.ALL, "", timezone.now())

        assert not EmailSuppression.objects.exists()


class TestOneWriterOfAnAddressAtATime:
    """Each writer of an address's suppressions takes its lock: while
    another session holds it, each waits (here until its 200 ms run out)
    and writes nothing."""

    def _lock(self) -> str:
        return f"emails:suppression:{optout.address_hash(STORE_INBOX)}"

    @pytest.mark.django_db(transaction=True)
    def test_an_event_waits(self):
        log = alert_log()

        with lock_held_elsewhere(self._lock()), pytest.raises(LockWaitRanOut):
            suppression.suppress(
                log,
                reason=suppression.Reason.HARD_BOUNCE,
                scope=suppression.Scope.ALL,
                **hold_now(),
            )

        assert not EmailSuppression.objects.exists()

    @pytest.mark.django_db(transaction=True)
    def test_an_event_that_waits_too_long_is_applied_by_its_retry(self):
        """The event's record and its effects commit together: a lock wait
        that runs out leaves neither, so the task's retry (it retries a
        transient database error) applies the event in full instead of
        finding it recorded and doing nothing."""
        log = alert_log()
        payload = events.queued_form(
            provider_event(
                log,
                "email.bounced",
                get_public_schema_name(),
                bounce={"type": events.PERMANENT, "subType": "General"},
            )
        )
        assert issubclass(
            LockWaitRanOut, email_tasks.process_provider_event.autoretry_for
        )

        with lock_held_elsewhere(self._lock()), pytest.raises(LockWaitRanOut):
            email_tasks.process_provider_event.run("msg_wait", payload)

        log.refresh_from_db()
        assert log.status == Status.SENT
        assert not EmailEvent.objects.exists()
        assert not EmailSuppression.objects.exists()

        assert email_tasks.process_provider_event.run("msg_wait", payload)

        log.refresh_from_db()
        assert log.status == Status.BOUNCED
        assert list(
            EmailEvent.objects.values_list("provider_event_id", flat=True)
        ) == ["msg_wait"]
        assert list(
            EmailSuppression.objects.values_list("team", "scope", "reason")
        ) == [(TEAM, suppression.Scope.ALL, suppression.Reason.HARD_BOUNCE)]

    @pytest.mark.django_db(transaction=True)
    def test_a_removal_waits(self):
        row = suppressed_row()

        with lock_held_elsewhere(self._lock()), pytest.raises(LockWaitRanOut):
            events.removed(
                row.address_hash, row.held_since + timedelta(seconds=1)
            )

        assert EmailSuppression.objects.filter(pk=row.pk).exists()
        assert not EmailSuppressionRemoval.objects.exists()

    @pytest.mark.django_db(transaction=True)
    def test_an_admin_deletion_waits(self):
        row = suppressed_row()

        with lock_held_elsewhere(self._lock()), pytest.raises(LockWaitRanOut):
            _admin().delete_model(RequestFactory().post("/"), row)

        assert EmailSuppression.objects.filter(pk=row.pk).exists()

    @pytest.mark.django_db(transaction=True)
    def test_a_bulk_deletion_waits(self):
        suppressed_row(SHOPPER)
        suppressed_row()

        with lock_held_elsewhere(self._lock()), pytest.raises(LockWaitRanOut):
            _admin().delete_queryset(
                RequestFactory().post("/"), EmailSuppression.objects.all()
            )

        assert EmailSuppression.objects.count() == 2

    def test_a_bulk_deletion_deletes_only_the_addresses_it_locked(self):
        """A row of another address, written while the deletion takes its
        locks, is not deleted without its lock."""
        suppressed_row()
        written = []
        take = suppression.lock

        def write_then_lock(key):
            if not written:
                written.append(suppressed_row(SHOPPER).pk)
            return take(key)

        with mock.patch.object(
            suppression, "lock", side_effect=write_then_lock
        ):
            _admin().delete_queryset(
                RequestFactory().post("/"), EmailSuppression.objects.all()
            )

        assert list(EmailSuppression.objects.values_list("pk", flat=True)) == (
            written
        )

    def test_a_bulk_deletion_locks_in_hash_order(self):
        """Every bulk deletion takes the same locks in the same order, so
        two of them never hold one each while waiting on the other's."""
        addresses = sorted(
            [SHOPPER, STORE_INBOX, "third@example.test"],
            key=optout.address_hash,
            reverse=True,
        )
        for address in addresses:
            suppressed_row(address)
            suppressed_row(address, team=EmailSuppression.Team.OWN)

        with mock.patch.object(
            suppression, "lock", wraps=suppression.lock
        ) as lock:
            _admin().delete_queryset(
                RequestFactory().post("/"), EmailSuppression.objects.all()
            )

        assert [each.args for each in lock.call_args_list] == [
            (key,) for key in sorted(map(optout.address_hash, addresses))
        ]
        assert not EmailSuppression.objects.exists()


def _admin() -> EmailSuppressionAdmin:
    model_admin = admin.site._registry[EmailSuppression]
    assert isinstance(model_admin, EmailSuppressionAdmin)
    return model_admin
