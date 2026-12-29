"""Where an admin is served, for a link into it from an email.

The task that writes the email has no request: it gets the host, the scheme
and the URLconf as plain values, and builds the link in the email's language
(the admin's addresses carry a language prefix)."""

from __future__ import annotations

from typing import TypedDict
from urllib.parse import urlsplit

from django.conf import settings
from django.http import HttpRequest
from django_tenants.utils import get_public_schema_urlconf

from core.utils.tenant_urls import get_tenant_api_base_url
from tenant.membership import get_current_tenant


class AdminAddress(TypedDict):
    host: str
    secure: bool
    urlconf: str


def of_request(request: HttpRequest) -> AdminAddress:
    """The admin *request* came in on; the tenant middleware has already
    matched its host to one of the store's own domains."""
    return AdminAddress(
        host=request.get_host(),
        secure=request.is_secure(),
        urlconf=getattr(request, "urlconf", None) or settings.ROOT_URLCONF,
    )


def of_bound_store() -> AdminAddress:
    """The admin of the store in whose context this runs, or the platform's
    own: for what an operator does at a terminal."""
    base = urlsplit(get_tenant_api_base_url())
    return AdminAddress(
        host=base.netloc,
        secure=base.scheme == "https",
        urlconf=get_public_schema_urlconf()
        if get_current_tenant() is None
        else settings.ROOT_URLCONF,
    )
