"""A store's customer routes read only customers' own rows.

A platform identity owns no rows on a store. Every API route is called twice by
a platform identity, as two accounts that differ in their number alone: both
must get the same answer and change the same rows. Where staff read or change
any customer's rows, the two are alike by themselves; a route that takes
``request.user`` for the owner of rows tells them apart. The views and actions
that sign one in are pinned (``OPEN``), so a right lost shows too.
"""

from __future__ import annotations

import json
import re
import secrets
import uuid
from collections import Counter

import pytest
from allauth.account.models import EmailAddress
from django.apps import apps
from django.conf import settings
from django.core.cache import DEFAULT_CACHE_ALIAS, cache, caches
from django.db import DatabaseError, connection, transaction
from django.urls import URLPattern, URLResolver, get_resolver
from django.utils import timezone
from django_tenants.test.client import TenantClient
from django_tenants.utils import get_public_schema_name, schema_context
from extra_settings.models import Setting
from rest_framework.authentication import SessionAuthentication
from rest_framework.views import APIView

from b2b.factories import BusinessProfileFactory
from blog.factories.comment import BlogCommentFactory
from blog.factories.post import BlogPostFactory
from blog.models.quiz import BlogQuizCompletion, BlogQuizQuestion
from cart.factories import CartFactory, CartItemFactory
from forms.factories import FormAnswerFactory
from giftcard.factories import GiftCardFactory, GiftCardPurchaseFactory
from loyalty.factories.transaction import PointsTransactionFactory
from loyalty.models import ReadingStreak, ReferralCode
from notification.factories import NotificationFactory, NotificationUserFactory
from notification.models.push import PushSubscription, endpoint_digest
from order.enum.status import OrderStatus, PaymentStatus
from order.factories.item import OrderItemFactory
from order.factories.order import OrderFactory
from order.models.stock_reservation import StockReservation
from product.enum.review import ReviewStatus
from product.factories.favourite import ProductFavouriteFactory
from product.factories.product import ProductFactory
from product.factories.review import ProductReviewFactory
from product.models.alert import ProductAlert, ProductAlertKind
from tenant.api_tokens import PlatformStaffTokenAuthentication
from tenant.auth_backends import PLATFORM_STAFF_BACKEND_PATH
from tenant.enum import TenantMembershipRole
from tenant.models import PlatformStaffToken, Tenant, UserTenantMembership
from tests.cache import WorkerScopedCache
from tests.utils.login import signed_in_token
from tests.utils.push import ENDPOINT, Browser
from urls import CUSTOMER_IDENTITY_VIEWS
from user.factories.address import UserAddressFactory
from user.factories.subscription import (
    SubscriptionTopicFactory,
    UserSubscriptionFactory,
)
from user.models import UserAccount
from user.models.data_export import UserDataExport

pytestmark = pytest.mark.django_db

#: The number of the customer, their rows and the first platform account, and
#: of the second platform account.
ROW = 900_960
OTHER = 900_970
ROW_UUID = uuid.UUID("5a1c0c0e-0000-4000-8000-000000900960")
MARK = "zzmarker"
PASSWORD = secrets.token_urlsafe(16)
BROWSER = Browser()

