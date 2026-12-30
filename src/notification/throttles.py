from core.api.throttling import UserOrIpRateThrottle


class PushThrottle(UserOrIpRateThrottle):
    """One budget per account. Sign-out can still unsubscribe during an outage."""

    scope = "push_devices"
