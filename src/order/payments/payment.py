"""The registry of payment providers: which codes exist and how to reach one."""

from __future__ import annotations

from django_stubs_ext import StrOrPromise

from order.payments.provider import PaymentProvider
from order.payments.stripe_provider import StripePaymentProvider
from order.payments.viva_provider import VivaWalletPaymentProvider

# Every code a PayWay row can carry that is NOT registered — "paypal",
# "cash", "" — fails fast instead of reaching a half-built charge path.
_PROVIDERS: dict[str, type[PaymentProvider]] = {
    cls.code: cls for cls in (StripePaymentProvider, VivaWalletPaymentProvider)
}


def get_payment_provider_class(
    provider_name: str,
) -> type[PaymentProvider] | None:
    """Look a provider up WITHOUT constructing it.

    Capability gates run for tenants that may hold no credentials, and
    every constructor raises ``ImproperlyConfigured`` in that case — so
    a gate that instantiated would reject the tenant with a 500 instead
    of the 400 it means. Returns None for an unknown or empty code so
    callers can answer "no such capability" rather than branch on an
    exception.
    """
    return _PROVIDERS.get((provider_name or "").lower())


def provider_supports(provider_name: str, capability: str) -> bool:
    """True when the named provider declares ``capability``.

    Unknown provider, or a code the registry does not carry, answers
    False — every caller is a gate, and an unknown PSP must fail closed
    rather than be assumed capable.
    """
    provider_class = get_payment_provider_class(provider_name)
    return bool(provider_class and getattr(provider_class, capability, False))


def payment_provider_label(provider_name: str) -> StrOrPromise | None:
    """The PSP's display name, or None for a code no provider registers
    (an offline method such as cash on delivery). Never instantiates."""
    provider_class = get_payment_provider_class(provider_name)
    return provider_class.display_name if provider_class else None


def registered_provider_codes() -> frozenset[str]:
    """Every provider code this deployment can actually charge through.

    The one place that knows. Callers that used to carry their own
    ``{"stripe", "viva_wallet"}`` literal ask here instead.
    """
    return frozenset(_PROVIDERS)


def registered_provider_classes() -> tuple[type[PaymentProvider], ...]:
    """Every registered provider, unconstructed."""
    return tuple(_PROVIDERS.values())


def get_payment_provider(provider_name: str) -> PaymentProvider:
    """Construct the named provider for the ACTIVE tenant.

    Raises ``ValueError`` for an unknown code and — from the
    constructor — ``ImproperlyConfigured`` when the tenant holds no
    credentials. Callers gate on
    ``PayWayService.is_provider_configured()`` before they get this far.
    """
    provider_class = get_payment_provider_class(provider_name)
    if not provider_class:
        raise ValueError(f"Unknown payment provider: {provider_name}")

    return provider_class()