#: Every model of a store's schema that points at an account.
SEEDED = {
    "account.EmailAddress",
    "b2b.BusinessProfile",
    "blog.BlogComment",
    "blog.BlogPost",
    "blog.BlogQuizCompletion",
    "cart.Cart",
    "forms.FormAnswer",
    "giftcard.GiftCard",
    "giftcard.GiftCardPurchase",
    "loyalty.PointsTransaction",
    "loyalty.ReadingStreak",
    "loyalty.ReferralCode",
    "notification.NotificationUser",
    "notification.PushSubscription",
    "order.Order",
    "order.StockReservation",
    "product.ProductAlert",
    "product.ProductFavourite",
    "product.ProductReview",
    "user.UserAddress",
    "user.UserDataExport",
    "user.UserSubscription",
}
NOT_A_CUSTOMERS_OWN_ROWS = {
    # Sign-in records, served by the account pages only.
    "account.EmailConfirmation",
    "allauth_idp_oidc.Client",
    "allauth_idp_oidc.Token",
    "knox.AuthToken",
    "mfa.Authenticator",
    "socialaccount.SocialAccount",
    "usersessions.UserSession",
    # Who did something, kept for the record.
    "admin.LogEntry",
    "order.ChargebackDecision",
    "order.OrderHistory",
    "order.OrderItemHistory",
    "order.StockLog",
    # Written by tracking, read by no API route.
    "meta_capi.MetaCapiEventLog",
    "recommendation.RecommendationEvent",
    "search.SearchQuery",
    # Staff's, through the admin.
    "blog.BlogAuthor",
    "djstripe.Customer",
    "promotion.PromotionCode",
    "promotion.PromotionRedemption",
    "loyalty.Referral",
}

#: Routes that are not DRF views: none reads a store's rows for its caller.
PLAIN_VIEWS = {
    "core.views.HomeView",
    "core.views.robots_txt",
    "core.views.set_language",
    "core.views.upload_image",
    "core.rosetta_views.DBBackedTranslationFormView",
    "django.views.generic.base.RedirectView",
    "djstripe.views.ProcessWebhookView",
    "order.webhooks.viva.endpoint.viva_wallet_webhook",
    "rosetta.views.TranslationFileDownload",
    "rosetta.views.TranslationFileListView",
    "rosetta.views.TranslationFormView",
    "rosetta.views.translate_text",
}

