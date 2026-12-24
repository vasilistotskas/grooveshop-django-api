"""GDPR services: right-of-access (export) + right-to-erasure (deletion).

Two responsibilities:

- :func:`compile_user_data` gathers every row linked to the user and
  returns a single JSON-serialisable dict. Used by
  ``export_user_data_task`` which writes it under private media and
  emails a one-off download link.

- :func:`anonymise_and_delete_user` is the right-to-erasure path.
  ``Order`` rows are intentionally kept — tax law (and dj-stripe
  reconciliation) requires retaining invoices for 5-10 years — but the
  attached buyer PII is stripped and the order's ``user`` FK is
  severed. Everything else cascades naturally when the ``UserAccount``
  row is hard-deleted.

Neither function sends mail or touches the request layer; the tasks in
``src/user/tasks.py`` orchestrate those. Deleting the account records its
profile photo for removal after the commit (``user.services.photo_removal``).
"""

from __future__ import annotations

import base64
import logging
import os
import uuid
from datetime import datetime, timedelta
from pathlib import PurePosixPath
from typing import Any

from allauth.account.models import EmailAddress
from allauth.mfa.models import Authenticator
from allauth.socialaccount.models import SocialAccount
from allauth.usersessions.models import UserSession
from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import connection, transaction
from django.db.models import Q
from django.utils import timezone
from knox.models import AuthToken

from blog.models.author import BlogAuthor
from blog.models.comment import BlogComment
from blog.models.post import BlogPost
from blog.models.quiz import BlogQuizCompletion
from cart.models.cart import Cart
from cart.models.checkout_visit import (
    CheckoutVisit,
    ReminderConsent,
    ReminderConsentModel,
)
from contact.models import Contact
from emails import optout
from giftcard.models import GiftCard, GiftCardPurchase
from loyalty.models import (
    PointsTransaction,
    Referral,
    ReferralCode,
    ReferralReward,
)
from meta_capi.models import MetaCapiEventLog
from order.models.history import OrderHistory
from order.models.order import Order
from order.privacy import (
    PLACEHOLDER_NAME,
    carrier_data,
    erase_orders,
    export_order,
)
from product.models.alert import ProductAlert
from product.models.favourite import ProductFavourite
from product.models.review import ProductReview
from promotion.models.code import PromotionCode
from promotion.models.redemption import PromotionRedemption
from search.models import SearchQuery
from tenant.credentials import tenant_site_name
from tenant.storage import ensure_mounted
from user.models.data_export import UserDataExport
from user.models.subscription import UserSubscription
from user.services.subscription import lock_account

logger = logging.getLogger(__name__)

User = get_user_model()

EXPORT_TTL = timedelta(days=7)

# A worker past the hard time limit was killed by Celery, so an unfinished
# export not touched for twice that is dead.
EXPORT_STUCK_AFTER = timedelta(seconds=2 * settings.CELERY_TASK_TIME_LIMIT)


def get_export_location() -> str:
    """Return the filesystem directory where GDPR export JSONs live.

    Uses the private-media tree (``PRIVATE_MEDIA_ROOT`` or
    ``MEDIA_ROOT + "_private"``): a bundle must never be under the public
    ``MEDIA_ROOT``, which is served. The celery worker and backend pods
    share that volume.

    Matches the pattern used by ``order.models.invoice`` for PDFs.

    The path is schema-namespaced (``_gdpr_exports/{schema}``) so one
    tenant's export/cleanup can never touch another tenant's PII
    bundles — the write path, the download view, and the fanout
    cleanup task all run inside the owning tenant's schema context.
    """
    base = getattr(
        settings,
        "PRIVATE_MEDIA_ROOT",
        (settings.MEDIA_ROOT + "_private")
        if settings.MEDIA_ROOT
        else "private_media",
    )
    return os.path.join(base, "_gdpr_exports", connection.schema_name)


def _serialize_money(value: Any) -> dict[str, Any] | None:
    """Best-effort MoneyField → dict. Models may or may not have money."""
    if value is None:
        return None
    amount = getattr(value, "amount", None)
    currency = getattr(value, "currency", None)
    if amount is None:
        return None
    return {
        "amount": str(amount),
        "currency": str(currency) if currency is not None else None,
    }


