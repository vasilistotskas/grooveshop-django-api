"""The guard that judges every API response against the schema
(``tests/response_contract.py``), on the real document."""

from __future__ import annotations

import pytest
from django.http import HttpResponse, JsonResponse

from tests import response_contract
from tests.response_contract import (
    CALL_PASSED,
    DRIFTS,
    OUTSIDE_THE_SCHEMA,
    Tally,
    check,
    drift_gone_report,
    failing_paths,
    operation_path,
    unmet_drifts,
)
from tests.utils.openapi import FORMATS, judge, openapi_document

PUBLIC_SETTINGS = "/api/v1/settings/public"


@pytest.fixture
def tally(monkeypatch):
    fresh = Tally()
    monkeypatch.setattr(response_contract, "TALLY", fresh)
    return fresh


def test_a_literal_route_wins_over_a_parametric_one():
    assert (
        operation_path("/api/v1/builder/media/resolve")
        == "/api/v1/builder/media/resolve"
    )
    assert operation_path("/api/v1/builder/media/7") == (
        "/api/v1/builder/media/{id}"
    )


def test_a_path_two_operations_fit_equally_fails():
    with pytest.raises(AssertionError, match="equally"):
        operation_path("/api/v1/product/alert/images")


def test_a_body_its_schema_rejects_fails_with_where_and_why(tally):
    with pytest.raises(AssertionError) as raised:
        check("GET", PUBLIC_SETTINGS, JsonResponse({"unexpected": 1}))

    message = str(raised.value)
    assert message.startswith(f"GET {PUBLIC_SETTINGS} answered 200 ")
    assert "at $" in message
    assert tally.validated == 1


def test_an_error_body_is_judged_too(tally):
    with pytest.raises(AssertionError, match="answered 500"):
        check("GET", PUBLIC_SETTINGS, JsonResponse({"detail": 1}, status=500))


def test_an_undeclared_error_is_judged_as_the_error_contract(tally):
    check(
        "GET",
        PUBLIC_SETTINGS,
        JsonResponse({"detail": "Slow down", "code": "throttled"}, status=429),
    )

    assert tally.error_contract == 1
    assert tally.validated == 0


def test_an_undeclared_error_that_is_not_the_contract_fails(tally):
    with pytest.raises(AssertionError, match="not the error contract"):
        check("GET", PUBLIC_SETTINGS, JsonResponse({}, status=418))


def test_an_undeclared_success_fails(tally):
    with pytest.raises(AssertionError, match="does not declare"):
        check("GET", PUBLIC_SETTINGS, JsonResponse({}, status=202))


def test_a_body_where_json_is_documented_fails(tally):
    with pytest.raises(AssertionError, match="documents JSON"):
        check(
            "GET",
            PUBLIC_SETTINGS,
            HttpResponse("a,b", content_type="text/csv"),
        )


def test_a_method_the_path_lacks_is_judged_as_the_error_contract(tally):
    check(
        "DELETE",
        PUBLIC_SETTINGS,
        JsonResponse(
            {"detail": 'Method "DELETE" not allowed.', "code": "x"},
            status=405,
        ),
    )

    assert tally.error_contract == 1


def test_a_method_the_path_does_not_document_answered_200_fails(tally):
    with pytest.raises(AssertionError, match="documents no such method"):
        check("DELETE", PUBLIC_SETTINGS, JsonResponse({}))


def test_a_documented_empty_answer_is_counted_on_its_own(tally):
    check("DELETE", "/api/v1/cart", HttpResponse(status=204))

    assert tally.no_json_body == 1
    assert tally.validated == 0
    assert tally.error_contract == 0


def test_a_documented_204_that_carries_a_body_fails(tally):
    with pytest.raises(AssertionError, match="documents none"):
        check(
            "DELETE",
            "/api/v1/cart",
            JsonResponse({"detail": "x"}, status=204),
        )


def test_a_file_of_an_undeclared_media_type_fails(tally):
    with pytest.raises(AssertionError, match="and documents"):
        check(
            "GET",
            "/api/v1/user/account/1/data_exports/1/download",
            HttpResponse(b"x", content_type="text/csv"),
        )


def test_options_is_answered_for_every_route(tally):
    check("OPTIONS", PUBLIC_SETTINGS, JsonResponse({"name": "x"}))

    assert tally.outside == {"OPTIONS: answered by DRF for every route": 1}


def test_a_route_kept_out_of_the_schema_is_listed_with_its_reason(tally):
    path = "/api/v1/health/live"
    check("GET", path, HttpResponse("ok"))

    assert list(tally.outside) == [f"{path}: {OUTSIDE_THE_SCHEMA[path]}"]


def test_a_path_the_url_conf_does_not_route_is_a_404(tally):
    check("GET", "/api/v1/nothing/here", HttpResponse(status=404))

    assert tally.outside == {"no route: Django answered 404": 1}


def test_a_path_outside_the_api_is_not_looked_at(tally):
    check("GET", "/admin/", HttpResponse("<html>"))

    assert tally == Tally()