#: Every view and action a platform identity signs in on: the reviewed list. A
#: ``+`` marks one that does what it is for when a superuser calls it: a ``GET``
#: answers with a row of the seeded customer, any other method succeeds. A
#: surface opened or closed, and a right staff lose, change it.
OPEN = {
    "AcsCancelView": "post",
    "AcsLabelView": "get",
    "AcsPickupListIssueView": "post+",
    "AcsPickupListManifestView": "get",
    "AcsTrackingView": "get",
    "AssetDetailView": "delete get patch put",
    "AssetImportView": "post",
    "AssetListView": "get post",
    "AssistantView": "get",
    "AttributeValueViewSet": "create destroy partial_update update",
    "AttributeViewSet": "create destroy partial_update update",
    "BlogAuthorViewSet": (
        "create destroy list+ partial_update posts retrieve update"
    ),
    "BlogCategoryViewSet": (
        "ancestors children create descendants destroy list partial_update "
        "posts reorder retrieve siblings tree update"
    ),
    "BlogCommentViewSet": (
        "comment_post+ destroy+ list+ partial_update+ replies retrieve+ "
        "thread+ update"
    ),
    "BlogPostViewSet": (
        "comments+ create destroy+ featured+ feed+ list+ partial_update+ "
        "popular+ related_posts retrieve+ trending+ update"
    ),
    "BlogTagViewSet": "create destroy partial_update update",
    "BoxNowCancelView": "post",
    "BoxNowLabelView": "get",
    "BrainReviewsView": "get",
    "BrainSearchView": "get",
    "BrandGuideHistoryDetailView": "get",
    "BrandGuideHistoryListView": "get",
    "BrandGuideRestoreView": "post",
    "BrandGuideView": "get put",
    "CartItemViewSet": "list+",
    "CartViewSet": "list+",
    "CatalogueView": "get",
    "CheckpointView": "post",
    "ContentPageViewSet": "create destroy list partial_update retrieve update",
    "CountryViewSet": "create destroy partial_update update",
    "DiscardView": "post",
    "DocumentListView": "get",
    "DocumentView": "delete get",
    "DraftView": "put",
    "FeaturesView": "get",
    "LinkLabelsView": "get",
    "LinkSearchView": "get",
    "NotificationUserViewSet": "destroy+ list+ retrieve+",
    "OrderItemViewSet": "list+ restock retrieve+",
    "OrderViewSet": (
        "add_tracking cancel+ create_checkout_session destroy+ invoice "
        "invoice_download list+ partial_update+ payment_status retrieve+ "
        "retrieve_by_uuid+ shipment_cancel shipment_label specimen_download "
        "update update_status"
    ),
    "PayWayViewSet": "create destroy list partial_update retrieve update",
    "PresenceView": "delete+ post",
    "PreviewLinkListView": "get post",
    "PreviewLinkView": "delete",
    "PreviewResolveView": "post",
    "ProductAlertViewSet": "destroy+ list+ retrieve+",
    "ProductCategoryImageViewSet": (
        "bulk_update create destroy partial_update update"
    ),
    "ProductCategoryViewSet": (
        "all create destroy list partial_update retrieve update"
    ),
    "ProductFavouriteViewSet": (
        "destroy+ list+ partial_update+ product+ retrieve+ update+"
    ),
    "ProductImageViewSet": "create destroy partial_update update",
    "ProductReviewViewSet": (
        "destroy+ list+ partial_update+ product+ retrieve+ update"
    ),
    "ProductViewSet": (
        "create destroy+ feed+ images list+ partial_update+ price_history "
        "retrieve+ reviews+ tags update variants+"
    ),
    "PublishCheckView": "post",
    "PublishVersionView": "post",
    "PublishView": "post",
    "RegionViewSet": "create destroy partial_update update",
    "ReleaseListView": "get",
    "RestoreView": "post",
    "RollbackView": "post",
    "ScheduleAcknowledgeView": "post",
    "ScheduleListView": "get post",
    "ScheduleView": "delete get patch",
    "ShippingProviderListView": "get",
    "SpectacularAPIView": "get",
    "SpectacularRedocView": "get",
    "SpectacularSwaggerView": "get",
    "StaffResolvedMediaView": "get",
    "StaffSessionView": "delete+ get+",
    "SubscriptionTopicViewSet": (
        "create destroy+ list+ partial_update+ retrieve+ update"
    ),
    "TagViewSet": "create destroy partial_update update",
    "TaggedItemViewSet": "create destroy partial_update update",
    "UserAccountViewSet": (
        "addresses+ blog_post_comments+ change_username+ data_exports+ "
        "delete_account+ favourite_products+ liked_blog_posts+ list+ "
        "notifications+ orders+ partial_update+ product_reviews+ "
        "request_data_export+ retrieve+ update+"
    ),
    "VersionListView": "get",
    "VersionView": "get",
    "WhatsNewSummaryView": "get",
    "get_setting_by_key": "get",
    "list_settings": "get",
    "search_analytics": "get",
}

BODY = {
    "amount": 1,
    "code": MARK,
    "commentIds": [ROW],
    "confirmation": "DELETE",
    "content": "written",
    "email": "written@example.com",
    "endpoint": ENDPOINT,
    "firstName": "Written",
    "ids": [ROW],
    "keys": BROWSER.keys,
    "kind": "restock",
    "language": "el",
    "notificationUserIds": [ROW],
    "orderId": ROW,
    "postIds": [ROW],
    "product": ROW,
    "productId": ROW,
    "productIds": [ROW],
    "quantity": 1,
    "rate": 5,
    "reason": "written",
    "showBadge": False,
    "username": "written",
    "uuid": str(ROW_UUID),
}
VOLATILE = {
    "id",
    "pk",
    "uuid",
    "createdAt",
    "updatedAt",
    "lastActivity",
    "statusUpdatedAt",
    "expiresAt",
    "expiresIn",
    "token",
}
MOMENT = re.compile(r"\d{4}-\d\d-\d\dT[0-9:.+Z-]+")
UUID_TEXT = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f-]{17}")


@pytest.fixture(autouse=True)
def _back_to_public():
    yield
    connection.set_schema_to_public()
    # The settings cache outlives the test's rollback.
    cache.clear()


def _owned_models() -> set[str]:
    public_only = {"tenant", "core"}
    return {
        model._meta.label
        for model in apps.get_models()
        if model._meta.app_label not in public_only
        and not model.__name__.startswith("Historical")
        and any(
            field.is_relation and field.related_model is UserAccount
            for field in (*model._meta.fields, *model._meta.many_to_many)
        )
        and model is not UserAccount
    }


