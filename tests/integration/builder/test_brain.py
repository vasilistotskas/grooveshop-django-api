"""Integration tests for ``GET /api/v1/builder/brain/search`` and ``reviews``."""

from __future__ import annotations

import secrets
from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
from allauth.idp.oidc.models import Client, Token
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from meilisearch.errors import MeilisearchCommunicationError
from rest_framework import status
from rest_framework.test import APIClient

from agent.staff import STAFF_CLIENT_SCOPES
from blog.factories.post import BlogPostFactory
from builder import storefront
from builder.models import ReferenceKind
from builder.services import drafts, publishing
from page_config.models import ContentPage, ContentPageTranslation
from product.enum.review import ReviewStatus
from product.factories.product import ProductFactory
from product.models.review import ProductReview
from product.models.translation import ProductTranslation
from tenant.enum import TenantMembershipRole
from tenant.models import TenantDomain
from tests.conftest import requires_meilisearch
from tests.integration.builder.conftest import api_as
from tests.utils.builder import FakeCatalogue
from tests.utils.meilisearch import (
    LiveSearchIndex,
    private_index,
    unique_marker,
)
from tests.utils.staff import store_staff
from tests.utils.store_settings import switch_store_settings
from user.factories.account import UserAccountFactory
from user.models.account import UserAccount

pytestmark = pytest.mark.django_db

DOMAIN = "brain-test.example"
RESOURCE = f"https://{DOMAIN}/mcp/admin"
BUILDER_READ = "admin:builder:read"


def _search_url() -> str:
    return reverse("builder:brain-search")


def _reviews_url() -> str:
    return reverse("builder:brain-reviews")


def _bearer(app: Client, user, scopes: list[str]) -> APIClient:
    raw = secrets.token_urlsafe(32)
    token = Token(
        type=Token.Type.ACCESS_TOKEN,
        client=app,
        user=user,
        expires_at=timezone.now() + timedelta(hours=1),
    )
    token.set_value(raw)
    token.set_scopes(scopes)
    token.set_resources([RESOURCE])
    token.save()
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {raw}")
    return client


@pytest.fixture
def owner(tenant):
    return store_staff(tenant, role=TenantMembershipRole.OWNER)


@pytest.fixture
def app(tenant) -> Client:
    TenantDomain.objects.create(tenant=tenant, domain=DOMAIN, is_primary=True)
    switch_store_settings(STAFF_AI_ACCESS_ENABLED=True)
    client = Client.objects.create(name="Claude")
    client.set_scopes(list(STAFF_CLIENT_SCOPES))
    client.save()
    return client


@pytest.fixture
def store_schema(tenant):
    """Point ``connection.schema_name`` at the bound store's schema without
    switching Postgres search_path (the unit/integration DB has public only)."""
    previous = connection.schema_name
    connection.schema_name = tenant.schema_name
    try:
        yield tenant
    finally:
        connection.schema_name = previous


def _mock_search_client(hits: list[dict]):
    search_client = MagicMock()
    search_client.multi_search.return_value = {"hits": hits}
    root = MagicMock()
    root.tenant_search_client.return_value = search_client
    return root, search_client


def _brain_features(on: set[str]):
    return patch(
        "builder.brain.feature_on",
        side_effect=lambda name: name in on,
    )


def test_every_query_names_only_this_stores_indexes(staff, store_schema):
    root, search_client = _mock_search_client([])

    with (
        _brain_features({"catalogue", "blog"}),
        patch("builder.brain.client", root),
    ):
        response = api_as(staff).get(_search_url(), {"q": "coffee"})

    assert response.status_code == status.HTTP_200_OK
    root.tenant_search_client.assert_called_once_with()
    search_client.multi_search.assert_called_once()
    queries = search_client.multi_search.call_args.args[0]
    federation = search_client.multi_search.call_args.kwargs["federation"]
    assert federation == {"limit": 5, "offset": 0}
    assert len(queries) == 4
    assert all(
        q["indexUid"].startswith(f"{store_schema.schema_name}__")
        for q in queries
    )
    for query in queries:
        for forbidden in ("limit", "offset", "page", "hitsPerPage", "facets"):
            assert forbidden not in query


