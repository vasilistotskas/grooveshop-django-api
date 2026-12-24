"""Creating subscriptions — the one place a subscription comes into being.

Two entry points, one per kind of subscriber:

- :func:`subscribe_account` — a signed-in account (the topic subscribe
  action, the bulk update, and the default topics at signup). A topic that requires confirmation gets a
  PENDING row with a live confirmation link and its email; any other
  topic an ACTIVE row. No path can leave a PENDING row without a token,
  or turn a confirmation-required topic ACTIVE without the click.

- :func:`subscribe_email_to_newsletter` — the anonymous newsletter form,
  run from ``user.tasks.subscribe_to_newsletter_task`` so the request
  never touches the rows (see the view for why).

:func:`ensure_default_newsletter_topic` gives a store the topic that
form subscribes to.
"""

from __future__ import annotations

import enum
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
lazy from collections.abc import Iterable

from allauth.account.models import EmailAddress
from django.db import IntegrityError, models, transaction
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from emails import optout
from emails.models import (
    EVERY_MARKETING_TYPE,
    MARKETING_WITHOUT_CONSENT,
    EmailOptOut,
)
from emails.preferences import offered_types
from emails.registry import registry
from emails.types import EmailType
from tenant.celery import dispatch_on_commit
from user.models.account import UserAccount
from user.models.subscription import (
    ConfirmOutcome,
    SubscriptionTopic,
    UserSubscription,
)
lazy from user import tasks
lazy from user.models.address_owner import AddressOwnerModel

logger = logging.getLogger(__name__)

#: A resubmission of the newsletter form inside this window re-sends
#: nothing: the link already on its way is the answer, and the form
#: cannot be used to flood one inbox.
NEWSLETTER_RESEND_COOLDOWN = timedelta(minutes=10)

Status = UserSubscription.SubscriptionStatus


class SubscribeOutcome(models.TextChoices):
    SUBSCRIBED = "subscribed", _("Subscribed")
    PENDING_CONFIRMATION = "pending_confirmation", _("Pending confirmation")
    ALREADY_ACTIVE = "already_active", _("Already subscribed")
    ALREADY_PENDING = "already_pending", _("Already pending confirmation")


@dataclass(frozen=True)
class SubscribeResult:
    subscription: UserSubscription
    outcome: SubscribeOutcome
    #: True when the row did not exist before this call.
    created: bool


class NewsletterFormOutcome(enum.Enum):
    """What a newsletter-form submission asks the caller to send."""

    #: The row was created or re-armed: send its confirmation link.
    ARMED = enum.auto()
    #: The address is already confirmed and the cooldown allows a notice.
    ALREADY_SUBSCRIBED = enum.auto()


@dataclass(frozen=True)
class NewsletterFormResult:
    outcome: NewsletterFormOutcome
    #: The row to mail about.
    subscription: UserSubscription


def lock_account(account_pk: int) -> UserAccount | None:
    """The account as it is now, its row locked until the transaction ends;
    ``None`` when it was deleted.

    Every writer that touches an account and its address's opt-outs, or its
    data exports (the request, the task and the erasure), takes the account
    first. ``no_key``: a transaction that wrote a row which only refers to
    the account (an order, a history line) can still commit, and it may hold
    what this one asks for next.
    """
    return (
        UserAccount.objects.select_for_update(no_key=True)
        .filter(pk=account_pk)
        .first()
    )


def opt_out_of_marketing(
    address_hash: str,
    *,
    account_pk: int | None,
    source: EmailOptOut.Source,
) -> bool:
    """Unsubscribe the address with *address_hash* from every marketing
    email: the one writer.

    Writes ``EmailOptOut`` for every marketing type, which is what stops the
    mail, and, for an account, ``marketing_opted_out_at`` (account state the
    admin shows), in one transaction. A guest has no account: *account_pk*
    is None. The customer admin comes here, so neither half is ever written
    alone.

    Returns True when this call recorded the account's flag, False when it
    was already set (the first time stands), there is no account, or the
    account does not exist.
    """
    with transaction.atomic():
        account = None if account_pk is None else lock_account(account_pk)
        optout.opt_out_hashed(address_hash, EVERY_MARKETING_TYPE, source=source)
        if account is None:
            return False
        return bool(
            UserAccount.objects.filter(
                pk=account.pk, marketing_opted_out_at__isnull=True
            ).update(marketing_opted_out_at=timezone.now())
        )


