"""Every API response the suite receives is what the schema documents.

The storefront parses each body with Zod schemas generated from
``schema.yml`` and answers 422 to one they reject, so a serializer that
drifts from its declaration is a live failure, whichever test happens upon
it. ``django.test.Client.request`` (which ``APIClient`` goes through) is
wrapped for the whole session, and each response is judged against the
document ``manage.py spectacular`` writes (``tests.utils.openapi``) for the
URL conf that served it, the store's or the platform host's:

- **The operation**: the request path matched against the document's
  paths. A path that fits several is given to the one with the fewest
  parameters (``media/resolve`` before ``media/{id}``); two with as few
  fail the request, since the document cannot say which one answered.
- **A documented JSON body** is judged against its schema: a body that
  does not satisfy it, or is not JSON, fails the request with the method,
  the path, the status and the first schema error. Error bodies are judged
  the same way (the error contract, ``docs/error-contract.md``).
- **A documented status without a JSON body** (a 204, a redirect, a file)
  is judged for its media type: no content declared means an empty body,
  a declared media type means that ``Content-Type``.
- **An error the operation does not declare** is judged against the error
  contract, ``ApiError`` or ``ApiValidationError``, whatever its status
  from 400 up: any view can raise a 401, a 403, a 429 or a validation
  error, no operation lists a 405 or a 415, and a client reads an error body
  generically, by its ``detail`` and ``code``, never by the status the
  operation named. So an undeclared status is not a failure, a body outside
  the contract is;
  under ``STRICT_PREFIXES`` (the builder) only a 401 or 403 may go
  undeclared.
  A 2xx or 3xx the operation does not declare fails: declare it.
- **What no operation can judge** is listed once, with its reason, in
  ``OUTSIDE_THE_SCHEMA`` and ``ANSWERED_FOR_EVERY_ROUTE``. Anything else
  that fits no operation fails, so a new endpoint cannot go unjudged.
- **A known drift**: ``@pytest.mark.known_schema_drift(method, path,
  status, at=..., issue=N)`` on a test lets a body of that operation and
  status fail at the places ``at`` names (``"$.results[*].description"``;
  a missing property is named by its own path, ``"$.reason"``), while its
  issue is open. A failure anywhere else still fails. A test so marked
  that passes without receiving such a failing body fails: the drift is
  gone, take the marker off.

The terminal summary counts the responses judged against an operation,
against the error contract, as a documented answer with no JSON body (an
empty 204 or redirect, a file), and answered outside the schema (``-v`` lists
those by reason).
"""

from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import dataclass, field
from functools import cache
from typing import Any

import pytest
from django.conf import settings
from django.test import Client
from django.urls import Resolver404, resolve
from jsonschema.exceptions import best_match
from rest_framework.status import (
    HTTP_401_UNAUTHORIZED,
    HTTP_403_FORBIDDEN,
    HTTP_404_NOT_FOUND,
    HTTP_405_METHOD_NOT_ALLOWED,
)

from tests.utils.openapi import judge, openapi_document

#: The platform host's URL conf. ``tests/conftest.py`` removes the setting
#: (the suite serves every request from ``ROOT_URLCONF``, which the platform
#: tests override), so it is read here, when the module is imported.
PLATFORM_URLCONF = settings.PUBLIC_SCHEMA_URLCONF

#: The prefix every documented operation lives under.
API_PREFIX = "/api/v1/"

#: The error bodies the handler sends for any view
#: (``core.api.exception_handler``): what an error status the operation does
#: not declare is judged against.
ERROR_CONTRACT = {
    "anyOf": [
        {"$ref": "#/components/schemas/ApiError"},
        {"$ref": "#/components/schemas/ApiValidationError"},
    ]
}

#: Methods DRF answers for every route (the metadata class, a body-less
#: ``HEAD``) and no operation documents.
ANSWERED_FOR_EVERY_ROUTE = frozenset({"OPTIONS", "HEAD"})

#: Operations under these prefixes declare every status they answer, except
#: 401 and 403 (answered by authentication before any view).
STRICT_PREFIXES = ("/api/v1/builder/",)