def test_the_public_schema_is_refused_without_calling_the_engine(staff, tenant):
    previous = connection.schema_name
    connection.schema_name = "public"
    root, search_client = _mock_search_client([])
    try:
        with (
            _brain_features({"catalogue", "blog"}),
            patch("builder.brain.client", root),
        ):
            response = api_as(staff).get(_search_url(), {"q": "coffee"})
    finally:
        connection.schema_name = previous

    assert response.status_code == status.HTTP_404_NOT_FOUND
    search_client.multi_search.assert_not_called()


def test_hits_carry_reference_kind_refs_that_a_link_setting_accepts(
    admin, store_schema, catalogue, features_on
):
    product = ProductFactory(active=True, num_images=0, num_reviews=0)
    post = BlogPostFactory(is_published=True)
    content = ContentPage.objects.create(slug="returns", is_published=True)
    content.set_current_language("el")
    content.title = "Returns"
    content.body = "<p>Free returns.</p>"
    content.save()

    parsed = storefront.parse_catalogue(FakeCatalogue().get("x").json())
    with patch("builder.storefront.pinned_catalogue", return_value=parsed):
        story = drafts.save_draft(
            admin,
            key="page:story",
            draft={
                "sections": {
                    "c1": {
                        "type": "columns@1",
                        "settings": {},
                        "blocks": {
                            "col1": {
                                "type": "column@1",
                                "settings": {},
                                "blocks": {
                                    "i1": {
                                        "type": "item@1",
                                        "settings": {"label": "Our Story"},
                                    }
                                },
                                "blockOrder": ["i1"],
                            }
                        },
                        "blockOrder": ["col1"],
                    }
                },
                "order": ["c1"],
            },
            i18n={},
            expected_revision=0,
        )
        publishing.publish(
            admin,
            keys=[story.key],
            reviewed={story.key: story.draft_revision},
        )

    hits = [
        {
            "_federation": {"queriesPosition": 0},
            "master_id": product.pk,
            "name": "Espresso",
            "description": "Rich roast",
        },
        {
            "_federation": {"queriesPosition": 1},
            "master_id": post.pk,
            "title": "Brew Guide",
            "body": "How to brew",
        },
        {
            "_federation": {"queriesPosition": 2},
            "name": "story",
            "source": "page",
            "title": "Our Story",
            "body": "Started in Athens",
        },
        {
            "_federation": {"queriesPosition": 3},
            "slug": "returns",
            "title": "Returns",
            "body": "Free returns.",
        },
    ]
    root, _ = _mock_search_client(hits)

    with (
        _brain_features({"catalogue", "blog"}),
        patch("builder.brain.client", root),
    ):
        response = api_as(admin).get(_search_url(), {"q": "coffee"})

    assert response.status_code == status.HTTP_200_OK
    results = response.json()["results"]
    assert len(results) == 4
    assert {r["kind"] for r in results} == {
        ReferenceKind.PRODUCT.value,
        ReferenceKind.BLOG_POST.value,
        ReferenceKind.PAGE.value,
        ReferenceKind.CONTENT_PAGE.value,
    }
    page_hit = next(r for r in results if r["kind"] == ReferenceKind.PAGE.value)
    assert page_hit["source"] == "page"

    # Save a hero on template:home whose link is {"ref": hit["ref"]} for each
    # kind and check publish reports no problem.
    for index, hit in enumerate(results):
        drafts.save_draft(
            admin,
            key="template:home",
            draft={
                "sections": {
                    "h1": {
                        "type": "hero@2",
                        "settings": {
                            "title": f"Check {index}",
                            "link": {"ref": hit["ref"]},
                        },
                    }
                },
                "order": ["h1"],
            },
            i18n={},
            expected_revision=index,
        )
        assert (
            publishing.check_publish(admin, keys=["template:home"]).problems
            == ()
        )


