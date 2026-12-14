class Ga4MpError(Exception):
    """Base error for a Measurement Protocol send.

    The messages never carry the request's URL: its query string holds the
    store's API secret, and ``requests`` puts the URL in its own messages.
    """


class Ga4MpTransientError(Ga4MpError):
    """No HTTP answer came back (connection error, timeout).

    The only failure Celery's ``autoretry_for`` retries. Google answers 2xx
    whenever it received the request, and for a non-2xx says "correct any
    errors in your HTTP request. Don't retry the same request", so an answer
    of any status ends the task.
    """


class Ga4MpRequestError(Ga4MpError):
    """The request could not be made at all (an invalid URL, too many
    redirects): the same request fails the same way, so it is not retried."""