#: Statuses DRF answers before it looks for the view's method: the
#: authentication and permission classes run first, so a method the path
#: lacks is a 401 or 403 to a caller who may not use it, and a 405 to one
#: who may.
ANSWERED_BEFORE_THE_METHOD = frozenset(
    {HTTP_401_UNAUTHORIZED, HTTP_403_FORBIDDEN, HTTP_405_METHOD_NOT_ALLOWED}
)

#: Routes the schema leaves out on purpose, each with why. A route that is
#: not here and has no operation fails the request that reaches it.
OUTSIDE_THE_SCHEMA = {
    "/api/v1/health/live": (
        "the orchestrator's liveness probe: a bare 200 for the process, "
        "no client reads it (`extend_schema(exclude=True)`)"
    ),
    "/api/v1/tenant/internal/domains": (
        "gated by the internal token and read only by the media service "
        "(`extend_schema(exclude=True)`)"
    ),
    "/api/v1/internal/releases/sync": (
        "gated by the releases sync secret and called only by the deployment "
        "recorder (`extend_schema(exclude=True)`)"
    ),
}

_PARAMETER = re.compile(r"\{[^}]+\}")


@dataclass
class Tally:
    """What this process judged, and what it answered outside the schema."""

    validated: int = 0
    error_contract: int = 0
    no_json_body: int = 0
    outside: Counter[str] = field(default_factory=Counter)

    def merge(self, other: dict[str, Any]) -> None:
        self.validated += other["validated"]
        self.error_contract += other["error_contract"]
        self.no_json_body += other["no_json_body"]
        self.outside.update(other["outside"])

    def as_dict(self) -> dict[str, Any]:
        return {
            "validated": self.validated,
            "error_contract": self.error_contract,
            "no_json_body": self.no_json_body,
            "outside": dict(self.outside),
        }


@dataclass(frozen=True)
class Drift:
    """One ``known_schema_drift`` marker: where a body may fail, and the
    issue that fixes it."""

    at: frozenset[str]
    issue: int


@dataclass
class KnownDrifts:
    """The running test, and which of its ``known_schema_drift`` markers a
    failing body has met. The markers are read when asked for, so one a
    test applies itself (``request.applymarker``, for one parameter of
    several) counts too."""

    node: pytest.Item | None = None
    met: set[tuple[str, str, int]] = field(default_factory=set)

    @property
    def allowed(self) -> dict[tuple[str, str, int], Drift]:
        if self.node is None:
            return {}
        allowed = {}
        for marker in self.node.iter_markers("known_schema_drift"):
            method, path, status = marker.args
            at = marker.kwargs["at"]
            allowed[method.upper(), path, int(status)] = Drift(
                at=frozenset((at,) if isinstance(at, str) else at),
                issue=marker.kwargs["issue"],
            )
        return allowed


_INDEX = re.compile(r"\[\d+\]")


def failing_paths(errors) -> frozenset[str]:
    """Where each error is, items as ``[*]``; a missing property is named
    by the path it would have (``$.reason``)."""
    paths = set()
    for error in errors:
        where = _INDEX.sub("[*]", error.json_path)
        if error.validator == "required" and isinstance(error.instance, dict):
            paths.update(
                f"{where}.{name}"
                for name in error.validator_value
                if name not in error.instance
            )
        else:
            paths.add(where)
    return frozenset(paths)


TALLY = Tally()
DRIFTS = KnownDrifts()


@cache
def _templates(
    urlconf: str,
) -> tuple[tuple[re.Pattern[str], str, int], ...]:
    return tuple(
        (
            re.compile(
                "^"
                + "[^/]+".join(
                    re.escape(literal) for literal in _PARAMETER.split(template)
                )
                + "$"
            ),
            template,
            template.count("{"),
        )
        for template in openapi_document(urlconf)["paths"]
    )


def operation_path(path: str, urlconf: str | None = None) -> str | None:
    """The path of ``urlconf``'s document (the store's by default) that
    ``path`` is an instance of, if any."""
    fits = sorted(
        (parameters, template)
        for pattern, template, parameters in _templates(
            urlconf or settings.ROOT_URLCONF
        )
        if pattern.match(path)
    )
    if not fits:
        return None
    if len(fits) > 1 and fits[0][0] == fits[1][0]:
        raise AssertionError(
            f"{path} fits {fits[0][1]} and {fits[1][1]} equally: the "
            "schema cannot say which operation answered"
        )
    return fits[0][1]