def test_a_hit_whose_record_is_gone_is_dropped(staff, store_schema):
    live_product = ProductFactory(active=True, num_images=0, num_reviews=0)
    hits = [
        {
            "_federation": {"queriesPosition": 0},
            "master_id": live_product.pk,
            "name": "Live",
            "description": "Still here",
        },
        {
            "_federation": {"queriesPosition": 0},
            "master_id": 999_999_999,
            "name": "Ghost",
            "description": "Deleted",
        },
    ]
    root, _ = _mock_search_client(hits)

    with (
        _brain_features({"catalogue", "blog"}),
        patch("builder.brain.client", root),
    ):
        response = api_as(staff).get(
            _search_url(), {"q": "coffee", "kinds": "product"}
        )

    assert response.status_code == status.HTTP_200_OK
    results = response.json()["results"]
    assert [r["ref"]["id"] for r in results] == [live_product.pk]


def test_blog_hits_are_omitted_while_the_blog_is_off(staff, store_schema):
    root, search_client = _mock_search_client([])

    with (
        _brain_features({"catalogue"}),
        patch("builder.brain.client", root),
    ):
        response = api_as(staff).get(_search_url(), {"q": "coffee"})

    assert response.status_code == status.HTTP_200_OK
    assert response.json()["kinds"] == ["product", "page", "contentPage"]
    queries = search_client.multi_search.call_args.args[0]
    assert not any("BlogPostTranslation" in q["indexUid"] for q in queries)


def test_product_hits_are_omitted_while_the_catalogue_is_off(
    staff, store_schema
):
    root, search_client = _mock_search_client([])

    with (
        _brain_features({"blog"}),
        patch("builder.brain.client", root),
    ):
        response = api_as(staff).get(_search_url(), {"q": "coffee"})

    assert response.status_code == status.HTTP_200_OK
    assert response.json()["kinds"] == ["blogPost", "page", "contentPage"]
    queries = search_client.multi_search.call_args.args[0]
    assert not any("ProductTranslation" in q["indexUid"] for q in queries)


def test_no_kind_left_answers_empty_without_calling_the_engine(
    staff, store_schema
):
    root, search_client = _mock_search_client([])

    with (
        _brain_features(set()),
        patch("builder.brain.client", root),
    ):
        response = api_as(staff).get(
            _search_url(), {"q": "coffee", "kinds": "product,blogPost"}
        )

    assert response.status_code == status.HTTP_200_OK
    assert response.json() == {"kinds": [], "results": []}
    search_client.multi_search.assert_not_called()


def test_reviews_404_while_product_reviews_are_off(staff, store_schema):
    switch_store_settings(PRODUCT_REVIEWS_ENABLED=False)
    response = api_as(staff).get(_reviews_url())
    assert response.status_code == status.HTTP_404_NOT_FOUND


def _serve(tenant, *codes: str) -> None:
    tenant.available_locales = list(codes)
    tenant.save(update_fields=["available_locales"])


def _reviewer() -> UserAccount:
    """A review's author whose name no test comment contains: the summary
    redacts the author's name from the excerpt, and a random one (Faker's
    surnames include "English") would redact the asserted text."""
    reviewer: UserAccount = UserAccountFactory(
        first_name="Reviewer", last_name="Placeholder"
    )
    return reviewer


def _make_review(
    product,
    user,
    *,
    rate: int,
    status_value: str = ReviewStatus.TRUE,
    is_published: bool = True,
    comment: str = "Great product!",
    locale: str = "el",
) -> ProductReview:
    review = ProductReview.objects.create(
        product=product,
        user=user,
        rate=rate,
        status=status_value,
        is_published=is_published,
        published_at=timezone.now() if is_published else None,
    )
    review.set_current_language(locale)
    review.comment = comment
    review.save()
    return review


def test_only_published_reviews_are_counted_and_quoted(staff, store_schema):
    switch_store_settings(PRODUCT_REVIEWS_ENABLED=True)
    product = ProductFactory(active=True, num_images=0, num_reviews=0)
    u1 = _reviewer()
    u2 = _reviewer()
    u3 = _reviewer()

    _make_review(product, u1, rate=10, comment="Approved and live")
    _make_review(
        product, u2, rate=2, status_value=ReviewStatus.NEW, comment="Pending"
    )
    unpublished = _make_review(
        product,
        u3,
        rate=2,
        status_value=ReviewStatus.TRUE,
        comment="Unpublished",
    )
    ProductReview.objects.filter(pk=unpublished.pk).update(is_published=False)

    response = api_as(staff).get(_reviews_url(), {"product": product.pk})

    assert response.status_code == status.HTTP_200_OK
    body = response.json()
    assert body["count"] == 1
    assert body["average"] == 5.0
    assert body["distribution"] == {"1": 0, "2": 0, "3": 0, "4": 0, "5": 1}
    assert len(body["excerpts"]) == 1
    assert body["excerpts"][0]["text"] == "Approved and live"


