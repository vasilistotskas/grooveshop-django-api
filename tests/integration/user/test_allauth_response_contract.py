"""Our real headless endpoints answer what ``allauth-schema.yml`` says.

The storefront generates its all-auth parsers from that file, which comes
from allauth's hand-maintained specification (``manage.py allauth_schema``).
The specification cannot know our ``TenantHeadlessAdapter``,
``SessionTokenStrategy``, signup form or settings, so each flow the
storefront depends on is driven through the real endpoint here and its
body is judged against the generated document. Where they disagree, ours
wins and the disagreement is a failure to fix, not a schema to loosen.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest
import yaml
from allauth.account.models import EmailAddress
from allauth.core.internal import ratelimit
from allauth.mfa.models import Authenticator
from allauth.mfa.recovery_codes.internal.auth import RecoveryCodes
from allauth.mfa.totp.internal import auth as totp_auth
from allauth.socialaccount.providers.google.provider import GoogleProvider
from django.core import mail
from django.test import Client
from rest_framework import status

from tests.utils.openapi import validate_against
from tests.utils.redis import stopped_cache
from tests.utils.totp import frozen_totp_clock, totp_code
from user.factories.account import UserAccountFactory

pytestmark = pytest.mark.django_db

BASE = "/_allauth/app/v1"
PASSWORD = "S3cure-pass-phrase!"
DOCUMENT = Path(__file__).resolve().parents[3] / "allauth-schema.yml"


@pytest.fixture(scope="module")
def document() -> dict[str, Any]:
    return yaml.safe_load(DOCUMENT.read_text(encoding="utf-8"))


def _resolve(document: dict, node: dict) -> dict:
    while "$ref" in node:
        target: Any = document
        for part in node["$ref"].removeprefix("#/").split("/"):
            target = target[part]
        node = target
    return node


def assert_documented(document: dict, path: str, method: str, response) -> dict:
    """``response``'s status is documented for the operation and its JSON
    body satisfies the schema declared for it."""
    operation = document["paths"][f"{BASE}{path}"][method]
    declared = operation["responses"]
    assert str(response.status_code) in declared, (
        f"{method.upper()} {path} answered {response.status_code}, which "
        f"the specification does not document: {sorted(declared)}"
    )
    content = _resolve(document, declared[str(response.status_code)]).get(
        "content", {}
    )
    schema = content["application/json"]["schema"]
    body = response.json()
    validate_against(document, schema, body)
    # A schema that does not forbid extra keys accepts them, so a field the
    # endpoint serves and the document omits would pass the check above and
    # still be missing from the generated parser.
    assert not undocumented(document, schema, body), undocumented(
        document, schema, body
    )
    return body


def _properties(document: dict, schema: dict) -> dict:
    """Every property a schema declares, through ``$ref``, ``allOf`` and the
    branches of ``oneOf``/``anyOf``."""
    schema = _resolve(document, schema)
    properties = dict(schema.get("properties", {}))
    for key in ("allOf", "oneOf", "anyOf"):
        for part in schema.get(key, []):
            for name, value in _properties(document, part).items():
                properties.setdefault(name, value)
    return properties


def undocumented(
    document: dict, schema: dict, body: Any, where: str = ""
) -> list[str]:
    """The keys of ``body`` that ``schema`` does not declare, by path."""
    schema = _resolve(document, schema)
    if isinstance(body, list) and "items" in schema:
        return [
            key
            for item in body
            for key in undocumented(document, schema["items"], item, where)
        ]
    if not isinstance(body, dict):
        return []
    properties = _properties(document, schema)
    if not properties or schema.get("additionalProperties"):
        return []
    found = []
    for key, value in body.items():
        if key not in properties:
            found.append(f"{where}{key}")
        else:
            found += undocumented(
                document, properties[key], value, f"{where}{key}."
            )
    return found


def _call(client: Client, method: str, path: str, body=None, token=None):
    headers = {"HTTP_X_SESSION_TOKEN": token} if token else {}
    return getattr(client, method)(
        f"{BASE}{path}",
        data=json.dumps(body) if body is not None else None,
        content_type="application/json",
        **headers,
    )


@pytest.fixture
def user():
    account = UserAccountFactory(plain_password=PASSWORD)
    EmailAddress.objects.create(
        user=account, email=account.email, verified=True, primary=True
    )
    return account


@pytest.fixture
def token(user):
    response = _call(
        Client(),
        "post",
        "/auth/login",
        {"email": user.email, "password": PASSWORD},
    )
    assert response.status_code == status.HTTP_200_OK
    return response.json()["meta"]["session_token"]


def test_the_document_covers_the_flows_the_storefront_uses(document):
    paths = {path.removeprefix(BASE) for path in document["paths"]}

    assert {
        "/config",
        "/auth/login",
        "/auth/signup",
        "/auth/session",
        "/auth/2fa/authenticate",
        "/auth/code/request",
        "/account/authenticators",
    } <= paths


def test_the_configuration(document):
    response = _call(Client(), "get", "/config")

    assert response.status_code == status.HTTP_200_OK
    assert_documented(document, "/config", "get", response)


def test_an_anonymous_session(document):
    response = _call(Client(), "get", "/auth/session")

    assert response.status_code == status.HTTP_401_UNAUTHORIZED
    assert_documented(document, "/auth/session", "get", response)


def test_a_login_with_a_wrong_password(document, user):
    response = _call(
        Client(),
        "post",
        "/auth/login",
        {"email": user.email, "password": "wrong-password-1!"},
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert_documented(document, "/auth/login", "post", response)


def test_a_login(document, user):
    response = _call(
        Client(),
        "post",
        "/auth/login",
        {"email": user.email, "password": PASSWORD},
    )

    assert response.status_code == status.HTTP_200_OK
    body = assert_documented(document, "/auth/login", "post", response)
    assert body["data"]["user"]["email"] == user.email
    assert "signed_up" not in body["meta"]


def test_a_session_once_logged_in(document, token):
    response = _call(Client(), "get", "/auth/session", token=token)

    assert response.status_code == status.HTTP_200_OK
    assert_documented(document, "/auth/session", "get", response)


def test_a_signup_that_awaits_email_verification(document):
    response = _call(
        Client(),
        "post",
        "/auth/signup",
        {
            "email": "new.customer@example.com",
            "password": PASSWORD,
        },
    )

    assert response.status_code == status.HTTP_401_UNAUTHORIZED
    body = assert_documented(document, "/auth/signup", "post", response)
    assert "signed_up" not in body["meta"]


def test_a_signup_with_a_taken_address_answers_like_a_new_one(user):
    """``ACCOUNT_PREVENT_ENUMERATION`` answers a sign-up with an address
    that has an account as if it were new; nothing in the answer may tell
    the two apart (``user.signup``)."""
    new = _call(
        Client(),
        "post",
        "/auth/signup",
        {"email": "someone.new@example.com", "password": PASSWORD},
    ).json()
    taken = _call(
        Client(),
        "post",
        "/auth/signup",
        {"email": user.email, "password": PASSWORD},
    ).json()

    assert (taken["status"], sorted(taken["meta"])) == (
        new["status"],
        sorted(new["meta"]),
    )
    assert taken["data"] == new["data"]


def test_the_first_signed_in_answer_after_a_signup_says_so_once(document):
    signup = _call(
        Client(),
        "post",
        "/auth/signup",
        {"email": "verifies@example.com", "password": PASSWORD},
    )
    token = signup.json()["meta"]["session_token"]
    code = re.search(r"\b([A-Z0-9]{6})\b", mail.outbox[-1].body)
    assert code, mail.outbox[-1].body

    verified = _call(
        Client(),
        "post",
        "/auth/email/verify",
        {"key": code.group(1)},
        token=token,
    )

    assert verified.status_code == status.HTTP_200_OK
    body = assert_documented(document, "/auth/email/verify", "post", verified)
    assert body["meta"]["signed_up"] is True
    again = _call(
        Client(),
        "get",
        "/auth/session",
        token=body["meta"]["session_token"],
    )
    assert again.status_code == status.HTTP_200_OK
    assert "signed_up" not in again.json()["meta"]


def test_a_provider_signup_says_so_on_its_own_answer(
    document, settings, monkeypatch
):
    """The storefront signs a shopper in with a provider through
    ``provider/token`` (app mode): the account is made and signed in by
    that one request, so its answer is the session's first signed-in one."""
    settings.SOCIALACCOUNT_PROVIDERS = {
        **settings.SOCIALACCOUNT_PROVIDERS,
        "google": {
            **settings.SOCIALACCOUNT_PROVIDERS["google"],
            "APP": {"client_id": "test-client", "secret": "test-secret"},
        },
    }

    def verified_by_google(provider, request, token):
        return provider.sociallogin_from_response(
            request,
            {
                "sub": "google-user-1",
                "email": "provider@example.com",
                "email_verified": True,
                "given_name": "Ada",
                "family_name": "Lovelace",
            },
        )

    monkeypatch.setattr(GoogleProvider, "verify_token", verified_by_google)

    response = _call(
        Client(),
        "post",
        "/auth/provider/token",
        {
            "provider": "google",
            "process": "login",
            "token": {"client_id": "test-client", "id_token": "signed"},
        },
    )

    assert response.status_code == status.HTTP_200_OK, response.json()
    body = assert_documented(document, "/auth/provider/token", "post", response)
    assert body["meta"]["signed_up"] is True
    again = _call(
        Client(), "get", "/auth/session", token=body["meta"]["session_token"]
    )
    assert again.status_code == status.HTTP_200_OK
    assert "signed_up" not in again.json()["meta"]


