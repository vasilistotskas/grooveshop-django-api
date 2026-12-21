"""Regression tests for Meta CAPI Purchase dedup + registration consent.

- G0198: the COD Purchase fallback event_id must be deterministic per order
  so re-dispatches collide on Meta's dedup instead of double-counting.
- G0199 / django #1052: CompleteRegistration must not send the registrant's
  PII to Meta unless the signup request carries ``X-Consent-Ads: granted``
  from the storefront signup proxy, and deduplicates with the browser via
  ``X-Meta-Event-Id``.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.db import connection
from django.test import RequestFactory

from meta_capi.services import (
    build_complete_registration_event,
    build_purchase_event,
)
from meta_capi.signals import _on_user_signed_up
from meta_capi.tasks import _serialize_event_payload
from order.factories.order import OrderFactory
from user.factories.account import UserAccountFactory


class _FakeUserData:
    def normalize(self):
        # Meta hashes em/ph but sends IP/UA/fbp/fbc in the clear.
        return {
            "em": "hashed-email",
            "client_ip_address": "203.0.113.9",
            "client_user_agent": "Mozilla/5.0",
            "fbp": "fb.1.123",
            "fbc": "fb.1.456",
        }


class _FakeEvent:
    def normalize(self):
        return {
            "event_name": "Purchase",
            "user_data": _FakeUserData().normalize(),
        }


def test_audit_payload_strips_unhashed_pii():
    """The persisted audit payload must not retain the raw client IP / user
    agent / _fbp / _fbc — CAPI does not hash those (G0200)."""
    payload = _serialize_event_payload(_FakeEvent())

    user_data = payload["user_data"]
    assert "em" in user_data  # hashed identifier retained
    for stripped in (
        "client_ip_address",
        "client_user_agent",
        "fbp",
        "fbc",
    ):
        assert stripped not in user_data


@pytest.mark.django_db
class TestPurchaseEventDedup:
    def test_fallback_event_id_is_deterministic_per_order(self):
        order = OrderFactory(num_order_items=0)

        _, id1 = build_purchase_event(order)
        _, id2 = build_purchase_event(order)

        # No browser-minted id → deterministic per-order id, so two server
        # dispatches (e.g. COD + retry) dedup at Meta instead of counting
        # twice (G0198).
        assert id1 == f"purchase-{order.pk}"
        assert str(order.uuid) not in id1
        assert id1 == id2


def _fake_store_tenant(
    primary_domain: str = "shop-b.example",
    available_locales: list[str] | None = None,
    default_locale: str = "el",
):
    primary_domain_obj = SimpleNamespace(domain=primary_domain)
    domains_qs = MagicMock()
    domains_qs.filter.return_value.first.return_value = primary_domain_obj
    return SimpleNamespace(
        schema_name="shop_b",
        domains=domains_qs,
        available_locales=(
            available_locales if available_locales is not None else ["el", "en"]
        ),
        default_locale=default_locale,
    )


@pytest.mark.django_db
class TestCompleteRegistrationConsent:
    EVENT_UUID = "550e8400-e29b-41d4-a716-446655440000"

    def _request(self, **meta):
        return RequestFactory().post("/_allauth/app/v1/auth/signup", **meta)

    def test_dispatches_with_consent_fbp_fbc_and_uuid_event_id(
        self, bind_tenant
    ):
        bind_tenant(_fake_store_tenant("shop-b.example"))
        user = UserAccountFactory()
        req = self._request(
            HTTP_X_CONSENT_ADS="granted",
            HTTP_X_META_FBP="fb.1.1700000000.123456",
            HTTP_X_META_FBC="fb.1.1700000000.AbCdEf",
            HTTP_X_META_EVENT_ID=self.EVENT_UUID,
            HTTP_USER_AGENT="TestBrowser/1.0",
            HTTP_REFERER="https://ignored.example/ref",
        )
        with patch(
            "meta_capi.signals.dispatch_complete_registration_event.apply_async"
        ) as mock_dispatch:
            _on_user_signed_up(sender=None, request=req, user=user)

        # `apply_async` carrying the schema header, not a bare `delay`:
        # allauth's signup runs inside an atomic block, so the hook fires
        # after that block's schema context can unwind.
        mock_dispatch.assert_called_once()
        assert mock_dispatch.call_args.kwargs["headers"] == {
            "_schema_name": connection.schema_name
        }
        assert mock_dispatch.call_args.kwargs["args"] == [user.id]
        task_kwargs = mock_dispatch.call_args.kwargs["kwargs"]
        assert task_kwargs == {
            "fbp": "fb.1.1700000000.123456",
            "fbc": "fb.1.1700000000.AbCdEf",
            "client_ip_address": None,
            "client_user_agent": "TestBrowser/1.0",
            "event_source_url": "https://shop-b.example/account/signup",
            "event_id": self.EVENT_UUID,
        }

        event, event_id = build_complete_registration_event(user, **task_kwargs)
        assert event_id == self.EVENT_UUID
        assert event.event_id == self.EVENT_UUID
        assert event.user_data.fbp == "fb.1.1700000000.123456"
        assert event.user_data.fbc == "fb.1.1700000000.AbCdEf"
        assert event.event_source_url == "https://shop-b.example/account/signup"

    def test_the_browsers_event_id_is_passed_on_as_sent(self, bind_tenant):
        # Meta pairs the two legs by comparing the strings.
        bind_tenant(_fake_store_tenant("shop-b.example"))
        req = self._request(
            HTTP_X_CONSENT_ADS="granted",
            HTTP_X_META_EVENT_ID="550E8400E29B41D4A716446655440000",
        )
        with patch(
            "meta_capi.signals.dispatch_complete_registration_event.apply_async"
        ) as mock_dispatch:
            _on_user_signed_up(
                sender=None, request=req, user=UserAccountFactory()
            )

        assert (
            mock_dispatch.call_args.kwargs["kwargs"]["event_id"]
            == "550E8400E29B41D4A716446655440000"
        )

    def test_non_uuid_event_id_falls_back_to_server_id(self, bind_tenant):
        bind_tenant(_fake_store_tenant("shop-b.example"))
        user = UserAccountFactory()
        req = self._request(
            HTTP_X_CONSENT_ADS="granted",
            HTTP_X_META_EVENT_ID="not-a-uuid",
        )
        with patch(
            "meta_capi.signals.dispatch_complete_registration_event.apply_async"
        ) as mock_dispatch:
            _on_user_signed_up(sender=None, request=req, user=user)

        mock_dispatch.assert_called_once()
        task_kwargs = mock_dispatch.call_args.kwargs["kwargs"]
        assert task_kwargs["event_id"] is None

        event, event_id = build_complete_registration_event(user, **task_kwargs)
        assert event_id == f"complete-registration-{user.pk}"
        assert event.event_id == f"complete-registration-{user.pk}"

    @pytest.mark.parametrize(
        "consent_value",
        [None, "", "denied", "true", "1"],
        ids=["missing", "empty", "denied", "true", "one"],
    )
    def test_no_dispatch_when_consent_header_missing_or_not_granted(
        self, consent_value
    ):
        user = UserAccountFactory()
        meta = (
            {"HTTP_X_CONSENT_ADS": consent_value}
            if consent_value is not None
            else {}
        )
        req = self._request(**meta)
        # Even if a stale cookie is present, only the proxy header grants
        # consent.
        req.COOKIES = {"ad_storage": "granted"}
        with patch(
            "meta_capi.signals.dispatch_complete_registration_event.apply_async"
        ) as mock_dispatch:
            _on_user_signed_up(sender=None, request=req, user=user)
        mock_dispatch.assert_not_called()

    def test_no_dispatch_without_request(self):
        user = UserAccountFactory()
        with patch(
            "meta_capi.signals.dispatch_complete_registration_event.apply_async"
        ) as mock_dispatch:
            _on_user_signed_up(sender=None, request=None, user=user)
        mock_dispatch.assert_not_called()

    @pytest.mark.parametrize(
        ("language", "expected_url"),
        [
            ("el", "https://shop-b.example/account/signup"),
            ("en", "https://shop-b.example/en/account/signup"),
        ],
    )
    def test_event_source_url_is_store_signup_url_in_request_language(
        self, bind_tenant, language, expected_url
    ):
        bind_tenant(_fake_store_tenant("shop-b.example"))
        user = UserAccountFactory()
        req = self._request(
            HTTP_X_CONSENT_ADS="granted",
            HTTP_X_LANGUAGE=language,
            HTTP_REFERER="https://other.example/not-used",
        )
        with patch(
            "meta_capi.signals.dispatch_complete_registration_event.apply_async"
        ) as mock_dispatch:
            _on_user_signed_up(sender=None, request=req, user=user)

        mock_dispatch.assert_called_once()
        assert (
            mock_dispatch.call_args.kwargs["kwargs"]["event_source_url"]
            == expected_url
        )


@pytest.mark.django_db
class TestCompleteRegistrationClientIp:
    """The IP sent to Meta is the visitor our edge vouched for, or none.

    ``X-Real-IP`` on the SSR path is the caller's own ``CF-Connecting-IP``
    relayed by Nuxt, so without ``X-Origin-Verify`` it is caller-chosen
    (#638). The peer is not sent either: it is a proxy, not the browser
    Meta asks for.
    """

    SECRET = "s3cret-edge-token"
    VISITOR = "203.0.113.9"
    FORGED = "198.51.100.66"

    def _sent_ip(self, **meta):
        req = RequestFactory().post(
            "/_allauth/app/v1/auth/signup",
            REMOTE_ADDR="10.42.1.0",
            HTTP_X_CONSENT_ADS="granted",
            **meta,
        )
        with patch(
            "meta_capi.signals.dispatch_complete_registration_event.apply_async"
        ) as mock_dispatch:
            _on_user_signed_up(
                sender=None, request=req, user=UserAccountFactory()
            )
        mock_dispatch.assert_called_once()
        return mock_dispatch.call_args.kwargs["kwargs"]["client_ip_address"]

    def test_forged_x_real_ip_without_the_edge_proof_is_not_sent(
        self, settings
    ):
        settings.ORIGIN_VERIFY_SECRET = self.SECRET
        assert (
            self._sent_ip(
                HTTP_X_REAL_IP=self.FORGED,
                HTTP_CF_CONNECTING_IP=self.FORGED,
                HTTP_X_FORWARDED_FOR=f"{self.FORGED}, 162.158.1.1",
            )
            is None
        )

    def test_forged_x_real_ip_with_a_wrong_proof_is_not_sent(self, settings):
        settings.ORIGIN_VERIFY_SECRET = self.SECRET
        assert (
            self._sent_ip(
                HTTP_X_ORIGIN_VERIFY="not-the-secret",
                HTTP_X_REAL_IP=self.FORGED,
            )
            is None
        )

    def test_the_proxy_peer_is_not_sent_as_the_visitor(self, settings):
        settings.ORIGIN_VERIFY_SECRET = self.SECRET
        assert self._sent_ip(HTTP_X_FORWARDED_FOR="162.158.1.1") is None

    def test_the_edge_proven_visitor_is_sent(self, settings):
        settings.ORIGIN_VERIFY_SECRET = self.SECRET
        assert (
            self._sent_ip(
                HTTP_X_ORIGIN_VERIFY=self.SECRET,
                HTTP_X_REAL_IP=self.VISITOR,
            )
            == self.VISITOR
        )