def _seed():
    customer = UserAccount.objects.create_user(
        id=ROW,
        email=f"{MARK}-shopper@example.com",
        password=PASSWORD,
        first_name=MARK,
    )
    EmailAddress.objects.create(
        user=customer, email=customer.email, verified=True, primary=True
    )
    UserAddressFactory(
        id=ROW,
        uuid=ROW_UUID,
        user=customer,
        title=MARK,
        street=MARK,
        is_main=False,
    )
    product = ProductFactory(
        id=ROW, num_images=0, num_reviews=0, active=True, stock=10
    )
    order = OrderFactory(
        id=ROW,
        uuid=ROW_UUID,
        user=customer,
        first_name=MARK,
        num_order_items=0,
        # Fixed where a write depends on it: a random state could leave a
        # route nothing to change, and so nothing to tell apart.
        status=OrderStatus.PENDING,
        payment_status=PaymentStatus.PENDING,
    )
    OrderItemFactory(id=ROW, order=order, product=product)
    ProductFavouriteFactory(id=ROW, user=customer, product=product)
    # Waiting, like the comment below: only its author and staff see it.
    ProductReviewFactory(
        id=ROW, user=customer, product=product, status=ReviewStatus.NEW
    )
    ProductAlert.objects.create(
        id=ROW, kind=ProductAlertKind.RESTOCK, product=product, user=customer
    )
    UserSubscriptionFactory(
        id=ROW, user=customer, topic=SubscriptionTopicFactory(id=ROW)
    )
    cart = CartFactory(id=ROW, user=customer, num_cart_items=0)
    CartItemFactory(id=ROW, cart=cart, product=product)
    # One unseen and one seen, for each way of marking them.
    for number, seen in ((ROW, False), (ROW + 1, True)):
        NotificationUserFactory(
            id=number,
            user=customer,
            seen=seen,
            notification=NotificationFactory(id=number),
        )
    PushSubscription.objects.create(
        id=ROW,
        account=customer,
        endpoint=ENDPOINT,
        digest=endpoint_digest(ENDPOINT),
        language="el",
        family=MARK,
        **BROWSER.keys,
    )
    PointsTransactionFactory(id=ROW, user=customer, description=MARK)
    ReadingStreak.objects.create(
        user=customer,
        last_read=timezone.localdate(),
        days=1,
        longest=ROW,
        show_badge=True,
    )
    ReferralCode.objects.create(id=ROW, user=customer, code=MARK)
    GiftCardFactory(id=ROW, issued_to=customer)
    GiftCardPurchaseFactory(id=ROW, buyer=customer)
    BusinessProfileFactory(id=ROW, user=customer, company_name=MARK)
    post = BlogPostFactory(
        id=ROW,
        num_tags=0,
        num_comments=0,
        is_published=True,
        featured=True,
    )
    comment = BlogCommentFactory(
        id=ROW, user=customer, post=post, approved=False
    )
    BlogQuizQuestion.objects.create(id=ROW, post=post, correct_option=1)
    BlogQuizCompletion.objects.create(
        id=ROW, user=customer, post=post, day=order.created_at, points=ROW
    )
    post.likes.add(customer)
    comment.likes.add(customer)
    StockReservation.objects.create(
        id=ROW,
        product=product,
        reserved_by=customer,
        quantity=1,
        session_id=MARK,
        expires_at=order.created_at,
    )
    UserDataExport.objects.create(id=ROW, user=customer)
    FormAnswerFactory(id=ROW, user=customer, form_name=MARK)


