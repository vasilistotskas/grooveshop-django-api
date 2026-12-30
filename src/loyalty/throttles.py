"""Per-account requests. The ledger independently limits the reward."""

from core.api.throttling import UserIdRateThrottle


class ReadingThrottle(UserIdRateThrottle):
    scope = "loyalty_read"


class ReadingBadgeThrottle(UserIdRateThrottle):
    scope = "loyalty_badge"