def _iso(dt: Any) -> str | None:
    return dt.isoformat() if dt else None


def _verified_emails(user) -> list[str]:
    return list(
        EmailAddress.objects.filter(user=user, verified=True).values_list(
            "email", flat=True
        )
    )


def _verified_email_match(user) -> Q | None:
    """A filter on ``email`` for any of ``user``'s VERIFIED addresses,
    or None when the account has proven none.

    VERIFIED only: ``user.email`` alone may be an address the account has
    never proven it owns, and exporting or deleting on it would reach a
    stranger's data. The export and the erasure read every address-keyed
    record through this, so they cannot drift apart.
    """
    match_any = Q()
    for email in _verified_emails(user):
        match_any |= Q(email__same_mailbox=email)
    return match_any or None


def _subject_orders(user):
    """The subject's orders: those of the account, and the guest orders
    placed with one of its VERIFIED addresses (``_verified_email_match``),
    as every other guest record is. Soft-deleted ones included: deleting an
    order in the admin only hides it, and the subject's data stays on it.
    The export and the erasure read this one queryset."""
    subject = Q(user=user)
    verified = _verified_email_match(user)
    if verified is not None:
        subject |= Q(user__isnull=True) & verified
    return Order.objects.all_with_deleted().filter(subject)


def _guest_subscriptions(user):
    """Guest (newsletter form) rows made with one of ``user``'s addresses.

    A guest row holds its subscriber's consent record (IP, user agent).
    Normally these rows were already attached by
    ``claim_guest_subscriptions`` when the address was verified; this
    catches any that were not.
    """
    match = _verified_email_match(user)
    if match is None:
        return UserSubscription.objects.none()
    return UserSubscription.objects.filter(match, user__isnull=True)


def _subject_product_alerts(user):
    """Back-in-stock / price-drop subscriptions about ``user``: the
    account's own, plus guest ones made with a verified address."""
    own = Q(user=user)
    match = _verified_email_match(user)
    if match is None:
        return ProductAlert.objects.filter(own)
    return ProductAlert.objects.filter(own | (Q(user__isnull=True) & match))


def _subject_checkout_visits(user):
    """The checkouts the store may still remind ``user`` of: their cart's,
    and those of guest carts where one of their verified addresses agreed to
    be reminded."""
    own = Q(cart__user=user)
    match = _verified_email_match(user)
    if match is None:
        return CheckoutVisit.objects.filter(own)
    return CheckoutVisit.objects.filter(own | match)


def _subject_reminder_consents(user):
    """The proofs that one of ``user``'s verified addresses agreed, as a
    guest, to a checkout reminder it was sent. They hold its hash only."""
    return ReminderConsent.objects.filter(
        address_hash__in=[
            optout.address_hash(email) for email in _verified_emails(user)
        ]
    )


def _subject_contact_messages(user):
    """Contact-form messages sent from a verified address. They carry no
    account link, only the address the sender typed."""
    match = _verified_email_match(user)
    if match is None:
        return Contact.objects.none()
    return Contact.objects.filter(match)


def _subject_subscriptions(user):
    """Every subscription row about ``user``: theirs, plus guest rows
    made with one of their verified addresses."""
    return UserSubscription.objects.filter(
        Q(user=user) | Q(pk__in=_guest_subscriptions(user).values("pk"))
    )


def _reminder_consent(record: ReminderConsentModel) -> dict[str, Any]:
    return {
        "language": record.language,
        "consent_text": record.consent_text,
        "consent_ip": record.consent_ip,
        "consent_user_agent": record.consent_user_agent,
        "consented_at": _iso(record.consented_at),
    }


def _profile_photo(user) -> dict[str, Any] | None:
    """The account's photo, in the bundle itself: the bundle is one JSON
    file, so the picture is base64 text (at most the few megabytes an upload
    may have, ``core.uploads``). One whose file is missing is named without
    its content. Any other failure to read it raises, a media volume that is
    not mounted included, so the task tries again rather than handing over an
    export that left it out."""
    if not user.image:
        return None
    name = user.image.name
    content = None
    try:
        with user.image.storage.open(name) as photo:
            content = base64.b64encode(photo.read()).decode("ascii")
    except FileNotFoundError:
        ensure_mounted(user.image.storage)
        logger.warning("GDPR export: the photo of user %s has no file", user.pk)
    return {
        "file_name": PurePosixPath(name).name,
        "content_base64": content,
    }


