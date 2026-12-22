"""An action that deletes asks for ``delete``, which STAFF do not hold."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from django.contrib import admin as django_admin
from django.contrib import messages
from django.urls import reverse
from django.utils import timezone, translation

from blog.factories.comment import BlogCommentFactory
from blog.models.comment import BlogComment
from cart.factories.item import CartItemFactory
from cart.models import CartItem
from shipping_acs.models import AcsUnrecognisedVoucher
from tenant.enum import TenantMembershipRole
from tests.integration.admin.action_permissions.support import (
    DIALOG,
    STORE_ROLES,
    admin_request,
    signed_in,
)
from tests.utils.staff import (
    store_staff,
)
from user.factories.account import UserAccountFactory

pytestmark = pytest.mark.django_db


class TestADeletionNeedsTheDeletePermission:
    """STAFF "cannot delete anything" (``TenantRolePermissionBackend``);
    an action that deletes rows asked only for ``change``."""

    @pytest.mark.parametrize(
        ("role", "deleted"),
        [
            (TenantMembershipRole.STAFF, False),
            (TenantMembershipRole.ADMIN, True),
        ],
    )
    def test_marking_a_comment_as_spam(self, store, role, deleted):
        comment = BlogCommentFactory()
        client = signed_in(store_staff(store, role=role))

        client.post(
            reverse("admin:blog_blogcomment_changelist"),
            {"action": "mark_as_spam", "_selected_action": [comment.pk]},
        )

        assert BlogComment.objects.filter(pk=comment.pk).exists() is not deleted

    @pytest.mark.parametrize(
        ("role", "deleted"),
        [
            (TenantMembershipRole.STAFF, False),
            (TenantMembershipRole.ADMIN, True),
        ],
    )
    def test_removing_a_cart_line(self, store, role, deleted):
        item = CartItemFactory(quantity=1)
        client = signed_in(store_staff(store, role=role))

        client.post(
            reverse("admin:cart_cartitem_changelist"),
            {"action": "remove_from_cart", "_selected_action": [item.pk]},
        )

        assert CartItem.objects.filter(pk=item.pk).exists() is not deleted

    @pytest.mark.parametrize(
        ("who", "deleted"),
        [
            (TenantMembershipRole.STAFF, False),
            (TenantMembershipRole.ADMIN, True),
            (TenantMembershipRole.OWNER, True),
            ("superuser", True),
        ],
    )
    def test_deleting_an_unrecognised_voucher_at_acs(self, store, who, deleted):
        """It cannot be undone at ACS, so it asks for ``delete`` on these
        rows although the admin deletes no row here (it resolves it)."""
        voucher = AcsUnrecognisedVoucher.objects.create(
            voucher_no="7000000004",
            pickup_date=timezone.localdate(),
            first_seen_at=timezone.now(),
            last_seen_at=timezone.now(),
        )
        user = (
            UserAccountFactory(admin=True)
            if who == "superuser"
            else store_staff(store, role=who)
        )

        with patch(
            "shipping_acs.services.unrecognised.AcsUnrecognisedVouchers.delete_unrecognised_voucher"
        ) as delete_at_acs:
            response = signed_in(user).post(
                reverse(
                    "admin:shipping_acs_acsunrecognisedvoucher_delete_at_acs",
                    args=[voucher.pk],
                ),
                DIALOG | {"note": "A second voucher for order 12"},
            )

        assert delete_at_acs.called is deleted
        assert (response.status_code == 403) is not deleted

    @pytest.mark.parametrize(
        ("role", "offered"),
        [
            (
                TenantMembershipRole.STAFF,
                {"increase_quantity", "decrease_quantity"},
            ),
            (
                TenantMembershipRole.ADMIN,
                {"increase_quantity", "decrease_quantity", "remove_from_cart"},
            ),
        ],
    )
    def test_the_cart_line_actions_each_role_is_offered(
        self, store, role, offered
    ):
        """Each is offered exactly where it runs: an action declared with
        Unfold's ``@action`` needs ALL its permissions to run, and
        Django's filter offers it on ANY of them."""
        model_admin = django_admin.site._registry[CartItem]
        request = admin_request(store_staff(store, role=role))

        actions = set(model_admin.get_actions(request)) & {
            "increase_quantity",
            "decrease_quantity",
            "remove_from_cart",
        }

        assert actions == offered

    @pytest.mark.parametrize("role", STORE_ROLES)
    @pytest.mark.parametrize(("before", "after"), [(3, 2), (1, 1)])
    def test_decreasing_a_cart_line_never_removes_it(
        self, store, role, before, after
    ):
        """It decreases only; at quantity 1 it says to use "Remove from
        cart", which asks for ``delete``."""
        item = CartItemFactory(quantity=before)
        client = signed_in(store_staff(store, role=role))

        response = client.post(
            reverse("admin:cart_cartitem_changelist"),
            {"action": "decrease_quantity", "_selected_action": [item.pk]},
            follow=True,
        )

        item.refresh_from_db()
        assert item.quantity == after
        warned = [
            message
            for message in response.context["messages"]
            if message.level == messages.WARNING
        ]
        assert len(warned) == (1 if before == 1 else 0)

    @pytest.mark.parametrize(
        ("role", "pointed_to_remove"),
        [
            (TenantMembershipRole.STAFF, False),
            (TenantMembershipRole.ADMIN, True),
            (TenantMembershipRole.OWNER, True),
        ],
    )
    def test_the_warning_at_one_names_only_an_action_on_offer(
        self, store, role, pointed_to_remove
    ):
        """STAFF are not offered "Remove from cart", so their warning says
        who can remove the line instead of pointing them to it."""
        item = CartItemFactory(quantity=1)
        client = signed_in(store_staff(store, role=role))

        response = client.post(
            reverse("admin:cart_cartitem_changelist"),
            {"action": "decrease_quantity", "_selected_action": [item.pk]},
            follow=True,
        )

        [warning] = [
            str(message)
            for message in response.context["messages"]
            if message.level == messages.WARNING
        ]
        with translation.override(response.wsgi_request.LANGUAGE_CODE):
            remove = translation.gettext("Remove from cart")
        assert (remove in warning) is pointed_to_remove

    def test_staff_still_approve_a_comment(self, store):
        comment = BlogCommentFactory(approved=False)
        client = signed_in(store_staff(store))

        client.post(
            reverse("admin:blog_blogcomment_changelist"),
            {"action": "approve_comments", "_selected_action": [comment.pk]},
        )

        comment.refresh_from_db()
        assert comment.approved is True
