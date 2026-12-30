"""A sign-up is one event at Meta: the server's and the pixel's share an id.

The answer that says ``meta.signed_up`` says the id of the event the server
sends (``meta.signed_up_event_id``), whichever way the customer signed up, and
only when it sends one: the request that made the account says the visitor
allows advertising, and the store can send (``meta_capi.signals``).
``MetaCapiClient`` is the only thing mocked of Meta.
"""

from __future__ import annotations

import hashlib
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import yaml
from allauth.socialaccount.providers.google.provider import GoogleProvider
from cryptography.hazmat.primitives.asymmetric import ec
from django.test import Client
from extra_settings.models import Setting
from fido2.cose import ES256
from fido2.utils import websafe_decode, websafe_encode
from fido2.webauthn import (
    AttestationObject,
    AttestedCredentialData,
    AuthenticatorData,
    CollectedClientData,
)
from rest_framework import status

from meta_capi.client import MetaCapiResponse
from meta_capi.models import MetaCapiEventLog
from tests.integration.user.test_allauth_response_contract import (
    DOCUMENT,
    assert_documented,
)
from tests.integration.user.test_kept_signup import (
    BASE,
    PASSWORD,
    _account,
    _call,
    _confirm,
    _pending,
    _session,
)
from tests.utils.staff import (
    bind_store_tenant,
    store_tenant,
    unbind_store_tenant,
)
from user.factories.account import UserAccountFactory
from user.signup import (
    mark_reported_to_meta,
    mark_signed_up,
    take_signed_up,
)

pytestmark = pytest.mark.django_db

NEW = "new.customer@example.com"
CONSENT = {"X-Consent-Ads": "granted", "X-Meta-Fbp": "fb.1.1700000000.1"}
CREDENTIALS = {
    "meta_pixel_id": "1234567890",
    "meta_capi_access_token": "EAA-test-token",
}


@pytest.fixture(scope="module")
def contract():
    return yaml.safe_load(DOCUMENT.read_text(encoding="utf-8"))


@pytest.fixture
def store():
    """Bind a store with these columns, able to send unless told otherwise."""
    bound = []

    def bind(*, switched_on: bool = True, **columns):
        Setting.objects.update_or_create(
            name="META_CAPI_ENABLED",
            defaults={"value": switched_on, "value_type": "bool"},
        )
        bound.append(
            bind_store_tenant(
                store_tenant("meta_store", **{**CREDENTIALS, **columns})
            )
        )

    yield bind
    for previous in bound:
        unbind_store_tenant(previous)


@pytest.fixture
def sent():
    """The events Meta received."""
    events = []

    def send(batch):
        events.extend(batch)
        return MetaCapiResponse(
            events_received=1, fbtrace_id="trace", messages=[]
        )

    with patch("meta_capi.tasks.MetaCapiClient") as client:
        client.return_value.send.side_effect = send
        yield events


@pytest.fixture
def google(settings, monkeypatch):
    settings.SOCIALACCOUNT_PROVIDERS = {
        **settings.SOCIALACCOUNT_PROVIDERS,
        "google": {
            **settings.SOCIALACCOUNT_PROVIDERS["google"],
            "APP": {"client_id": "test-client", "secret": "test-secret"},
        },
    }

    def sign_in(headers, **identity):
        monkeypatch.setattr(
            GoogleProvider,
            "verify_token",
            lambda provider, request, token: provider.sociallogin_from_response(
                request, {"sub": "google-user-1", **identity}
            ),
        )
        return _call(
            "/auth/provider/token",
            {
                "provider": "google",
                "process": "login",
                "token": {"client_id": "test-client", "id_token": "signed"},
            },
            **headers,
        )

    return sign_in


def _enter_code(started, headers):
    """The code of the sign-up *started* answered, from a visitor who says
    *headers*."""
    assert _pending(started) == ["verify_email"], started.json()
    return _confirm(started.json()["meta"]["session_token"], **headers)


def _by_form(headers, google):
    body = {"email": NEW, "password": PASSWORD}
    return _enter_code(_call("/auth/signup", body), headers)