def compile_user_data(user) -> dict[str, Any]:
    """Return a JSON-serialisable dict capturing every row linked to ``user``.

    Fields that carry PII other users submitted about this user (e.g.
    a blog comment's parent comment author) are NOT traversed — the
    subject only has a right to data *about themselves*, not a graph
    dump of adjacent users.
    """
    profile = {
        "id": user.id,
        "uuid": str(user.uuid),
        "email": user.email,
        "username": user.username,
        "first_name": user.first_name,
        "last_name": user.last_name,
        "phone": str(user.phone) if user.phone else None,
        "birth_date": _iso(user.birth_date),
        "bio": user.bio,
        "language_code": user.language_code,
        "city": user.city,
        "zipcode": user.zipcode,
        "address": user.address,
        "place": user.place,
        "country_id": user.country_id,
        "region_id": user.region_id,
        "twitter": user.twitter,
        "linkedin": user.linkedin,
        "facebook": user.facebook,
        "instagram": user.instagram,
        "website": user.website,
        "youtube": user.youtube,
        "github": user.github,
        "photo": _profile_photo(user),
        "total_xp": user.total_xp,
        "loyalty_tier_id": user.loyalty_tier_id,
        "is_active": user.is_active,
        "created_at": _iso(user.created_at),
        "updated_at": _iso(user.updated_at),
    }

    addresses = [
        {
            "id": a.id,
            "title": a.title,
            "first_name": a.first_name,
            "last_name": a.last_name,
            "street": a.street,
            "street_number": a.street_number,
            "address_line_2": a.address_line_2,
            "city": a.city,
            "zipcode": a.zipcode,
            "country_id": a.country_id,
            "region_id": a.region_id,
            "floor": a.floor,
            "location_type": a.location_type,
            "phone": str(a.phone) if a.phone else None,
            "notes": a.notes,
            "is_main": a.is_main,
            "created_at": _iso(a.created_at),
        }
        for a in user.addresses.all()
    ]

    orders = []
    user_orders = list(
        _subject_orders(user).prefetch_related("items", "withdrawals__items")
    )
    reported = carrier_data([o.id for o in user_orders])
    for o in user_orders:
        orders.append(
            {
                "id": o.id,
                "uuid": str(o.uuid),
                "status": o.status,
                "payment_status": getattr(o, "payment_status", None),
                "amount_due": _serialize_money(o.amount_due),
                "shipping_price": _serialize_money(o.shipping_price),
                "total_price": _serialize_money(o.total_price),
                **export_order(o),
                "carrier": reported.get(o.id, {}),
                "created_at": _iso(o.created_at),
                "items": [
                    {
                        "id": it.id,
                        "product_id": it.product_id,
                        "quantity": it.quantity,
                        "price": _serialize_money(it.price),
                    }
                    for it in o.items.all()
                ],
            }
        )

    favourites = [
        {
            "id": f.id,
            "product_id": f.product_id,
            "created_at": _iso(f.created_at),
        }
        for f in ProductFavourite.objects.filter(user=user)
    ]

    reviews = []
    for r in ProductReview.objects.filter(user=user).prefetch_related(
        "translations"
    ):
        translations = {
            t.language_code: {"comment": t.comment}
            for t in r.translations.all()
        }
        reviews.append(
            {
                "id": r.id,
                "product_id": r.product_id,
                "rate": r.rate,
                "status": r.status,
                "translations": translations,
                "created_at": _iso(r.created_at),
            }
        )

    blog_comments = []
    for c in BlogComment.objects.filter(user=user).prefetch_related(
        "translations"
    ):
        translations = {
            t.language_code: {"content": t.content}
            for t in c.translations.all()
        }
        blog_comments.append(
            {
                "id": c.id,
                "post_id": c.post_id,
                "parent_id": getattr(c, "parent_id", None),
                "approved": c.approved,
                "translations": translations,
                "created_at": _iso(c.created_at),
            }
        )

    liked_posts = list(
        BlogPost.objects.filter(likes=user).values_list("id", flat=True)
    )

    quiz_rewards = [
        {
            "post_id": completion.post_id,
            "day": completion.day.isoformat(),
            "points": completion.points,
            "created_at": _iso(completion.created_at),
        }
        for completion in BlogQuizCompletion.objects.filter(user=user)
    ]

    notifications = []
    for nu in user.notification_users.select_related("notification"):
        n = nu.notification
        notifications.append(
            {
                "id": nu.id,
                "notification_id": n.id,
                "kind": getattr(n, "kind", None),
                "category": getattr(n, "category", None),
                "notification_type": getattr(n, "notification_type", None),
                "link": getattr(n, "link", None),
                "seen": nu.seen,
                "seen_at": _iso(getattr(nu, "seen_at", None)),
                "created_at": _iso(nu.created_at),
            }
        )

    subscriptions = [
        {
            "id": s.id,
            "topic_slug": s.topic.slug if s.topic_id else None,
            "topic_name": s.topic.name if s.topic_id else None,
            "status": s.status,
            "source": s.source,
            "email": s.email,
            "language": s.language,
            "consent_text": s.consent_text,
            "consent_ip": s.consent_ip,
            "consent_user_agent": s.consent_user_agent,
            "confirmation_sent_at": _iso(s.confirmation_sent_at),
            "confirmed_at": _iso(s.confirmed_at),
            "confirmed_ip": s.confirmed_ip,
            "unsubscribed_at": _iso(s.unsubscribed_at),
            "created_at": _iso(s.created_at),
        }
        for s in _subject_subscriptions(user).select_related("topic")
    ]

    product_alerts = [
        {
            "id": a.id,
            "product_id": a.product_id,
            "kind": a.kind,
            "email": a.email,
            "target_price": _serialize_money(a.target_price),
            "is_active": a.is_active,
            "notified_at": _iso(a.notified_at),
            "created_at": _iso(a.created_at),
        }
        for a in _subject_product_alerts(user)
    ]

    contact_messages = [
        {
            "id": c.id,
            "name": c.name,
            "email": c.email,
            "company": c.company,
            "phone": c.phone,
            "subject": c.subject,
            "message": c.message,
            "created_at": _iso(c.created_at),
        }
        for c in _subject_contact_messages(user)
    ]

    loyalty: dict[str, Any] = {
        "transactions": [
            {
                "id": t.id,
                "points": t.points,
                "transaction_type": getattr(t, "transaction_type", None),
                "description": getattr(t, "description", ""),
                "created_at": _iso(t.created_at),
            }
            for t in PointsTransaction.objects.filter(user=user)
        ],
        "points_balance": None,
        # The subject's side of a referral alone: that they were invited
        # and what inviting earned them, never the other person.
        "referral_code": ReferralCode.objects.filter(user=user)
        .values_list("code", flat=True)
        .first(),
        "invited_by_a_friend": Referral.objects.filter(friend=user).exists(),
        "referral_rewards": [
            {
                "points": reward.referrer_points,
                "points_taken_back": reward.referrer_points_taken_back,
                "taken_back_at": _iso(reward.taken_back_at),
                "created_at": _iso(reward.created_at),
            }
            for reward in ReferralReward.objects.filter(
                referral__referrer=user, referrer_points__gt=0
            )
        ],
    }

    # Search history the user generated while authenticated — the query
    # text plus the IP/user-agent captured at search time are all personal
    # data about the subject, so right-of-access must include them.
    search_history = [
        {
            "id": sq.id,
            "query": sq.query,
            "language_code": sq.language_code,
            "content_type": sq.content_type,
            "results_count": sq.results_count,
            "ip_address": sq.ip_address,
            "user_agent": sq.user_agent,
            "timestamp": _iso(sq.timestamp),
        }
        for sq in SearchQuery.objects.filter(user=user)
    ]

    checkout_visits = [
        {
            "checkout_at": _iso(visit.checkout_at),
            "last_reminder_at": _iso(visit.last_sent_at),
            "told_of_consent_at": _iso(visit.informed_at),
            "told_reminder_hours": visit.told_hours,
            "email": visit.email,
            **_reminder_consent(visit),
        }
        for visit in _subject_checkout_visits(user)
    ]
    reminder_consents = [
        {
            "last_reminder_at": _iso(consent.last_sent_at),
            **_reminder_consent(consent),
        }
        for consent in _subject_reminder_consents(user)
    ]

    # Current (unconverted) cart — one per user via the unique constraint.
    cart_row = Cart.objects.filter(user=user).prefetch_related("items").first()
    cart: dict[str, Any] | None = None
    if cart_row is not None:
        cart = {
            "id": cart_row.id,
            "uuid": str(cart_row.uuid),
            "last_activity": _iso(cart_row.last_activity),
            "created_at": _iso(cart_row.created_at),
            "items": [
                {
                    "id": ci.id,
                    "product_id": ci.product_id,
                    "quantity": ci.quantity,
                    "price_at_add": _serialize_money(ci.price_at_add),
                }
                for ci in cart_row.items.all()
            ],
        }

    return {
        "meta": {
            "exported_at": timezone.now().isoformat(),
            "site": tenant_site_name(),
            "schema_version": 1,
        },
        "profile": profile,
        "addresses": addresses,
        "orders": orders,
        "favourites": favourites,
        "reviews": reviews,
        "blog_comments": blog_comments,
        "liked_blog_posts": liked_posts,
        "blog_quiz_rewards": quiz_rewards,
        "notifications": notifications,
        "subscriptions": subscriptions,
        "product_alerts": product_alerts,
        "contact_messages": contact_messages,
        "loyalty": loyalty,
        "search_history": search_history,
        "cart": cart,
        "checkout_visits": checkout_visits,
        "checkout_reminder_consents": reminder_consents,
    }