def refuse_marketing_without_consent(
    *owners: AddressOwnerModel, source: EmailOptOut.Source
) -> None:
    """Record that a person refused, where the store collected an address of
    theirs, the marketing mail a store may send without asking first: the one
    writer. *owners* are the rows that know them by an address, the account
    before the order, each new in this transaction or locked by it.

    Each row notes that the refusal is its own, also when its address refused
    before: a correction of the address then takes it along
    (``user.models.address_owner``).

    It covers every type of that kind, the later ones too, and nothing the
    person asked for: a confirmed newsletter, a product alert and a guest's
    checkout reminder rest on consent, withdrawn in its own place. So the
    account's ``marketing_opted_out_at`` (every marketing email) stays as it
    is and no topic subscription ends.

    Nobody proves the address is theirs: all a refusal can do is stop mail.
    Runs in the caller's transaction, so it stands only with the order or
    the account it came with. Refusing again covers the types turned back on
    since, and otherwise changes nothing.
    """
    for owner in owners:
        # Not ``save``: nothing that listens to an order or an account has
        # anything to do for this.
        type(owner)._base_manager.filter(pk=owner.pk).update(
            recorded_marketing_refusal=True
        )
        owner.recorded_marketing_refusal = True
    # In one order, so that two refusals naming the same addresses wait for
    # each other instead of deadlocking.
    for hashed in sorted(
        {optout.address_hash(owner.email) for owner in owners if owner.email}
    ):
        optout.opt_out_hashed(hashed, MARKETING_WITHOUT_CONSENT, source=source)


def _locked_opt_outs(hashed: str) -> list[EmailOptOut]:
    """Every opt-out of the address, locked, in the one order every writer of
    several of them takes."""
    return list(
        EmailOptOut.objects.select_for_update()
        .filter(address_hash=hashed)
        .order_by("pk")
    )


def _set_except_types(row: EmailOptOut, except_types: Iterable[str]) -> None:
    row.except_types = sorted(except_types)
    row.save(update_fields=["except_types", "updated_at"])


def carry_opt_outs(old_address: str, new_address: str) -> None:
    """What the person behind *old_address* refused holds for *new_address*
    too: they proved that the new one is theirs. Called where an account's
    email changes to an address it verified (``user.models.address_owner``),
    in that transaction.
    """
    _carry(EmailOptOut.objects.all(), old_address, new_address)


def carry_refusal(old_address: str, new_address: str) -> None:
    """The refusal of the mail sent without consent holds for *new_address*
    too, as far as *old_address* still refuses: a type its owner turned back
    on stays on. Called where the email of an order or an account that
    recorded such a refusal itself changes and nobody proved that the new one
    is theirs (``user.models.address_owner``), in that transaction.

    Nothing else goes along: the old address may be somebody else's, whose
    choices would show in the new one's preferences, and so may the new one,
    whose consent to a mail (a guest's tick) a wider refusal would withdraw.
    """
    _carry(
        EmailOptOut.objects.filter(type_key=MARKETING_WITHOUT_CONSENT),
        old_address,
        new_address,
    )


def _carry(
    refusals: models.QuerySet[EmailOptOut], old_address: str, new_address: str
) -> None:
    """Give *new_address* the rows of *old_address* among *refusals*.

    It only adds. What the new address refused before stands, and a type that
    either address refuses stays refused. The old address keeps its rows: a
    mistyped one may be somebody else's, and a refusal only stops mail.
    """
    old_hash = optout.address_hash(old_address)
    new_hash = optout.address_hash(new_address)
    if old_hash == new_hash:
        return
    with transaction.atomic():
        _locked_opt_outs(new_hash)
        # By type, the one order in which the unique index lets two
        # transactions that add the same rows wait for each other.
        for refused in refusals.filter(address_hash=old_hash).order_by(
            "type_key"
        ):
            # Locked where it exists, also one that another transaction added
            # since the read above: its exceptions are narrowed from what
            # they are now, never from what somebody else narrows meanwhile.
            row, created = (
                EmailOptOut.objects.select_for_update().get_or_create(
                    address_hash=new_hash,
                    type_key=refused.type_key,
                    defaults={
                        "source": refused.source,
                        "except_types": refused.except_types,
                    },
                )
            )
            if created:
                # Staff read when the person refused, not when they moved.
                EmailOptOut.objects.filter(pk=row.pk).update(
                    created_at=refused.created_at
                )
                continue
            # Of two refusals the later date stands: nothing sent before it
            # may lift the carried one.
            if refused.created_at > row.created_at:
                EmailOptOut.objects.filter(pk=row.pk).update(
                    created_at=refused.created_at
                )
            both_allow = set(row.except_types) & set(refused.except_types)
            if both_allow != set(row.except_types):
                _set_except_types(row, both_allow)


