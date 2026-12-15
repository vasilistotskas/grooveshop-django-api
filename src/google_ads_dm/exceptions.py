from __future__ import annotations

lazy from google_ads_dm.client import IngestAnswer


class GoogleAdsDmError(Exception):
    """Base error for a Data Manager send.

    The messages never carry the access token or the service account key.
    """


class GoogleAdsDmTransientError(GoogleAdsDmError):
    """No HTTP answer came back (connection error, timeout), from the token
    endpoint or from the Data Manager API, the token endpoint refused the
    token request in a way google-auth marks retryable, or the API answered
    with a status Google says to retry (``google_ads_dm.client``).

    The only failure Celery's ``autoretry_for`` retries. Any other answer
    ends the task: a refused request fails the same way again.

    ``answer`` is what the Data Manager API answered, ``None`` when the
    request never got an answer from it.
    """

    def __init__(self, message: str, answer: IngestAnswer | None) -> None:
        super().__init__(message)
        self.answer = answer

    def __reduce__(self) -> tuple[type, tuple[str, IngestAnswer | None]]:
        # Celery pickles a task's exception from the pool process to the
        # worker; the default rebuilds it from ``args``, the message alone.
        return type(self), (str(self), self.answer)


class GoogleAdsDmRequestError(GoogleAdsDmError):
    """The request could not be made at all (the platform's key is not a
    service account key, the token endpoint refused it for good, an invalid
    URL): the same request fails the same way, so it is not retried."""
