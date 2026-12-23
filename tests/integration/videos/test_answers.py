"""``embeddedVideos``: every answer that carries a rich text says of each
video in it whether it is Made For Kids, or that this is not known."""

from __future__ import annotations

from collections.abc import Callable

import pytest
from django.core.cache import cache
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from blog.factories.author import BlogAuthorFactory
from blog.factories.category import BlogCategoryFactory
from blog.models import BlogPost
from builder.factories import (
    BuilderDocumentFactory,
    BuilderReleaseFactory,
    BuilderVersionFactory,
)
from page_config.models import ContentPage
from pay_way.factories import PayWayFactory
from product.factories.category import ProductCategoryFactory
from product.factories.product import ProductFactory
from product.models.product import Product
from tests.utils.staff import (
    bind_store_tenant,
    store_tenant,
    unbind_store_tenant,
)
from tests.utils.youtube import OTHER_VIDEO, VIDEO, embed
from user.factories.account import UserAccountFactory
from videos.models import EmbeddedVideo

pytestmark = pytest.mark.django_db

TABLE = EmbeddedVideo._meta.db_table
UNKNOWN = "abcdefghijk"
TEXT = embed(VIDEO) + embed(OTHER_VIDEO) + embed(UNKNOWN) + embed(VIDEO)
SAID = [
    {"videoId": VIDEO, "madeForKids": False},
    {"videoId": OTHER_VIDEO, "madeForKids": True},
    {"videoId": UNKNOWN, "madeForKids": None},
]


@pytest.fixture(autouse=True)
def _known():
    cache.clear()
    now = timezone.now()
    for video_id, status in ((VIDEO, False), (OTHER_VIDEO, True)):
        EmbeddedVideo.objects.create(
            video_id=video_id, made_for_kids=status, checked_at=now, seen_at=now
        )


def _with_text(row, **texts: str):
    """``row`` with each rich text column in ``texts`` set, in Greek."""
    row.set_current_language("el")
    for column, text in texts.items():
        setattr(row, column, text)
    row.save()
    return row


def _post(slug: str = "post") -> BlogPost:
    return _with_text(
        BlogPost(
            slug=slug,
            author=BlogAuthorFactory(),
            category=BlogCategoryFactory(),
            is_published=True,
        ),
        title="Title",
        body=TEXT,
    )


def _page() -> ContentPage:
    return _with_text(
        ContentPage(slug="about", is_published=True), title="T", body=TEXT
    )


def _get(url: str) -> dict:
    response = APIClient().get(url)
    assert response.status_code == 200, response.content
    return response.json()


def _detail(name: str, row, key: str = "pk") -> dict:
    return _get(reverse(name, args=[getattr(row, key)]))


DETAILS: dict[str, Callable[[], dict]] = {
    "post": lambda: _detail("blog-post-detail", _post()),
    "author": lambda: _detail(
        "blog-author-detail", _with_text(BlogAuthorFactory(), bio=TEXT)
    ),
    "author of a post": lambda: _detail(
        "blog-post-detail",
        _with_text(
            BlogPost(
                slug="p",
                author=_with_text(BlogAuthorFactory(), bio=TEXT),
                category=BlogCategoryFactory(),
                is_published=True,
            ),
            title="Title",
        ),
    )["author"],
    "blog category, over two texts": lambda: _detail(
        "blog-category-detail",
        _with_text(
            BlogCategoryFactory(),
            intro_text=embed(VIDEO) + embed(OTHER_VIDEO),
            footer_text=embed(UNKNOWN),
        ),
    ),
    "product": lambda: _detail(
        "product-detail",
        _with_text(ProductFactory(active=True), description=TEXT),
    ),
    "product, over its safety information": lambda: _detail(
        "product-detail",
        _with_text(
            ProductFactory(active=True),
            description=embed(VIDEO) + embed(OTHER_VIDEO),
            safety_information=embed(UNKNOWN),
        ),
    ),
    "product category": lambda: _detail(
        "product-category-detail",
        _with_text(ProductCategoryFactory(active=True), footer_text=TEXT),
    ),
    "content page": lambda: _detail(
        "page_config:content-page-detail", _page(), "slug"
    ),
    "pay way": lambda: _detail(
        "payway-detail",
        _with_text(PayWayFactory(active=True), confirmation_note=TEXT),
    ),
}


@pytest.mark.parametrize("answer", DETAILS.values(), ids=DETAILS)
def test_a_detail_says_it_of_every_video_in_its_texts(answer):
    assert answer()["embeddedVideos"] == SAID