def _of_mailbox(
    subscriptions: models.QuerySet[UserSubscription], address_hash: str
) -> list[int]:
    """The pks of *subscriptions* whose mail goes to the mailbox with
    *address_hash*. The hash cannot be turned back into an address, so every
    row's own is hashed: an account's is the account's, a guest's the row's."""
    addresses = subscriptions.values_list(
        "pk",
        models.Case(
            models.When(user__isnull=True, then="email"),
            default="user__email",
        ),
    )
    return [
        pk
        for pk, address in addresses.iterator()
        if optout.address_hash(address) == address_hash
    ]


#: The rows an unsubscribe still has something to end: a PENDING one would
#: become a subscription again by the click of a link already sent.
_LIVE = (Status.ACTIVE, Status.PENDING)


def _end(pks: Iterable[int]) -> None:
    # In pk order, so that two endings naming the same rows wait for each
    # other instead of deadlocking.
    for subscription in (
        UserSubscription.objects.select_for_update()
        .filter(pk__in=pks)
        .order_by("pk")
    ):
        subscription.unsubscribe()


def _named_by(
    subscriptions: models.QuerySet[UserSubscription],
    claims: optout.TokenClaims,
) -> list[int]:
    """The pks of *subscriptions* that the token itself points at, whatever
    address they write to now: the row its mail went out for, and the rows of
    the account its address belonged to."""
    named = models.Q(pk__in=[])
    if claims.subscription is not None:
        named |= models.Q(uuid=claims.subscription.uuid)
    if claims.account_pk is not None:
        named |= models.Q(user_id=claims.account_pk)
    return list(subscriptions.filter(named).values_list("pk", flat=True))


def unsubscribe_by_mail(
    claims: optout.TokenClaims, *, source: EmailOptOut.Source
) -> None:
    """What a mail's own unsubscribe means for the holder of its token.

    A mail sent by topic (``EmailType.by_topic``) ends that topic for the
    mailbox, and writes no opt-out: its other topics stay. Every other type
    is opted out. Repeating it, or a subscription that is gone, does nothing.
    """
    if claims.type_key not in {each.key for each in optout.topic_types()}:
        optout.opt_out_hashed(
            claims.address_hash, claims.type_key, source=source
        )
        return
    if claims.subscription is None:
        return  # a test send belongs to no subscription
    rows = UserSubscription.objects.filter(
        topic_id=claims.subscription.topic_id
    ).exclude(status=Status.UNSUBSCRIBED)
    with transaction.atomic():
        # The mail's own rows, and every other row of the topic that writes
        # to the same mailbox: a guest's and an account's get one mail, so
        # one click ends both.
        _end(
            [
                *_named_by(rows, claims),
                *_of_mailbox(rows, claims.address_hash),
            ]
        )


def unsubscribe_from_all_marketing(
    claims: optout.TokenClaims, *, source: EmailOptOut.Source
) -> None:
    """What "stop all marketing emails from the store" means for the holder
    of a valid token: every marketing type is opted out, every topic
    subscription of the mailbox ends, a guest's and a pending one included,
    and an account's flag is set, together. So do the rows the token names
    itself (``_named_by``), whatever address they write to now, and the
    address the account behind them has today is opted out too: the person
    asked the store to stop, not one spelling of where it reaches them.
    """
    with transaction.atomic():
        # The accounts behind the mail: the token's, and those its own rows
        # belong to now, ended ones included. Locked before any opt-out.
        everything = UserSubscription.objects.all()
        owner_pks = set(
            everything.filter(
                pk__in=_named_by(everything, claims), user__isnull=False
            ).values_list("user_id", flat=True)
        )
        if claims.account_pk is not None:
            owner_pks.add(claims.account_pk)
        owners = list(
            UserAccount.objects.select_for_update(no_key=True)
            .filter(pk__in=owner_pks)
            .order_by("pk")
        )
        refused = {(claims.address_hash, claims.account_pk)} | {
            (optout.address_hash(owner.email), owner.pk) for owner in owners
        }
        # Sorted, so that two requests naming the same addresses wait for
        # each other instead of deadlocking.
        for hashed, account_pk in sorted(
            refused, key=lambda each: (each[0], each[1] or 0)
        ):
            opt_out_of_marketing(hashed, account_pk=account_pk, source=source)
        live = UserSubscription.objects.filter(status__in=_LIVE)
        _end(
            [
                *_named_by(live, claims),
                *_of_mailbox(live, claims.address_hash),
            ]
        )


