"""The agent app's throttles, built on ``core.api.throttling`` (its
module docstring says what each one does while Redis is unreachable)."""

from __future__ import annotations

from core.api.throttling import (
    UserOrIpRateThrottle,
)


class StaffAgentThrottle(UserOrIpRateThrottle):
    """The store-admin agent surface (``src/agent/staff_views.py``).

    Keyed by the staff member, and per store, since the cache key carries
    the schema (``tenant.cache.make_tenant_key``): one AI app's burst of
    tool calls spends that person's budget at that store, nobody else's.
    """

    scope = "agent_staff"


class StaffAgentWriteThrottle(UserOrIpRateThrottle):
    """An AI app's writes (``agent.actions.views``), on top of
    ``StaffAgentThrottle``: a tighter budget of its own, per staff member
    and store, so a looping app cannot rewrite a store at read speed."""

    scope = "agent_staff_write"
    # While Redis is unreachable no budget can be counted, and a runaway
    # app's writes are what this one exists to stop: refuse (503) rather
    # than let them through. The app can retry; the admin keeps working.
    fail_closed = True
