"""The platform's keyless Google credentials (Workload Identity Federation).

Covers ``src/google_ads_dm/client.py``: the credential configuration at
``GOOGLE_DATA_MANAGER_CREDENTIALS_FILE`` loaded with google-auth's
identity-pool credentials, refused when it is missing or not a
file-sourced ``external_account`` configuration, the service account email
read from it, and a send through google-auth's real token exchange (the
STS exchange of the projected token, then ``generateAccessToken`` for the
service account). Mocked: every HTTP call (``requests.Session.request``),
routed by URL.
"""

from __future__ import annotations

import json
from unittest.mock import Mock, patch
from urllib.parse import parse_qsl

import pytest
import requests
from google.auth import identity_pool

from core.order_event_log import EventStatus
from google_ads_dm import client
from google_ads_dm.exceptions import (
    GoogleAdsDmRequestError,
    GoogleAdsDmTransientError,
)
from google_ads_dm.models import GoogleAdsDmEventLog
from google_ads_dm.tasks import dispatch_purchase_event
from tests.unit.google_ads_dm.conftest import (
    ACCESS_TOKEN,
    ads_order,
    micros_ago,
    set_switch,
    store_stand_in,
)
from tests.utils.google_ads import (
    IMPERSONATION_URL,
    PROVIDER,
    SERVICE_ACCOUNT_EMAIL,
    STS_URL,
    SUBJECT_TOKEN,
    credential_configuration,
)

INGEST_URL = "https://datamanager.googleapis.com/v1/events:ingest"
FEDERATED_TOKEN = "ya29.d.not-a-real-federated-token"
NOT_A_CONFIGURATION = (
    "GOOGLE_DATA_MANAGER_CREDENTIALS_FILE is not an external_account "
    "credential configuration"
)
NO_ACCESS_TOKEN = (
    "No access token for the platform's service account: Google refused "
    "the token request, or the pod has no projected token to exchange"
)
TOKEN_CALL_TO_RETRY = (
    "Google's token endpoint refused the token request, to retry"
)


def _with(**overrides) -> str:
    """The configuration's JSON with *overrides* on its top level."""
    return json.dumps(credential_configuration("/token", **overrides))


class TestLoading:
    def test_the_configuration_becomes_identity_pool_credentials(
        self, configuration_file, tmp_path
    ):
        path = configuration_file()

        credentials = client._credentials(path)

        assert isinstance(credentials, identity_pool.Credentials)
        assert credentials.info == credential_configuration(
            str(tmp_path / "token")
        )
        assert credentials.scopes == [
            "https://www.googleapis.com/auth/datamanager"
        ]
        assert credentials.service_account_email == SERVICE_ACCOUNT_EMAIL

    def test_it_is_read_once_per_process(self, configuration_file):
        path = configuration_file()

        assert client._credentials(path) is client._credentials(path)

    def test_a_missing_file_is_refused(self, tmp_path):
        with pytest.raises(GoogleAdsDmRequestError) as raised:
            client._credentials(str(tmp_path / "absent.json"))

        assert str(raised.value) == (
            "GOOGLE_DATA_MANAGER_CREDENTIALS_FILE cannot be read"
        )

    @pytest.mark.parametrize(
        "text",
        [
            "not json",
            "[1, 2]",
            "{}",
            json.dumps(
                {
                    "type": "service_account",
                    "client_email": SERVICE_ACCOUNT_EMAIL,
                    "private_key": "-----BEGIN PRIVATE KEY-----not-a-key",
                }
            ),
            _with(type="authorized_user"),
            _with(credential_source={"url": "https://metadata/token"}),
            _with(credential_source={"file": "/token", "format": "text"}),
            _with(
                credential_source={"file": "/token", "format": {"type": "json"}}
            ),
            _with(service_account_impersonation_url=None),
            _with(service_account_impersonation_url=7),
            _with(audience=None),
            _with(token_url=None),
            _with(subject_token_type=None),
        ],
        ids=[
            "not json",
            "not an object",
            "no type",
            "a service account key",
            "another type",
            "a url source",
            "a format that is not an object",
            "a json token file",
            "no impersonation",
            "an impersonation url that is not text",
            "no audience",
            "no token url",
            "no subject token type",
        ],
    )
    def test_anything_but_a_file_sourced_external_account_is_refused(
        self, configuration_file, text
    ):
        path = configuration_file(text)

        with pytest.raises(GoogleAdsDmRequestError) as raised:
            client._credentials(path)

        assert str(raised.value) == NOT_A_CONFIGURATION

    def test_an_impersonation_url_without_an_account_is_refused(
        self, configuration_file
    ):
        path = configuration_file(
            _with(
                service_account_impersonation_url=(
                    "https://iamcredentials.googleapis.com/v1/projects/-"
                )
            )
        )

        with pytest.raises(GoogleAdsDmRequestError) as raised:
            client._credentials(path)

        assert str(raised.value) == (
            "GOOGLE_DATA_MANAGER_CREDENTIALS_FILE names no service account "
            "to impersonate"
        )

    def test_a_failure_is_not_kept(self, configuration_file):
        path = configuration_file("not json")
        with pytest.raises(GoogleAdsDmRequestError):
            client._credentials(path)

        configuration_file()

        assert client._credentials(path).service_account_email == (
            SERVICE_ACCOUNT_EMAIL
        )