HEALTH = "/api/v1/health"
#: A health body whose ``celery`` is not a boolean and has no ``redis``.
TWO_DRIFTS = {"database": True, "celery": "yes"}


def test_where_a_body_fails_is_named_by_path():
    validator = judge(openapi_document()).validator(
        openapi_document()["components"]["schemas"]["HealthCheckResponse"]
    )

    assert failing_paths(validator.iter_errors(TWO_DRIFTS)) == {
        "$.celery",
        "$.redis",
    }


@pytest.mark.known_schema_drift(
    "GET", HEALTH, 200, at=("$.celery", "$.redis"), issue=684
)
def test_a_marked_drift_is_let_through(tally):
    check("GET", HEALTH, JsonResponse(TWO_DRIFTS))

    assert DRIFTS.met == {("GET", HEALTH, 200)}


def test_a_failure_the_marker_does_not_name_still_fails(request, tally):
    request.applymarker(
        pytest.mark.known_schema_drift(
            "GET", HEALTH, 200, at="$.celery", issue=684
        )
    )

    with pytest.raises(
        AssertionError, match=r"it fails at \$\.celery, \$\.redis"
    ):
        check("GET", HEALTH, JsonResponse(TWO_DRIFTS))

    # Met by hand, so this test's own teardown does not report it.
    DRIFTS.met.add(("GET", HEALTH, 200))


def test_a_marker_applied_in_the_test_counts(request, tally):
    request.applymarker(
        pytest.mark.known_schema_drift(
            "GET", HEALTH, 200, at=("$.celery", "$.redis"), issue=684
        )
    )

    check("GET", HEALTH, JsonResponse(TWO_DRIFTS))

    assert DRIFTS.met == {("GET", HEALTH, 200)}


def test_a_marker_whose_drift_is_gone_is_reported(request):
    key = ("GET", HEALTH, 200)
    request.applymarker(pytest.mark.known_schema_drift(*key, at="$", issue=1))
    request.node.stash[CALL_PASSED] = True

    assert unmet_drifts() == [f"GET {HEALTH} 200 (issue 1)"]
    assert drift_gone_report() == (
        f"No body broke the schema for GET {HEALTH} 200 (issue 1): the "
        "drift is gone, remove its known_schema_drift marker"
    )
    # Met by hand, so this test's own teardown does not report it.
    DRIFTS.met.add(key)


@pytest.mark.parametrize("call", ["failed", "skipped"])
def test_a_test_whose_call_did_not_pass_is_not_told_its_drift_is_gone(
    request, call
):
    request.applymarker(
        pytest.mark.known_schema_drift("GET", HEALTH, 200, at="$", issue=1)
    )
    # A skipped call leaves no report, so nothing is stashed.
    if call == "failed":
        request.node.stash[CALL_PASSED] = False

    assert drift_gone_report() is None

    DRIFTS.met.add(("GET", HEALTH, 200))


def test_an_undeclared_status_under_a_strict_prefix_fails(tally):
    with pytest.raises(AssertionError, match="does not declare"):
        check(
            "GET",
            "/api/v1/builder/media/7",
            JsonResponse({"detail": "x", "code": "y"}, status=418),
        )


def test_a_path_with_no_route_that_is_answered_fails(tally):
    with pytest.raises(AssertionError, match="no route for it"):
        check("GET", "/api/v1/builder/nothing/here/at/all", HttpResponse())


@pytest.mark.parametrize(
    ("value", "kind", "conforms"),
    [
        ("f16502d5-b2db-4af5-9b2a-f9bc3b2d87a8", "uuid", True),
        # Version 5 digit, variant 1: an 8-4-4-4-12 hex z.uuid() rejects.
        ("12345678-1234-5678-1234-567812345678", "uuid", False),
        ("a@b.gr", "email", True),
        ("user@localhost", "email", False),
        ("", "email", False),
        ("https://example.gr/a.png", "uri", True),
        ("http://testserver/api/v1/tag?page=2", "uri", True),
        ("mailto:a@b.gr", "uri", True),
        ("/media/a.png", "uri", False),
        ("http://[bad", "uri", False),
        ("http://example.gr:70000/", "uri", False),
        ("http://[::1]/", "uri", True),
        ("http://[fe80::1%25eth0]/", "uri", False),
        ("file:///x", "uri", True),
        ("file://a b/x", "uri", False),
        ("git://a b/x", "uri", False),
        ("git://a:99999/", "uri", False),
        ("2026-11-21T10:00:00Z", "date-time", True),
        ("2026-11-21T10:00", "date-time", False),
        ("2026-11-21", "date", True),
        ("20261121", "date", False),
    ],
)
def test_a_format_is_what_the_storefront_accepts(value, kind, conforms):
    assert FORMATS.conforms(value, kind) is conforms


def test_a_literal_dot_in_a_route_is_not_a_wildcard():
    label = next(path for path in openapi_document()["paths"] if ".pdf" in path)

    assert operation_path(label) == label
    assert operation_path(label.replace(".pdf", "xpdf")) is None