def needs_asking(subscription: UserSubscription, address: str) -> bool:
    """Whether an ACTIVE row must be confirmed before it counts: an opt-out
    stops its mail, or its topic needs a click it never got."""
    return subscription.status == Status.ACTIVE and (
        _refused(subscription.topic, address)
        or (
            subscription.topic.requires_confirmation
            and subscription.confirmed_at is None
        )
    )


def ask_again_at_new_address(account_pk: int) -> None:
    """An account's address moved to one nobody proved: what a click at the
    old one consented to, or was about to, is asked again at the new one, and
    the links already sent die. In the transaction of that change."""
    rows = (
        UserSubscription.objects.select_for_update(of=("self",))
        .select_related("topic")
        .filter(
            models.Q(status=Status.PENDING)
            | models.Q(status=Status.ACTIVE, topic__requires_confirmation=True),
            user_id=account_pk,
        )
        .order_by("pk")
    )
    for row in rows:
        row.arm_confirmation()
        row.save()
        dispatch_confirmation(row)


@dataclass(frozen=True)
class MarketingPreference:
    email_type: EmailType
    #: False while an opt-out row stops the type (``emails.optout.stops``).
    enabled: bool


def marketing_preferences(address: str) -> list[MarketingPreference]:
    """The marketing types the store offers, each with whether *address*
    still receives it."""
    rows = list(
        EmailOptOut.objects.filter(address_hash=optout.address_hash(address))
    )
    return [
        MarketingPreference(
            email_type=email_type,
            enabled=not any(optout.stops(row, email_type) for row in rows),
        )
        for email_type in offered_types()
    ]


def _allow_marketing_type(hashed: str, email_type: EmailType) -> None:
    """Lift the opt-outs that stop *email_type*, and nothing else: its own row
    goes, and a row for several types (``*``, or the mail sent without
    consent) stays and lets this one through, so it still covers the others
    and the types added later."""
    for row in _locked_opt_outs(hashed):
        if not optout.stops(row, email_type):
            continue
        if row.type_key == email_type.key:
            row.delete()
        else:
            _set_except_types(row, {*row.except_types, email_type.key})


def _decline_marketing_type(hashed: str, email_type: EmailType) -> None:
    """Stop *email_type*. A row for several types covers it again, and a row
    of its own is written unless ``*`` says it all: under the refusal of the
    mail sent without consent alone, turning the type off says more, that a
    consent to it given elsewhere (a guest's tick) is withdrawn too."""
    rows = _locked_opt_outs(hashed)
    for row in rows:
        if email_type.key in row.except_types:
            _set_except_types(row, {*row.except_types} - {email_type.key})
    if all(row.type_key != EVERY_MARKETING_TYPE for row in rows):
        optout.opt_out_hashed(
            hashed, email_type.key, source=EmailOptOut.Source.ACCOUNT
        )


def _any_type_declined(hashed: str) -> bool:
    """Whether a type the account page switches is declined. A type sent by
    topic is none of them: its consent is each subscription's."""
    rows = list(EmailOptOut.objects.filter(address_hash=hashed))
    return any(
        optout.stops(row, email_type)
        for row in rows
        for email_type in registry.all_types()
        if not email_type.by_topic
    )


def set_marketing_preferences(
    account_pk: int, *, choices: dict[str, bool]
) -> list[MarketingPreference]:
    """Apply a signed-in customer's *choices* for their account's address.

    The address is the one the account has once its row is locked: a change
    of it that committed since the customer was read is seen, and a later one
    waits and takes the choices along.
    """
    with transaction.atomic():
        account = UserAccount.objects.select_for_update(no_key=True).get(
            pk=account_pk
        )
        _apply_choices(account.email, account, choices)
    return marketing_preferences(account.email)