def test_review_excerpts_carry_only_allowlisted_fields(staff, store_schema):
    switch_store_settings(PRODUCT_REVIEWS_ENABLED=True)
    product = ProductFactory(active=True, num_images=0, num_reviews=0)
    _make_review(product, _reviewer(), rate=9, comment="Solid build")

    response = api_as(staff).get(_reviews_url())

    assert response.status_code == status.HTTP_200_OK
    excerpt = response.json()["excerpts"][0]
    assert set(excerpt.keys()) == {
        "rating",
        "text",
        "locale",
        "month",
        "product",
    }
    assert excerpt["rating"] == 4.5
    assert excerpt["product"] == {"kind": "product", "id": product.pk}


def test_privacy_canary_reaches_neither_endpoint(staff, store_schema):
    switch_store_settings(PRODUCT_REVIEWS_ENABLED=True)
    product = ProductFactory(active=True, num_images=0, num_reviews=0)
    reviewer = UserAccountFactory(
        first_name="Ξενοφών",
        last_name="Καλλιγάς",
        username="xenofon.canary",
        email="xenofon.kalligas@canary.example",
    )
    comment = (
        "Είμαι ο Ξενοφών Καλλιγάς (ΞΕΝΟΦΩΝ ΚΑΛΛΙΓΑΣ), "
        "email xenofon.kalligas@canary.example, τηλ 694 123 4567."
    )
    _make_review(product, reviewer, rate=8, comment=comment)

    root, _ = _mock_search_client([])
    with (
        _brain_features({"catalogue", "blog"}),
        patch("builder.brain.client", root),
    ):
        search_resp = api_as(staff).get(_search_url(), {"q": "Ξενοφών"})
    reviews_resp = api_as(staff).get(_reviews_url())

    assert search_resp.status_code == status.HTTP_200_OK
    assert reviews_resp.status_code == status.HTTP_200_OK

    for canary in (
        "Ξενοφών Καλλιγάς",
        "ΞΕΝΟΦΩΝ ΚΑΛΛΙΓΑΣ",
        "xenofon.canary",
        "xenofon.kalligas@canary.example",
        "694 123 4567",
    ):
        assert canary not in search_resp.content.decode()
        assert canary not in reviews_resp.content.decode()

    assert "[deleted]" in reviews_resp.json()["excerpts"][0]["text"]


def test_staff_and_builder_read_apps_may_read_and_customers_may_not(
    staff, owner, app, store_schema
):
    switch_store_settings(PRODUCT_REVIEWS_ENABLED=True)
    customer = UserAccountFactory()
    root, _ = _mock_search_client([])

    with (
        _brain_features({"catalogue", "blog"}),
        patch("builder.brain.client", root),
    ):
        # STAFF -> 200
        assert (
            api_as(staff).get(_search_url(), {"q": "ok"}).status_code
            == status.HTTP_200_OK
        )
        assert (
            api_as(staff).get(_reviews_url()).status_code == status.HTTP_200_OK
        )

        # AI app with admin:builder:read -> 200
        read_app = _bearer(app, owner, [BUILDER_READ])
        assert (
            read_app.get(_search_url(), {"q": "ok"}).status_code
            == status.HTTP_200_OK
        )
        assert read_app.get(_reviews_url()).status_code == status.HTTP_200_OK

        # AI app without builder scope -> 403
        no_scope_app = _bearer(app, owner, ["admin:orders:read"])
        assert (
            no_scope_app.get(_search_url(), {"q": "ok"}).status_code
            == status.HTTP_403_FORBIDDEN
        )
        assert (
            no_scope_app.get(_reviews_url()).status_code
            == status.HTTP_403_FORBIDDEN
        )

        # AI app while STAFF_AI_ACCESS_ENABLED is off -> 404
        switch_store_settings(STAFF_AI_ACCESS_ENABLED=False)
        assert (
            read_app.get(_search_url(), {"q": "ok"}).status_code
            == status.HTTP_404_NOT_FOUND
        )
        assert (
            read_app.get(_reviews_url()).status_code
            == status.HTTP_404_NOT_FOUND
        )
        switch_store_settings(STAFF_AI_ACCESS_ENABLED=True)

        # Customer -> 403
        assert (
            api_as(customer).get(_search_url(), {"q": "ok"}).status_code
            == status.HTTP_403_FORBIDDEN
        )
        assert (
            api_as(customer).get(_reviews_url()).status_code
            == status.HTTP_403_FORBIDDEN
        )

        # Anonymous -> 401
        anon = APIClient()
        assert (
            anon.get(_search_url(), {"q": "ok"}).status_code
            == status.HTTP_401_UNAUTHORIZED
        )
        assert (
            anon.get(_reviews_url()).status_code == status.HTTP_401_UNAUTHORIZED
        )


