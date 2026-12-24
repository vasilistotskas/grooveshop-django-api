from __future__ import annotations

import json
from collections.abc import Iterator, Mapping
from typing import Any
from uuid import UUID

from django import urls
from django.contrib import admin, messages
from django.contrib.admin.options import IncorrectLookupParameters
from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.serializers.json import DjangoJSONEncoder
from django.db import IntegrityError, transaction
from django.db.models import Q, QuerySet
from django.http import HttpRequest, HttpResponse, HttpResponseNotAllowed
from django.utils import timezone
from django.utils.html import format_html, format_html_join
from django.utils.translation import gettext_lazy as _
from rest_framework.exceptions import APIException
from rest_framework.fields import ListField
from rest_framework.relations import PrimaryKeyRelatedField
from rest_framework.serializers import Serializer
from unfold.contrib.filters.admin import DropdownFilter, RangeDateTimeFilter
from unfold.dataclasses import ActionDialog
from unfold.decorators import action, display
from unfold.enums import ActionVariant

from admin.base import BaseModelAdmin
from admin.mixins import IsSuperuserOnlyModelAdmin
from admin.responses import hx_redirect
from agent.actions import proposals
from agent.actions.areas import REGISTRY
from agent.actions.registry import Action
from agent.enum import ChangeState
from agent.models import AgentChange, AgentOrderEvent
from agent.outbox import retry_now
from tenant.staff_actors import UnknownActor, resolve_staff


@admin.register(AgentOrderEvent)
class AgentOrderEventAdmin(IsSuperuserOnlyModelAdmin, BaseModelAdmin):
    """The order events owed to the agent gateway, read-only; a failed or
    waiting one can be sent again now."""

    list_display = (
        "id",
        "order",
        "event_type",
        "status",
        "attempts",
        "occurred_at",
        "next_attempt_at",
        "finished_at",
        "last_error",
    )
    list_filter = ("status", "event_type", "occurred_at")
    search_fields = ("=order__id", "=order__uuid")
    date_hierarchy = "occurred_at"
    list_select_related = ("order",)
    readonly_fields = (
        "id",
        "order",
        "event_type",
        "occurred_at",
        "status",
        "attempts",
        "next_attempt_at",
        "last_attempt_at",
        "finished_at",
        "last_error",
    )
    actions = ("retry_events",)

    def has_add_permission(self, request: HttpRequest) -> bool:
        return False

    def has_delete_permission(self, request: HttpRequest, obj=None) -> bool:
        return False

    @action(
        description=_("Send again now"), permissions=["change"], icon="replay"
    )
    def retry_events(
        self, request: HttpRequest, queryset: QuerySet[AgentOrderEvent]
    ) -> None:
        queued = retry_now(queryset)
        self.message_user(
            request,
            _(
                "%(count)d events queued; delivered events and events of "
                "deleted orders are not sent again."
            )
            % {"count": queued},
            messages.SUCCESS,
        )


def _actor_label(actor: Any) -> str:
    """A staff member as the admin names them, or a dash for none or for
    an account that no longer exists."""
    if actor is None or isinstance(actor, UnknownActor):
        return "—"
    return actor.get_full_name() or str(actor)


class StaffMemberFilter(DropdownFilter):
    """The AI changes made for one store user, from the staff ids the rows
    hold (public-schema accounts, so a plain id match, not a relation)."""

    title = _("Store user")
    parameter_name = "staff"

    def lookups(self, request, model_admin):
        # Without the model's ordering, which DISTINCT would otherwise
        # take in and list a person once per change.
        ids = list(
            AgentChange.objects.order_by()
            .values_list("staff_id", flat=True)
            .distinct()
        )
        people = resolve_staff(ids)
        # An account deleted since keeps its changes in the list, so it
        # stays a choice, named by its id.
        return sorted(
            (
                (
                    pk,
                    _actor_label(people[pk])
                    if pk in people
                    else _("Deleted staff account (%(id)s)") % {"id": pk},
                )
                for pk in ids
                if pk is not None
            ),
            key=lambda choice: str(choice[1]).casefold(),
        )

    def queryset(self, request, queryset):
        value = self.value()
        if not value:
            return queryset
        try:
            pk = int(value)
        except ValueError as error:
            # The changelist answers its own "?e=1" page, as for any lookup
            # value its fields refuse.
            raise IncorrectLookupParameters(error) from error
        return queryset.filter(staff_id=pk)


