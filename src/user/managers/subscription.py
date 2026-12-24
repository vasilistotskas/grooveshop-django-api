from __future__ import annotations

from typing import Self

from django.db.models import Exists, OuterRef, Q

from core.managers import (
    OptimizedManager,
    OptimizedQuerySet,
    TranslatableOptimizedManager,
    TranslatableOptimizedQuerySet,
)
lazy from user.models.subscription import SubscriptionTopic


class SubscriptionTopicQuerySet(TranslatableOptimizedQuerySet):
    """
    Optimized QuerySet for SubscriptionTopic model.

    Provides `for_list()` and `for_detail()` methods for consistent
    query optimization across ViewSets.
    """

    def active(self) -> Self:
        """Filter only active topics."""
        return self.filter(is_active=True)

    def by_category(self, category) -> Self:
        """Filter by category."""
        return self.filter(category=category)

    def default_topics(self) -> Self:
        """Get topics that are default subscriptions."""
        return self.filter(is_default=True, is_active=True)

    def default_newsletter(self) -> Self:
        """The tenant's default newsletter topic — the one the storefront
        newsletter form subscribes to. A DB constraint holds it to at
        most one row, so ``.first()`` on this is the answer, not a pick.
        """
        return self.filter(
            is_default=True, is_active=True, category="NEWSLETTER"
        )

    def newsletters(self) -> Self:
        """The topics the newsletter form may subscribe a visitor to. Only
        newsletters: what the visitor ticks says so, and it is stored as the
        proof of their consent, so it must be true of the topic."""
        return self.filter(is_active=True, category="NEWSLETTER").named()

    def named(self) -> Self:
        """Topics named in every language they have, and in at least one.
        The newsletter form asks for consent to a newsletter by its name,
        so a topic with a blank name in the language a visitor reads
        cannot take sign-ups."""
        translations = self.model._parler_meta.root_model.objects.filter(
            master=OuterRef("pk")
        )
        return self.filter(Exists(translations)).exclude(
            Exists(translations.filter(name=""))
        )

    def for_list(self) -> Self:
        """
        Optimized queryset for list views.
        Includes translations and subscriber counts.
        """
        return self.with_translations()

    def for_detail(self) -> Self:
        """
        Optimized queryset for detail views.
        Includes all related data.
        """
        return self.for_list()


class SubscriptionTopicManager(TranslatableOptimizedManager):
    """
    Manager for SubscriptionTopic model with optimized queryset methods.

    Methods not explicitly defined are automatically delegated to
    SubscriptionTopicQuerySet via __getattr__.
    """

    queryset_class = SubscriptionTopicQuerySet

    def get_queryset(self) -> SubscriptionTopicQuerySet:
        return SubscriptionTopicQuerySet(self.model, using=self._db)

    def for_list(self) -> SubscriptionTopicQuerySet:
        """Get optimized queryset for list views."""
        return self.get_queryset().for_list()

    def for_detail(self) -> SubscriptionTopicQuerySet:
        """Get optimized queryset for detail views."""
        return self.get_queryset().for_detail()


class UserSubscriptionQuerySet(OptimizedQuerySet):
    """
    Optimized QuerySet for UserSubscription model.

    Provides `for_list()` and `for_detail()` methods for consistent
    query optimization across ViewSets.
    """

    def active(self) -> Self:
        """Filter only active subscriptions."""
        return self.filter(status="ACTIVE")

    def mailable(self) -> Self:
        """The subscriptions a campaign may be mailed to, as far as the row
        and its topic say: ACTIVE, confirmed where the topic asks for it, on
        an active topic campaigns are written to. The address's own refusals
        come on top (``newsletter.audience``; ``docs/emails/topics.md``)."""
        return self.active().filter(
            Q(confirmed_at__isnull=False)
            | Q(topic__requires_confirmation=False),
            topic__is_active=True,
            topic__category__in=sorted(SubscriptionTopic.CAMPAIGN_CATEGORIES),
        )

    def pending(self) -> Self:
        """Filter pending subscriptions."""
        return self.filter(status="PENDING")

    def for_user(self, user) -> Self:
        """Filter subscriptions for a specific user."""
        return self.filter(user=user)

    def for_list(self) -> Self:
        """
        Optimized queryset for list views.
        Includes user and topic with translations.
        """
        return self.select_related(
            "user",
            "topic",
        ).prefetch_related(
            "topic__translations",
        )

    def for_detail(self) -> Self:
        """
        Optimized queryset for detail views.
        Includes all related data.
        """
        return self.for_list()


class UserSubscriptionManager(OptimizedManager):
    """
    Manager for UserSubscription model with optimized queryset methods.

    Methods not explicitly defined are automatically delegated to
    UserSubscriptionQuerySet via __getattr__.
    """

    queryset_class = UserSubscriptionQuerySet

    def get_queryset(self) -> UserSubscriptionQuerySet:
        return UserSubscriptionQuerySet(self.model, using=self._db)

    def for_list(self) -> UserSubscriptionQuerySet:
        """Get optimized queryset for list views."""
        return self.get_queryset().for_list()

    def for_detail(self) -> UserSubscriptionQuerySet:
        """Get optimized queryset for detail views."""
        return self.get_queryset().for_detail()
