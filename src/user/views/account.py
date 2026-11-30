from __future__ import annotations

from django.contrib.auth import get_user_model
from django.db import IntegrityError
from django.utils.translation import gettext_lazy as _
from drf_spectacular.openapi import OpenApiTypes
from drf_spectacular.utils import (
    OpenApiParameter,
    OpenApiResponse,
    extend_schema_view,
)
from rest_framework import status
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound
from rest_framework.generics import get_object_or_404
from rest_framework.response import Response

from blog.filters.comment import BlogCommentFilter
from blog.filters.post import BlogPostFilter
from blog.serializers.comment import BlogCommentSerializer
from blog.serializers.post import BlogPostSerializer
from blog.views.post import BLOG_POST_ORDERING
from core.api.action_config import (
    ActionConfig,
    SerializersConfig,
    create_schema_view_config,
    crud_config,
)
from core.api.permissions import IsOwnerOrAdmin
from core.api.serializers import ErrorResponseSerializer
from core.api.views import BaseModelViewSet
from core.filters.camel_case_ordering import ActionOrdering
from notification.filters import NotificationUserFilter
from notification.serializers.user import NotificationUserDetailSerializer
from order.filters import OrderFilter
from order.serializers.order import OrderSerializer
from product.filters.favourite import ProductFavouriteFilter
from product.filters.review import ProductReviewFilter
from product.serializers.favourite import ProductFavouriteSerializer
from product.serializers.review import ProductReviewSerializer
from tenant.celery import dispatch_on_commit
from tenant.features import feature_gates
from tenant.membership import is_store_staff
from user.filters import UserAddressFilter
from user.filters.account import UserAccountFilter
from user.serializers.account import (
    DeleteAccountRequestSerializer,
    DeleteAccountResponseSerializer,
    ReauthenticationFlowSerializer,
    ReauthenticationRequiredSerializer,
    UserDataExportSerializer,
    UserDetailsSerializer,
    UsernameUpdateResponseSerializer,
    UsernameUpdateSerializer,
    UserWriteSerializer,
)
from user.serializers.address import UserAddressSerializer
from user.views.data_export import export_file_response

User = get_user_model()