def test_bad_parameters_answer_their_codes(staff, store_schema):
    switch_store_settings(PRODUCT_REVIEWS_ENABLED=True)
    client = api_as(staff)

    for params, expected_param in (
        ({}, "q"),
        ({"q": "x" * 201}, "q"),
        ({"q": "ok", "kinds": "unknown"}, "kinds"),
        ({"q": "ok", "limit": "0"}, "limit"),
        ({"q": "ok", "limit": "99"}, "limit"),
        ({"q": "ok", "limit": "abc"}, "limit"),
    ):
        resp = client.get(_search_url(), params)
        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        body = resp.json()
        assert body["code"] == "invalid_brain_search"
        assert body["param"] == expected_param

    for params, expected_param in (
        ({"product": "abc"}, "product"),
        ({"product": "0"}, "product"),
        ({"q": "a"}, "q"),
        ({"q": "x" * 201}, "q"),
    ):
        resp = client.get(_reviews_url(), params)
        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        body = resp.json()
        assert body["code"] == "invalid_review_summary"
        assert body["param"] == expected_param

    resp = client.get(_reviews_url(), {"product": "999999999"})
    assert resp.status_code == status.HTTP_404_NOT_FOUND


def test_engine_outage_answers_503_search_unavailable(staff, store_schema):
    root, search_client = _mock_search_client([])
    search_client.multi_search.side_effect = MeilisearchCommunicationError(
        "down"
    )

    with (
        _brain_features({"catalogue", "blog"}),
        patch("builder.brain.client", root),
    ):
        response = api_as(staff).get(_search_url(), {"q": "coffee"})

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert response.json()["code"] == "search_unavailable"


def test_search_query_count_is_fixed(staff, store_schema):
    products = [
        ProductFactory(active=True, num_images=0, num_reviews=0)
        for _ in range(10)
    ]

    def run_search(n: int) -> int:
        hits = [
            {
                "_federation": {"queriesPosition": 0},
                "master_id": p.pk,
                "name": f"Product {i}",
                "description": "Desc",
            }
            for i, p in enumerate(products[:n])
        ]
        root, _ = _mock_search_client(hits)
        with (
            _brain_features({"catalogue", "blog"}),
            patch("builder.brain.client", root),
        ):
            with CaptureQueriesContext(connection) as ctx:
                resp = api_as(staff).get(
                    _search_url(),
                    {"q": "product", "kinds": "product", "limit": str(n)},
                )
        assert resp.status_code == status.HTTP_200_OK
        assert len(resp.json()["results"]) == n
        return len(ctx)

    # Warm-up call
    run_search(1)
    q1 = run_search(1)
    q10 = run_search(10)
    assert q1 == q10
    assert q1 <= 6


def test_review_query_count_is_fixed(staff, store_schema):
    switch_store_settings(PRODUCT_REVIEWS_ENABLED=True)
    product = ProductFactory(active=True, num_images=0, num_reviews=0)
    _make_review(product, _reviewer(), rate=10, comment="First")

    # Warm-up
    assert api_as(staff).get(_reviews_url()).status_code == status.HTTP_200_OK

    with CaptureQueriesContext(connection) as ctx1:
        resp1 = api_as(staff).get(_reviews_url())
    assert resp1.status_code == status.HTTP_200_OK
    assert len(resp1.json()["excerpts"]) == 1

    for i in range(7):
        _make_review(product, _reviewer(), rate=8, comment=f"Review {i}")

    with CaptureQueriesContext(connection) as ctx8:
        resp8 = api_as(staff).get(_reviews_url())
    assert resp8.status_code == status.HTTP_200_OK
    assert len(resp8.json()["excerpts"]) == 8

    assert len(ctx1) == len(ctx8)
    assert len(ctx1) <= 6


