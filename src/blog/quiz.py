"""What finishing a post's quiz pays a signed-in customer (django#1087).

The quiz is answered in the browser, the right answers being public: the
reward is for finishing, so nothing here reads an answer.
"""

from dataclasses import dataclass
from uuid import uuid4

from allauth.account.models import EmailAddress
from django.db import transaction
from django.utils import timezone

from blog.enum import BlogQuizReason
from blog.models.post import BlogPost
from blog.models.quiz import BlogQuizCompletion
from core.store_settings import store_settings
from loyalty import descriptions
from loyalty.services import LoyaltyService
from user.models.account import UserAccount


@dataclass(frozen=True)
class QuizReward:
    points: int
    reason: BlogQuizReason | None = None


@transaction.atomic
def reward_quiz(post: BlogPost, user: UserAccount) -> QuizReward:
    """Pay *user* for finishing the quiz of *post*, once.

    A completion is recorded only with its points, so a reader refused for a
    reason that may pass (an address not yet verified, the day's limit, a
    store that does not pay yet) earns them by finishing again later.
    """
    # One reward at a time per account: two requests, for one post or two,
    # would both read the same rows and both pay.
    UserAccount.objects.select_for_update().get(pk=user.pk)
    completions = BlogQuizCompletion.objects.filter(user=user)
    if completions.filter(post=post).exists():
        return QuizReward(0, BlogQuizReason.ALREADY_COMPLETED)
    if not LoyaltyService.is_enabled():
        return QuizReward(0, BlogQuizReason.LOYALTY_OFF)
    values = store_settings(("LOYALTY_QUIZ_POINTS", "LOYALTY_QUIZ_DAILY_LIMIT"))
    points = values["LOYALTY_QUIZ_POINTS"]
    if not points:
        return QuizReward(0, BlogQuizReason.NO_POINTS)
    if not EmailAddress.objects.filter(user=user, verified=True).exists():
        return QuizReward(0, BlogQuizReason.UNVERIFIED_EMAIL)
    today = timezone.localdate()
    if (
        completions.filter(day=today).count()
        >= values["LOYALTY_QUIZ_DAILY_LIMIT"]
    ):
        return QuizReward(0, BlogQuizReason.DAILY_LIMIT)
    BlogQuizCompletion.objects.create(
        user=user, post=post, day=today, points=points
    )
    LoyaltyService.grant_bonus(
        user,
        points,
        description=descriptions.QUIZ_REWARD,
        transaction_id=uuid4(),
    )
    return QuizReward(points)
