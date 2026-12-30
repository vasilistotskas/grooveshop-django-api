from django.urls import path

from notification.views import push
from notification.views.notification import notifications_by_ids
from notification.views.user import NotificationUserViewSet
from notification.views.websocket import create_websocket_ticket

urlpatterns = [
    path(
        "notification/push/subscribe",
        push.SubscribeView.as_view(),
        name="push-subscribe",
    ),
    path(
        "notification/push/unsubscribe",
        push.UnsubscribeView.as_view(),
        name="push-unsubscribe",
    ),
    path(
        "notification/push/devices",
        push.DevicesView.as_view(),
        name="push-devices",
    ),
    path(
        "notification/push/devices/<int:pk>",
        push.DeleteDeviceView.as_view(),
        name="push-delete",
    ),
    path(
        "notification/ids",
        notifications_by_ids,
        name="notifications-by-ids",
    ),
    path(
        "websocket/ticket",
        create_websocket_ticket,
        name="websocket-ticket",
    ),
    path(
        "notification/user/unseen_count",
        NotificationUserViewSet.as_view({"get": "unseen_count"}),
        name="notification-user-unseen-count",
    ),
    path(
        "notification/user/mark_all_as_seen",
        NotificationUserViewSet.as_view({"post": "mark_all_as_seen"}),
        name="notification-user-mark-all-as-seen",
    ),
    path(
        "notification/user/mark_all_as_unseen",
        NotificationUserViewSet.as_view({"post": "mark_all_as_unseen"}),
        name="notification-user-mark-all-as-unseen",
    ),
    path(
        "notification/user/mark_as_seen",
        NotificationUserViewSet.as_view({"post": "mark_as_seen"}),
        name="notification-user-mark-as-seen",
    ),
    path(
        "notification/user/mark_as_unseen",
        NotificationUserViewSet.as_view({"post": "mark_as_unseen"}),
        name="notification-user-mark-as-unseen",
    ),
    path(
        # No POST/create: NotificationUser rows are created server-side when
        # a notification is delivered. A client-facing create let any user
        # attach themselves to an arbitrary notification and read it (IDOR).
        "notification/user",
        NotificationUserViewSet.as_view({"get": "list"}),
        name="notification-user-list",
    ),
    path(
        "notification/user/<str:pk>",
        NotificationUserViewSet.as_view(
            {
                "get": "retrieve",
                "put": "update",
                "patch": "partial_update",
                "delete": "destroy",
            }
        ),
        name="notification-user-detail",
    ),
]
