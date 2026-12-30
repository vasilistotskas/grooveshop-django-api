import secrets

from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from py_vapid.utils import b64urlencode

from notification.devices import subscribe
from notification.models.push import PushSubscription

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
        subscribe(
            user,
            endpoint=endpoint,
            keys=self.keys,
            language=language,
            family="Firefox",
        )
        return PushSubscription.objects.get(account=user, endpoint=endpoint)
