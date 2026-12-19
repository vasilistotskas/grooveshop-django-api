"""Whose hold a suppression row is (django#1130): ``suppression.removed``
lifts only its own team's older holds, a late older event writes nothing,
a newer hold survives a delayed removal, and every writer of an address's
rows takes its lock."""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.utils import timezone

from core.db.locks import LockWaitRanOut
from emails import events, lift, optout, suppression
from emails import tasks as email_tasks
from emails.models import EmailSuppression, EmailSuppressionRemoval
from tests.integration.emails.conftest import STORE_INBOX
from tests.utils.concurrency import lock_held_elsewhere
from tests.utils.store_inboxes import (
    SHOPPER,
    TEAM,
    alert_log,
    hold_now,
    suppressed_row,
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
        """The address bounced again after Resend let it go (the lift's own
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
        [EmailSuppression.Team.OWN, ""],
        ids=["another-team", "ours-alone"],
    )
    def test_only_the_endpoints_teams_holds_are_lifted(self, team):
        """This suite runs in ``public``: the removal came through the
        platform's endpoint, so a store's own team's hold, or one no
        provider holds, is not its to lift."""
        row = suppressed_row(team=team)
        later = (row.held_since + timedelta(seconds=1)).isoformat()

        assert self._apply(self._removed(STORE_INBOX, later)) is True

        assert EmailSuppression.objects.filter(pk=row.pk).exists()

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
        assert (row.team, row.held_since) == (TEAM, after)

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
        held = (row.team, row.held_since)

        suppression.suppress(
            alert_log(),
            reason=suppression.Reason.PROVIDER,
            scope=suppression.Scope.ALL,
            team=EmailSuppression.Team.OWN,
            occurred_at=row.held_since - timedelta(seconds=1),
        )

        row.refresh_from_db()
        assert (row.team, row.held_since) == held

    @pytest.mark.parametrize(
        "payload",
        [
            {"type": "suppression.removed", "created_at": "2026-11-17T19:32Z"},
            {
                "type": "suppression.removed",
                "data": {"email": STORE_INBOX},
            },
        ],
        ids=["no-address", "no-time"],
    )
    def test_an_event_without_an_address_or_a_time_is_dropped(self, payload):
        row = suppressed_row()

        assert self._apply(payload) is False

        assert EmailSuppression.objects.filter(pk=row.pk).exists()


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
    def test_a_removal_waits(self):
        row = suppressed_row()

        with lock_held_elsewhere(self._lock()), pytest.raises(LockWaitRanOut):
            events.removed(
                row.address_hash, row.held_since + timedelta(seconds=1)
            )

        assert EmailSuppression.objects.filter(pk=row.pk).exists()
        assert not EmailSuppressionRemoval.objects.exists()

    @pytest.mark.django_db(transaction=True)
    def test_the_lift_waits(self, tenant, resend):
        delete, _post = resend
        row = suppressed_row()

        with lock_held_elsewhere(self._lock()), pytest.raises(LockWaitRanOut):
            lift.lift(object(), row, record=lambda rows: None)

        delete.assert_not_called()
        assert EmailSuppression.objects.filter(pk=row.pk).exists()