def _switch_everything_on(store):
    """Every feature's routes must answer, or the walk proves nothing."""
    with schema_context(get_public_schema_name()):
        Tenant.objects.filter(pk=store.pk).update(
            **{
                field.name: True
                for field in Tenant._meta.fields
                if field.name.endswith("_enabled")
            }
        )
    with schema_context(store.schema_name):
        for declared in settings.EXTRA_SETTINGS_DEFAULTS:
            name = declared["name"]
            if name.endswith("_ENABLED"):
                Setting.objects.update_or_create(
                    name=name,
                    defaults={"value_type": "bool", "value_bool": True},
                )
        Setting.objects.update_or_create(
            name="LOYALTY_STREAK_POINTS",
            defaults={"value_type": "int", "value_int": 10},
        )


def _platform_accounts(store, kind):
    """The two platform accounts of *kind*, by number."""
    accounts = {}
    with schema_context(get_public_schema_name()):
        for number in (ROW, OTHER):
            staff = UserAccount.objects.create_user(
                id=number,
                email=f"mt-platform-{number}@example.com",
                password=PASSWORD,
                # One name, so a route that names its caller answers alike.
                first_name="Platform",
                is_staff=True,
                is_superuser=kind == "superuser",
            )
            if kind != "superuser":
                UserTenantMembership.objects.create(
                    user=staff,
                    tenant=store,
                    role=TenantMembershipRole(kind),
                )
            accounts[number] = staff
    return accounts


def _value(name, converter):
    if converter == "uuid" or name.endswith("uuid"):
        return str(ROW_UUID)
    if name == "token":
        return MARK
    return str(ROW)


def _routes():
    """``(method, url, "View.action", credentials)`` of every API route, and the
    plain views. ``credentials`` are the ways of signing in the view reads."""
    calls, plain, views = [], set(), {}

    def walk(patterns, prefix=""):
        for pattern in patterns:
            path = prefix + str(pattern.pattern)
            if isinstance(pattern, URLResolver):
                if pattern.namespace != "admin":
                    walk(pattern.url_patterns, path)
                continue
            assert isinstance(pattern, URLPattern)
            view = pattern.callback
            if view in CUSTOMER_IDENTITY_VIEWS:
                continue
            if path.startswith(("__debug__", "^media", "^static")):
                continue
            cls = getattr(view, "cls", None) or getattr(
                view, "view_class", None
            )
            if cls is None or not issubclass(cls, APIView):
                target = cls or view
                plain.add(f"{target.__module__}.{target.__name__}")
                continue
            methods = getattr(view, "actions", None) or [
                method
                for method in ("get", "post", "put", "patch", "delete")
                if hasattr(cls, method)
            ]
            url = "/" + re.sub(
                r"<(?:(\w+):)?(\w+)>",
                lambda m: _value(m[2], m[1]),
                path,
            )
            assert not set("^$()?<") & set(url), f"cannot call {path}"
            actions = getattr(view, "actions", None) or {}
            authenticators = getattr(view, "initkwargs", {}).get(
                "authentication_classes", cls.authentication_classes
            )
            credentials = frozenset(
                credential
                for credential, reader in (
                    ("session", SessionAuthentication),
                    ("token", PlatformStaffTokenAuthentication),
                )
                if any(issubclass(one, reader) for one in authenticators)
            )
            assert views.setdefault(cls.__name__, cls) is cls, (
                f"two views named {cls.__name__}"
            )
            calls.extend(
                (
                    method,
                    url,
                    f"{cls.__name__}.{actions.get(method, method)}",
                    credentials,
                )
                for method in methods
                if method != "head"
            )

    walk(get_resolver().url_patterns)
    return sorted(set(calls)), plain


def _tables():
    """``SELECT``s of every row of the seeded tables, the accounts and the
    likes: its key, its version and whether it is the customer's."""
    models = [apps.get_model(label) for label in [*SEEDED, "user.UserAccount"]]
    models += [
        apps.get_model("blog", "BlogPost").likes.through,
        apps.get_model("blog", "BlogComment").likes.through,
    ]
    selects = []
    for model in models:
        owners = [
            field.column
            for field in model._meta.fields
            if field.is_relation and field.related_model is UserAccount
        ] or (["id"] if model is UserAccount else [])
        theirs = (
            " OR ".join(f"{column} = {ROW}" for column in owners) or "false"
        )
        selects.append(
            f"SELECT '{model._meta.label}', {model._meta.pk.column}::text, "
            f"xmin::text, COALESCE({theirs}, false) "
            f"FROM {model._meta.db_table}"
        )
    return " UNION ALL ".join(selects)