def test_the_videos_of_every_language_are_listed():
    page = _with_text(
        ContentPage(slug="about", is_published=True),
        title="T",
        body=embed(VIDEO),
    )
    page.set_current_language("en")
    page.title, page.body = "T", embed(OTHER_VIDEO)
    page.save()

    assert _detail("page_config:content-page-detail", page, "slug")[
        "embeddedVideos"
    ] == [
        {"videoId": VIDEO, "madeForKids": False},
        {"videoId": OTHER_VIDEO, "madeForKids": True},
    ]


def _queries(url: str) -> tuple[list[dict], int]:
    with CaptureQueriesContext(connection) as queries:
        rows = _get(url)
    rows = rows["results"] if isinstance(rows, dict) else rows
    return rows, sum(TABLE in query["sql"] for query in queries)


LISTS: dict[str, tuple[str, Callable[[], object]]] = {
    "products": (
        "product-list",
        lambda: _with_text(ProductFactory(active=True), description=TEXT),
    ),
    "the product feed": (
        "product-feed",
        lambda: _with_text(ProductFactory(active=True), description=TEXT),
    ),
    "product categories": (
        "product-category-list",
        lambda: _with_text(
            ProductCategoryFactory(active=True), description=TEXT
        ),
    ),
    "authors": (
        "blog-author-list",
        lambda: _with_text(
            BlogAuthorFactory(user=UserAccountFactory()), bio=TEXT
        ),
    ),
    "the blog feed": (
        "blog-post-feed",
        lambda: _post(slug=f"post-{BlogPost.objects.count()}"),
    ),
    "pay ways": (
        "payway-list",
        lambda: _with_text(PayWayFactory(active=True), instructions=TEXT),
    ),
}


@pytest.mark.parametrize(("name", "make"), LISTS.values(), ids=LISTS)
def test_a_list_asks_once_whatever_its_rows(name, make):
    for _ in range(3):
        make()

    rows, asked = _queries(reverse(name))

    saying = [row for row in rows if row["embeddedVideos"]]
    assert len(saying) >= 3
    assert all(row["embeddedVideos"] == SAID for row in saying)
    assert asked == 1


def test_an_answer_without_a_video_asks_nothing():
    _with_text(ProductFactory(active=True), description="<p>text</p>")
    Product.objects.exclude(pk=Product.objects.latest("pk").pk).delete()

    rows, asked = _queries(reverse("product-list"))

    assert [row["embeddedVideos"] for row in rows] == [[]]
    assert asked == 0


class TestPageBuilder:
    """The page builder's answers are cached for a release, which never
    changes; what is known of a video does, and is read beside them."""

    @pytest.fixture(autouse=True)
    def _in_a_store(self):
        previous = bind_store_tenant(
            store_tenant("videos_builder", available_locales=["el", "en"])
        )
        yield
        unbind_store_tenant(previous)

    @pytest.fixture
    def released(self):
        def document(key: str, *video_ids: str) -> int:
            section = {
                "type": "rich_text@1",
                "settings": {
                    "contents": [{"html": embed(i)} for i in video_ids]
                },
            }
            return BuilderVersionFactory(
                document=BuilderDocumentFactory(
                    key=key, kind=key.partition(":")[0]
                ),
                data={"sections": {"a": section}, "order": ["a"]},
            ).pk

        return BuilderReleaseFactory(
            versions={
                "template:home": document("template:home", VIDEO, UNKNOWN),
                "group:footer": document("group:footer", OTHER_VIDEO),
            }
        )

    @staticmethod
    def _said(name: str, **kwargs) -> dict[str, bool | None]:
        body = _get(reverse(name, kwargs=kwargs))
        return {
            video["videoId"]: video["madeForKids"]
            for video in body["embeddedVideos"]
        }

    def test_a_page_with_its_chrome(self, released):
        said = self._said("builder:published", page_key="home")
        assert said == {VIDEO: False, OTHER_VIDEO: True, UNKNOWN: None}

        EmbeddedVideo.objects.filter(pk=VIDEO).update(made_for_kids=True)

        again = self._said("builder:published", page_key="home")
        assert again == {**said, VIDEO: True}

    def test_the_index_carries_the_chromes(self, released):
        assert self._said("builder:published-index") == {OTHER_VIDEO: True}

    def test_a_store_with_no_release_has_none(self):
        assert self._said("builder:published-index") == {}