class AgentClientFilter(DropdownFilter):
    """The AI changes one AI app made, matched on its OAuth client id (the
    name is the app's own choice)."""

    title = _("AI app")
    parameter_name = "agent_client"

    def lookups(self, request, model_admin):
        """One choice per client id, named as the app last named itself,
        with the id, which tells apart two apps of the same name."""
        latest = (
            AgentChange.objects.order_by("agent_client_id", "-created_at")
            .distinct("agent_client_id")
            .values_list("agent_client_id", "agent_client")
        )
        return sorted(
            (
                (client_id, f"{name} ({client_id})")
                for client_id, name in latest
            ),
            key=lambda choice: choice[1].casefold(),
        )

    def queryset(self, request, queryset):
        value = self.value()
        if not value:
            return queryset
        return queryset.filter(agent_client_id=value)


class StateFilter(DropdownFilter):
    """The changes in a state as the list shows it: a proposal past its
    time is expired before the sweep has marked it, so it is under
    Expired and not under Proposed."""

    title = _("State")
    parameter_name = "state"

    def lookups(self, request, model_admin):
        return ChangeState.choices

    def queryset(self, request, queryset):
        value = self.value()
        if not value:
            return queryset
        now = timezone.now()
        overdue = Q(state=ChangeState.PROPOSED, expires_at__lte=now)
        if value == ChangeState.PROPOSED:
            return queryset.filter(state=ChangeState.PROPOSED).exclude(overdue)
        if value == ChangeState.EXPIRED:
            return queryset.filter(Q(state=ChangeState.EXPIRED) | overdue)
        return queryset.filter(state=value)


_NOTHING = "—"


def _as_text(value: Any) -> str:
    """A proposed or current value as the page shows it."""
    if isinstance(value, str):
        return value
    # Greek as letters, not as \u escapes: a person reads it here.
    return json.dumps(
        value, cls=DjangoJSONEncoder, sort_keys=True, ensure_ascii=False
    )


def _relation(field: Any) -> PrimaryKeyRelatedField | None:
    """The relation *field* holds one or a list of, if it holds any."""
    if isinstance(field, ListField):
        field = field.child
    return field if isinstance(field, PrimaryKeyRelatedField) else None


def _proposed_text(field: Any, stored: Any, validated: Any) -> str:
    """A related object by its name and id, a list of them by theirs; any
    other value as the proposal stored it."""
    if _relation(field) is None or validated is None:
        return _as_text(stored)
    if isinstance(field, ListField):
        return ", ".join(_named(item) for item in validated)
    return _named(validated)


def _current_text(field: Any, value: Any) -> str:
    """A value the change would overwrite. An integer of a relation is an
    id, named as the proposed one is; any other value is shown as it is."""
    relation = _relation(field)
    ids = value if isinstance(value, list) else [value]
    if value is None or not ids:
        return _NOTHING
    if relation is None or not all(isinstance(pk, int) for pk in ids):
        return _as_text(value)
    # Not the field's own queryset: what is there now may be something the
    # input would no longer accept (a tag switched off since).
    model = relation.get_queryset().model
    found = model._default_manager.in_bulk(ids)
    return ", ".join(
        _named(found[pk]) if pk in found else str(pk) for pk in ids
    )


def _named(obj: Any) -> str:
    """A related object by its name and its id: two products can share a
    name."""
    return f"{obj} ({obj.pk})"


def _rows(
    fields: Any,
    proposed: dict[str, Any],
    validated: dict[str, Any],
    now: Mapping[str, Any],
    under: str = "",
) -> Iterator[tuple[str, str, str]]:
    """One row per value: a nested input (the texts of each language) is
    shown field by field, not as one blob."""
    for name, field in fields.items():
        if name not in proposed:
            continue
        label = f"{under}{field.label or name}"
        if isinstance(field, Serializer):
            yield from _rows(
                field.fields,
                proposed[name],
                validated.get(name, {}),
                now.get(name, {}),
                f"{label} / ",
            )
            continue
        yield (
            label,
            _proposed_text(field, proposed[name], validated.get(name)),
            _current_text(field, now[name]) if name in now else _NOTHING,
        )


def proposal_rows(
    action_: Action, proposed: dict[str, Any]
) -> list[tuple[str, str, str]]:
    """What a proposal asks for, value by value: its label, the proposed
    value, and the value now where the action's ``current_state`` names
    one under the same name.

    The stored input is validated, as applying it would, to name related
    objects; an input that no longer validates, or an action that no longer
    applies to its target (``current_state`` refuses), is shown without
    current values (approving it is refused). ``current_state`` locks the
    rows it reads, so it is read in a transaction of its own.
    """
    serializer = action_.input_serializer(data=proposed)
    valid = serializer.is_valid()
    validated = serializer.validated_data if valid else {}
    now: Mapping[str, Any] = {}
    if valid and action_.current_state is not None:
        try:
            with transaction.atomic():
                now = action_.current_state(validated)
        except APIException:
            now = {}
    return list(_rows(serializer.fields, proposed, validated, now))


