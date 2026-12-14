"""The Measurement Protocol HTTP call.

Google answers 2xx whenever it received the request, even for a payload it
cannot use, and for a non-2xx says "correct any errors in your HTTP request.
Don't retry the same request". So ``send`` returns the status of ANY answer
and raises only when none came back: that failure alone is transient.

The API secret travels in the URL's query string (Google offers nothing
else), and ``requests`` quotes the URL in its own error messages, so no error
here carries the ``requests`` one: it is dropped (``from None``), not chained.
"""

from __future__ import annotations

import logging
from typing import Any

import requests
from django.conf import settings

from ga4_mp.exceptions import Ga4MpRequestError, Ga4MpTransientError
from tenant.credentials import tenant_ga4_api_secret, tenant_ga_tracking_id

logger = logging.getLogger(__name__)


def send(payload: dict[str, Any]) -> int:
    """POST *payload* to the active store's web stream; return the HTTP
    status Google answered.

    Raises:
        Ga4MpTransientError: no answer came back (connection error, timeout)
        Ga4MpRequestError: the request could not be made at all
    """
    try:
        response = requests.post(
            settings.GA4_MP_ENDPOINT,
            params={
                "measurement_id": tenant_ga_tracking_id(),
                "api_secret": tenant_ga4_api_secret(),
            },
            json=payload,
            timeout=settings.GA4_MP_TIMEOUT_SECONDS,
        )
    except (requests.ConnectionError, requests.Timeout) as exc:
        raise Ga4MpTransientError(
            f"No answer from Google Analytics ({type(exc).__name__})"
        ) from None
    except requests.RequestException as exc:
        raise Ga4MpRequestError(
            f"The request to Google Analytics could not be made "
            f"({type(exc).__name__})"
        ) from None
    return response.status_code
