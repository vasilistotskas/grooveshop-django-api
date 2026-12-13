"""The agent app's rows: the order events kept until the agent gateway
has them (``docs/agent-order-events.md``) and the changes staff members'
AI apps made or proposed through actions (``docs/agent-actions.md``).
"""

from __future__ import annotations

import uuid
from datetime import datetime

from django.db import models
from django.utils import timezone
from django.utils.functional import cached_property
from django.utils.translation import gettext_lazy as _
from django_stubs_ext.db.models import TypedModelMeta

from agent.enum import ChangeState, Tier
from tenant.staff_actors import StaffActor


class AgentOrderEventType(models.TextChoices):
    CREATED = "created", _("Order created")
    UPDATED = "updated", _("Order updated")


class AgentOrderEventStatus(models.TextChoices):
    PENDING = "pending", _("Pending")
    DELIVERED = "delivered", _("Delivered")
    FAILED = "failed", _("Failed")


class AgentOrderEvent(models.Model):
    """One event of an agent's order that the agent gateway must be told of.

    Written in the transaction of the change it records, so an event
    exists exactly when its change committed. Its id is the event's
    ``Webhook-Id`` and ``occurred_at`` its ``Webhook-Timestamp``: both
    are sent unchanged on every attempt, so a platform can tell a retry
    from a new event. ``agent.outbox`` delivers it.
    """

    id = models.UUIDField(
        _("Webhook ID"), primary_key=True, default=uuid.uuid7, editable=False
    )
    order = models.ForeignKey(
        "order.Order",
        on_delete=models.CASCADE,
        related_name="agent_events",
        verbose_name=_("Order"),
    )
    event_type = models.CharField(
        _("Event"), max_length=16, choices=AgentOrderEventType.choices
    )
    occurred_at = models.DateTimeField(_("Occurred at"), default=timezone.now)
    status = models.CharField(
        _("Status"),
        max_length=16,
        choices=AgentOrderEventStatus.choices,
        default=AgentOrderEventStatus.PENDING,
    )
    attempts = models.PositiveSmallIntegerField(_("Attempts"), default=0)
    next_attempt_at = models.DateTimeField(
        _("Next attempt at"), default=timezone.now
    )
    last_attempt_at = models.DateTimeField(
        _("Last attempt at"), null=True, blank=True
    )
    finished_at = models.DateTimeField(_("Finished at"), null=True, blank=True)
    last_error = models.CharField(
        _("Last error"), max_length=255, blank=True, default=""
    )
    # The attempt that holds the row: set by its claim, cleared by a manual
    # retry. Every write an attempt makes after its call names it, so an
    # attempt the retry superseded changes nothing.
    claim = models.UUIDField(_("Claim"), null=True, blank=True, editable=False)

    class Meta(TypedModelMeta):
        verbose_name = _("Agent order event")
        verbose_name_plural = _("Agent order events")
        ordering = ("-occurred_at",)
        indexes = [
            # The sweep's query: pending rows whose attempt is due.
            models.Index(
                fields=("status", "next_attempt_at"), name="agent_event_due_ix"
            ),
            # The retention sweep's query: finished rows past their days.
            models.Index(
                fields=("status", "finished_at"),
                name="agent_event_finished_ix",
            ),
            models.Index(fields=("-occurred_at",), name="agent_event_time_ix"),
        ]

    def __str__(self) -> str:
        return f"{self.event_type} {self.order_id} [{self.status}] {self.pk}"


