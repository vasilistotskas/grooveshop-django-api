from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from allauth.headless.tokens.strategies.sessions import (
    SessionTokenStrategy as BaseSessionTokenStrategy,
)
from django.contrib.auth import get_user_model
from django.utils import timezone
from knox.crypto import hash_token
from knox.models import get_token_model
from rest_framework.exceptions import AuthenticationFailed

from core.api.tokens import (
    KNOX_ABSOLUTE_MAX_AGE,
    AuthToken,
    BoundedTokenAuthentication,
    SessionTokenStrategy,
)
from tests.utils.login import signed_in_token, stored_session
from user.factories.account import UserAccountFactory
from user.models.login_token import LoginToken

User = get_user_model()


pytestmark = pytest.mark.assert_english


@pytest.mark.django_db
class TestSessionTokenStrategy:
    def test_strategy_inherits_from_base_session_token_strategy(self):
        assert isinstance(SessionTokenStrategy(), BaseSessionTokenStrategy)

    def test_a_token_is_linked_to_the_session_it_was_given_to(self):
        user = UserAccountFactory()
        session = stored_session(user)

        token = SessionTokenStrategy().create_access_token(
            SimpleNamespace(user=user, session=session)
        )

        assert list(LoginToken.objects.values_list()) == [
            (session.session_key, hash_token(token))
        ]

    def test_another_token_for_the_session_replaces_the_one_before(self):
        user = UserAccountFactory()
        request = SimpleNamespace(user=user, session=stored_session(user))
        before, after = (
            SessionTokenStrategy().create_access_token(request)
            for _ in range(2)
        )

        with pytest.raises(AuthenticationFailed):
            BoundedTokenAuthentication().authenticate_credentials(
                before.encode()
            )
        found, _ = BoundedTokenAuthentication().authenticate_credentials(
            after.encode()
        )
        assert found == user

    def test_a_token_without_its_link_is_not_kept(self):
        user = UserAccountFactory()
        request = SimpleNamespace(user=user, session=stored_session(user))

        with (
            patch.object(
                SessionTokenStrategy,
                "create_session_token",
                side_effect=RuntimeError,
            ),
            pytest.raises(RuntimeError),
        ):
            SessionTokenStrategy().create_access_token(request)

        assert not AuthToken.objects.exists()


class TestAuthTokenModel:
    def test_auth_token_model_is_imported(self):
        assert AuthToken is not None
        assert hasattr(AuthToken, "objects")

    def test_auth_token_get_token_model(self):
        token_model = get_token_model()
        assert AuthToken == token_model

    def test_auth_token_has_manager(self):
        assert hasattr(AuthToken, "objects")
        assert hasattr(AuthToken.objects, "create")


@pytest.mark.django_db
class TestBoundedTokenAuthentication:
    """Tests for the absolute max-age cap on Knox tokens.

    BoundedTokenAuthentication rejects tokens whose *creation* timestamp
    is older than KNOX_ABSOLUTE_MAX_AGE (30 days), regardless of their
    expiry field. This closes the gap where AUTO_REFRESH could push expiry
    forward but the session would be active for arbitrarily long.
    """

    def test_fresh_token_is_accepted(self):
        """A newly-created token passes the absolute-age check."""

        user = User.objects.create_user(
            username="freshuser",
            email="freshuser@example.com",
            password="testpass",
        )
        _, raw_token = signed_in_token(user)

        auth = BoundedTokenAuthentication()
        # encode as bytes to match how authenticate_credentials receives it
        result_user, _result_token = auth.authenticate_credentials(
            raw_token.encode()
        )
        assert result_user == user

    def test_token_older_than_absolute_max_age_is_rejected(self):
        """A token whose created timestamp is older than KNOX_ABSOLUTE_MAX_AGE
        must be rejected with 401 and deleted from the database."""
        user = User.objects.create_user(
            username="oldtokenuser",
            email="oldtokenuser@example.com",
            password="testpass",
        )
        _, raw_token = signed_in_token(user)

        # Back-date the token's created timestamp to exceed the max age.
        old_created = timezone.now() - KNOX_ABSOLUTE_MAX_AGE - timedelta(days=1)
        AuthToken.objects.filter(user=user).update(created=old_created)

        auth = BoundedTokenAuthentication()
        with pytest.raises(AuthenticationFailed) as exc_info:
            auth.authenticate_credentials(raw_token.encode())

        assert "maximum lifetime" in str(exc_info.value).lower()

        # The expired token must be deleted so it cannot accumulate.
        assert not AuthToken.objects.filter(user=user).exists()

    def test_token_exactly_at_max_age_boundary_is_rejected(self):
        """A token created exactly KNOX_ABSOLUTE_MAX_AGE ago is rejected
        (boundary is exclusive — age must be strictly less than max)."""
        user = User.objects.create_user(
            username="boundaryuser",
            email="boundaryuser@example.com",
            password="testpass",
        )
        _, raw_token = signed_in_token(user)

        # created = now - max_age → age == max_age → over the limit
        exactly_at_limit = timezone.now() - KNOX_ABSOLUTE_MAX_AGE
        AuthToken.objects.filter(user=user).update(created=exactly_at_limit)

        auth = BoundedTokenAuthentication()
        with pytest.raises(AuthenticationFailed):
            auth.authenticate_credentials(raw_token.encode())