def export_file_path(export: UserDataExport) -> str:
    """Return the relative path of ``export``'s JSON bundle.

    A rerun keeps the file it already named (a bundle written before
    v3.231.3 is named by its old token): writing a second one would
    leave the first where neither the expiry sweep nor an erasure finds it.
    """
    return export.file_path or f"{export.user_id}/{export.uuid}.json"


def remove_bundle(rel_path: str) -> bool:
    """Remove a bundle from private media; whether there was one. Raises
    ``OSError`` when it cannot tell or cannot remove it: ``os.path.exists``
    answers ``False`` for a file it may not reach, and a bundle taken for
    absent is never looked for again."""
    try:
        os.remove(os.path.join(get_export_location(), rel_path))
    except FileNotFoundError:
        return False
    return True


@transaction.atomic
def claim_export(export_id: int, *, retrying: bool) -> UserDataExport | None:
    """The export its task has to work on: marked as being compiled, or READY
    when only its email is left to send. ``None`` when there is nothing to do:

    * the account is gone;
    * the user has asked for another since, which an export that failed or
      was given up on lets them do: that one is theirs, and this one would be
      a second file and a second email, so it ends here;
    * it was given up on (:func:`fail_stuck_exports`) while its task waited in
      the queue. A *retrying* task takes up the row its own last attempt
      marked FAILED.
    """
    user_id = (
        UserDataExport.objects.filter(pk=export_id)
        .values_list("user_id", flat=True)
        .first()
    )
    if user_id is None or not lock_account(user_id):
        return None
    export = UserDataExport.objects.select_related("user").get(pk=export_id)
    if UserDataExport.objects.filter(
        user=export.user, pk__gt=export_id
    ).exists():
        fail_export(export_id, "Another export was requested since.")
        return None
    if export.is_ready:
        return export
    claimable = [
        UserDataExport.Status.PENDING,
        UserDataExport.Status.PROCESSING,
    ]
    if retrying:
        claimable.append(UserDataExport.Status.FAILED)
    claimed = UserDataExport.objects.filter(
        pk=export_id, status__in=claimable
    ).update(
        status=UserDataExport.Status.PROCESSING,
        error_message="",
        updated_at=timezone.now(),
    )
    return export if claimed else None