def set_address_preferences(address: str, *, choices: dict[str, bool]) -> None:
    """Apply *choices* made from the inbox of *address*: a guest who
    confirmed a product alert (``product.alerts``). An account that has the
    address, read as its row is locked, is kept in step."""
    with transaction.atomic():
        account = (
            UserAccount.objects.select_for_update(no_key=True)
            .filter(email__same_mailbox=address)
            .first()
        )
        _apply_choices(address, account, choices)


def _apply_choices(
    address: str, account: UserAccount | None, choices: dict[str, bool]
) -> None:
    """The one writer of a lifted opt-out.

    ``choices`` maps a marketing type key to whether the person wants it.
    See :func:`_decline_marketing_type` and :func:`_allow_marketing_type`.
    When no marketing type is declined any more the account's
    ``marketing_opted_out_at`` is cleared as well, in the same transaction, so
    the flag and the rows never disagree about "none", and staff can record a
    later objection. A row for several types may remain: it stops the types
    added later.
    *account*, locked by the caller so that the flag is judged on the rows
    this request leaves, is None for an address no account holds.
    Staff never come through here: they record, only the owner of the
    address lifts.
    """
    hashed = optout.address_hash(address)
    for type_key, enabled in choices.items():
        email_type = registry.get(type_key)
        if enabled:
            _allow_marketing_type(hashed, email_type)
        else:
            _decline_marketing_type(hashed, email_type)
    if account is not None and not _any_type_declined(hashed):
        UserAccount.objects.filter(
            pk=account.pk, marketing_opted_out_at__isnull=False
        ).update(marketing_opted_out_at=None)


def dispatch_confirmation(subscription: UserSubscription) -> None:
    """Queue the confirmation email for an armed row, after commit, in
    the row's own schema (``dispatch_on_commit`` pins it now)."""
    dispatch_on_commit(
        tasks.send_subscription_confirmation_email_task, [subscription.id]
    )


def subscribe_account(
    user,
    topic: SubscriptionTopic,
    *,
    source: str = UserSubscription.Source.ACCOUNT,
    language: str = "",
) -> SubscribeResult:
    """Subscribe ``user`` to ``topic``, honouring its confirmation rule.

    An ACTIVE or PENDING row is returned unchanged with the matching
    ``ALREADY_*`` outcome — a pending one is re-sent only on request
    (the admin's "Resend confirmation"). A new row, or an UNSUBSCRIBED
    or BOUNCED one, becomes PENDING with a fresh link and its email when
    the topic requires confirmation, and ACTIVE otherwise.

    An ACTIVE row of a campaign topic whose address refused the mail sent by
    topic is not "already subscribed": the account asking is the later
    choice, taken up again like a new one.
    """
    with transaction.atomic():
        # The account, then the address's opt-outs, then the row: a lifted
        # refusal writes the opt-outs, in the order "stop all" takes them.
        # The address is the one the locked row has, not the one the request
        # read: a change that committed since is seen.
        address = (
            UserAccount.objects.select_for_update(no_key=True)
            .get(pk=user.pk)
            .email
        )
        _locked_opt_outs(optout.address_hash(address))
        subscription, created = (
            UserSubscription.objects.select_for_update().get_or_create(
                user=user,
                topic=topic,
                defaults={"source": source, "language": language},
            )
        )
        if not created:
            if subscription.status == Status.ACTIVE and not needs_asking(
                subscription, address
            ):
                return SubscribeResult(
                    subscription, SubscribeOutcome.ALREADY_ACTIVE, False
                )
            if subscription.status == Status.PENDING:
                return SubscribeResult(
                    subscription, SubscribeOutcome.ALREADY_PENDING, False
                )
            subscription.source = source
            subscription.language = language or subscription.language

        if topic.requires_confirmation:
            subscription.arm_confirmation()
            subscription.save()
            dispatch_confirmation(subscription)
            return SubscribeResult(
                subscription, SubscribeOutcome.PENDING_CONFIRMATION, created
            )

        subscription.status = Status.ACTIVE
        subscription.unsubscribed_at = None
        # A click of an earlier time is no click for this sign-up.
        subscription.confirmed_at = None
        subscription.confirmed_ip = None
        subscription.save()
        _lift_topic_refusal(subscription, address, asked_at=timezone.now())
        return SubscribeResult(
            subscription, SubscribeOutcome.SUBSCRIBED, created
        )


