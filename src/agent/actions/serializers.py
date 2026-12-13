"""The bodies of the action catalogue and of an action's run
(``agent.actions.views``). An action's own input and result are free-form
objects here: each is described by its action (its ``inputSchema``), so a
new action changes no part of ``schema.yml``."""

from __future__ import annotations

from rest_framework import serializers

from agent.enum import ChangeState, Tier
from core.api.url_field import WebURLField


class StaffActionSerializer(serializers.Serializer):
    name = serializers.CharField(help_text="The MCP tool name.")
    title = serializers.CharField()
    description = serializers.CharField()
    tier = serializers.ChoiceField(choices=Tier.choices)
    scope = serializers.CharField(
        help_text="The consent scope the action needs."
    )
    destructive_hint = serializers.BooleanField(
        help_text="MCP destructiveHint: the action may change or remove what "
        "exists, not only add."
    )
    idempotent_hint = serializers.BooleanField(
        help_text="MCP idempotentHint: calling it again with the same "
        "arguments has no further effect."
    )
    read_only_hint = serializers.BooleanField(
        help_text="MCP readOnlyHint: the action only reads. It is run at "
        "agent/staff/actions/<name>/read, never at the write route."
    )
    input_schema = serializers.DictField(
        help_text="JSON Schema (2020-12) of the request body the action "
        "accepts."
    )


class StaffActionCatalogueSerializer(serializers.Serializer):
    version = serializers.CharField(
        help_text="Changes whenever any action of the store changes; the "
        "same value as actionsVersion on agent/staff/me."
    )
    actions = StaffActionSerializer(
        many=True, help_text="The actions this AI app may use now."
    )


class StaffActionResultSerializer(serializers.Serializer):
    action = serializers.CharField()
    tier = serializers.ChoiceField(choices=Tier.choices)
    state = serializers.ChoiceField(choices=ChangeState.choices)
    change = serializers.UUIDField(help_text="The record of this change.")
    result = serializers.DictField(
        help_text="The action's own output: what it made or changed."
    )


class StaffActionReadResultSerializer(serializers.Serializer):
    action = serializers.CharField()
    result = serializers.DictField(
        help_text="What the read found, in the shape its action describes."
    )


class StaffActionProposalSerializer(serializers.Serializer):
    """The answer to a tier B or C action: nothing changed yet."""

    action = serializers.CharField()
    tier = serializers.ChoiceField(choices=Tier.choices)
    state = serializers.ChoiceField(choices=ChangeState.choices)
    change = serializers.UUIDField(help_text="The proposal's id.")
    expires_at = serializers.DateTimeField(
        help_text="After this the proposal can no longer be decided."
    )
    admin_url = WebURLField(
        help_text="The page in the store's admin where the person decides it, "
        "after signing in as usual."
    )


class StaffProposalSerializer(serializers.Serializer):
    """How a proposal stands, for the AI app that made it."""

    action = serializers.CharField()
    tier = serializers.ChoiceField(choices=Tier.choices)
    state = serializers.ChoiceField(choices=ChangeState.choices)
    change = serializers.UUIDField(help_text="The proposal's id.")
    expires_at = serializers.DateTimeField(
        allow_null=True,
        help_text="After this a waiting proposal can no longer be decided.",
    )
    decided_at = serializers.DateTimeField(
        allow_null=True,
        help_text="When the person decided it, or when it expired.",
    )
    admin_url = WebURLField(
        help_text="The page in the store's admin where the person decides "
        "it, after signing in as usual."
    )
