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
import logging
from logging.handlers import BufferingHandler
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
    EMAIL,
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


def _without(key: str) -> str:
    """The configuration's JSON without its *key*."""
    configuration = credential_configuration("/token")
    del configuration[key]
    return json.dumps(configuration)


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
            pytest.param("not json", id="not json"),
            pytest.param("[1, 2]", id="not an object"),
            pytest.param("{}", id="no keys"),
            pytest.param(
                json.dumps(
                    {
                        "type": "service_account",
                        "client_email": SERVICE_ACCOUNT_EMAIL,
                        "private_key": "-----BEGIN PRIVATE KEY-----not-a-key",
                    }
                ),
                id="a service account key",
            ),
            pytest.param(_with(type="authorized_user"), id="another type"),
            pytest.param(_without("universe_domain"), id="no universe"),
            pytest.param(_with(universe_domain=1), id="a universe not text"),
            pytest.param(
                _with(universe_domain="example.com"), id="another universe"
            ),
            pytest.param(_with(audience=None), id="no audience"),
            pytest.param(_with(audience=""), id="an empty audience"),
            pytest.param(
                _with(audience=PROVIDER.removeprefix("//")),
                id="an audience without its leading slashes",
            ),
            pytest.param(
                _with(audience=f"{PROVIDER}/extra"),
                id="an audience that is not a provider",
            ),
            pytest.param(_with(token_url=""), id="an empty token url"),
            pytest.param(
                _with(token_url="https://sts.example.com/v1/token"),
                id="another token url",
            ),
            pytest.param(
                _with(
                    subject_token_type="urn:ietf:params:oauth:token-type:saml2"
                ),
                id="another subject token type",
            ),
            pytest.param(
                _with(credential_source={"url": "https://metadata/token"}),
                id="a url source",
            ),
            pytest.param(
                _with(
                    credential_source={"file": "", "format": {"type": "text"}}
                ),
                id="an empty token path",
            ),
            pytest.param(
                _with(
                    credential_source={
                        "file": "token",
                        "format": {"type": "text"},
                    }
                ),
                id="a relative token path",
            ),
            pytest.param(
                _with(credential_source={"file": "/token", "format": "text"}),
                id="a format that is not an object",
            ),
            pytest.param(
                _with(
                    credential_source={
                        "file": "/token",
                        "format": {"type": "json"},
                    }
                ),
                id="a json token file",
            ),
            pytest.param(
                _with(
                    credential_source={
                        "file": "/token",
                        "format": {"type": "text"},
                        "headers": {},
                    }
                ),
                id="a token source with more keys",
            ),
            pytest.param(
                _without("service_account_impersonation_url"),
                id="no impersonation",
            ),
            pytest.param(
                _with(service_account_impersonation_url=7),
                id="an impersonation url that is not text",
            ),
            pytest.param(
                _with(
                    service_account_impersonation_url=(
                        "https://iamcredentials.googleapis.com/v1/projects/-"
                    )
                ),
                id="an impersonation url without an account",
            ),
            pytest.param(
                _with(
                    service_account_impersonation_url=(
                        "https://iamcredentials.googleapis.com/v1/projects/-/"
                        "serviceAccounts/12345:generateAccessToken"
                    )
                ),
                id="an account that is a number",
            ),
            pytest.param(
                _with(
                    service_account_impersonation_url=(
                        "https://iamcredentials.googleapis.com/v1/projects/-/"
                        "serviceAccounts/someone@gmail.com:generateAccessToken"
                    )
                ),
                id="an account that is not a service account",
            ),
            pytest.param(
                _with(
                    service_account_impersonation_url=IMPERSONATION_URL.replace(
                        "iamcredentials.googleapis.com", "iam.example.com"
                    )
                ),
                id="an impersonation url on another host",
            ),
            pytest.param(
                _with(
                    service_account_impersonation={"token_lifetime_seconds": 1}
                ),
                id="impersonation options",
            ),
            pytest.param(
                _with(service_account_impersonation=True),
                id="impersonation options that are not an object",
            ),
            pytest.param(
                _with(quota_project_id="platform-project"), id="a quota project"
            ),
            pytest.param(_with(client_id="client"), id="a client id"),
            pytest.param(
                _with(
                    token_info_url="https://sts.googleapis.com/v1/introspect"
                ),
                id="a token info url",
            ),
            pytest.param(
                _with(workforce_pool_user_project="123"),
                id="a workforce pool project",
            ),
        ],
    )
    def test_anything_but_the_platforms_configuration_is_refused(
        self, configuration_file, text
    ):
        path = configuration_file(text)

        with pytest.raises(GoogleAdsDmRequestError) as raised:
            client._credentials(path)

        assert str(raised.value) == NOT_A_CONFIGURATION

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
        [
            None,
            "not json",
            _with(service_account_impersonation_url=None),
            _with(service_account_impersonation=True),
            _with(universe_domain=1),
            _with(credential_source={"file": "", "format": {"type": "text"}}),
            _with(
                service_account_impersonation_url=(
                    "https://iamcredentials.googleapis.com/v1/projects/-/"
                    "serviceAccounts/12345:generateAccessToken"
                )
            ),
        ],
        ids=[
            "missing file",
            "malformed",
            "no impersonation",
            "impersonation options that are not an object",
            "a universe not text",
            "an empty token path",
            "an account that is a number",
        ],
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


