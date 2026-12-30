"""What the order's page says of a refused card or a 3D Secure prompt."""

from __future__ import annotations

from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _
from django_stubs_ext import StrOrPromise

from order.enum.payment_attempt import NOTE_OF_ATTEMPT, PaymentAttempt

_DECLINED = _("the card was declined")
_WRONG_CVC = _("the card's security code (CVC) was wrong")
_NOT_CONFIRMED = _(
    "the customer had to confirm the payment with their bank (3D Secure) and "
    "this was not done"
)

#: Stripe's codes staff meet most, in words (docs.stripe.com/declines/codes).
#: Any other is shown as Stripe writes it.
_REASONS: dict[str, StrOrPromise] = {
    "card_declined": _DECLINED,
    "generic_decline": _DECLINED,
    "do_not_honor": _DECLINED,
    "insufficient_funds": _("the card does not have enough money"),
    "stolen_card": _("the card is reported stolen"),
    "lost_card": _("the card is reported lost"),
    "expired_card": _("the card has expired"),
    "incorrect_cvc": _WRONG_CVC,
    "invalid_cvc": _WRONG_CVC,
    "authentication_required": _NOT_CONFIRMED,
    "authentication_not_handled": _NOT_CONFIRMED,
    "payment_intent_authentication_failure": _NOT_CONFIRMED,
}


def attempt_line(value: dict[str, str | None]) -> str:
    """What a note about a payment attempt (``NOTE_OF_ATTEMPT``) says, in the
    language of whoever reads the page."""
    reason = value["reason"]
    if value[NOTE_OF_ATTEMPT] == PaymentAttempt.PROMPTED:
        said = gettext(
            "Stripe asked the customer for one more step, such as 3D Secure."
        )
    elif reason is None:
        said = gettext("Stripe refused a payment attempt.")
    else:
        said = gettext("Stripe refused a payment attempt: %(reason)s.") % {
            "reason": _REASONS.get(reason, reason)
        }
    parts = [said, gettext("Payment: %(id)s.") % {"id": value["payment_id"]}]
    if value["charge"] is not None:
        parts.append(gettext("Charge: %(id)s.") % {"id": value["charge"]})
    return " ".join(parts)
