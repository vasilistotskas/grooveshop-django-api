"""The addresses staff write, checked and brought to their stored forms.

A redirect stays on the store: a target is a path of it, and a full address
is accepted only on one of the store's own domains, which is dropped.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Collection
from urllib.parse import urlsplit, urlunsplit

from django.core.exceptions import ValidationError
from django.utils.translation import gettext_lazy as _

from core.utils.tenant_urls import is_service_host
from redirects.models import FROM_PATH_MAX_LENGTH, TO_PATH_MAX_LENGTH
from redirects.paths import decode, encode_target, has_bad_escape, normalise
from tenant.membership import bound_tenant

_SCHEME = re.compile(r"https?://", re.IGNORECASE)


def _refuse(message, code: str) -> ValidationError:
    return ValidationError(message, code=code)


def _not_of_the_store() -> ValidationError:
    return _refuse(
        _(
            "Enter a path starting with '/', or a full address on one of "
            "your store's own domains."
        ),
        "not_a_store_path",
    )


def _bad_escape() -> ValidationError:
    return _refuse(
        _("The address has a '%' that is not part of a valid code."),
        "invalid_encoding",
    )


def store_hosts() -> frozenset[str]:
    """The domains a full address may name: the ones the store's pages are
    on, not its API, image or static-file hosts."""
    tenant = bound_tenant()
    if tenant is None:
        return frozenset()
    return frozenset(
        domain
        for domain, is_primary in tenant.domains.values_list(
            "domain", "is_primary"
        )
        if is_primary or not is_service_host(domain)
    )


def _local(raw: str, hosts: Collection[str]) -> str:
    """*raw* as a reference on this store: ``/path?query#fragment``."""
    value = raw.strip()
    # A browser drops tabs and line breaks and reads a backslash as a
    # slash, so either could turn a path into another host's address.
    if "\\" in value or any(
        char.isspace() or unicodedata.category(char) == "Cc" for char in value
    ):
        raise _refuse(
            _("An address cannot contain spaces or backslashes."),
            "invalid_address",
        )
    if _SCHEME.match(value):
        try:
            parts = urlsplit(value)
            host = (parts.hostname or "").encode("idna").decode("ascii")
        except ValueError as error:
            raise _not_of_the_store() from error
        if host not in hosts:
            raise _not_of_the_store()
        value = urlunsplit(
            ("", "", parts.path or "/", parts.query, parts.fragment)
        )
    if not value.startswith("/") or value.startswith("//"):
        raise _not_of_the_store()
    return value


def _decoded_path(reference: str) -> str:
    """The decoded path of *reference*, refused when it cannot be read or
    could be resolved to somewhere else."""
    path = decode(urlsplit(reference).path)
    if path is None:
        raise _bad_escape()
    if (
        path.startswith("//")
        or "\\" in path
        or any(segment in {".", ".."} for segment in path.split("/"))
    ):
        raise _not_of_the_store()
    return path


def read_source(raw: str, hosts: Collection[str]) -> str:
    """The old address *raw* in the form it is stored and looked up in;
    *hosts* are the domains a full address may name (``store_hosts``)."""
    reference = _local(raw, hosts)
    if "?" in reference or "#" in reference:
        raise _refuse(
            _(
                "An old address is matched without what follows '?' or '#'. "
                "Leave that part out."
            ),
            "source_has_query",
        )
    _decoded_path(reference)
    path = normalise(reference)
    if path is None or path.startswith("//"):
        raise _not_of_the_store()
    if path == "/":
        raise _refuse(
            _("The home page always exists, so it cannot be redirected."),
            "source_is_home",
        )
    if len(path) > FROM_PATH_MAX_LENGTH:
        raise _too_long(FROM_PATH_MAX_LENGTH)
    return path


def read_target(raw: str, hosts: Collection[str]) -> str:
    """The new address *raw* as a path of the store, as it was written."""
    reference = _local(raw, hosts)
    _decoded_path(reference)
    # The query and the fragment go into the Location header too.
    if has_bad_escape(reference):
        raise _bad_escape()
    # The length that is sent: a Greek letter is six characters there.
    if len(encode_target(reference)) > TO_PATH_MAX_LENGTH:
        raise _too_long(TO_PATH_MAX_LENGTH)
    return reference


def _too_long(limit: int) -> ValidationError:
    return ValidationError(
        _("The address is longer than %(limit)d characters."),
        code="address_too_long",
        params={"limit": limit},
    )