def test_reviews_of_inactive_products_are_excluded_from_totals_and_excerpts(
    staff, store_schema
):
    switch_store_settings(PRODUCT_REVIEWS_ENABLED=True)
    visible = ProductFactory(active=True, num_images=0, num_reviews=0)
    hidden = ProductFactory(active=False, num_images=0, num_reviews=0)

    _make_review(
        visible, _reviewer(), rate=10, comment="Visible product review"
    )
    _make_review(hidden, _reviewer(), rate=2, comment="Hidden product review")

    response = api_as(staff).get(_reviews_url())

    assert response.status_code == status.HTTP_200_OK
    body = response.json()
    assert body["count"] == 1
    assert body["average"] == 5.0
    assert body["distribution"] == {"1": 0, "2": 0, "3": 0, "4": 0, "5": 1}
    assert [e["text"] for e in body["excerpts"]] == ["Visible product review"]
    assert [e["product"]["id"] for e in body["excerpts"]] == [visible.pk]

    hidden_resp = api_as(staff).get(_reviews_url(), {"product": hidden.pk})
    assert hidden_resp.status_code == status.HTTP_404_NOT_FOUND


def test_review_locale_narrows_totals_and_excerpts_without_q(
    staff, tenant, store_schema
):
    switch_store_settings(PRODUCT_REVIEWS_ENABLED=True)
    _serve(tenant, "el", "en")
    product = ProductFactory(active=True, num_images=0, num_reviews=0)

    _make_review(
        product,
        _reviewer(),
        rate=4,
        comment="Εξαιρετικό προϊόν",
        locale="el",
    )
    _make_review(
        product,
        _reviewer(),
        rate=10,
        comment="Great product in English",
        locale="en",
    )

    response = api_as(staff).get(_reviews_url(), {"locale": "en"})

    assert response.status_code == status.HTTP_200_OK
    body = response.json()
    assert body["count"] == 1
    assert body["average"] == 5.0
    assert body["distribution"] == {"1": 0, "2": 0, "3": 0, "4": 0, "5": 1}
    assert [e["text"] for e in body["excerpts"]] == ["Great product in English"]
    assert [e["locale"] for e in body["excerpts"]] == ["en"]


@pytest.mark.parametrize("locale", ["de", "en-US", "el_GR", "xx"])
def test_review_locale_the_platform_does_not_know_is_refused(
    staff, store_schema, locale: str
):
    switch_store_settings(PRODUCT_REVIEWS_ENABLED=True)
    product = ProductFactory(active=True, num_images=0, num_reviews=0)
    _make_review(product, _reviewer(), rate=10, comment="Ελληνικό", locale="el")

    response = api_as(staff).get(_reviews_url(), {"locale": locale})

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    body = response.json()
    assert body["code"] == "invalid_review_summary"
    assert body["param"] == "locale"


def test_review_locale_the_store_does_not_serve_is_refused(
    staff, tenant, store_schema
):
    """``en`` is a platform language, but this store serves ``el`` only: its
    reviews hold nothing in ``en``, so a totals-of-nothing answer would
    read as "no English reviews" about a language the store never offers."""
    switch_store_settings(PRODUCT_REVIEWS_ENABLED=True)
    _serve(tenant, "el")
    product = ProductFactory(active=True, num_images=0, num_reviews=0)
    _make_review(product, _reviewer(), rate=10, comment="Ελληνικό", locale="el")
    client = api_as(staff)

    refused = client.get(_reviews_url(), {"locale": "en"})
    served = client.get(_reviews_url(), {"locale": "el"})

    assert refused.status_code == status.HTTP_400_BAD_REQUEST
    assert refused.json()["param"] == "locale"
    assert served.status_code == status.HTTP_200_OK
    assert served.json()["count"] == 1


