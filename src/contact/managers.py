from __future__ import annotations

from typing import Self

from core.managers import OptimizedManager, OptimizedQuerySet


class ContactQuerySet(OptimizedQuerySet):
    """
    Optimized QuerySet for Contact model.

    Provides chainable methods for common operations and
    standardized `for_list()` and `for_detail()` methods.
    """

    def for_list(self) -> Self:
        """
        Optimized queryset for list views.

        Simple model with no relations to prefetch.
        """
        return self

    def for_detail(self) -> Self:
        """
        Optimized queryset for detail views.

        Same as for_list() for this simple model.
        """
        return self.for_list()

    def by_email_domain(self, domain: str) -> Self:
        return self.filter(email__iendswith=f"@{domain}")


class ContactManager(OptimizedManager):
    """
    Manager for Contact model with optimized queryset methods.

    Most methods are automatically delegated to ContactQuerySet
    via __getattr__. Only for_list() and for_detail() are explicitly
    defined for IDE support.

    Usage in ViewSet:
        def get_queryset(self):
            if self.action == "list":
                return Contact.objects.for_list()
            return Contact.objects.for_detail()
    """

    queryset_class = ContactQuerySet

    def get_queryset(self) -> ContactQuerySet:
        return ContactQuerySet(self.model, using=self._db)

    def filter(self, *args, **kwargs) -> ContactQuerySet:
        return self.get_queryset().filter(*args, **kwargs)

    def exclude(self, *args, **kwargs) -> ContactQuerySet:
        return self.get_queryset().exclude(*args, **kwargs)

    def annotate(self, *args, **kwargs) -> ContactQuerySet:
        return self.get_queryset().annotate(*args, **kwargs)

    def by_email_domain(self, domain: str) -> ContactQuerySet:
        return self.get_queryset().by_email_domain(domain)

    def for_list(self) -> ContactQuerySet:
        """Return optimized queryset for list views."""
        return self.get_queryset().for_list()

    def for_detail(self) -> ContactQuerySet:
        """Return optimized queryset for detail views."""
        return self.get_queryset().for_detail()


class FeedbackQuerySet(OptimizedQuerySet):
    """
    Optimized QuerySet for Feedback model.

    Provides chainable methods for common operations and
    standardized `for_list()` and `for_detail()` methods.
    """

    def for_list(self) -> Self:
        """
        Optimized queryset for list views.

        Simple model with no relations to prefetch.
        """
        return self

    def for_detail(self) -> Self:
        """
        Optimized queryset for detail views.

        Same as for_list() for this simple model.
        """
        return self.for_list()

    def by_rating(self, rating) -> Self:
        return self.filter(rating=rating)

    def by_category(self, category) -> Self:
        return self.filter(category=category)


class FeedbackManager(OptimizedManager):
    """
    Manager for Feedback model with optimized queryset methods.

    Most methods are automatically delegated to FeedbackQuerySet
    via __getattr__. Only for_list() and for_detail() are explicitly
    defined for IDE support.

    Usage in ViewSet:
        def get_queryset(self):
            if self.action == "list":
                return Feedback.objects.for_list()
            return Feedback.objects.for_detail()
    """

    queryset_class = FeedbackQuerySet

    def get_queryset(self) -> FeedbackQuerySet:
        return FeedbackQuerySet(self.model, using=self._db)

    def for_list(self) -> FeedbackQuerySet:
        """Return optimized queryset for list views."""
        return self.get_queryset().for_list()

    def for_detail(self) -> FeedbackQuerySet:
        """Return optimized queryset for detail views."""
        return self.get_queryset().for_detail()