class AgentChange(models.Model):
    """One change a staff member's AI app made, or proposed, through an
    action.

    The record behind the store's list of AI changes: who, through which
    AI app, which action, what it changed and the ids its input named. A
    tier A action is recorded ``applied`` in the transaction of its
    change, so a row exists exactly when its change committed. A tier B or
    C action is recorded ``proposed`` with its input and the digest of the
    state it would change (``agent.actions.proposals``); a person applies
    or declines it, or it expires, and that is all this row's later life.

    The input's text is kept only while the proposal waits, so a person can
    read what they confirm, and is cleared when it is decided. What stays
    is the ids an action declares (``Action.audit_fields``). Read
    ``docs/agent-actions.md``.
    """

    id = models.UUIDField(
        _("Change ID"), primary_key=True, default=uuid.uuid7, editable=False
    )
    action = models.CharField(_("Action"), max_length=64)
    tier = models.CharField(_("Tier"), max_length=1, choices=Tier.choices)
    state = models.CharField(
        _("State"), max_length=16, choices=ChangeState.choices
    )
    staff_id = models.BigIntegerField(
        _("Staff member"),
        help_text=_(
            "Id of the platform staff member the AI app acted for (public "
            "schema, not a store user)."
        ),
    )
    staff = StaffActor()
    agent_client = models.CharField(
        _("AI app"),
        max_length=100,
        help_text=_("The AI app's name when it made the change."),
    )
    agent_client_id = models.CharField(
        _("AI app id"),
        max_length=100,
        help_text=_("The id of the AI app's OAuth client."),
    )
    target_type = models.CharField(
        _("Target type"),
        max_length=100,
        blank=True,
        default="",
        help_text=_(
            "The model of the object the change made or changed. Empty "
            "until a proposal is applied."
        ),
    )
    target_id = models.CharField(
        _("Target id"), max_length=64, blank=True, default=""
    )
    input_ids = models.JSONField(
        _("Input ids"),
        default=dict,
        help_text=_("The ids the action's input named, by field."),
    )
    input = models.JSONField(
        _("Proposed input"),
        null=True,
        blank=True,
        help_text=_(
            "What the AI app asked for, kept while the proposal waits for "
            "a decision and cleared when it is decided."
        ),
    )
    expected_state = models.CharField(
        _("Expected state"),
        max_length=64,
        blank=True,
        db_default="",
        help_text=_(
            "Digest of the state the proposal would change, taken when it "
            "was made. Applying is refused once the state is another."
        ),
    )
    expires_at = models.DateTimeField(
        _("Expires at"),
        null=True,
        blank=True,
        help_text=_("After this a waiting proposal can no longer be applied."),
    )
    decided_by_id = models.BigIntegerField(
        _("Decided by"),
        null=True,
        blank=True,
        help_text=_(
            "Id of the platform staff member who applied or declined the "
            "proposal."
        ),
    )
    decided_by = StaffActor()
    decided_at = models.DateTimeField(_("Decided at"), null=True, blank=True)
    created_at = models.DateTimeField(_("Created at"), default=timezone.now)

    class Meta(TypedModelMeta):
        verbose_name = _("AI app change")
        verbose_name_plural = _("AI app changes")
        ordering = ("-created_at",)
        indexes = [
            models.Index(fields=("-created_at",), name="agent_change_time_ix"),
            models.Index(fields=("staff_id",), name="agent_change_staff_ix"),
            # The expiry sweep's query: waiting proposals past their time.
            models.Index(
                fields=("state", "expires_at"), name="agent_change_due_ix"
            ),
        ]
        constraints = [
            models.CheckConstraint(
                condition=~models.Q(state=ChangeState.PROPOSED)
                | (
                    models.Q(input__isnull=False)
                    & models.Q(expires_at__isnull=False)
                ),
                name="agent_change_proposal_complete",
            ),
            # A proposal (tier B or C) always has its expiry, decided or
            # not: the AI app reads it (``StaffProposalSerializer``).
            models.CheckConstraint(
                condition=models.Q(tier=Tier.A)
                | models.Q(expires_at__isnull=False),
                name="agent_change_proposal_expires",
            ),
        ]

    def __str__(self) -> str:
        return (
            f"{self.action} {self.target_type}:{self.target_id} [{self.state}]"
        )

    @cached_property
    def effective_status(self) -> tuple[str, datetime | None]:
        """The state a reader should see and when it ended, from one
        reading of the clock, kept for as long as this object is read (one
        response, one admin page): a waiting proposal past its time is
        expired, whether or not the sweep has marked it yet, and ended when
        its time ran out, which is also what the sweep, apply and decline
        write once they mark it. Deciding a proposal reads the clock again
        itself (``agent.actions.proposals``)."""
        if (
            self.state == ChangeState.PROPOSED
            and self.expires_at is not None
            and self.expires_at <= timezone.now()
        ):
            return ChangeState.EXPIRED, self.expires_at
        return self.state, self.decided_at