def _snapshot():
    with connection.cursor() as cursor:
        cursor.execute(_tables())
        return {
            (label, key): (version, theirs)
            for label, key, version, theirs in cursor.fetchall()
        }


def _changes(before, after):
    """What a call did to the rows: the ones it wrote, the ones it removed, and
    the ones it added, told apart by whether they are the customer's."""
    written = {
        row
        for row, (version, _) in before.items()
        if row in after and after[row][0] != version
    }
    removed = set(before) - set(after)
    added = Counter(
        (row[0], theirs)
        for row, (_, theirs) in after.items()
        if row not in before
    )
    return written, removed, added


def _steady(value):
    """*value* without what differs between any two calls."""
    if isinstance(value, dict):
        return {
            key: _steady(item)
            for key, item in value.items()
            if key not in VOLATILE
        }
    if isinstance(value, list):
        return [_steady(item) for item in value]
    if isinstance(value, str):
        return UUID_TEXT.sub("uuid", MOMENT.sub("moment", value))
    return value


def _call(client, method, url, headers, before):
    """Make one call and undo it: whether it ran signed out, and its answer
    (status, body and what it changed)."""
    # ``django.core.cache.cache`` is a proxy, never an instance of its backend.
    backend = caches[DEFAULT_CACHE_ALIAS]
    assert isinstance(backend, WorkerScopedCache)
    backend.clear_keeping_settings()
    savepoint = transaction.savepoint_create()
    response = None
    try:
        arguments = {"headers": headers}
        if method != "get":
            arguments |= {"data": BODY, "content_type": "application/json"}
        try:
            response = getattr(client, method)(url, **arguments)
            status = response.status_code
            body = holds = None
            if response.get("Content-Type", "").startswith("application/json"):
                text = response.content.decode()
                # Every seeded row is numbered ``ROW`` or says ``MARK``.
                holds = status == 200 and (MARK in text or str(ROW) in text)
                body = _steady(json.loads(text))
        except DatabaseError:
            status, body, holds = 500, None, None
        connection.set_tenant(client.tenant)
        try:
            after = _snapshot()
        except DatabaseError:
            # A failed query aborted the transaction: nothing to read.
            after = before
        # No user on the request: a middleware answered before anyone signed
        # in. No answer at all: the call counts as signed in.
        request = getattr(response, "wsgi_request", None)
        signed_out = response is not None and not getattr(
            getattr(request, "user", None), "is_authenticated", False
        )
    finally:
        transaction.savepoint_rollback(savepoint)
    return signed_out, holds, (status, body, _changes(before, after))


def _touches_the_customer(answer):
    _status, body, changes = answer
    return any(changes) or MARK in json.dumps(body)