@transaction.atomic
def store_export(export_id: int, bundle: bytes) -> UserDataExport | None:
    """Write *bundle* to private media and mark its export READY, or return
    ``None`` and write nothing when the row is gone or was given up on.

    Both under the row's lock, which erasure (``_delete_export_files``) and
    :func:`fail_stuck_exports` take too: a bundle holds all the personal data
    of its subject, so none may be written after its row stopped naming it."""
    export = (
        UserDataExport.objects.select_for_update(of=("self",))
        .select_related("user")
        .filter(pk=export_id, status=UserDataExport.Status.PROCESSING)
        .first()
    )
    if export is None:
        return None
    rel_path = export_file_path(export)
    abs_path = os.path.join(get_export_location(), rel_path)
    os.makedirs(os.path.dirname(abs_path), exist_ok=True)
    with open(abs_path, "wb") as fh:
        fh.write(bundle)
    export.file_path = rel_path
    export.file_size = len(bundle)
    export.status = UserDataExport.Status.READY
    export.expires_at = timezone.now() + EXPORT_TTL
    export.save(
        update_fields=[
            "file_path",
            "file_size",
            "status",
            "expires_at",
            "updated_at",
        ]
    )
    return export


def _fail(export: UserDataExport, message: str) -> bool:
    """Remove what *export* (its row locked by the caller) has on disk and
    mark it FAILED. Returns ``False``, the row left as it is, when the file
    cannot be removed: the row is the only reference to it, and the next
    sweep tries again."""
    rel_path = export_file_path(export)
    try:
        remove_bundle(rel_path)
    except OSError:
        logger.exception(
            "Could not remove %s of export %s — leaving the row as it is for "
            "the next run",
            rel_path,
            export.pk,
        )
        return False

    export.status = UserDataExport.Status.FAILED
    export.error_message = message
    export.file_path = ""
    export.file_size = None
    export.expires_at = None
    export.save(
        update_fields=[
            "status",
            "error_message",
            "file_path",
            "file_size",
            "expires_at",
            "updated_at",
        ]
    )
    return True