def _is_json(response) -> bool:
    return not response.streaming and response.get(
        "Content-Type", ""
    ).startswith("application/json")


def _urlconf_of(response) -> str:
    """The URL conf that served ``response``: django-tenants sets it on the
    request for the platform host, otherwise the root one answered."""
    sent = getattr(response, "wsgi_request", None)
    return getattr(sent, "urlconf", None) or settings.ROOT_URLCONF


def _judge_error_contract(method, path, response) -> None:
    TALLY.error_contract += 1
    errors = list(
        judge(openapi_document(_urlconf_of(response)))
        .validator(ERROR_CONTRACT)
        .iter_errors(json.loads(response.content))
    )
    if errors:
        raise AssertionError(
            f"{method} {path} answered {response.status_code} with a body "
            f"that is not the error contract (ApiError or ApiValidationError)"
            f", at {best_match(errors).json_path}: {best_match(errors).message}"
        )


def _media_type(response) -> str:
    return response.get("Content-Type", "").split(";")[0].strip().lower()


def _check_undeclared_body(method, path, status, declared, response) -> None:
    """A documented status that carries no JSON schema: a 204 or a redirect
    is empty, a file is of the media type the operation declares."""
    media_types = set(declared.get("content", {}))
    if not media_types:
        if not response.streaming and response.content:
            raise AssertionError(
                f"{method} {path} answered {status} with a body "
                f"({response.content[:200]!r}), and documents none"
            )
    elif not media_types & {_media_type(response), "*/*"}:
        raise AssertionError(
            f"{method} {path} answered {status} as "
            f"{_media_type(response)!r}, and documents "
            f"{', '.join(sorted(media_types))}"
        )


def check(method: str, path: str, response) -> None:
    """Judge ``response`` to ``method path`` against the document."""
    if not path.startswith(API_PREFIX):
        return
    status = response.status_code
    urlconf = _urlconf_of(response)
    if method in ANSWERED_FOR_EVERY_ROUTE:
        TALLY.outside[f"{method}: answered by DRF for every route"] += 1
        return
    template = operation_path(path, urlconf)
    if template is None:
        if path in OUTSIDE_THE_SCHEMA:
            TALLY.outside[f"{path}: {OUTSIDE_THE_SCHEMA[path]}"] += 1
            return
        try:
            resolve(path, urlconf)
        except Resolver404:
            if status == HTTP_404_NOT_FOUND:
                TALLY.outside["no route: Django answered 404"] += 1
                return
            raise AssertionError(
                f"{method} {path} answered {status}, and the URL conf has "
                "no route for it"
            ) from None
        raise AssertionError(
            f"{method} {path} answered {status}, and no operation of the "
            "schema fits the path: document it, or list it in "
            "OUTSIDE_THE_SCHEMA with the reason"
        )
    document = openapi_document(urlconf)
    operation = document["paths"][template].get(method.lower())
    declared = (operation or {}).get("responses", {}).get(str(status))
    if (
        declared is None
        and template.startswith(STRICT_PREFIXES)
        and status not in (HTTP_401_UNAUTHORIZED, HTTP_403_FORBIDDEN)
    ):
        raise AssertionError(
            f"{method} {template} answered {status} "
            f"({response.content[:500]!r}), which it does not declare"
        )
    if declared is None and status in ANSWERED_BEFORE_THE_METHOD:
        _judge_error_contract(method, path, response)
        return
    if operation is None:
        raise AssertionError(
            f"{method} {path} answered {status}, and {template} documents "
            "no such method"
        )
    schema = (declared or {}).get("content", {}).get("application/json", {})
    schema = schema.get("schema")
    if schema is not None and schema.get("format") == "binary":
        # A file the operation names as bytes, whatever its media type.
        schema = None
    if schema is None:
        if status >= 400 and _is_json(response):
            _judge_error_contract(method, path, response)
        elif declared is not None:
            _check_undeclared_body(method, path, status, declared, response)
            TALLY.no_json_body += 1
        else:
            raise AssertionError(
                f"{method} {template} answered {status} "
                f"({response.content[:300]!r}), which it does not declare"
            )
        return
    if not _is_json(response):
        raise AssertionError(
            f"{method} {template} answered {status} as "
            f"{_media_type(response)!r}, and documents JSON"
        )
    TALLY.validated += 1
    errors = list(
        judge(document)
        .validator(schema)
        .iter_errors(json.loads(response.content))
    )
    if not errors:
        return
    key = (method, template, status)
    paths = failing_paths(errors)
    drift = DRIFTS.allowed.get(key)
    if drift is not None and paths <= drift.at:
        DRIFTS.met.add(key)
        return
    error = best_match(errors)
    message = (
        f"{method} {template} answered {status} with a body its schema "
        f"rejects, at {error.json_path}: {error.message}"
    )
    if drift is not None:
        message += (
            f" (it fails at {', '.join(sorted(paths))}; the marker allows "
            f"{', '.join(sorted(drift.at))})"
        )
    raise AssertionError(message)


