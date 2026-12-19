from django.contrib.postgres.aggregates import BoolOr
from django.db import transaction
from django.db.models import Count, Q
from rest_framework.decorators import action
from rest_framework.response import Response

from core.api.views import BaseModelViewSet


class BlogLikeViewSet(BaseModelViewSet):
    @action(detail=True, methods=["PUT"])
    def like(self, request, pk=None):
        return self._set_like(request.user, liked=True)

    @action(detail=True, methods=["DELETE"])
    def unlike(self, request, pk=None):
        return self._set_like(request.user, liked=False)

    def like_changed(self, target) -> None:
        """Run after this account's like was added to or removed from target."""

    @transaction.atomic
    def _set_like(self, user, *, liked: bool):
        # Conflict suppression protects the through row, but two concurrent
        # adds could still both save the post or notify the comment owner.
        self.lock_object_for_update()
        target = self.get_object()
        if target.likes.filter(pk=user.pk).exists() != liked:
            if liked:
                target.likes.add(user)
            else:
                target.likes.remove(user)
            self.like_changed(target)

        # Count and membership must describe the same database snapshot.
        state = target.likes.aggregate(
            likes_count=Count("pk"),
            user_has_liked=BoolOr(Q(pk=user.pk), default=False),
        )
        serializer = self.get_response_serializer()
        return Response(serializer(state).data)