@transaction.atomic
def fail_export(export_id: int, message: str) -> None:
    """Mark an unfinished export as FAILED and remove what it has on disk, if
    only half a bundle. Nothing to do when the row is gone with its account,
    or READY: another copy of the task finished it."""
    export = (
        UserDataExport.objects.unfinished()
        .select_for_update()
        .filter(pk=export_id)
        .first()
    )
    if export is not None:
        _fail(export, message)


def stuck_before() -> datetime:
    """An unfinished export not touched since this moment is dead."""
    return timezone.now() - EXPORT_STUCK_AFTER


@transaction.atomic
def fail_stuck_exports(before: datetime, *, user=None) -> tuple[int, int]:
    """Mark unfinished exports not touched since *before*
    (:func:`stuck_before`) as FAILED.

    Returns ``(failed, stranded)``: how many rows were marked ``FAILED`` and
    how many were left untouched because their bundle on disk could not be
    removed.
    """
    stuck = UserDataExport.objects.stuck(before)
    if user is not None:
        stuck = stuck.filter(user=user)
    # A worker killed after writing the file and before saving the row leaves
    # personal data on disk that no row names: ``_fail`` removes it.
    results = [
        _fail(export, "Export did not finish in time.")
        for export in stuck.select_for_update(skip_locked=True)
    ]
    return results.count(True), results.count(False)


@transaction.atomic
def request_export(user) -> tuple[UserDataExport, bool]:
    """The export *user* gets for asking now, and whether it is a new one
    whose task is still to be queued: the one in progress answers a second
    request. A dead one is marked ``FAILED`` first and never blocks."""
    lock_account(user.pk)
    # One limit for both: every unfinished export is dead or in flight.
    limit = stuck_before()
    fail_stuck_exports(limit, user=user)
    existing = (
        UserDataExport.objects.in_flight(limit)
        .filter(user=user)
        .order_by("-created_at")
        .first()
    )
    if existing is not None:
        return existing, False
    return UserDataExport.objects.create(user=user), True


def _delete_export_files(user) -> int:
    """Remove this user's GDPR export bundles from the private volume.
    The caller holds the account's lock (``lock_account``).

    Raises on a removal failure so the caller's transaction rolls back
    and the task retries, rather than committing a deletion that leaves
    unreferenced personal data behind.
    """
    removed = 0
    # Locked until the erasure commits: a task compiling an export right now
    # then finds the row gone and writes nothing (``store_export``).
    for export in UserDataExport.objects.select_for_update().filter(user=user):
        removed += remove_bundle(export_file_path(export))

    logger.info(
        "GDPR erasure: removed %s export bundle(s) for user %s",
        removed,
        user.pk,
    )
    return removed