class TestTheServiceAccountEmail:
    def test_it_is_the_account_the_configuration_impersonates(
        self, configuration_file
    ):
        configuration_file()

        assert client.service_account_email() == SERVICE_ACCOUNT_EMAIL

    def test_there_is_none_without_the_setting(self, settings):
        settings.GOOGLE_DATA_MANAGER_CREDENTIALS_FILE = ""

        assert client.service_account_email() == ""

    @pytest.mark.parametrize(
        "text",
        [None, "not json", _with(service_account_impersonation_url=None)],
        ids=["missing file", "malformed", "no impersonation"],
    )
    def test_there_is_none_without_a_usable_configuration(
        self, configuration_file, settings, tmp_path, text
    ):
        if text is None:
            settings.GOOGLE_DATA_MANAGER_CREDENTIALS_FILE = str(
                tmp_path / "absent.json"
            )
        else:
            configuration_file(text)

        assert client.service_account_email() == ""


def _answer(status: int, body: dict) -> Mock:
    """A ``requests.Response`` stand-in google-auth's transport reads
    (``status_code``, ``content``, ``headers``) and the client reads
    (``json``)."""
    return Mock(
        status_code=status,
        content=json.dumps(body).encode(),
        headers={},
        json=Mock(return_value=body),
    )


STS_OK = _answer(
    200,
    {
        "access_token": FEDERATED_TOKEN,
        "issued_token_type": "urn:ietf:params:oauth:token-type:access_token",
        "token_type": "Bearer",
        "expires_in": 3600,
    },
)
IAM_OK = _answer(
    200, {"accessToken": ACCESS_TOKEN, "expireTime": "2099-01-01T00:00:00Z"}
)


@pytest.fixture
def google(configuration_file, bind_tenant, db):
    """A store set up to send, the platform's real configuration, and
    Google answering each URL with what ``google.answers`` holds for it."""
    configuration_file()
    bind_tenant(store_stand_in())
    set_switch(True)
    answers = {
        STS_URL: STS_OK,
        IMPERSONATION_URL: IAM_OK,
        INGEST_URL: _answer(200, {"requestId": "req-1"}),
    }

    def route(method, url, **kwargs):
        return answers[url]

    with patch.object(
        requests.Session, "request", side_effect=route
    ) as request:
        request.answers = answers
        yield request