def test_a_signup_the_form_refuses(document):
    response = _call(
        Client(),
        "post",
        "/auth/signup",
        {"email": "not-an-email", "password": "x"},
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert_documented(document, "/auth/signup", "post", response)


def test_a_login_code_request(document, user):
    response = _call(
        Client(), "post", "/auth/code/request", {"email": user.email}
    )

    assert response.status_code == status.HTTP_401_UNAUTHORIZED
    assert_documented(document, "/auth/code/request", "post", response)


def test_the_authenticators_list(document, token):
    response = _call(Client(), "get", "/account/authenticators", token=token)

    assert response.status_code == status.HTTP_200_OK
    assert_documented(document, "/account/authenticators", "get", response)


def test_the_email_addresses(document, token):
    response = _call(Client(), "get", "/account/email", token=token)

    assert response.status_code == status.HTTP_200_OK
    assert_documented(document, "/account/email", "get", response)


def test_the_answers_that_change_the_email_address(document, user, token):
    """Each carries the session's new API token (``user.services.logins``)."""
    mail.outbox.clear()
    added = _call(
        Client(),
        "post",
        "/account/email",
        {"email": "new.address@example.com"},
        token=token,
    )
    assert added.status_code == status.HTTP_200_OK
    assert_documented(document, "/account/email", "post", added)
    code = re.search(r"\b(\d{6})\b", mail.outbox[-1].body)

    verified = _call(
        Client(),
        "post",
        "/auth/email/verify",
        {"key": code.group(1)},
        token=token,
    )

    assert verified.status_code == status.HTTP_200_OK
    body = assert_documented(document, "/auth/email/verify", "post", verified)
    assert body["meta"]["access_token"]

    EmailAddress.objects.create(
        user=user, email="second.address@example.com", verified=True
    )
    chosen = _call(
        Client(),
        "patch",
        "/account/email",
        {"email": "second.address@example.com", "primary": True},
        token=token,
    )
    assert chosen.status_code == status.HTTP_200_OK
    body = assert_documented(document, "/account/email", "patch", chosen)
    assert body["meta"]["access_token"]


def test_the_connected_providers(document, token):
    response = _call(Client(), "get", "/account/providers", token=token)

    assert response.status_code == status.HTTP_200_OK
    assert_documented(document, "/account/providers", "get", response)


def test_the_logged_in_sessions(document, token):
    response = _call(Client(), "get", "/auth/sessions", token=token)

    assert response.status_code == status.HTTP_200_OK
    assert_documented(document, "/auth/sessions", "get", response)


def test_a_login_that_awaits_the_second_factor(document, user):
    secret = totp_auth.generate_totp_secret()
    Authenticator.objects.create(
        user=user,
        type=Authenticator.Type.TOTP,
        data={"secret": secret},
    )

    response = _call(
        Client(),
        "post",
        "/auth/login",
        {"email": user.email, "password": PASSWORD},
    )

    assert response.status_code == status.HTTP_401_UNAUTHORIZED
    body = assert_documented(document, "/auth/login", "post", response)
    assert any(
        flow["id"] == "mfa_authenticate" and flow.get("is_pending")
        for flow in body["data"]["flows"]
    )

    wrong = _call(
        Client(),
        "post",
        "/auth/2fa/authenticate",
        {"code": "000000"},
        token=body["meta"]["session_token"],
    )
    assert wrong.status_code == status.HTTP_400_BAD_REQUEST
    assert_documented(document, "/auth/2fa/authenticate", "post", wrong)


def test_an_expired_session_is_gone_and_unauthenticated_is_null(document):
    response = _call(
        Client(), "get", "/auth/session", token="not-a-session-token"
    )

    assert response.status_code == status.HTTP_410_GONE
    body = assert_documented(document, "/auth/session", "get", response)
    assert body["meta"]["is_authenticated"] is None


def test_the_configuration_documents_every_key_it_serves(document):
    response = _call(Client(), "get", "/config")

    body = assert_documented(document, "/config", "get", response)
    assert "passkey_login_enabled" in body["data"]["mfa"]
    assert body["data"]["account"]["authentication_method"] == "email"


def test_regenerating_recovery_codes(document, user, token):
    # Codes are regenerated for a user who has another authenticator.
    Authenticator.objects.create(
        user=user,
        type=Authenticator.Type.TOTP,
        data={"secret": totp_auth.generate_totp_secret()},
    )
    RecoveryCodes.activate(user)
    # Regenerating is a sensitive action: it asks for the password again.
    reauthenticated = _call(
        Client(),
        "post",
        "/auth/reauthenticate",
        {"password": PASSWORD},
        token=token,
    )
    assert reauthenticated.status_code == status.HTTP_200_OK

    response = _call(
        Client(), "post", "/account/authenticators/recovery-codes", token=token
    )

    assert response.status_code == status.HTTP_200_OK
    assert_documented(
        document, "/account/authenticators/recovery-codes", "post", response
    )


def test_the_totp_enrolment_with_its_qr_code(document, token):
    response = _call(
        Client(), "get", "/account/authenticators/totp/svg", token=token
    )

    assert response.status_code == status.HTTP_404_NOT_FOUND
    body = assert_documented(
        document, "/account/authenticators/totp/svg", "get", response
    )
    assert body["meta"]["totp_svg"].lstrip().startswith("<")


def test_the_totp_status_without_an_authenticator(document, token):
    response = _call(
        Client(), "get", "/account/authenticators/totp", token=token
    )

    assert response.status_code == status.HTTP_404_NOT_FOUND
    body = assert_documented(
        document, "/account/authenticators/totp", "get", response
    )
    assert set(body["meta"]) >= {"secret", "totp_url"}


def test_a_rate_limited_call(document, user, settings):
    settings.ACCOUNT_RATE_LIMITS = {"login_failed": False, "login": "1/m/ip"}
    client = Client()
    body = {"email": user.email, "password": PASSWORD}

    first = _call(client, "post", "/auth/login", body)
    second = _call(client, "post", "/auth/login", body)

    assert first.status_code == status.HTTP_200_OK
    assert second.status_code == status.HTTP_429_TOO_MANY_REQUESTS
    assert_documented(document, "/auth/login", "post", second)


def test_a_call_whose_limits_cannot_count(document, user, monkeypatch):
    """Redis down: allauth's own limits (strict keys) raise inside its
    view, and the answer is the documented 503, not a 500 or a pass."""
    monkeypatch.setattr(ratelimit, "cache", stopped_cache())

    response = _call(
        Client(),
        "post",
        "/auth/login",
        {"email": user.email, "password": PASSWORD},
    )

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    body = assert_documented(document, "/auth/login", "post", response)
    assert [error["code"] for error in body["errors"]] == [
        "temporarily_unavailable"
    ]


def test_the_passkey_login_options_carry_the_session_token(document):
    response = _call(Client(), "get", "/auth/webauthn/login")

    assert response.status_code == status.HTTP_200_OK
    body = assert_documented(document, "/auth/webauthn/login", "get", response)
    assert body["meta"]["session_token"]


def test_the_passkey_signup_options_are_creation_options(document, settings):
    """A passkey signup registers a new credential, so the browser needs
    creation options, whatever the upstream document calls them."""
    # Verifying the email is the stage before this one.
    settings.ACCOUNT_EMAIL_VERIFICATION = "none"
    pending = _call(
        Client(),
        "post",
        "/auth/webauthn/signup",
        {"email": "passkey@example.com"},
    )
    assert pending.status_code == status.HTTP_401_UNAUTHORIZED
    token = pending.json()["meta"]["session_token"]

    response = _call(Client(), "get", "/auth/webauthn/signup", token=token)

    assert response.status_code == status.HTTP_200_OK
    body = assert_documented(document, "/auth/webauthn/signup", "get", response)
    assert body["data"]["creation_options"]["publicKey"]


def test_a_passkey_signup_finished_with_none_pending_is_a_conflict(document):
    """allauth built the form first, which needs the pending sign-up's user:
    a 500 for anyone."""
    response = _call(
        Client(), "put", "/auth/webauthn/signup", {"credential": {}}
    )

    assert response.status_code == status.HTTP_409_CONFLICT
    assert_documented(document, "/auth/webauthn/signup", "put", response)


def test_a_pending_passkey_signup_still_reads_its_credential(
    document, settings
):
    settings.ACCOUNT_EMAIL_VERIFICATION = "none"
    token = _call(
        Client(),
        "post",
        "/auth/webauthn/signup",
        {"email": "passkey@example.com"},
    ).json()["meta"]["session_token"]

    response = _call(Client(), "put", "/auth/webauthn/signup", {}, token=token)

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    body = assert_documented(document, "/auth/webauthn/signup", "put", response)
    assert [error["param"] for error in body["errors"]] == ["credential"]


def test_resending_a_login_code_carries_the_session_token(document, user):
    pending = _call(
        Client(), "post", "/auth/code/request", {"email": user.email}
    )
    token = pending.json()["meta"]["session_token"]

    response = _call(Client(), "post", "/auth/code/resend", token=token)

    assert response.status_code == status.HTTP_200_OK
    assert_documented(document, "/auth/code/resend", "post", response)


def test_resending_an_email_verification_carries_the_session_token(
    document, settings
):
    # The signup just sent one, and a second inside the window is a 429.
    settings.ACCOUNT_RATE_LIMITS = {"confirm_email": False}
    signup = _call(
        Client(),
        "post",
        "/auth/signup",
        {"email": "pending.customer@example.com", "password": PASSWORD},
    )
    token = signup.json()["meta"]["session_token"]

    response = _call(Client(), "post", "/auth/email/verify/resend", token=token)

    assert response.status_code == status.HTTP_200_OK
    assert_documented(document, "/auth/email/verify/resend", "post", response)


def _sensitive_action(token, user):
    """An action allauth guards with reauthentication
    (``MFA_REAUTHENTICATION_REQUIRED`` is on by default): managing a
    second factor. Its 401 lists the ways this customer can prove who they
    are."""
    if Authenticator.objects.filter(
        user=user, type=Authenticator.Type.TOTP
    ).exists():
        return _call(
            Client(),
            "delete",
            "/account/authenticators/totp",
            {},
            token=token,
        )
    secret = _call(
        Client(), "get", "/account/authenticators/totp", token=token
    ).json()["meta"]["secret"]
    with frozen_totp_clock():
        return _call(
            Client(),
            "post",
            "/account/authenticators/totp",
            {"code": totp_code(secret)},
            token=token,
        )


def _sensitive_operation(user) -> tuple[str, str]:
    """The path and method ``_sensitive_action`` called."""
    if Authenticator.objects.filter(
        user=user, type=Authenticator.Type.TOTP
    ).exists():
        return "/account/authenticators/totp", "delete"
    return "/account/authenticators/totp", "post"


def _code_in(message) -> str:
    return next(
        part
        for part in message.body.split()
        if part.isdigit() and len(part) == 6
    )


@pytest.fixture
def passwordless_token(user) -> str:
    """The session of a customer who has no password (a sign-up through a
    provider, say) and signs in by the code mailed to them. Taking the
    password away from a signed-in session would end that session."""
    user.set_unusable_password()
    user.save(update_fields=["password"])
    mail.outbox.clear()
    pending = _call(
        Client(), "post", "/auth/code/request", {"email": user.email}
    )
    token = pending.json()["meta"]["session_token"]
    confirmed = _call(
        Client(),
        "post",
        "/auth/code/confirm",
        {"code": _code_in(mail.outbox[-1])},
        token=token,
    )
    assert confirmed.status_code == status.HTTP_200_OK
    assert not user.has_usable_password()
    return confirmed.json()["meta"].get("session_token", token)


def _with_totp(user) -> None:
    Authenticator.objects.create(
        user=user,
        type=Authenticator.Type.TOTP,
        data={"secret": totp_auth.generate_totp_secret()},
    )


def _flow_ids(body: dict) -> list[str]:
    return [flow["id"] for flow in body["data"]["flows"]]


def test_a_password_customer_may_reauthenticate_by_a_code_too(
    document, user, token
):
    response = _sensitive_action(token, user)

    assert response.status_code == status.HTTP_401_UNAUTHORIZED
    body = assert_documented(document, *_sensitive_operation(user), response)
    assert body["data"]["flows"] == [
        {"id": "reauthenticate"},
        {
            "id": "reauthenticate_by_code",
            "recipients": [{"email": user.email}],
        },
    ]


def test_a_customer_without_a_password_reauthenticates_by_a_code(
    document, user, passwordless_token
):
    # Before allauth 65.22 this customer had no way to reauthenticate and
    # the check was skipped; now the code is the way.
    response = _sensitive_action(passwordless_token, user)

    assert response.status_code == status.HTTP_401_UNAUTHORIZED
    body = assert_documented(document, *_sensitive_operation(user), response)
    assert _flow_ids(body) == ["reauthenticate_by_code"]


def test_a_customer_with_a_second_factor_is_offered_all_three(
    document, user, token
):
    _with_totp(user)

    response = _sensitive_action(token, user)

    body = assert_documented(document, *_sensitive_operation(user), response)
    assert _flow_ids(body) == [
        "reauthenticate",
        "reauthenticate_by_code",
        "mfa_reauthenticate",
    ]


def test_reauthenticating_by_the_code_sent_to_a_verified_address(
    document, user, token
):
    mail.outbox.clear()
    asked = _call(
        Client(),
        "post",
        "/auth/reauthenticate/code/request",
        {"email": user.email},
        token=token,
    )
    assert asked.status_code == status.HTTP_200_OK
    assert_documented(
        document, "/auth/reauthenticate/code/request", "post", asked
    )
    [message] = mail.outbox
    assert message.to == [user.email]
    code = _code_in(message)

    pending = _sensitive_action(token, user)
    pending_body = assert_documented(
        document, *_sensitive_operation(user), pending
    )
    assert {
        "id": "reauthenticate_by_code",
        "recipients": [{"email": user.email}],
        "is_pending": True,
    } in pending_body["data"]["flows"]

    confirmed = _call(
        Client(),
        "post",
        "/auth/reauthenticate/code/confirm",
        {"code": code},
        token=token,
    )
    assert confirmed.status_code == status.HTTP_200_OK
    body = assert_documented(
        document, "/auth/reauthenticate/code/confirm", "post", confirmed
    )
    assert body["data"]["methods"][-1]["method"] == "code"
    assert body["data"]["methods"][-1]["reauthenticated"] is True

    activated = _sensitive_action(token, user)

    assert activated.status_code == status.HTTP_200_OK
    assert Authenticator.objects.filter(
        user=user, type=Authenticator.Type.TOTP
    ).exists()


def test_a_wrong_reauthentication_code_is_a_documented_400(
    document, user, token
):
    _call(
        Client(),
        "post",
        "/auth/reauthenticate/code/request",
        {"email": user.email},
        token=token,
    )

    response = _call(
        Client(),
        "post",
        "/auth/reauthenticate/code/confirm",
        {"code": "000000"},
        token=token,
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert_documented(
        document, "/auth/reauthenticate/code/confirm", "post", response
    )


def test_a_reauthentication_code_goes_only_to_an_address_of_the_customer(
    document, user, token
):
    response = _call(
        Client(),
        "post",
        "/auth/reauthenticate/code/request",
        {"email": "someone.else@example.com"},
        token=token,
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert_documented(
        document, "/auth/reauthenticate/code/request", "post", response
    )


def test_confirming_a_reauthentication_code_that_was_never_asked_for(
    document, token
):
    response = _call(
        Client(),
        "post",
        "/auth/reauthenticate/code/confirm",
        {"code": "123456"},
        token=token,
    )

    assert response.status_code == status.HTTP_409_CONFLICT
    assert_documented(
        document, "/auth/reauthenticate/code/confirm", "post", response
    )


def test_resending_a_reauthentication_code(document, user, token):
    _call(
        Client(),
        "post",
        "/auth/reauthenticate/code/request",
        {"email": user.email},
        token=token,
    )
    mail.outbox.clear()

    response = _call(
        Client(), "post", "/auth/reauthenticate/code/resend", token=token
    )

    assert response.status_code == status.HTTP_200_OK
    assert_documented(
        document, "/auth/reauthenticate/code/resend", "post", response
    )
    # The resend is the reauthentication mail again, not a sign-in code.
    [message] = mail.outbox
    assert message.to == [user.email]
    assert message.extra_headers["List-ID"].startswith(
        "<account-reauthentication_code."
    )