def _by_google(headers, google):
    return google(headers, email=NEW, email_verified=True)


def _by_google_with_an_unproven_address(headers, google):
    return _enter_code(google({}, email=NEW, email_verified=False), headers)


def _by_googles_form(headers, google):
    token = google({}).json()["meta"]["session_token"]
    started = _call("/auth/provider/signup", {"email": NEW}, token=token)
    assert _pending(started) == ["verify_email"], started.json()
    return _confirm(token, **headers)


def _by_passkey(headers, google):
    started = _call("/auth/webauthn/signup", {"email": NEW})
    token = started.json()["meta"]["session_token"]
    confirmed = _enter_code(started, headers)
    assert _pending(confirmed) == ["mfa_signup_webauthn"]
    assert "signed_up" not in confirmed.json()["meta"]
    session = {"X-Session-Token": token}
    options = Client().get(f"{BASE}/auth/webauthn/signup", headers=session)
    created = _new_passkey(options.json()["data"]["creation_options"])
    return Client().put(
        f"{BASE}/auth/webauthn/signup",
        {"name": "Phone", "credential": created},
        content_type="application/json",
        headers=session,
    )


def _new_passkey(options) -> dict:
    """What a browser answers to creation *options*."""
    public_key = options["publicKey"]
    rp = public_key["rp"]["id"]
    key = ec.generate_private_key(ec.SECP256R1()).public_key()
    client_data = CollectedClientData.create(
        type="webauthn.create",
        challenge=websafe_decode(public_key["challenge"]),
        origin=f"https://{rp}",
    )
    credential_id = b"c" * 16
    flags = AuthenticatorData.FLAG
    attestation = AttestationObject.create(
        "none",
        AuthenticatorData.create(
            hashlib.sha256(rp.encode()).digest(),
            flags.UP | flags.UV | flags.AT,
            0,
            AttestedCredentialData.create(
                b"\0" * 16, credential_id, ES256.from_cryptography_key(key)
            ),
        ),
        {},
    )
    return {
        "id": websafe_encode(credential_id),
        "rawId": websafe_encode(credential_id),
        "type": "public-key",
        "response": {
            "clientDataJSON": websafe_encode(client_data),
            "attestationObject": websafe_encode(attestation),
        },
        "clientExtensionResults": {"credProps": {"rk": True}},
    }


WAYS = {
    "form": _by_form,
    "Google": _by_google,
    "Google, an unproven address": _by_google_with_an_unproven_address,
    "Google, its form": _by_googles_form,
    "passkey": _by_passkey,
}


@pytest.mark.parametrize("sign_up", WAYS.values(), ids=WAYS)
class TestEveryWayIn:
    def test_the_answer_says_the_id_the_server_sent(
        self, sign_up, store, sent, google, contract
    ):
        store()

        answer = sign_up(CONSENT, google)

        assert answer.status_code == status.HTTP_200_OK, answer.json()
        asked = answer.request
        meta = assert_documented(
            contract,
            asked["PATH_INFO"].removeprefix(BASE),
            asked["REQUEST_METHOD"].lower(),
            answer,
        )["meta"]
        [event] = sent
        assert (event.event_name, event.user_data.fbp) == (
            "CompleteRegistration",
            CONSENT["X-Meta-Fbp"],
        )
        assert meta["signed_up"] is True
        assert meta["signed_up_event_id"] == event.event_id
        assert MetaCapiEventLog.objects.get().event_id == event.event_id
        again = _session(meta["session_token"]).json()["meta"]
        assert {"signed_up", "signed_up_event_id"} & set(again) == set()

    def test_without_consent_neither_is_sent(
        self, sign_up, store, sent, google
    ):
        store()

        answer = sign_up({}, google)

        assert answer.status_code == status.HTTP_200_OK, answer.json()
        meta = answer.json()["meta"]
        assert meta["signed_up"] is True
        assert "signed_up_event_id" not in meta
        assert sent == []


