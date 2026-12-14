class GoogleAdsDmError(Exception):
    """Base error for a Data Manager send.

    The messages never carry the access token or the service account key.
    """


class GoogleAdsDmTransientError(GoogleAdsDmError):
    """No HTTP answer came back (connection error, timeout), from the token
    endpoint or from the Data Manager API, or Google answered with a status
    it says to retry (``google_ads_dm.client``).

    The only failure Celery's ``autoretry_for`` retries. Any other answer
    ends the task: a refused request fails the same way again.
    """


class GoogleAdsDmRequestError(GoogleAdsDmError):
    """The request could not be made at all (the platform's key is not a
    service account key, the token endpoint refused it, an invalid URL): the
    same request fails the same way, so it is not retried."""