def _answer(status: int, body: object) -> Mock:
    """A ``requests.Response`` stand-in google-auth's transport reads
    (``status_code``, ``content``, ``headers``) and the client reads
    (``json``): *body* as JSON, or as it is when it is bytes."""
    return Mock(
        status_code=status,
        content=body if isinstance(body, bytes) else json.dumps(body).encode(),
        headers={},
        json=Mock(return_value=body),
    )


def _token_unusable(error_type: str) -> str:
    return (
        "No access token for the platform's service account: the projected "
        f"token could not be read or a token answer could not be used "
        f"({error_type})"
    )


#: A value no log line, row or error may carry.
MARKER = "marker-of-a-token-answer-value"
MARKER_NUMBER = 918273645


def _sts_answer(token: object) -> Mock:
    return _answer(
        200,
        {
            "access_token": token,
            "issued_token_type": "urn:ietf:params:oauth:token-type:access_token",
            "token_type": "Bearer",
            "expires_in": 3600,
        },
    )


def _iam_answer(token: object) -> Mock:
    return _answer(
        200, {"accessToken": token, "expireTime": "2099-01-01T00:00:00Z"}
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

    @pytest.mark.parametrize(
        "token",
        [None, MARKER_NUMBER, {"marker": MARKER}, ""],
        ids=["null", "a number", "an object", "empty"],
    )
    @pytest.mark.parametrize(
        ("url", "unusable", "usable", "calls"),
        [
            (
                STS_URL,
                _sts_answer,
                STS_OK,
                [STS_URL, STS_URL, IMPERSONATION_URL, INGEST_URL],
            ),
            (
                IMPERSONATION_URL,
                _iam_answer,
                IAM_OK,
                # The federated token is still valid: no second exchange.
                [STS_URL, IMPERSONATION_URL, IMPERSONATION_URL, INGEST_URL],
            ),
        ],
        ids=["from the exchange", "from the impersonation"],
    )
    def test_an_answer_without_a_text_token_fails_and_is_not_kept(
        self, google, caplog, url, unusable, usable, calls, token
    ):
        google.answers[url] = unusable(token)
        failed = ads_order()

        with caplog.at_level(logging.DEBUG):
            dispatch_purchase_event.run(failed.pk, micros_ago(minutes=2))
        google.answers[url] = usable
        sent = ads_order()
        dispatch_purchase_event.run(sent.pk, micros_ago(minutes=1))

        assert [call.args[1] for call in google.call_args_list] == calls
        rows = {
            row.order_id: (row.status, row.error_message)
            for row in GoogleAdsDmEventLog.objects.all()
        }
        assert rows == {
            failed.pk: (
                EventStatus.FAILED,
                _token_unusable("no token in the answer"),
            ),
            sent.pk: (EventStatus.SENT, ""),
        }
        written = [repr(vars(record)) for record in caplog.records]
        written += [text for pair in rows.values() for text in pair]
        for marker in (MARKER, str(MARKER_NUMBER)):
            assert [text for text in written if marker in text] == []

    @pytest.mark.parametrize("url", [STS_URL, IMPERSONATION_URL])
    def test_a_token_call_answered_502_fails_without_a_retry(self, google, url):
        # google-auth retries 408, 429, 500, 503 and 504 for a token
        # endpoint, not 502 (``DEFAULT_RETRYABLE_STATUS_CODES``).
        google.answers[url] = _answer(502, {"error": "bad_gateway"})
        order = ads_order()

        dispatch_purchase_event.run(order.pk, micros_ago(minutes=1))

        assert INGEST_URL not in [c.args[1] for c in google.call_args_list]
        row = GoogleAdsDmEventLog.objects.get(order=order)
        assert row.status == EventStatus.FAILED
        assert row.error_message == NO_ACCESS_TOKEN

    @pytest.mark.parametrize(
        ("refusal", "message"),
        [
            (_answer(400, {"error": "invalid_grant"}), NO_ACCESS_TOKEN),
            (_answer(200, {}), _token_unusable("TypeError")),
        ],
        ids=["refused", "an answer of the wrong shape"],
    )
    def test_the_cached_session_failing_at_its_next_refresh_fails_that_send(
        self, google, refusal, message
    ):
        # Tokens that expire at once: every send refreshes both.
        google.answers[STS_URL] = _answer(
            200,
            {
                "access_token": FEDERATED_TOKEN,
                "issued_token_type": (
                    "urn:ietf:params:oauth:token-type:access_token"
                ),
                "token_type": "Bearer",
                "expires_in": 0,
            },
        )
        google.answers[IMPERSONATION_URL] = _answer(
            200,
            {"accessToken": ACCESS_TOKEN, "expireTime": "2000-01-01T00:00:00Z"},
        )
        sent_first = ads_order()
        dispatch_purchase_event.run(sent_first.pk, micros_ago(minutes=3))
        working = google.answers[STS_URL]
        google.answers[STS_URL] = refusal
        failed = ads_order()

        dispatch_purchase_event.run(failed.pk, micros_ago(minutes=2))
        google.answers[STS_URL] = working
        sent_after = ads_order()
        dispatch_purchase_event.run(sent_after.pk, micros_ago(minutes=1))

        assert [call.args[1] for call in google.call_args_list] == [
            STS_URL,
            IMPERSONATION_URL,
            INGEST_URL,
            STS_URL,
            STS_URL,
            IMPERSONATION_URL,
            INGEST_URL,
        ]
        rows = {
            row.order_id: (row.status, row.error_message)
            for row in GoogleAdsDmEventLog.objects.all()
        }
        assert rows == {
            sent_first.pk: (EventStatus.SENT, ""),
            failed.pk: (EventStatus.FAILED, message),
            sent_after.pk: (EventStatus.SENT, ""),
        }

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
        ("url", "answer", "error_type"),
        [
            (STS_URL, _answer(200, {}), "TypeError"),
            (STS_URL, _answer(200, []), "AttributeError"),
            (STS_URL, _answer(200, b"<html>"), "JSONDecodeError"),
            (STS_URL, _answer(403, []), "TypeError"),
            (IMPERSONATION_URL, _answer(200, []), "TypeError"),
        ],
        ids=[
            "an exchange answer without a token",
            "an exchange answer that is a list",
            "an exchange answer that is not JSON",
            "an exchange refusal that is a list",
            "an impersonation answer that is a list",
        ],
    )
    def test_a_token_answer_of_the_wrong_shape_fails_without_a_retry(
        self, google, url, answer, error_type
    ):
        google.answers[url] = answer
        order = ads_order()

        dispatch_purchase_event.run(order.pk, micros_ago(minutes=1))

        assert INGEST_URL not in [c.args[1] for c in google.call_args_list]
        row = GoogleAdsDmEventLog.objects.get(order=order)
        assert row.status == EventStatus.FAILED
        assert row.error_message == _token_unusable(error_type)

    @pytest.mark.parametrize(
        ("spoil", "error_type"),
        [
            (lambda token: token.chmod(0), "PermissionError"),
            (
                lambda token: token.write_bytes(b"\xff\xfe"),
                "UnicodeDecodeError",
            ),
            (
                lambda token: (token.unlink(), token.mkdir()),
                "IsADirectoryError",
            ),
        ],
        ids=["unreadable", "not UTF-8", "a directory"],
    )
    def test_a_projected_token_that_cannot_be_read_fails_without_a_retry(
        self, google, tmp_path, spoil, error_type
    ):
        spoil(tmp_path / "token")
        order = ads_order()

        dispatch_purchase_event.run(order.pk, micros_ago(minutes=1))

        google.assert_not_called()
        row = GoogleAdsDmEventLog.objects.get(order=order)
        assert row.status == EventStatus.FAILED
        assert row.error_message == _token_unusable(error_type)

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


