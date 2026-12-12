"""The agent app's rows: the order events kept until the agent gateway
has them (``docs/agent-order-events.md``) and the changes staff members'
AI apps made through actions (``docs/agent-actions.md``).
"""

from __future__ import annotations

import uuid

from django.db import models
from django.utils import timezone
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
    """One write a staff member's AI app made through an action.

    The record behind the store's list of AI changes: who, through which
    AI app, which action, what it changed and the ids its input named.
    Never the input's text: an action declares which of its fields hold
    ids (``agent.actions.registry.Action.audit_fields``) and only those
    are kept. Written in the transaction of the change, so a row exists
    exactly when its change committed. Read ``docs/agent-actions.md``.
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
        help_text=_("The model of the object the change made or changed."),
    )
    target_id = models.CharField(_("Target id"), max_length=64)
    input_ids = models.JSONField(
        _("Input ids"),
        default=dict,
        help_text=_("The ids the action's input named, by field."),
    )
    created_at = models.DateTimeField(_("Created at"), default=timezone.now)

    class Meta(TypedModelMeta):
        verbose_name = _("AI app change")
        verbose_name_plural = _("AI app changes")
        ordering = ("-created_at",)
        indexes = [
            models.Index(fields=("-created_at",), name="agent_change_time_ix"),
            models.Index(fields=("staff_id",), name="agent_change_staff_ix"),
        ]

    def __str__(self) -> str:
        return (
            f"{self.action} {self.target_type}:{self.target_id} [{self.state}]"
        )
