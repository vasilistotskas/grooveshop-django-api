"""An operator who deletes a customer's API token or session in the store admin
ends the login it belongs to, by the page of one row and by the bulk action.

A token works only while its login exists, and a login that goes on is given
another token (``core.api.tokens``), so the row alone would come back.
"""

from __future__ import annotations

from collections.abc import Callable
from unittest.mock import patch

import pytest
from allauth.idp.oidc.models import Token as AgentToken
from allauth.usersessions.models import UserSession
from django.contrib.admin.helpers import ACTION_CHECKBOX_NAME
from django.contrib.sessions.models import Session
from django.core.cache import cache
from django.db.models import Model
from django.test import Client
from django.urls import reverse
from knox.models import AuthToken
from rest_framework import status

from cart.agent_token import (
    CartTokenInvalid,
    mint_cart_token,
    resolve_cart_token,
)
from cart.factories.cart import CartFactory
from settings.security import SESSION_ENGINE
from tests.integration.admin.action_permissions.support import signed_in
from tests.integration.user.test_email_change_keeps_session import _agent_token
from tests.integration.user.test_ended_login_token import (
    ENDED,
    LIVE,
    PUSH,
    Login,
    _account,
    _call,
    _digests,
    _sign_in,
    _works,
)
from tests.utils.dispatch import assert_published_once
from user.factories.account import UserAccountFactory
from user.models.account import UserAccount

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _as_in_production(settings):
    settings.SESSION_ENGINE = SESSION_ENGINE
    cache.clear()


@pytest.fixture
def operator() -> Client:
    return signed_in(UserAccountFactory(is_staff=True, is_superuser=True))


@pytest.fixture
def account() -> UserAccount:
    return _account()


def _by_its_page(operator: Client, rows: list[Model]) -> None:
    for row in rows:
        opts = row._meta
        answer = operator.post(
            reverse(
                f"admin:{opts.app_label}_{opts.model_name}_delete",
                args=[row.pk],
            ),
            {"post": "yes"},
        )
        assert answer.status_code == status.HTTP_302_FOUND


def _by_the_bulk_action(operator: Client, rows: list[Model]) -> None:
    opts = rows[0]._meta
    answer = operator.post(
        reverse(f"admin:{opts.app_label}_{opts.model_name}_changelist"),
        {
            "action": "delete_selected",
            ACTION_CHECKBOX_NAME: [row.pk for row in rows],
            "post": "yes",
        },
    )
    assert answer.status_code == status.HTTP_302_FOUND


def _token(login: Login) -> Model:
    return AuthToken.objects.get(digest=login.digest)


def _session(login: Login) -> Model:
    return UserSession.objects.get(session_key=login.session)


Delete = Callable[[Client, list[Model]], None]
every_way = pytest.mark.parametrize(
    "delete", [_by_its_page, _by_the_bulk_action]
)


@every_way
@pytest.mark.parametrize("row_of", [_token, _session])
def test_the_login_ends_and_the_others_go_on(
    operator, account, delete, row_of, django_capture_on_commit_callbacks
):
    first, second, other = (_sign_in(account) for _ in range(3))
    cart = CartFactory(user=account, num_cart_items=0)
    cart_token = mint_cart_token(cart, AuthToken.objects.get(pk=first.digest))
    _agent_token(account)

    with (
        patch(PUSH) as push,
        django_capture_on_commit_callbacks(execute=True),
    ):
        delete(operator, [row_of(first)])
    assert_published_once(push, [account.pk, 0])
    delete(operator, [row_of(second)])

    for ended in (first, second):
        assert _works(account, ended) == ENDED
        answer = _call("get", "/auth/session", session=ended.session)
        assert answer.status_code == status.HTTP_410_GONE
        assert "access_token" not in answer.json()["meta"]
        assert not Session.objects.filter(session_key=ended.session).exists()
    with pytest.raises(CartTokenInvalid):
        resolve_cart_token(cart_token)
    assert _works(account, other) == LIVE
    assert _digests(account) == {other.digest}
    sessions = UserSession.objects.filter(user=account)
    assert [row.session_key for row in sessions] == [other.session]
    # As after a sign-out: an AI app belongs to the account.
    assert AgentToken.objects.filter(user=account).count() == 1


@pytest.mark.parametrize("row_of", [_token, _session])
def test_a_selection_ends_every_login_in_it(operator, account, row_of):
    stranger = _account()
    logins = [_sign_in(account), _sign_in(account), _sign_in(stranger)]

    _by_the_bulk_action(operator, [row_of(login) for login in logins])

    assert _works(account, logins[0]) == ENDED
    assert _works(account, logins[1]) == ENDED
    assert _works(stranger, logins[2]) == ENDED
    assert not AuthToken.objects.exists()


@every_way
def test_a_token_that_no_session_has_is_only_deleted(operator, account, delete):
    login = _sign_in(account)
    alone, _ = AuthToken.objects.create(user=account)

    delete(operator, [alone])

    assert _digests(account) == {login.digest}
    assert _works(account, login) == LIVE


@pytest.mark.parametrize("page", ["knox_authtoken", "usersessions_usersession"])
def test_neither_is_added_by_hand(operator, page):
    answer = operator.get(reverse(f"admin:{page}_add"))

    assert answer.status_code == status.HTTP_403_FORBIDDEN