def test_review_locale_is_matched_case_and_space_insensitively(
    staff, store_schema
):
    switch_store_settings(PRODUCT_REVIEWS_ENABLED=True)
    product = ProductFactory(active=True, num_images=0, num_reviews=0)
    _make_review(product, _reviewer(), rate=10, comment="Ελληνικό", locale="el")

    response = api_as(staff).get(_reviews_url(), {"locale": " EL "})

    assert response.status_code == status.HTTP_200_OK
    assert response.json()["count"] == 1


@pytest.mark.parametrize("params", [{}, {"locale": ""}, {"locale": "  "}])
def test_review_locale_omitted_or_blank_means_every_language(
    staff, store_schema, params: dict[str, str]
):
    switch_store_settings(PRODUCT_REVIEWS_ENABLED=True)
    product = ProductFactory(active=True, num_images=0, num_reviews=0)
    _make_review(product, _reviewer(), rate=4, comment="Ελληνικό", locale="el")
    _make_review(product, _reviewer(), rate=10, comment="English", locale="en")

    response = api_as(staff).get(_reviews_url(), params)

    assert response.status_code == status.HTTP_200_OK
    assert response.json()["count"] == 2


@pytest.mark.parametrize(
    "bad_q",
    [
        "6941234567",
        "694 123 4567",
        "6944-123-456",
        "+30 694 123 4567",
        "0030 694 123 4567",
        "99123456",
        "22 123456",
        "alice@example.com",
        "contact alice.smith@store.gr",
    ],
)
def test_review_search_refuses_personal_contact_details(
    staff, store_schema, bad_q: str
):
    switch_store_settings(PRODUCT_REVIEWS_ENABLED=True)
    response = api_as(staff).get(_reviews_url(), {"q": bad_q})

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    body = response.json()
    assert body["code"] == "invalid_review_summary"
    assert body["param"] == "q"


def test_review_search_accepts_ordinary_word(staff, store_schema):
    switch_store_settings(PRODUCT_REVIEWS_ENABLED=True)
    product = ProductFactory(active=True, num_images=0, num_reviews=0)
    _make_review(
        product,
        _reviewer(),
        rate=8,
        comment="Very durable ceramic mug",
        locale="en",
    )

    response = api_as(staff).get(_reviews_url(), {"q": "durable"})

    assert response.status_code == status.HTTP_200_OK
    body = response.json()
    assert body["count"] == 1
    assert [e["text"] for e in body["excerpts"]] == ["Very durable ceramic mug"]


@requires_meilisearch
def test_federated_search_returns_indexed_hits_from_live_engine(
    staff, store_schema
):
    marker = unique_marker()
    with (
        private_index(ProductTranslation),
        private_index(ContentPageTranslation),
        LiveSearchIndex() as index,
    ):
        product = ProductFactory(active=True, num_images=0, num_reviews=0)
        product.set_current_language("el")
        product.name = f"Espresso {marker}"
        product.description = f"Rich {marker} blend"
        product.save()

        content = ContentPage.objects.create(
            slug=f"guide-{marker}", is_published=True
        )
        content.set_current_language("el")
        content.title = f"Brewing {marker}"
        content.body = f"<p>How to brew {marker}.</p>"
        content.save()

        product_tr = ProductTranslation.objects.get(
            master=product, language_code="el"
        )
        content_tr = ContentPageTranslation.objects.get(
            master=content, language_code="el"
        )
        index.add(product_tr, content_tr)

        with _brain_features({"catalogue"}):
            response = api_as(staff).get(
                _search_url(),
                {
                    "q": marker,
                    "kinds": "product,contentPage",
                    "locale": "el",
                },
            )

    assert response.status_code == status.HTTP_200_OK
    body = response.json()
    assert body["kinds"] == [
        ReferenceKind.PRODUCT.value,
        ReferenceKind.CONTENT_PAGE.value,
    ]
    assert {
        (hit["kind"], hit["ref"]["kind"], hit["ref"]["id"])
        for hit in body["results"]
    } == {
        (
            ReferenceKind.PRODUCT.value,
            ReferenceKind.PRODUCT.value,
            product.pk,
        ),
        (
            ReferenceKind.CONTENT_PAGE.value,
            ReferenceKind.CONTENT_PAGE.value,
            content.slug,
        ),
    }
