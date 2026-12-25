"""The store's answer to a review: every write of it, and its rules.

One path for whoever writes (the admin today, a confirmed AI proposal
later): the text is checked, the review is locked, and the write goes
through ``save``/``delete`` so that the history row and the purge of the
storefront's reviews (the ``products`` cache surface) follow.
"""

from __future__ import annotations

import unicodedata
from typing import Any

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from core.utils.links import first_link
from core.utils.redaction import first_contact_detail
from emails import optout
from emails.registry import registry
from product.enum.review import ReviewStatus
from product.models.review import ProductReview
from product.models.review_answer import ANSWER_MAX_LENGTH, ReviewAnswer
from tenant import celery as tenant_celery
from user.services import subscription
lazy from product import tasks as product_tasks
lazy from user.models.account import UserAccount

#: The email that tells a customer of the answer (``product.emails``).
ANSWERED_EMAIL = "product.review_answered"

ANSWER_EMPTY = "answer_empty"
ANSWER_TOO_LONG = "answer_too_long"
ANSWER_HAS_CONTACT_DETAILS = "answer_has_contact_details"
ANSWER_HAS_LINK = "answer_has_link"
ANSWER_LANGUAGE_UNKNOWN = "answer_language_unknown"
REVIEW_NOT_APPROVED = "review_not_approved"
REVIEW_GONE = "review_gone"


def _is_blank(text: str) -> bool:
    """Whether nothing in ``text`` shows: only spaces, line breaks and
    invisible characters (a zero-width space, which ``strip`` keeps)."""
    return all(unicodedata.category(char)[0] in "ZC" for char in text)


def clean_answer(text: str) -> str:
    """The answer as it is stored, or a ``ValidationError`` saying why it is
    refused. Everybody reads it on the product page, so it holds no email
    address, no phone number and no link."""
    text = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    if _is_blank(text):
        raise ValidationError(_("Write an answer."), code=ANSWER_EMPTY)
    if len(text) > ANSWER_MAX_LENGTH:
        raise ValidationError(
            _("An answer has at most %(limit)d characters; this has %(size)d."),
            code=ANSWER_TOO_LONG,
            params={"limit": ANSWER_MAX_LENGTH, "size": len(text)},
        )
    if detail := first_contact_detail(text):
        raise ValidationError(
            _(
                "The answer has an email address, or a number that can be a "
                'phone: "%(detail)s". Everybody reads it on the product page, '
                "so take it out."
            ),
            code=ANSWER_HAS_CONTACT_DETAILS,
            params={"detail": detail},
        )
    if link := first_link(text):
        raise ValidationError(
            _(
                'The answer has a link: "%(link)s". Take it out, or put a '
                "space after the full stop if it is none."
            ),
            code=ANSWER_HAS_LINK,
            params={"link": link},
        )
    return text


def _locked(review_id: Any) -> ProductReview:
    review = (
        ProductReview.objects.select_for_update().filter(pk=review_id).first()
    )
    if review is None:
        raise ValidationError(
            _("The review no longer exists."), code=REVIEW_GONE
        )
    return review


@transaction.atomic
def answer_review(
    user: Any, review_id: Any, *, text: str, language: str
) -> ReviewAnswer:
    """Write the store's answer to a review, or change the one it has.

    Only an approved review is answered: the answer is public the moment it
    is written, under a review shoppers can read. The same text again
    changes nothing. The first answer tells the customer, if they asked to
    be told (``product.tasks.send_review_answer_notice``).
    """
    text = clean_answer(text)
    if language not in dict(settings.LANGUAGES):
        raise ValidationError(
            _("Unknown language: %(language)s."),
            code=ANSWER_LANGUAGE_UNKNOWN,
            params={"language": language},
        )
    review = _locked(review_id)
    if review.status != ReviewStatus.TRUE:
        raise ValidationError(
            _("Approve the review first: only an approved one is answered."),
            code=REVIEW_NOT_APPROVED,
        )
    answer = review.store_answer
    is_new = answer is None
    if answer is None:
        answer = ReviewAnswer(review=review)
    elif (answer.text, answer.language_code) == (text, language):
        return answer
    else:
        answer.edited_at = timezone.now()
    answer.text = text
    answer.language_code = language
    answer.written_by_staff = user
    answer._history_user = user
    answer.save()
    if is_new and review.notify_on_answer and not review.answer_notified_at:
        tenant_celery.dispatch_on_commit(
            product_tasks.send_review_answer_notice,
            kwargs={"review_id": review.pk},
        )
    return answer


@transaction.atomic
def remove_answer(user: Any, review_id: Any) -> bool:
    """Take the store's answer off the review, whatever the review's status.
    Its history keeps the text and who removed it. False when it had none."""
    answer = _locked(review_id).store_answer
    if answer is None:
        return False
    answer._history_user = user
    answer.delete()
    return True


def lock_customer(user_pk: int) -> UserAccount | None:
    """The customer's account and then every review of theirs, locked until
    the transaction ends; ``None`` when the account was deleted.

    Taken before anything else of a write by the customer, which can change
    their other reviews too (``renew_consent``): the account first, as the
    erasure takes them, and the reviews in id order, as a bulk approval does
    (``admin.bulk.update_each``), so none of them deadlocks with another.
    """
    account = subscription.lock_account(user_pk)
    list(
        ProductReview._base_manager.select_for_update(no_key=True)
        .filter(user_id=user_pk)
        .order_by("pk")
        .values_list("pk", flat=True)
    )
    return account


def renew_consent(account: UserAccount, review: ProductReview) -> None:
    """*account* just asked, on *review*, to be told of the store's answer:
    a later choice than an opt-out that stops that email, so it lifts it, for
    this email type alone.

    The opt-out is kept per type, so lifting it would free the emails of the
    other reviews they had asked about before they stopped them. Those wishes
    end here, as the topics of a lifted newsletter refusal do
    (``user.services.subscription``), and each can be made again on its own.

    A wish that ends takes its in-app notification along: a review has one
    wish for both. The caller holds the customer's rows (``lock_customer``).
    """
    if not optout.is_opted_out(account.email, registry.get(ANSWERED_EMAIL)):
        return
    ProductReview.objects.filter(
        user=account, notify_on_answer=True, answer_notified_at__isnull=True
    ).exclude(pk=review.pk).update(notify_on_answer=False)
    subscription.set_marketing_preferences(
        account.pk, choices={ANSWERED_EMAIL: True}
    )