@pytest.mark.parametrize(
    ("with_the_form", "with_the_code", "is_sent"),
    [
        (CONSENT, CONSENT, True),
        (CONSENT, {}, False),
        (CONSENT, {"X-Consent-Ads": "denied"}, False),
        ({}, CONSENT, True),
    ],
    ids=["both", "withdrawn", "refused since", "given since"],
)
def test_the_request_with_the_code_says_whether_ads_are_allowed(
    with_the_form, with_the_code, is_sent, store, sent
):
    store()
    form_cookie = {"X-Meta-Fbp": "fb.1.1600000000.9"} if with_the_form else {}
    started = _call(
        "/auth/signup",
        {"email": NEW, "password": PASSWORD},
        **{**with_the_form, **form_cookie},
    )

    answer = _enter_code(started, with_the_code)

    assert _account(NEW)
    assert [event.user_data.fbp for event in sent] == (
        [CONSENT["X-Meta-Fbp"]] if is_sent else []
    )
    assert ("signed_up_event_id" in answer.json()["meta"]) is is_sent


def test_an_id_the_browser_sends_is_not_the_events(store, sent, google):
    store()
    of_the_browser = "0b8e4c6a5f0d4a399d583f2b1c7a9e10"

    answer = _by_google({**CONSENT, "X-Meta-Event-Id": of_the_browser}, google)

    [event] = sent
    assert event.event_id != of_the_browser
    assert answer.json()["meta"]["signed_up_event_id"] == event.event_id


@pytest.mark.parametrize(
    "columns",
    [
        {"switched_on": False},
        {"meta_pixel_id": ""},
        {"meta_capi_access_token": ""},
    ],
    ids=["switched off", "no pixel", "no token"],
)
def test_a_store_that_sends_nothing_says_no_id(columns, store, sent, google):
    store(**columns)

    with patch(
        "meta_capi.signals.dispatch_complete_registration_event.apply_async"
    ) as queued:
        meta = _by_google(CONSENT, google).json()["meta"]

    assert meta["signed_up"] is True
    assert "signed_up_event_id" not in meta
    assert (sent, queued.call_count) == ([], 0)


class TestTheMark:
    """An id is told of its own account alone (``user.signup``)."""

    @pytest.fixture
    def accounts(self):
        return UserAccountFactory.create_batch(2)

    def _request(self, user):
        return SimpleNamespace(session={}, user=user)

    @pytest.mark.parametrize("reported_first", [True, False])
    def test_in_whichever_order_the_receivers_ran(
        self, accounts, reported_first
    ):
        request = self._request(accounts[0])
        marks = [
            lambda: mark_signed_up(request, accounts[0]),
            lambda: mark_reported_to_meta(request, accounts[0], "an-id"),
        ]
        for mark in reversed(marks) if reported_first else marks:
            mark()

        taken = take_signed_up(request)
        assert taken is not None
        assert taken.meta_event_id == "an-id"
        assert request.session == {}

    def test_every_answer_built_to_one_request_says_it(self, accounts):
        """allauth builds two at the end of a passkey sign-up, and sends the
        second."""
        request = self._request(accounts[0])
        mark_signed_up(request, accounts[0])
        mark_reported_to_meta(request, accounts[0], "an-id")
        next_request = SimpleNamespace(
            session=request.session, user=accounts[0]
        )

        first, second = take_signed_up(request), take_signed_up(request)

        assert first is second
        assert second is not None
        assert second.meta_event_id == "an-id"
        assert take_signed_up(next_request) is None

    def test_an_earlier_sign_ups_id_is_not_the_next_ones(self, accounts):
        """The first never came to its first sign-in; the second allowed no
        advertising."""
        request = self._request(accounts[1])
        mark_signed_up(request, accounts[0])
        mark_reported_to_meta(request, accounts[0], "an-id")
        mark_signed_up(request, accounts[1])

        taken = take_signed_up(request)
        assert taken is not None
        assert taken.meta_event_id is None
        assert request.session == {}

    def test_another_accounts_sign_in_drops_both(self, accounts):
        request = self._request(accounts[1])
        mark_signed_up(request, accounts[0])
        mark_reported_to_meta(request, accounts[0], "an-id")

        assert take_signed_up(request) is None
        assert request.session == {}