@pytest.fixture
def google_records():
    """Every record a ``google`` logger writes, caught on the base logger
    itself, so google-auth's own ``propagate`` setting does not hide one."""
    handler = BufferingHandler(capacity=10_000)
    logger = logging.getLogger("google")
    logger.addHandler(handler)
    yield handler.buffer
    logger.removeHandler(handler)


class TestNoTokenReachesALog:
    @pytest.mark.parametrize(
        ("url", "answer"),
        [
            (None, None),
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
            (
                INGEST_URL,
                _answer(
                    403,
                    {
                        "error": {
                            "code": 403,
                            "message": "The caller does not have permission",
                            "status": "PERMISSION_DENIED",
                        }
                    },
                ),
            ),
        ],
        ids=[
            "a send",
            "a refused exchange",
            "a refused impersonation",
            "a refused send",
        ],
    )
    def test_debug_on_the_root_writes_no_token(
        self, google, google_records, caplog, url, answer
    ):
        if url is not None:
            google.answers[url] = answer
        order = ads_order()

        with caplog.at_level(logging.DEBUG):
            dispatch_purchase_event.run(order.pk, micros_ago(minutes=1))

        assert google_records == []
        row = GoogleAdsDmEventLog.objects.get(order=order)
        stored = [row.error_message, str(row.payload)]
        written = [repr(vars(record)) for record in caplog.records] + stored
        for token in (SUBJECT_TOKEN, FEDERATED_TOKEN, ACCESS_TOKEN):
            assert [text for text in written if token in text] == []
        # The buyer's email: the order's confirmation logs it on purpose
        # (``order.tasks.email``), this app never.
        ours = [
            repr(vars(record))
            for record in caplog.records
            if record.name.startswith("google_ads_dm")
        ] + stored
        assert [text for text in ours if EMAIL in text] == []