def _refused_types(
    topic: SubscriptionTopic, address: str
) -> tuple[EmailType, ...]:
    """The types sent by topic that an opt-out of *address* stops, for a
    campaign topic; none for any other."""
    if topic.category not in SubscriptionTopic.CAMPAIGN_CATEGORIES:
        return ()
    return tuple(
        email_type
        for email_type in optout.topic_types()
        if optout.is_opted_out(address, email_type)
    )


def _refused(topic: SubscriptionTopic, address: str) -> bool:
    """Whether a subscription of *address* to *topic* gets nothing."""
    return bool(_refused_types(topic, address))


def _lift_topic_refusal(
    subscription: UserSubscription, address: str, *, asked_at: datetime
) -> None:
    """A consent given by *subscription*, asked for at *asked_at*, lifts an
    opt-out of *address* recorded before that, for the types sent by topic
    and for no other: the later choice wins. A link sent before the refusal
    lifts nothing.

    The refusal is kept per type, so lifting it would free every other topic
    the mailbox was on too: those subscriptions end here, all but the account
    and system ones, and each is taken up again on its own.
    """
    refused = _refused_types(subscription.topic, address)
    if not refused:
        return
    refusals = EmailOptOut.objects.filter(
        address_hash=optout.address_hash(address)
    )
    if any(
        row.created_at >= asked_at and optout.stops(row, email_type)
        for row in refusals
        for email_type in refused
    ):
        return
    others = (
        UserSubscription.objects.filter(status=Status.ACTIVE)
        .exclude(pk=subscription.pk)
        .exclude(
            topic__category__in=SubscriptionTopic.AUTO_SUBSCRIBE_CATEGORIES
        )
    )
    _end(_of_mailbox(others, optout.address_hash(address)))
    set_address_preferences(
        address, choices={each.key: True for each in refused}
    )


def confirm_subscription(
    subscription: UserSubscription, token: str, *, ip: str | None
) -> ConfirmOutcome:
    """The double opt-in click (``UserSubscription.confirm``) and what it
    means for an address that had refused: the one caller of ``confirm``."""
    with transaction.atomic():
        # The account, then the address's opt-outs, then the row: the order
        # "stop all" takes them in (``unsubscribe_from_all_marketing``). An
        # account's row names its account, whose address may have changed
        # since the row was read; a guest's names its mailbox only.
        owner = (
            models.Q(pk=subscription.user_id)
            if subscription.user_id
            else models.Q(email__same_mailbox=subscription.email)
        )
        account = (
            UserAccount.objects.select_for_update(no_key=True)
            .filter(owner)
            .first()
        )
        address = account.email if account else subscription.email
        _locked_opt_outs(optout.address_hash(address))
        # The row as it is now: an unsubscribe that committed since it was
        # read, or while this waited, is not overwritten by the click.
        try:
            subscription.refresh_from_db(
                from_queryset=UserSubscription.objects.select_for_update()
            )
        except UserSubscription.DoesNotExist:
            return ConfirmOutcome.INVALID
        outcome = subscription.confirm(token, ip=ip)
        sent_at = subscription.confirmation_sent_at
        if outcome == ConfirmOutcome.CONFIRMED and sent_at is not None:
            _lift_topic_refusal(subscription, address, asked_at=sent_at)
    return outcome


def _cooldown_over(sent_at: datetime | None) -> bool:
    return sent_at is None or timezone.now() - sent_at >= (
        NEWSLETTER_RESEND_COOLDOWN
    )


def _resolve_submission(
    subscription: UserSubscription,
) -> NewsletterFormOutcome | None:
    """What a submission for an EXISTING row asks for, claiming the
    cooldown when it asks for a mail; ``None`` when a mail already went
    out inside the cooldown. The caller holds the row's lock."""
    match subscription.status:
        case Status.ACTIVE if needs_asking(
            subscription, subscription.recipient_email
        ):
            # "Already subscribed" would be untrue: ask again.
            if not _cooldown_over(subscription.confirmation_sent_at):
                return None
        case Status.ACTIVE:
            # The already-subscribed notice has its own timestamp:
            # ``confirmation_sent_at`` dates a confirmation link, which an
            # active row no longer has.
            if not _cooldown_over(
                subscription.already_subscribed_notice_sent_at
            ):
                return None
            subscription.already_subscribed_notice_sent_at = timezone.now()
            subscription.save(
                update_fields=[
                    "already_subscribed_notice_sent_at",
                    "updated_at",
                ]
            )
            return NewsletterFormOutcome.ALREADY_SUBSCRIBED
        case Status.PENDING:
            # A link went out inside the cooldown: it is the answer.
            if not _cooldown_over(subscription.confirmation_sent_at):
                return None
        case _:
            # UNSUBSCRIBED / BOUNCED: a new, explicit request: a fresh
            # link and a fresh consent record.
            pass
    return NewsletterFormOutcome.ARMED