#: What a person is told when the change broke a database constraint:
#: never the database's own text.
_CONFLICT = _(
    "It conflicts with data the store already holds. Ask for it again."
)


def _reason(
    error: APIException | DjangoValidationError | IntegrityError,
) -> str:
    """What to tell a person whose approval was refused: the API error's
    detail, a model check's own messages, or that it broke a constraint."""
    if isinstance(error, IntegrityError):
        return str(_CONFLICT)
    if isinstance(error, DjangoValidationError):
        return " ".join(error.messages)
    detail = error.detail
    return str(detail) if isinstance(detail, str) else str(error.default_detail)


#: What the page of an AI change shows, in order.
CHANGE_FIELDS: tuple[str, ...] = (
    "action_title",
    "tier",
    "state_shown",
    "staff_member",
    "agent_client",
    "agent_client_id",
    "proposed_input",
    "input_ids",
    "target",
    "expires_at",
    "decided_by_member",
    "ended_at",
    "created_at",
)


@admin.register(AgentChange)
class AgentChangeAdmin(BaseModelAdmin):
    """What the team's AI apps changed or asked to change, read-only. A
    proposal waits here to be approved or declined by a person who may
    make that change themselves; a proposal that is not decided in time
    expires."""

    list_display = (
        "created_at",
        "action_title",
        "tier_label",
        "state_label",
        "staff_member",
        "agent_client",
        "target",
        "expires_at",
    )
    list_filter = (
        StateFilter,
        "tier",
        StaffMemberFilter,
        AgentClientFilter,
        ("created_at", RangeDateTimeFilter),
    )
    search_fields = ("action", "agent_client", "=target_id")
    date_hierarchy = "created_at"
    ordering = ("-created_at",)
    list_per_page = 50
    actions_detail = ["approve", "decline"]
    staff_actor_fields = ("staff", "decided_by")
    fields = CHANGE_FIELDS
    readonly_fields = CHANGE_FIELDS

    def changeform_view(
        self, request, object_id=None, form_url="", extra_context=None
    ):
        """The page of a change only shows it. A change is decided by its
        actions, which lock the row; a saved form would write back the
        values it was opened with, over whatever happened since."""
        if request.method == "POST":
            return HttpResponseNotAllowed(["GET"])
        return super().changeform_view(
            request,
            object_id,
            form_url,
            {
                **(extra_context or {}),
                "show_save": False,
                "show_save_and_continue": False,
                "show_save_and_add_another": False,
            },
        )

    def get_fields(self, request: HttpRequest, obj=None) -> tuple[str, ...]:
        """What a waiting proposal asks for is shown only to who may make
        that change, and only while it can still be decided: the list is
        the whole team's, and a proposed value (a cost price) is not. Past
        its time nobody reads it, swept or not."""
        if obj is not None and not self._may_read_input(request, obj):
            return tuple(f for f in CHANGE_FIELDS if f != "proposed_input")
        return CHANGE_FIELDS

    def _may_read_input(self, request: HttpRequest, obj: AgentChange) -> bool:
        state, _ended = obj.effective_status
        action_ = self._action_of(obj)
        return (
            state == ChangeState.PROPOSED
            and action_ is not None
            and request.user.has_perm(action_.permission)
        )

    def has_add_permission(self, request: HttpRequest) -> bool:
        return False

    def has_delete_permission(self, request: HttpRequest, obj=None) -> bool:
        return False

    @staticmethod
    def _action_of(change: AgentChange) -> Action | None:
        return REGISTRY.get(change.action)

    @display(description=_("Action"), ordering="action")
    def action_title(self, obj: AgentChange) -> str:
        action_ = self._action_of(obj)
        return str(action_.title) if action_ else obj.action

    @display(
        description=_("Tier"),
        ordering="tier",
        label={"a": "info", "b": "warning", "c": "danger"},
    )
    def tier_label(self, obj: AgentChange):
        return obj.tier, obj.get_tier_display()

    @display(
        description=_("State"),
        ordering="state",
        label={
            ChangeState.PROPOSED: "warning",
            ChangeState.APPLIED: "success",
            ChangeState.DECLINED: "danger",
            ChangeState.EXPIRED: "info",
        },
    )
    def state_label(self, obj: AgentChange):
        """The state a person should see: a proposal past its time is
        expired before the sweep has marked it."""
        state, _ended = obj.effective_status
        return state, ChangeState(state).label

    @display(description=_("State"))
    def state_shown(self, obj: AgentChange) -> str:
        """``state_label`` as text, for the page of a change, where a
        label is not drawn."""
        state, _ended = obj.effective_status
        return str(ChangeState(state).label)

    @display(description=_("Decided at"))
    def ended_at(self, obj: AgentChange):
        """When it was decided, or when it expired, swept or not."""
        _state, ended = obj.effective_status
        return ended if ended is not None else _NOTHING

    @display(description=_("Store user"))
    def staff_member(self, obj: AgentChange) -> str:
        return _actor_label(obj.staff)

    @display(description=_("Decided by"))
    def decided_by_member(self, obj: AgentChange) -> str:
        return _actor_label(obj.decided_by)

    @display(description=_("Target"))
    def target(self, obj: AgentChange) -> str:
        if not obj.target_type:
            return "—"
        return f"{obj.target_type} {obj.target_id}"

    @display(description=_("Proposed input"))
    def proposed_input(self, obj: AgentChange):
        """What a waiting proposal asks for, beside what is there now
        (``proposal_rows``). Only offered with the action's permission
        while it can be decided (``get_fields``), so a proposal whose
        action is gone, or past its time, shows none."""
        state, _ended = obj.effective_status
        action_ = self._action_of(obj)
        if (
            obj.input is None
            or action_ is None
            or state != ChangeState.PROPOSED
        ):
            return _NOTHING
        return format_html(
            "<table><thead><tr><th>{}</th><th>{}</th><th>{}</th></tr>"
            "</thead><tbody>{}</tbody></table>",
            _("Field"),
            _("Proposed"),
            _("Now"),
            format_html_join(
                "",
                "<tr><th>{}</th><td>{}</td><td>{}</td></tr>",
                proposal_rows(action_, obj.input),
            ),
        )

    def has_approve_permission(self, request, object_id=None) -> bool:
        """Offered on a waiting proposal, to someone who may make that
        change themselves: the action's own permission, read from the
        person, as for the change in its own admin."""
        change = self._waiting(object_id)
        action_ = self._action_of(change) if change else None
        return action_ is not None and request.user.has_perm(action_.permission)

    def has_decline_permission(self, request, object_id=None) -> bool:
        """The same, and also for a proposal whose action has since been
        removed, which nobody could approve."""
        change = self._waiting(object_id)
        return change is not None and proposals.may_decline(
            request.user, change
        )

    @staticmethod
    def _waiting(object_id) -> AgentChange | None:
        try:
            pk = UUID(str(object_id))
        except ValueError:
            return None
        # A proposal past its time is expired, swept or not: nothing is
        # left to decide (and the apply path refuses it all the same).
        return AgentChange.objects.filter(
            pk=pk, state=ChangeState.PROPOSED, expires_at__gt=timezone.now()
        ).first()

    @staticmethod
    def _back(object_id) -> HttpResponse:
        return hx_redirect(
            urls.reverse("admin:agent_agentchange_change", args=[object_id])
        )

    @action(
        description=_("Approve"),
        icon="check_circle",
        permissions=["change", "approve"],
        dialog=ActionDialog(
            title=_("Approve this change"),
            description=_(
                "Makes the change now, as you: the AI app asked for it and "
                "nothing has been done yet. It is refused if what it would "
                "change has changed since."
            ),
        ),
    )
    def approve(
        self, request: HttpRequest, form, object_id=None, **kwargs
    ) -> HttpResponse:
        try:
            proposals.apply(object_id, request.user)
        # A service's own refusal, a model's check or a broken constraint:
        # apply's transaction is rolled back and the proposal still waits.
        except (APIException, DjangoValidationError, IntegrityError) as error:
            self.message_user(
                request,
                _("The change was not made: %(reason)s")
                % {"reason": _reason(error)},
                messages.ERROR,
            )
        else:
            self.message_user(
                request, _("The change was made."), messages.SUCCESS
            )
        return self._back(object_id)

    @action(
        description=_("Decline"),
        icon="cancel",
        variant=ActionVariant.DANGER,
        permissions=["change", "decline"],
        dialog=ActionDialog(
            title=_("Decline this change"),
            description=_(
                "Nothing is changed. The AI app has to ask again if it "
                "should be made."
            ),
        ),
    )
    def decline(
        self, request: HttpRequest, form, object_id=None, **kwargs
    ) -> HttpResponse:
        try:
            proposals.decline(object_id, request.user)
        except APIException as error:
            self.message_user(request, _reason(error), messages.ERROR)
        else:
            self.message_user(
                request, _("The change was declined."), messages.SUCCESS
            )
        return self._back(object_id)
