from __future__ import annotations

from django.utils.translation import gettext_lazy as _
from drf_spectacular.utils import (
    OpenApiParameter,
    extend_schema,
)
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from core.api.serializers import ErrorResponseSerializer
from notification.models.notification import Notification
from notification.models.user import NotificationUser
from notification.serializers.notification import (
    NotificationIdsSerializer,
    NotificationSerializer,
)


# `@extend_schema` over `@api_view` is drf-spectacular's own documented
# pattern (see its FAQ). The suppressions on the decorators below are a ty
# limitation, not a defect here: `djangorestframework-stubs` declares
# `AsView` as `Protocol[_View]` with `__call__: _View` — an attribute
# annotated with the class's own TypeVar — and ty will not resolve that
# into callability when checking `TypeVar F, bound=Callable[..., Any]`.
# Reduced to 25 lines with no Django involved: the same Protocol with a
# concrete `__call__: Callable[..., Any]` passes, the generic form fails.
# Upstream master still declares it the same way, so a stubs bump does
# not help. Suppressed per line rather than per file so real
# argument-type errors in these modules are still reported.
@extend_schema(  # ty: ignore[invalid-argument-type]
    operation_id="getNotificationsByIds",
    summary=_("Returns the notifications for a list of ids."),
    description=_("Returns the notifications for a list of ids."),
    tags=["Notifications"],
    parameters=[
        OpenApiParameter(
            name="seen",
            type=bool,
            location=OpenApiParameter.QUERY,
            required=False,
            description=_(
                "Filter notifications by seen status. If false, returns only unseen notifications."
            ),
        ),
    ],
    request=NotificationIdsSerializer,
    responses={
        200: NotificationSerializer(many=True),
        400: ErrorResponseSerializer,
        404: ErrorResponseSerializer,
    },
    methods=["POST"],
)
@api_view(["POST"])
@permission_classes([IsAuthenticated])
def notifications_by_ids(request):
    seen_query = request.query_params.get("seen", None)
    ids_serializer = NotificationIdsSerializer(data=request.data)
    ids_serializer.is_valid(raise_exception=True)
    notification_ids = ids_serializer.validated_data["ids"][:500]

    if not notification_ids:
        return Response(
            {
                "error": _("No notification ids provided."),
                "detail": _("No notification ids provided."),
                "code": "notification_ids_required",
            },
            status=status.HTTP_400_BAD_REQUEST,
        )

    notifications = Notification.objects.filter(
        id__in=notification_ids,
        notification_users__user=request.user,
    ).distinct()

    if seen_query is not None:
        user = request.user
        seen_value = seen_query.lower() == "true"

        if seen_value:
            notifications = notifications.filter(
                notification_users__user=user,
                notification_users__seen=True,
            )
        else:
            seen_notification_ids = NotificationUser.objects.filter(
                user=user, notification_id__in=notification_ids, seen=True
            ).values_list("notification_id", flat=True)

            notifications = notifications.exclude(id__in=seen_notification_ids)

    if not notifications.exists():
        return Response(
            {
                "error": _("No notifications found for the provided ids."),
                "detail": _("No notifications found for the provided ids."),
                "code": "notifications_not_found",
            },
            status=status.HTTP_404_NOT_FOUND,
        )

    serializer = NotificationSerializer(notifications, many=True)
    return Response(serializer.data)