def subscribe_email_to_newsletter(
    *,
    topic: SubscriptionTopic,
    email: str,
    consent_text: str,
    consent_ip: str | None,
    consent_user_agent: str,
    language: str,
    consented_at: datetime,
) -> NewsletterFormResult | None:
    """Handle a newsletter-form submission for *email*.

    ``ARMED``: the PENDING row was created or re-armed; its confirmation
    email is the caller's to send. ``ALREADY_SUBSCRIBED``: the address is
    confirmed, so the caller sends the notice that says so (the cooldown
    is claimed here, under the row lock, so concurrent submissions send
    one). ``None``: nothing to send, because a mail already went out
    inside the cooldown or a concurrent submission for the same address
    won the insert.

    An address that a VERIFIED account owns is subscribed as that
    account, still double opt-in. The ``consent_*`` values are the
    snapshot the request took; they replace the row's evidence only
    when the row is (re-)armed, since only then was consent asked for.
    """
    owner = (
        EmailAddress.objects.filter(email__same_mailbox=email, verified=True)
        .values_list("user_id", flat=True)
        .first()
    )
    try:
        with transaction.atomic():
            rows = UserSubscription.objects.select_for_update()
            if owner is not None:
                rows = rows.filter(user_id=owner)
            else:
                rows = rows.filter(user__isnull=True, email__same_mailbox=email)
            subscription = rows.filter(topic=topic).first()

            if subscription is not None:
                outcome = _resolve_submission(subscription)
                if outcome is None:
                    return None
                if outcome is NewsletterFormOutcome.ALREADY_SUBSCRIBED:
                    return NewsletterFormResult(outcome, subscription)
            else:
                subscription = UserSubscription(user_id=owner, topic=topic)

            subscription.arm_confirmation()
            subscription.email = email
            subscription.source = UserSubscription.Source.NEWSLETTER_FORM
            subscription.language = language
            subscription.consent_text = consent_text
            subscription.consent_ip = consent_ip
            subscription.consent_user_agent = consent_user_agent
            subscription.consented_at = consented_at
            subscription.save()
            return NewsletterFormResult(
                NewsletterFormOutcome.ARMED, subscription
            )
    except IntegrityError:
        # A concurrent submission for the same address created the row
        # between our read and our insert; its email covers this one.
        logger.info(
            "newsletter: concurrent signup for topic %s collapsed", topic.pk
        )
        return None


def dispatch_already_subscribed_notice(
    subscription: UserSubscription,
) -> None:
    """Queue the already-subscribed notice, after commit, in the row's own
    schema (``dispatch_on_commit`` pins it now)."""
    dispatch_on_commit(
        tasks.send_newsletter_already_subscribed_email_task, [subscription.id]
    )


def holds_active_newsletter_subscription(
    user, topic: SubscriptionTopic, email: str
) -> bool:
    """Whether *email* is one of *user*'s own VERIFIED addresses, *user*
    is confirmed on *topic* and no opt-out stops its mail.

    The one fact a signed-in submitter may be told synchronously: it is
    about their own data. An address that is not theirs answers False
    exactly as an unsubscribed one does.
    """
    row = UserSubscription.objects.filter(
        user=user, topic=topic, status=Status.ACTIVE
    ).first()
    return (
        row is not None
        and not needs_asking(row, user.email)
        and EmailAddress.objects.filter(
            user=user, email__same_mailbox=email, verified=True
        ).exists()
    )


def has_confirmed_newsletter(address: str) -> bool:
    """Whether *address* holds a newsletter subscription it confirmed by the
    link emailed to it: the proof that whoever reads it asked.

    The row names the address its form was given. One that an account took
    over counts while the account still has that address: confirmed again, its
    link went to the account's."""
    return (
        UserSubscription.objects.filter(
            email__same_mailbox=address,
            topic__category=SubscriptionTopic.TopicCategory.NEWSLETTER,
            status=Status.ACTIVE,
            confirmed_at__isnull=False,
        )
        .filter(
            models.Q(user__isnull=True)
            | models.Q(user__email__same_mailbox=address)
        )
        .exists()
    )