serializers_config: SerializersConfig = {
    **crud_config(
        list=UserDetailsSerializer,
        detail=UserDetailsSerializer,
        write=UserWriteSerializer,
    ),
    "favourite_products": ActionConfig(
        response=ProductFavouriteSerializer,
        many=True,
        operation_id="getUserAccountFavouriteProducts",
        summary=_("Get user's favourite products"),
        description=_("Get all favourite products for a specific user."),
        tags=["User Accounts"],
    ),
    "orders": ActionConfig(
        response=OrderSerializer,
        many=True,
        operation_id="getUserAccountOrders",
        summary=_("Get user's orders"),
        description=_("Get all orders for a specific user."),
        tags=["User Accounts"],
    ),
    "product_reviews": ActionConfig(
        response=ProductReviewSerializer,
        many=True,
        operation_id="getUserAccountProductReviews",
        summary=_("Get user's product reviews"),
        description=_("Get all product reviews written by a specific user."),
        tags=["User Accounts"],
    ),
    "addresses": ActionConfig(
        response=UserAddressSerializer,
        many=True,
        operation_id="getUserAccountAddresses",
        summary=_("Get user's addresses"),
        description=_("Get all addresses for a specific user."),
        tags=["User Accounts"],
    ),
    "blog_post_comments": ActionConfig(
        response=BlogCommentSerializer,
        many=True,
        operation_id="getUserAccountBlogPostComments",
        summary=_("Get user's blog comments"),
        description=_("Get all blog post comments written by a specific user."),
        tags=["User Accounts"],
    ),
    "liked_blog_posts": ActionConfig(
        response=BlogPostSerializer,
        many=True,
        operation_id="getUserAccountLikedBlogPosts",
        summary=_("Get user's liked blog posts"),
        description=_("Get all blog posts liked by a specific user."),
        tags=["User Accounts"],
    ),
    "notifications": ActionConfig(
        response=NotificationUserDetailSerializer,
        many=True,
        operation_id="getUserAccountNotifications",
        summary=_("Get user's notifications"),
        description=_("Get all notifications for a specific user."),
        tags=["User Accounts"],
        # Advertise the seen filter (comes from NotificationUserFilter on
        # the ViewSet) so the generated OpenAPI schema matches reality.
        # Without this, ``drf-spectacular`` only picks up the ordering /
        # pagination / search params and the Nuxt client has no way to
        # pass ``?seen=true|false`` via the generated types.
        parameters=[
            OpenApiParameter(
                name="seen",
                type=OpenApiTypes.BOOL,
                location=OpenApiParameter.QUERY,
                required=False,
                description=_("Filter notifications by seen/unseen state."),
            ),
        ],
    ),
    "change_username": ActionConfig(
        request=UsernameUpdateSerializer,
        response=UsernameUpdateResponseSerializer,
        operation_id="changeUserAccountUsername",
        summary=_("Change username"),
        description=_("Change the username for a specific user."),
        tags=["User Accounts"],
    ),
    "request_data_export": ActionConfig(
        response=UserDataExportSerializer,
        responses={
            202: OpenApiResponse(
                response=UserDataExportSerializer,
                description=_(
                    "The export is queued, or the one already in flight"
                ),
            ),
        },
        operation_id="requestUserAccountDataExport",
        summary=_("Request GDPR data export"),
        description=_(
            "Queue a job that compiles the user's personal data and emails "
            "them when it is ready. Returns the new UserDataExport record."
        ),
        tags=["User Accounts"],
    ),
    "data_exports": ActionConfig(
        response=UserDataExportSerializer,
        many=True,
        operation_id="listUserAccountDataExports",
        summary=_("List GDPR data exports"),
        description=_(
            "List recent data-export requests for this user so the UI can "
            "show their progress."
        ),
        tags=["User Accounts"],
    ),
    "download_data_export": ActionConfig(
        responses={
            (200, "application/json"): OpenApiTypes.BINARY,
            404: OpenApiResponse(
                response=ErrorResponseSerializer,
                description=_("No such export, or it is not ready"),
            ),
            410: OpenApiResponse(
                response=ErrorResponseSerializer,
                description=_("The export has expired"),
            ),
        },
        operation_id="downloadUserAccountDataExport",
        summary=_("Download a GDPR data export"),
        description=_(
            "Streams the JSON bundle of one of this user's data exports. "
            "Only the account's owner can read it, signed in: the address "
            "holds no credential."
        ),
        tags=["User Accounts"],
    ),
    "delete_account": ActionConfig(
        request=DeleteAccountRequestSerializer,
        response=DeleteAccountResponseSerializer,
        responses={
            202: OpenApiResponse(
                response=DeleteAccountResponseSerializer,
                description=_("The erasure is queued"),
            ),
            403: OpenApiResponse(
                response=ReauthenticationRequiredSerializer,
                description=_(
                    "Not the caller's account, or the caller has not "
                    "confirmed it is them recently "
                    "(``reauthentication_required``, with the ways it can)"
                ),
            ),
        },
        operation_id="deleteUserAccountGdpr",
        parameters=[
            OpenApiParameter(
                name="X-Session-Token",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.HEADER,
                required=False,
                description=_(
                    "The allauth app session the customer signed in with, "
                    "where it confirmed it is them."
                ),
            ),
        ],
        summary=_("Delete account (GDPR right-to-erasure)"),
        description=_(
            "Anonymises the user's orders (kept for tax/accounting) and "
            "hard-deletes every other linked record. Irreversible. "
            "A customer deleting their own account must have "
            "re-authenticated via allauth within "
            "``ACCOUNT_REAUTHENTICATION_TIMEOUT``, in the allauth session "
            "it names with ``X-Session-Token``; the refusal lists the ways "
            "it can."
        ),
        tags=["User Accounts"],
    ),
}


def _reauthentication_required(request, user) -> bool:
    """Whether ``user`` must confirm it is them before this request.

    allauth records a reauthentication in the session it happened in: for
    the storefront, the allauth app session it signed the customer in with,
    named by ``X-Session-Token`` (this API is authenticated by a Knox
    token, whose request carries no session of its own). That session is
    read when it is the same customer's; any other is not looked at. A
    request without it is checked on its own session, where allauth counts
    only records written for this customer
    (``get_authentication_records`` compares the user they were written
    for).
    """

    from allauth.account.internal.flows.reauthentication import (
        is_reauthentication_required,
    )
    from allauth.headless.internal.sessionkit import (
        authenticate_by_x_session_token,
    )

    http = request._request
    token = http.headers.get("X-Session-Token")
    found = authenticate_by_x_session_token(token) if token else None
    if found is None or found.user is None or found.user.pk != user.pk:
        return is_reauthentication_required(http, app="user")
    own = http.session
    http.session = found.session
    try:
        return is_reauthentication_required(http, app="user")
    finally:
        http.session = own


