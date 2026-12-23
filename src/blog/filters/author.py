from django.db.models import Q
from django.utils.translation import gettext_lazy as _
from django_filters import rest_framework as filters

from blog.models.author import BlogAuthor
from core.filters.camel_case_filters import CamelCaseTimeStampFilterSet
from core.filters.core import UUIDFilterMixin


class BlogAuthorFilter(UUIDFilterMixin, CamelCaseTimeStampFilterSet):
    user = filters.NumberFilter(
        field_name="user__id",
        lookup_expr="exact",
        help_text=_("Filter by user ID"),
    )
    has_website = filters.BooleanFilter(
        method="filter_has_website",
        help_text=_("Filter authors who have/don't have a website"),
    )
    website = filters.CharFilter(
        field_name="website",
        lookup_expr="icontains",
        help_text=_("Filter by website URL (partial match)"),
    )

    bio = filters.CharFilter(
        field_name="translations__bio",
        lookup_expr="icontains",
        help_text=_("Filter by bio content (partial match)"),
    )

    min_posts = filters.NumberFilter(
        method="filter_min_posts",
        help_text=_("Filter authors with at least X posts"),
    )
    max_posts = filters.NumberFilter(
        method="filter_max_posts",
        help_text=_("Filter authors with at most X posts"),
    )
    has_posts = filters.BooleanFilter(
        method="filter_has_posts",
        help_text=_("Filter authors who have/don't have posts"),
    )

    min_total_likes = filters.NumberFilter(
        method="filter_min_total_likes",
        help_text=_(
            "Filter authors with at least X total likes across all posts"
        ),
    )
    has_likes = filters.BooleanFilter(
        method="filter_has_likes",
        help_text=_("Filter authors who have/don't have likes on their posts"),
    )

    class Meta:
        model = BlogAuthor
        fields = {
            "created_at": ["gte", "lte", "date"],
            "updated_at": ["gte", "lte", "date"],
            "uuid": ["exact"],
            "id": ["exact", "in"],
            "website": ["exact", "icontains"],
            "user": ["exact"],
        }

    def filter_has_website(self, queryset, name, value):
        """Filter authors who have/don't have a website"""
        if value is True:
            return queryset.exclude(
                Q(website__isnull=True) | Q(website__exact="")
            )
        elif value is False:
            return queryset.filter(
                Q(website__isnull=True) | Q(website__exact="")
            )
        return queryset

    # The counting filters read ``BlogAuthorQuerySet.with_engagement``
    # (published posts only — the figures the list shows), which the
    # list queryset already carries; ``_engaged`` adds it otherwise.

    @staticmethod
    def _engaged(queryset):
        if "number_of_posts" in queryset.query.annotations:
            return queryset
        return queryset.with_engagement()

    def filter_min_posts(self, queryset, name, value):
        """Filter authors with at least X published posts"""
        if value is not None and value >= 0:
            return self._engaged(queryset).filter(number_of_posts__gte=value)
        return queryset

    def filter_max_posts(self, queryset, name, value):
        """Filter authors with at most X published posts"""
        if value is not None and value >= 0:
            return self._engaged(queryset).filter(number_of_posts__lte=value)
        return queryset

    def filter_has_posts(self, queryset, name, value):
        """Filter authors who have/don't have published posts"""
        if value is None:
            return queryset
        engaged = self._engaged(queryset)
        return (
            engaged.filter(number_of_posts__gt=0)
            if value
            else engaged.filter(number_of_posts=0)
        )

    def filter_min_total_likes(self, queryset, name, value):
        """Filter authors with at least X likes across published posts"""
        if value is not None and value >= 0:
            return self._engaged(queryset).filter(
                total_likes_received__gte=value
            )
        return queryset

    def filter_has_likes(self, queryset, name, value):
        """Filter authors who have/don't have likes on published posts"""
        if value is None:
            return queryset
        engaged = self._engaged(queryset)
        return (
            engaged.filter(total_likes_received__gt=0)
            if value
            else engaged.filter(total_likes_received=0)
        )