#: The topic a store starts with, so the newsletter band that the
#: default page layout carries has something to subscribe to. Written in
#: every storefront language; the merchant renames or retires it in the
#: admin like any other topic.
DEFAULT_NEWSLETTER_TOPIC_SLUG = "newsletter"
DEFAULT_NEWSLETTER_TOPIC_TRANSLATIONS = {
    "el": {
        "name": "Newsletter",
        "description": "Νέα προϊόντα και προσφορές του καταστήματος.",
    },
    "en": {
        "name": "Newsletter",
        "description": "New products and offers from the store.",
    },
}


def ensure_default_newsletter_topic() -> SubscriptionTopic | None:
    """Create the current schema's default newsletter topic if it has none.

    Returns the new topic, or ``None`` when nothing was created: the
    store already has a default newsletter topic, or a topic already
    uses the slug. A topic the merchant made is never touched, so this
    is safe to run on an existing store as well as a new one.

    The topic requires confirmation: a marketing list is double opt-in.
    """
    if SubscriptionTopic.objects.default_newsletter().exists():
        return None
    if SubscriptionTopic.objects.filter(
        slug=DEFAULT_NEWSLETTER_TOPIC_SLUG
    ).exists():
        return None

    with transaction.atomic():
        topic = SubscriptionTopic(
            slug=DEFAULT_NEWSLETTER_TOPIC_SLUG,
            category=SubscriptionTopic.TopicCategory.NEWSLETTER,
            is_active=True,
            is_default=True,
            requires_confirmation=True,
        )
        for language, fields in DEFAULT_NEWSLETTER_TOPIC_TRANSLATIONS.items():
            topic.set_current_language(language)
            topic.name = fields["name"]
            topic.description = fields["description"]
        topic.save()
    return topic


def _guest_row_stays(
    guest: UserSubscription, account_row: UserSubscription
) -> bool:
    """Whether the guest's row is the one kept of two rows of one mailbox and
    topic. Of an ACTIVE and an UNSUBSCRIBED one the later decision stays: an
    unsubscribe is not undone by an older consent. Otherwise an ACTIVE row
    wins, else the account's."""
    if guest.status == account_row.status == Status.ACTIVE:
        # The confirmed one is the proof of consent.
        return (
            guest.confirmed_at is not None and account_row.confirmed_at is None
        )
    if {guest.status, account_row.status} != {
        Status.ACTIVE,
        Status.UNSUBSCRIBED,
    }:
        return (
            guest.status == Status.ACTIVE
            and account_row.status != Status.ACTIVE
        )
    active, ended = (
        (guest, account_row)
        if guest.status == Status.ACTIVE
        else (account_row, guest)
    )
    # A topic that needs no confirmation records none: the sign-up is it.
    consented_at = active.confirmed_at or (
        None if active.topic.requires_confirmation else active.subscribed_at
    )
    renewed = (
        consented_at is not None
        and ended.unsubscribed_at is not None
        and consented_at > ended.unsubscribed_at
    )
    return (active if renewed else ended) is guest


def claim_guest_subscriptions(user: UserAccount, email: str) -> int:
    """Attach the guest subscriptions made with ``email`` to ``user``.

    Call ONLY once ``email`` is a verified address of ``user``: a guest
    row carries its subscriber's consent record, and an unverified
    address may belong to someone else. Where the account already has a
    row for the same topic, one of the two stays (``_guest_row_stays``)
    and the other is deleted.

    Returns the number of guest rows attached.
    """
    claimed = 0
    with transaction.atomic():
        guests = UserSubscription.objects.select_for_update().filter(
            user__isnull=True, email__same_mailbox=email
        )
        for guest in guests:
            existing = (
                UserSubscription.objects.select_for_update()
                .filter(user=user, topic_id=guest.topic_id)
                .first()
            )
            if existing is not None:
                if _guest_row_stays(guest, existing):
                    existing.delete()
                else:
                    # The kept row answers the links of the deleted one.
                    uuid = guest.uuid
                    guest.delete()
                    existing.uuid = uuid
                    existing.save(update_fields=["uuid", "updated_at"])
                    continue
            guest.user = user
            guest.save(update_fields=["user", "updated_at"])
            claimed += 1
    if claimed:
        logger.info(
            "Claimed %s guest subscription(s) for user %s", claimed, user.pk
        )
    return claimed
