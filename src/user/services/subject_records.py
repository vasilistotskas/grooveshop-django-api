"""Whose records are these: every row about one person, by their account and
by the addresses they VERIFIED.

The export and the erasure (``user.services.gdpr``) read the same querysets,
so what a person is given and what is erased cannot drift apart.
"""

from __future__ import annotations

from allauth.account.models import EmailAddress
from django.db.models import Q

from cart.models.checkout_visit import CheckoutVisit, ReminderConsent
from contact.models import Contact
from emails import optout
from forms.models import FormAnswer
from order.models.order import Order
from product.models.alert import ProductAlert
from user.models.subscription import UserSubscription


def verified_emails(user) -> list[str]:
    return list(
        EmailAddress.objects.filter(user=user, verified=True).values_list(
            "email", flat=True
        )
    )


def verified_email_match(user) -> Q | None:
    """A filter on ``email`` for any of ``user``'s VERIFIED addresses,
    or None when the account has proven none.

    VERIFIED only: ``user.email`` alone may be an address the account has
    never proven it owns, and exporting or deleting on it would reach a
    stranger's data. The export and the erasure read every address-keyed
    record through this, so they cannot drift apart.
    """
    match_any = Q()
    for email in verified_emails(user):
        match_any |= Q(email__same_mailbox=email)
    return match_any or None


def subject_orders(user):
    """The subject's orders: those of the account, and the guest orders
    placed with one of its VERIFIED addresses (``verified_email_match``),
    as every other guest record is. Soft-deleted ones included: deleting an
    order in the admin only hides it, and the subject's data stays on it.
    The export and the erasure read this one queryset."""
    subject = Q(user=user)
    verified = verified_email_match(user)
    if verified is not None:
        subject |= Q(user__isnull=True) & verified
    return Order.objects.all_with_deleted().filter(subject)


def guest_subscriptions(user):
    """Guest (newsletter form) rows made with one of ``user``'s addresses.

    A guest row holds its subscriber's consent record (IP, user agent).
    Normally these rows were already attached by
    ``claim_guest_subscriptions`` when the address was verified; this
    catches any that were not.
    """
    match = verified_email_match(user)
    if match is None:
        return UserSubscription.objects.none()
    return UserSubscription.objects.filter(match, user__isnull=True)


def subject_product_alerts(user):
    """Back-in-stock / price-drop subscriptions about ``user``: the
    account's own, plus guest ones made with a verified address."""
    own = Q(user=user)
    match = verified_email_match(user)
    if match is None:
        return ProductAlert.objects.filter(own)
    return ProductAlert.objects.filter(own | (Q(user__isnull=True) & match))


def subject_checkout_visits(user):
    """The checkouts the store may still remind ``user`` of: their cart's,
    and those of guest carts where one of their verified addresses agreed to
    be reminded."""
    own = Q(cart__user=user)
    match = verified_email_match(user)
    if match is None:
        return CheckoutVisit.objects.filter(own)
    return CheckoutVisit.objects.filter(own | match)


def subject_reminder_consents(user):
    """The proofs that one of ``user``'s verified addresses agreed, as a
    guest, to a checkout reminder it was sent. They hold its hash only."""
    return ReminderConsent.objects.filter(
        address_hash__in=[
            optout.address_hash(email) for email in verified_emails(user)
        ]
    )


def subject_contact_messages(user):
    """Contact-form messages sent from a verified address. They carry no
    account link, only the address the sender typed."""
    match = verified_email_match(user)
    if match is None:
        return Contact.objects.none()
    return Contact.objects.filter(match)


def subject_form_answers(user):
    """The answers ``user`` sent to the forms of the store's pages: signed in,
    or with a verified address in the form's email field."""
    own = Q(user=user)
    match = verified_email_match(user)
    if match is None:
        return FormAnswer.objects.filter(own)
    return FormAnswer.objects.filter(own | (Q(user__isnull=True) & match))


def subject_subscriptions(user):
    """Every subscription row about ``user``: theirs, plus guest rows
    made with one of their verified addresses."""
    return UserSubscription.objects.filter(
        Q(user=user) | Q(pk__in=guest_subscriptions(user).values("pk"))
    )