# The rule reads no role (``tests/unit/tenant/test_staff_surface.py``), so the
# most privileged by both ways of signing in, and the least by token.
@pytest.mark.parametrize(
    ("kind", "credential"),
    [
        ("superuser", "session"),
        ("superuser", "token"),
        (TenantMembershipRole.STAFF.value, "token"),
    ],
)
def test_no_route_takes_a_platform_identity_for_a_customer(
    mt_tenant, monkeypatch, settings, kind, credential
):
    monkeypatch.setattr(APIView, "check_throttles", lambda *args: None)
    # Which routes answer whom does not turn on allauth's session list, and
    # writing it is a fifth of the walk.
    settings.USERSESSIONS_TRACK_ACTIVITY = False
    with schema_context(mt_tenant.schema_name):
        _seed()
    _switch_everything_on(mt_tenant)
    accounts = _platform_accounts(mt_tenant, kind)
    routes, plain = _routes()
    assert plain == PLAIN_VIEWS, "a new plain view needs an answer here"
    assert _owned_models() <= SEEDED | NOT_A_CUSTOMERS_OWN_ROWS

    callers = {}
    for number, staff in accounts.items():
        client = TenantClient(mt_tenant)
        client.raise_request_exception = False
        headers = {}
        if credential == "session":
            with schema_context(mt_tenant.schema_name):
                client.force_login(staff, backend=PLATFORM_STAFF_BACKEND_PATH)
        else:
            with schema_context(get_public_schema_name()):
                _, token = PlatformStaffToken.objects.create(staff)
            headers = {"Authorization": f"StaffBearer {token}"}
        callers[number] = client, headers

    connection.set_tenant(mt_tenant)
    # Every call is undone, so each one starts from these rows.
    before = _snapshot()
    apart = []
    opened = {}
    notification_deleted = False
    for method, url, pair, _credentials in routes:
        client, headers = callers[ROW]
        signed_out, holds, first = _call(client, method, url, headers, before)
        if not signed_out:
            # What a lost right would change: a read answers with the row, a
            # write succeeds.
            shows = bool(holds) if method == "get" else first[0] < 300
            opened[pair] = opened.get(pair, False) or shows
        # A ``+`` says the call succeeded; this one also says what it did.
        if pair == "NotificationUserViewSet.destroy" and not signed_out:
            status, _, (_, removed, _) = first
            assert (status, removed) == (
                204,
                {("notification.NotificationUser", str(ROW))},
            )
            notification_deleted = True
        # A call that ran signed out never saw which account made it: one
        # that also touched nothing of the customer's needs no second.
        if signed_out and not _touches_the_customer(first):
            continue
        client, headers = callers[OTHER]
        _, _, second = _call(client, method, url, headers, before)
        if first != second:
            apart.append((method, url, first, second))
    assert not apart, [
        (method, url, first[0], second[0], first[2], second[2])
        for method, url, first, second in apart
    ]
    assert len(routes) > 250
    assert notification_deleted == (
        "NotificationUserViewSet.destroy"
        in {pair for _, _, pair, ways in routes if credential in ways}
    )

    read_by_this = {pair for _, _, pair, ways in routes if credential in ways}
    listed = {
        f"{view}.{action.rstrip('+')}": action.endswith("+")
        for view, actions in OPEN.items()
        for action in actions.split()
    }
    expected = {
        pair: shows for pair, shows in listed.items() if pair in read_by_this
    }
    assert sorted(opened) == sorted(expected)
    # A superuser may do everything, so a ``+`` that stops holding is a right
    # staff lost.
    if kind == "superuser":
        assert {p for p, shows in opened.items() if shows} == {
            p for p, shows in expected.items() if shows
        }


def test_the_customer_reads_what_the_routes_hold(mt_tenant, monkeypatch):
    """The rows above are reachable: the customer's own token reads them."""
    monkeypatch.setattr(APIView, "check_throttles", lambda *args: None)
    with schema_context(mt_tenant.schema_name):
        _seed()
        _, token = signed_in_token(UserAccount.objects.get(id=ROW))
    _switch_everything_on(mt_tenant)
    client = TenantClient(mt_tenant)
    client.raise_request_exception = False
    headers = {
        "Authorization": f"{settings.REST_KNOX['AUTH_HEADER_PREFIX']} {token}"
    }
    routes, _ = _routes()

    connection.set_tenant(mt_tenant)
    before = _snapshot()
    read = {
        url
        for method, url, _, _ in routes
        if method == "get"
        and MARK
        in json.dumps(_call(client, method, url, headers, before)[2][1])
    }

    assert {
        "/api/v1/user/address",
        f"/api/v1/user/account/{ROW}",
        f"/api/v1/user/account/{ROW}/addresses",
        "/api/v1/order/my_orders",
        "/api/v1/loyalty/transactions",
    } <= read
    _, _, (summary_status, summary_body, _) = _call(
        client, "get", "/api/v1/loyalty/summary", headers, before
    )
    assert summary_status == 200
    assert summary_body["streak"]["longest"] == ROW
    assert summary_body["streak"]["showBadge"] is True