_original_request = Client.request


def _checked_request(self, **request):
    response = _original_request(self, **request)
    sent = response.wsgi_request
    check(sent.method, sent.path_info, response)
    return response


@pytest.fixture(scope="session", autouse=True)
def responses_match_the_schema():
    """Judge every test client response for the whole session.

    The document is built here, before any test runs, and not on the
    first response: a test that overrides ``ROOT_URLCONF`` (the platform
    admin's ``tenant.urls_public``) would otherwise build the store's
    document from that URL conf, and every later test would be judged
    against a document missing the store's operations. The platform host's
    own document is built beside it.
    """
    openapi_document(settings.ROOT_URLCONF)
    openapi_document(PLATFORM_URLCONF)
    Client.request = _checked_request
    yield
    Client.request = _original_request


@pytest.fixture(autouse=True)
def known_schema_drifts(request):
    """Allow the drifts the test's ``known_schema_drift`` markers name, and
    fail a marker whose drift no longer shows."""
    DRIFTS.node, DRIFTS.met = request.node, set()
    yield
    report = drift_gone_report()
    DRIFTS.node, DRIFTS.met = None, set()
    if report:
        pytest.fail(report)


def drift_gone_report() -> str | None:
    """The failure for markers no failing body met, or ``None``. Only a
    test whose call ran and passed is judged: one that failed may have
    stopped before the drifting request, and one skipped never made it."""
    gone = unmet_drifts()
    if not gone or (
        DRIFTS.node is None or not DRIFTS.node.stash.get(CALL_PASSED, False)
    ):
        return None
    return (
        "No body broke the schema for "
        + ", ".join(gone)
        + ": the drift is gone, remove its known_schema_drift marker"
    )


def unmet_drifts() -> list[str]:
    """The current test's markers that no failing body has met."""
    allowed = DRIFTS.allowed
    return [
        f"{method} {path} {status} (issue {allowed[method, path, status].issue})"
        for method, path, status in sorted(set(allowed) - DRIFTS.met)
    ]


#: Whether the test's own call ran and passed, for ``known_schema_drifts``.
CALL_PASSED = pytest.StashKey[bool]()


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item, call):
    report = yield
    if report.when == "call":
        item.stash[CALL_PASSED] = report.passed
    return report


def pytest_sessionfinish(session):
    workeroutput = getattr(session.config, "workeroutput", None)
    if workeroutput is not None:
        workeroutput["response_contract"] = TALLY.as_dict()


@pytest.hookimpl(optionalhook=True)
def pytest_testnodedown(node, error):
    output = getattr(node, "workeroutput", None) or {}
    if "response_contract" in output:
        TALLY.merge(output["response_contract"])


def pytest_terminal_summary(terminalreporter, config):
    if hasattr(config, "workeroutput"):
        return
    if not (
        TALLY.validated
        or TALLY.error_contract
        or TALLY.no_json_body
        or TALLY.outside
    ):
        return
    terminalreporter.write_line(
        f"API responses judged against the schema: {TALLY.validated}; "
        f"against the error contract: {TALLY.error_contract}; "
        f"as documented bodiless or file answers: {TALLY.no_json_body}; "
        f"answered outside the schema: {TALLY.outside.total()} "
        "(-v lists them)"
    )
    if config.get_verbosity() > 0:
        for reason, count in sorted(TALLY.outside.items()):
            terminalreporter.write_line(f"  {count:>5}  {reason}")