class TestTheSendThroughTheTokenExchange:
    def test_the_projected_token_is_exchanged_then_impersonated(
        self, google, settings
    ):
        order = ads_order()

        dispatch_purchase_event.run(order.pk, micros_ago(minutes=1))

        sts, iam, ingest = google.call_args_list
        assert sts.args == ("POST", STS_URL)
        assert dict(parse_qsl(sts.kwargs["data"].decode())) == {
            "grant_type": "urn:ietf:params:oauth:grant-type:token-exchange",
            "audience": PROVIDER,
            "scope": "https://www.googleapis.com/auth/iam",
            "requested_token_type": (
                "urn:ietf:params:oauth:token-type:access_token"
            ),
            "subject_token": SUBJECT_TOKEN,
            "subject_token_type": "urn:ietf:params:oauth:token-type:jwt",
        }
        assert iam.args == ("POST", IMPERSONATION_URL)
        assert iam.kwargs["headers"]["authorization"] == (
            f"Bearer {FEDERATED_TOKEN}"
        )
        assert json.loads(iam.kwargs["data"]) == {
            "delegates": None,
            "scope": ["https://www.googleapis.com/auth/datamanager"],
            "lifetime": "3600s",
        }
        assert ingest.args == ("POST", INGEST_URL)
        assert ingest.kwargs["headers"]["authorization"] == (
            f"Bearer {ACCESS_TOKEN}"
        )
        for call in (sts, iam, ingest):
            assert call.kwargs["timeout"] == (
                settings.GOOGLE_ADS_DM_TIMEOUT_SECONDS
            )
        row = GoogleAdsDmEventLog.objects.get(order=order)
        assert row.status == EventStatus.SENT
        assert row.request_id == "req-1"

    def test_the_token_is_kept_for_the_next_send(self, google):
        dispatch_purchase_event.run(ads_order().pk, micros_ago(minutes=2))

        dispatch_purchase_event.run(ads_order().pk, micros_ago(minutes=1))

        assert [call.args[1] for call in google.call_args_list] == [
            STS_URL,
            IMPERSONATION_URL,
            INGEST_URL,
            INGEST_URL,
        ]

    @pytest.mark.parametrize(
        ("url", "refusal"),
        [
            (
                STS_URL,
                _answer(
                    400,
                    {
                        "error": "invalid_grant",
                        "error_description": f"rejected {SUBJECT_TOKEN}",
                    },
                ),
            ),
            (
                IMPERSONATION_URL,
                _answer(403, {"error": {"code": 403, "status": "DENIED"}}),
            ),
        ],
        ids=["the exchange", "the impersonation"],
    )
    def test_a_refused_token_call_fails_without_a_retry(
        self, google, url, refusal
    ):
        google.answers[url] = refusal
        order = ads_order()

        dispatch_purchase_event.run(order.pk, micros_ago(minutes=1))

        assert INGEST_URL not in [c.args[1] for c in google.call_args_list]
        row = GoogleAdsDmEventLog.objects.get(order=order)
        assert row.status == EventStatus.FAILED
        assert row.error_message == NO_ACCESS_TOKEN

    @pytest.mark.parametrize("url", [STS_URL, IMPERSONATION_URL])
    @pytest.mark.parametrize("status", [408, 429, 500, 503, 504])
    def test_a_token_call_answered_with_a_status_to_retry_is_retried(
        self, google, url, status
    ):
        google.answers[url] = _answer(status, {"error": "unavailable"})
        order = ads_order()

        with pytest.raises(GoogleAdsDmTransientError) as raised:
            dispatch_purchase_event.run(order.pk, micros_ago(minutes=1))

        assert str(raised.value) == TOKEN_CALL_TO_RETRY
        assert raised.value.answer is None
        row = GoogleAdsDmEventLog.objects.get(order=order)
        assert row.status == EventStatus.PENDING
        assert row.error_message == TOKEN_CALL_TO_RETRY

    def test_a_pod_without_its_projected_token_fails_without_a_retry(
        self, google, tmp_path
    ):
        (tmp_path / "token").unlink()
        order = ads_order()

        dispatch_purchase_event.run(order.pk, micros_ago(minutes=1))

        google.assert_not_called()
        row = GoogleAdsDmEventLog.objects.get(order=order)
        assert row.status == EventStatus.FAILED
        assert row.error_message == NO_ACCESS_TOKEN

    @pytest.mark.parametrize(
        "text",
        [None, "not json"],
        ids=["missing file", "malformed"],
    )
    def test_an_unusable_configuration_fails_without_a_retry(
        self, google, configuration_file, settings, tmp_path, text
    ):
        if text is None:
            settings.GOOGLE_DATA_MANAGER_CREDENTIALS_FILE = str(
                tmp_path / "absent.json"
            )
            message = "GOOGLE_DATA_MANAGER_CREDENTIALS_FILE cannot be read"
        else:
            configuration_file(text)
            message = NOT_A_CONFIGURATION
        order = ads_order()

        dispatch_purchase_event.run(order.pk, micros_ago(minutes=1))

        google.assert_not_called()
        row = GoogleAdsDmEventLog.objects.get(order=order)
        assert row.status == EventStatus.FAILED
        assert row.error_message == message