@transaction.atomic
def anonymise_and_delete_user(user) -> dict[str, int]:
    """Right-to-erasure. Anonymises orders, then deletes the user row.

    Returns a tally of rows touched so the caller (and tests) can
    verify the blast radius. Everything happens inside a single
    transaction — a failure halfway through leaves the user intact.

    Why anonymise rather than delete orders:
      - Tax authorities mandate invoice retention for years
      - Stripe reconciliation reads ``order.email`` / ``order.first_name``
      - Hard-deleting cascades to OrderItem + PaymentTransaction which
        breaks finance reports

    The ``Order.user`` FK is nulled and all personal fields on the
    order are replaced with placeholders; the invoice (if any) keeps
    its ``buyer_snapshot`` — that snapshot is a legal document and
    cannot be scrubbed retroactively without invalidating the invoice.
    """
    counts: dict[str, int] = {}

    placeholder_email = f"deleted-{uuid.uuid4().hex[:12]}@deleted.invalid"
    placeholder_name = PLACEHOLDER_NAME

    # The cart, the account, then the orders: the order a checkout takes them
    # in, which would otherwise wait for the account while the delete of its
    # cart, last below, waits for the checkout.
    list(
        Cart.objects.select_for_update()
        .filter(user=user)
        .values_list("pk", flat=True)
    )
    lock_account(user.pk)
    order_ids = list(_subject_orders(user).values_list("id", flat=True))
    # The orders are kept (tax law, payment reconciliation, finance
    # reports), cleared of the buyer's data and every copy of it: the
    # carriers' records, the typed cancel reason where the cancel flow
    # copied it. ``order.privacy`` holds what that is.
    counts.update(erase_orders(order_ids, placeholder_email=placeholder_email))

    # Order history rows document the state transitions of an order we
    # are legally required to keep, so the rows stay — but the request
    # metadata on them is the subject's own network identity, which has
    # no place in a retained financial record.
    counts["order_history_scrubbed"] = OrderHistory.objects.filter(
        user=user
    ).update(ip_address=None, user_agent="")

    # Product alerts are single-shot opt-ins — just delete them, no
    # historical value to preserve. The guest ones made with a verified
    # address are the subject's too (the export includes them), and they
    # do not cascade with the account. Read before the EmailAddress rows
    # go below.
    counts["product_alerts"] = _subject_product_alerts(user).delete()[0]

    # The account's own goes with its cart; a guest cart that holds a
    # verified address and its consent does not, and keeps only that its
    # box was ticked, as when the reminders end for any other reason.
    visits = _subject_checkout_visits(user)
    counts["checkout_visits"] = (
        visits.filter(cart__user=user).delete()[0] + visits.forget_address()
    )
    counts["checkout_reminder_consents"] = _subject_reminder_consents(
        user
    ).delete()[0]

    # Contact-form messages carry no account link, only the address the
    # sender typed, and the export includes the ones from a verified
    # address. Deleted through the ORM so the attachment rows cascade and
    # ``contact.signals.delete_attachment_file`` has their bytes removed once
    # this commits.
    counts["contact_messages"] = _subject_contact_messages(user).delete()[0]

    # The account's own subscriptions cascade with the user row; guest
    # newsletter rows made with one of its verified addresses do not,
    # and they are the subject's data too (address + consent record).
    # Read before the EmailAddress rows go below.
    counts["guest_subscriptions"] = _guest_subscriptions(user).delete()[0]

    # Search history is behavioural data about the subject and nothing
    # else: the query text is theirs, and the row also carries the IP,
    # user agent and session key it was made from. Nulling the FK — all
    # SET_NULL does on its own — leaves every one of those in place.
    # Analytics aggregates recompute without them.
    counts["search_queries"] = SearchQuery.objects.filter(user=user).delete()[0]

    # Conversions-API logs hold a payload of identifiers hashed for
    # Meta's matching. Hashing here is pseudonymisation, not anonymity —
    # a stable hash exists precisely so the subject can be recognised —
    # and these rows are replay aids for incident debugging with no
    # retention duty behind them.
    # A guest order of the subject's logs with no user: found by its order.
    counts["meta_capi_events"] = MetaCapiEventLog.objects.filter(
        Q(user=user) | Q(order_id__in=order_ids)
    ).delete()[0]

    # Redemptions hang off a retained order, so the row stays and only
    # the denormalised address goes.
    counts["promotion_redemptions_scrubbed"] = (
        PromotionRedemption.objects.filter(
            Q(user=user) | Q(order_id__in=order_ids)
        ).update(email="")
    )
    # A personal code ends with the account: the subject's own, and one bound
    # to a verified address alone, in one write, so it is never active without
    # its owner. Another account's code only loses the subject's address.
    emails = _verified_emails(user)
    counts["promotion_codes_scrubbed"] = PromotionCode.objects.of_account(
        user, emails
    ).update(assigned_to_email="", is_active=False, owner_deleted=True)
    counts["promotion_codes_scrubbed"] += (
        PromotionCode.objects.of_others_naming(user, emails).update(
            assigned_to_email=""
        )
    )

    # Gift cards are bearer instruments: the balance and the code must
    # survive, or erasing a buyer would destroy a stranger's money. Only
    # the SUBJECT's side of each row is scrubbed, and which side that is
    # depends on which FK points at them:
    #
    #   issued_to == subject → they are the recipient, so
    #                          recipient_email/recipient_name are theirs.
    #   buyer == subject     → they are the purchaser, so
    #                          buyer_email/sender_name are theirs, while
    #                          the recipient fields belong to a third
    #                          party still holding a live card.
    counts["giftcards_scrubbed"] = GiftCard.objects.filter(
        issued_to=user
    ).update(recipient_email="", recipient_name=placeholder_name)
    counts["giftcard_purchases_scrubbed"] = GiftCardPurchase.objects.filter(
        buyer=user
    ).update(buyer_email=placeholder_email, sender_name=placeholder_name)

    # Right-of-access bundles are the single most complete copy of the
    # subject's data the system produces, and UserDataExport.user is
    # CASCADE — so deleting the account took the rows and left the JSON
    # on the private-media PVC with nothing left pointing at it. The
    # expiry sweep walks rows, so it would never see them again.
    #
    # Deleted before user.delete() cascades the rows, and a failure is
    # raised rather than logged: the task retries, and the retry is
    # idempotent because a file already removed on a failed attempt is
    # simply not there the next time.
    counts["export_files_deleted"] = _delete_export_files(user)

    # The one PROTECT FK to UserAccount, and the reason erasure was
    # impossible for anyone who had ever authored a post: user.delete()
    # raised ProtectedError, the atomic rolled everything back, and the
    # account stayed exactly as it was — after the endpoint had already
    # revoked the caller's tokens and told them they were being deleted.
    # BlogPost.author is SET_NULL, so the articles stay published (they
    # are the store's content) while the authorship identity, including
    # the translated bio, goes with the row.
    counts["blog_authors"] = BlogAuthor.objects.filter(user=user).delete()[0]

    counts["knox_tokens"] = AuthToken.objects.filter(user=user).delete()[0]

    # allauth is a declared runtime dependency and all four of its apps
    # (account, socialaccount, mfa, usersessions) are unconditionally in
    # INSTALLED_APPS, so these imports cannot fail — the process would
    # not have started. The ImportError guards that stood here described
    # a supported configuration that does not exist, and their `else:`
    # shape hid the deletes one level deeper than the rest of the
    # function.
    #
    # There is no `except` of any kind, and that is the other half: a
    # broad one used to swallow DELETE failures, and this function
    # documents that "a failure halfway through leaves the user intact"
    # before going on to log "GDPR deletion complete". A failure now
    # propagates, the atomic rolls back, and the claim stays true.
    counts["email_addresses"] = EmailAddress.objects.filter(user=user).delete()[
        0
    ]
    counts["social_accounts"] = SocialAccount.objects.filter(
        user=user
    ).delete()[0]
    counts["authenticators"] = Authenticator.objects.filter(user=user).delete()[
        0
    ]
    counts["user_sessions"] = UserSession.objects.filter(user=user).delete()[0]

    user_id = user.id
    user.delete()
    counts["user_deleted"] = 1

    logger.info(
        "GDPR deletion complete for user %s — counts=%s", user_id, counts
    )
    return counts