# ``crud_config`` emits a "create" entry because ``write=`` also drives
# update/partial_update, which ARE routed. Creation is not: accounts are
# made by allauth's headless signup (``/_allauth/app/v1/auth/signup``),
# which hashes the password, writes the ``EmailAddress`` row allauth
# treats as the source of truth for an address, sends the verification
# mail and applies the signup rate limit. A second create path here did
# none of that. Dropping the key keeps the OpenAPI schema honest about
# an endpoint the URLconf does not route.
del serializers_config["create"]


@extend_schema_view(
    **create_schema_view_config(
        model_class=User,
        display_config={
            "tag": "User Accounts",
        },
        serializers_config=serializers_config,
        error_serializer=ErrorResponseSerializer,
    ),
)
class UserAccountViewSet(BaseModelViewSet):
    queryset = User.objects.none()
    serializers_config = serializers_config
    permission_classes = [IsOwnerOrAdmin]
    # The sub-resources that belong to an optional store feature answer
    # 404 while it is off, exactly as the feature's own routes do.
    action_features: dict[str, str] = {
        "favourite_products": "favourites",
        "product_reviews": "account_reviews",
        "blog_post_comments": "blog_comments",
        "liked_blog_posts": "blog",
    }
    ordering_fields = ["id", "email", "username", "created_at", "updated_at"]
    ordering = ["-created_at"]

    def get_permissions(self):
        feature = self.action_features.get(self.action or "")
        gates = feature_gates(feature) if feature else ()
        return [*(gate() for gate in gates), *super().get_permissions()]

    # Every sub-resource action paginates another model, so each names
    # its own sortable columns; the user fields above never apply there.
    action_ordering = {
        "favourite_products": ActionOrdering(
            fields=("id", "created_at", "updated_at"),
            default=("-created_at",),
        ),
        "orders": ActionOrdering(
            fields=(
                "id",
                "created_at",
                "updated_at",
                "status",
                "status_updated_at",
                "payment_status",
                "amount_due",
            ),
            default=("-created_at",),
        ),
        "product_reviews": ActionOrdering(
            fields=("id", "created_at", "updated_at", "rate"),
            default=("-created_at",),
        ),
        "addresses": ActionOrdering(
            fields=("id", "created_at", "updated_at", "is_main"),
            default=("-is_main", "-created_at"),
        ),
        "blog_post_comments": ActionOrdering(
            fields=("id", "created_at", "updated_at"),
            default=("-created_at",),
        ),
        "liked_blog_posts": BLOG_POST_ORDERING,
        "notifications": ActionOrdering(
            fields=("id", "created_at", "updated_at"),
            default=("-created_at",),
        ),
    }
    search_fields = ["id", "email", "username", "first_name", "last_name"]

    # Per-action filtersets — each nested action operates over a
    # different model (orders, favourites, notifications, …) so we
    # switch filter classes based on ``self.action``.
    #
    # NOTE: ``django-filter``'s ``DjangoFilterBackend`` reads the
    # ``filterset_class`` *attribute* via ``getattr(view,
    # 'filterset_class', None)`` — it does NOT call this method. Just
    # defining ``get_filterset_class`` as a method silently bound no
    # filter at all on every nested action (unseen/seen tab on the
    # notifications page returned identical counts because ``seen``
    # was never forwarded to the QuerySet). We override
    # ``filter_queryset`` below to materialise the per-action class
    # onto the instance attribute right before DRF's filter chain
    # runs, so the backend actually sees it.
    _action_filter_map: dict[str, type] = {
        "favourite_products": ProductFavouriteFilter,
        "orders": OrderFilter,
        "product_reviews": ProductReviewFilter,
        "addresses": UserAddressFilter,
        "blog_post_comments": BlogCommentFilter,
        "liked_blog_posts": BlogPostFilter,
        "notifications": NotificationUserFilter,
    }

    def get_filterset_class(self):
        return self._action_filter_map.get(self.action or "", UserAccountFilter)

    def filter_queryset(self, queryset):
        self.filterset_class = self.get_filterset_class()
        return super().filter_queryset(queryset)

    def _get_checked_user(self):
        """Get the target user with ownership/admin permission check."""
        user = get_object_or_404(User, id=self.kwargs["pk"])
        self.check_object_permissions(self.request, user)
        return user

    def get_queryset(self):
        match self.action:
            case "favourite_products":
                from product.models.favourite import ProductFavourite

                user = self._get_checked_user()
                queryset = ProductFavourite.objects.for_list().filter(user=user)
            case "orders":
                from order.models.order import Order

                user = self._get_checked_user()
                queryset = Order.objects.for_list().filter(user=user)
            case "product_reviews":
                from product.models.review import ProductReview

                user = self._get_checked_user()
                queryset = ProductReview.objects.for_list().filter(user=user)
            case "addresses":
                from user.models.address import UserAddress

                user = self._get_checked_user()
                queryset = UserAddress.objects.for_list().filter(user=user)
            case "blog_post_comments":
                from blog.models.comment import BlogComment

                user = self._get_checked_user()
                queryset = BlogComment.objects.for_list().filter(user=user)
            case "liked_blog_posts":
                from blog.models.post import BlogPost

                user = self._get_checked_user()
                queryset = BlogPost.objects.for_list().filter(likes=user)
            case "notifications":
                from notification.models import NotificationUser

                user = self._get_checked_user()
                queryset = NotificationUser.objects.for_list().filter(user=user)
            case _:
                queryset = (
                    User.objects.all()
                    if is_store_staff(self.request.user)
                    else User.objects.filter(id=self.request.user.id)
                )

        return queryset

    def get_object(self):
        obj = super().get_object()
        self.check_object_permissions(self.request, obj)
        return obj

    @action(detail=True, methods=["GET"])
    def favourite_products(self, request, pk=None):
        self.search_fields = []

        queryset = self.filter_queryset(self.get_queryset())

        response_serializer_class = self.get_response_serializer()
        return self.paginate_and_serialize(
            queryset, request, serializer_class=response_serializer_class
        )

    @action(detail=True, methods=["GET"])
    def orders(self, request, pk=None):
        self.search_fields = []

        queryset = self.filter_queryset(self.get_queryset())

        response_serializer_class = self.get_response_serializer()
        return self.paginate_and_serialize(
            queryset, request, serializer_class=response_serializer_class
        )

    @action(detail=True, methods=["GET"])
    def product_reviews(self, request, pk=None):
        self.search_fields = []

        queryset = self.filter_queryset(self.get_queryset())

        response_serializer_class = self.get_response_serializer()
        return self.paginate_and_serialize(
            queryset, request, serializer_class=response_serializer_class
        )

    @action(detail=True, methods=["GET"])
    def addresses(self, request, pk=None):
        self.search_fields = []

        queryset = self.filter_queryset(self.get_queryset())

        response_serializer_class = self.get_response_serializer()
        return self.paginate_and_serialize(
            queryset, request, serializer_class=response_serializer_class
        )

    @action(detail=True, methods=["GET"])
    def blog_post_comments(self, request, pk=None):
        self.search_fields = []

        queryset = self.filter_queryset(self.get_queryset())

        response_serializer_class = self.get_response_serializer()
        return self.paginate_and_serialize(
            queryset, request, serializer_class=response_serializer_class
        )

    @action(detail=True, methods=["GET"])
    def liked_blog_posts(self, request, pk=None):
        self.search_fields = []

        queryset = self.filter_queryset(self.get_queryset())

        response_serializer_class = self.get_response_serializer()
        return self.paginate_and_serialize(
            queryset, request, serializer_class=response_serializer_class
        )

    @action(detail=True, methods=["GET"])
    def notifications(self, request, pk=None):
        self.search_fields = []

        queryset = self.filter_queryset(self.get_queryset())

        response_serializer_class = self.get_response_serializer()
        return self.paginate_and_serialize(
            queryset, request, serializer_class=response_serializer_class
        )

    @action(detail=True, methods=["POST"])
    def change_username(self, request, pk=None):
        user = self.get_object()

        request_serializer_class = self.get_request_serializer()
        # ``instance=user`` so the uniqueness check excludes the caller's
        # own row — re-submitting your current username is a no-op, not
        # a collision with yourself.
        request_serializer = request_serializer_class(
            instance=user, data=request.data
        )
        request_serializer.is_valid(raise_exception=True)

        new_username = request_serializer.validated_data["username"]

        # The serializer's uniqueness check is not a lock: two requests
        # can both pass it and then race on the DB constraint.
        try:
            user.username = new_username
            user.save(update_fields=["username"])
        except IntegrityError:
            return Response(
                {
                    "detail": _("Username already taken."),
                    "code": "username_taken",
                },
                status=status.HTTP_409_CONFLICT,
            )

        response_data = {"detail": _("Username updated successfully.")}

        response_serializer_class = self.get_response_serializer()
        response_serializer = response_serializer_class(response_data)
        return Response(response_serializer.data, status=status.HTTP_200_OK)

    @action(detail=True, methods=["GET"])
    def data_exports(self, request, pk=None):
        """List this user's recent GDPR export jobs (paginated)."""
        from user.models.data_export import UserDataExport

        self.search_fields = []

        user = self.get_object()
        queryset = UserDataExport.objects.filter(user=user).order_by(
            "-created_at"
        )

        return self.paginate_and_serialize(
            queryset, request, serializer_class=UserDataExportSerializer
        )

    @action(detail=True, methods=["POST"])
    def request_data_export(self, request, pk=None):
        """Queue a data-export job for this user.

        Rate-limited to one PENDING/PROCESSING export at a time per
        user so a double-click doesn't spawn duplicate jobs. The
        Celery task is idempotent per ``UserDataExport`` row anyway,
        but the UX point is to show the in-flight one not a stack.
        """
        from user.models.data_export import UserDataExport
        from user.services.gdpr import create_export_request
        from user.tasks import export_user_data_task

        user = self.get_object()

        existing = (
            UserDataExport.objects.filter(
                user=user,
                status__in=[
                    UserDataExport.Status.PENDING,
                    UserDataExport.Status.PROCESSING,
                ],
            )
            .order_by("-created_at")
            .first()
        )
        if existing is not None:
            serializer = UserDataExportSerializer(
                existing, context={"request": request}
            )
            return Response(serializer.data, status=status.HTTP_202_ACCEPTED)

        export = create_export_request(user)
        dispatch_on_commit(export_user_data_task, [export.id])

        serializer = UserDataExportSerializer(
            export, context={"request": request}
        )
        return Response(serializer.data, status=status.HTTP_202_ACCEPTED)

    @action(detail=True, methods=["GET"])
    def download_data_export(self, request, pk=None, export_id=None):
        """Stream one of this user's export bundles.

        The most complete copy of a person's data the system makes, so
        nobody but its owner reads it: the viewset's check also lets store
        staff through. Nothing in the address is a credential.
        """
        from user.models.data_export import UserDataExport

        user = self.get_object()
        export = (
            UserDataExport.objects.filter(user=user, pk=export_id).first()
            if user.pk == request.user.pk
            else None
        )
        if export is None:
            raise NotFound(_("Export not found."), code="export_not_found")
        return export_file_response(export)

    @action(detail=True, methods=["POST"])
    def delete_account(self, request, pk=None):
        """Right-to-erasure endpoint.

        The caller must POST ``{"confirmation": "DELETE"}``. The
        actual scrub runs in ``delete_user_account_task``; we respond
        immediately and the session is invalidated on the next
        request when the User row is gone.

        The caller must have re-authenticated within
        ``ACCOUNT_REAUTHENTICATION_TIMEOUT`` seconds (default 300).
        Staff users acting on behalf of another account are exempt
        from this check.
        """
        from allauth.account.internal.flows.reauthentication import (
            get_reauthentication_flows,
        )

        from user.signals import (
            _broadcast_force_logout,
            _revoke_knox_tokens,
        )
        from user.tasks import delete_user_account_task

        user = self.get_object()

        if request.user != user and not is_store_staff(request.user):
            return Response(
                {
                    "detail": _("You can only delete your own account."),
                    "code": "account_delete_forbidden",
                },
                status=status.HTTP_403_FORBIDDEN,
            )

        # Require recent reauthentication for the account owner.
        # Staff acting on behalf of another user are exempt.
        if request.user == user and _reauthentication_required(request, user):
            return Response(
                {
                    "detail": _("Re-authentication required."),
                    "code": "reauthentication_required",
                    # Only what the schema declares: the code flow's
                    # recipients name addresses no client here reads.
                    "flows": ReauthenticationFlowSerializer(
                        get_reauthentication_flows(user), many=True
                    ).data,
                },
                status=status.HTTP_403_FORBIDDEN,
            )

        req_serializer = DeleteAccountRequestSerializer(data=request.data)
        req_serializer.is_valid(raise_exception=True)

        # Revoke all Knox tokens synchronously BEFORE the task fires so
        # the tokens are invalid immediately — not after the Celery worker
        # picks up the job (which may take seconds or longer under load).
        _revoke_knox_tokens(user)
        _broadcast_force_logout(user)

        dispatch_on_commit(delete_user_account_task, [user.id])

        return Response(
            {
                "detail": _(
                    "Your account is being deleted. You will be logged out "
                    "shortly. Orders are retained in anonymised form for "
                    "tax/accounting purposes."
                )
            },
            status=status.HTTP_202_ACCEPTED,
        )
