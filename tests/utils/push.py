"""A browser with real subscription keys, and the push service it names."""

import secrets
from contextlib import contextmanager
from unittest.mock import patch

import http_ece
import requests
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from py_vapid import Vapid02
from py_vapid.utils import b64urlencode
from requests.adapters import HTTPAdapter

from core.api.tokens import session_key_of
from notification.devices import subscribe
from notification.models.push import PushSubscription
from tests.utils.login import signed_in_token

ENDPOINT = "https://fcm.googleapis.com/push/device"


class Browser:
    def __init__(self):
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.auth = secrets.token_bytes(16)
        self.keys = {
            "p256dh": b64urlencode(
                self.key.public_key().public_bytes(
                    Encoding.X962, PublicFormat.UncompressedPoint
                )
            ),
            "auth": b64urlencode(self.auth),
        }

    def register(self, user, language="en", endpoint=ENDPOINT):
        """Switch notices on for this browser under a new login of *user*."""
        token, _ = signed_in_token(user)
        assert subscribe(
            user,
            lambda: session_key_of(token),
            endpoint=endpoint,
            keys=self.keys,
            language=language,
            family="Firefox",
        )
        return PushSubscription.objects.get(account=user, endpoint=endpoint)

    def decrypt(self, request) -> bytes:
        """What the worker reads of a request made to this browser."""
        assert Vapid02.verify(request.headers["Authorization"])
        assert request.headers["Content-Encoding"] == "aes128gcm"
        assert request.headers["Content-Type"] == "application/octet-stream"
        assert len(request.body) <= 4096
        return http_ece.decrypt(
            request.body, private_key=self.key, auth_secret=self.auth
        )


class _UnreadBody:
    """The body of an answer. The sender never reads one: the address is
    whatever the browser named, and the body may have no end."""

    def read(self, *args, **kwargs):
        raise AssertionError("The answer's body was read")

    stream = read

    def close(self):
        pass


@contextmanager
def push_service(answer):
    """The push services, behind ``requests``' transport.

    ``answer`` gets each request as it would go on the wire, and returns the
    status and headers of the response (or raises what the transport would).
    Yields the ``(request, send keyword arguments)`` pairs it got.
    """
    sent = []

    def send(adapter, request, **kwargs):
        sent.append((request, kwargs))
        status, headers = answer(request)
        response = requests.Response()
        response.raw = _UnreadBody()
        response.status_code = status
        response.headers.update(headers)
        response.url = request.url
        response.request = request
        return response

    with patch.object(HTTPAdapter, "send", autospec=True, side_effect=send):
        yield sent
