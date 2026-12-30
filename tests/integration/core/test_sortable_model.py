"""The place of a row in its list: where a new one goes, what a deletion
leaves, and what a move does (``core.models.SortableModel``)."""

from __future__ import annotations

import itertools
from collections.abc import Callable
from typing import Any

import pytest
from django.contrib import admin
from django.db import connection
from django.test import Client, RequestFactory
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from rest_framework.test import APIClient

from admin.base import AlreadyGone
from admin.platform_site import platform_admin_site
from blog.factories.category import BlogCategoryFactory
from blog.factories.post import BlogPostFactory
from blog.factories.tag import BlogTagFactory
from blog.models.category import BlogCategory
from blog.models.quiz import BlogQuizQuestion
from core.models import TreeModel
from country.factories import CountryFactory
from country.models import Country
from order.factories.item import OrderItemFactory
from order.factories.order import OrderFactory
from pay_way.factories import PayWayFactory
from product.factories.attribute import AttributeFactory
from product.factories.attribute_value import AttributeValueFactory
from product.factories.category import ProductCategoryFactory
from product.factories.highlight import ProductHighlightFactory
from product.factories.image import ProductImageFactory
from product.factories.product import ProductFactory
from product.models.category import ProductCategory
from product.models.highlight import ProductHighlight
from product.models.relation import ProductRelation
from region.admin import RegionAdmin
from region.factories import RegionFactory
from region.models import Region
from tag.factories.tag import TagFactory
from tag.models.tag import Tag
from tenant.auth_backends import PLATFORM_STAFF_BACKEND_PATH
from tests.utils.admin_forms import submit_change_page
from tests.utils.store_settings import switch_every_feature_on
from tests.utils.trees import assert_tree_is_whole
from user.factories import UserAccountFactory

pytestmark = pytest.mark.django_db


def product() -> Any:
    return ProductFactory(num_images=0, num_reviews=0)


def places(rows: list[Any]) -> list[int | None]:
    """The place of each of *rows* now; None for one that is gone."""
    stored = dict(
        type(rows[0])._base_manager.order_by().values_list("pk", "sort_order")
    )
    return [stored.get(row.pk) for row in rows]


def set_places(rows: list[Any], to: list[int]) -> None:
    for row, place in zip(rows, to, strict=True):
        type(row)._base_manager.filter(pk=row.pk).update(sort_order=place)


def _of(factory: Any, **parent: Any) -> list[Any]:
    return [factory(**parent) for _ in range(4)]


#: Four rows of one list, for every model that has a list of more than one.
#: A category has one photo of a kind, and a loyalty tier goes by its level.
LISTS: dict[str, Callable[[], list[Any]]] = {
    "product.ProductCategory": lambda: _of(ProductCategoryFactory),
    "blog.BlogCategory": lambda: _of(BlogCategoryFactory),
    "blog.BlogTag": lambda: _of(BlogTagFactory, active=True),
    "blog.BlogQuizQuestion": lambda: _of(
        BlogQuizQuestion.objects.create,
        post=BlogPostFactory(),
        correct_option=1,
    ),
    "tag.Tag": lambda: _of(TagFactory, active=True),
    "country.Country": lambda: _of(CountryFactory, num_regions=0),
    "region.Region": lambda: _of(
        RegionFactory, country=CountryFactory(num_regions=0)
    ),
    "pay_way.PayWay": lambda: _of(PayWayFactory, active=True),
    "order.OrderItem": lambda: [
        OrderItemFactory(order=order, product=product())
        for order in [OrderFactory(num_order_items=0)]
        for _ in range(4)
    ],
    "product.Attribute": lambda: _of(AttributeFactory, active=True),
    "product.AttributeValue": lambda: _of(
        AttributeValueFactory, attribute=AttributeFactory(), active=True
    ),
    "product.ProductHighlight": lambda: _of(
        ProductHighlightFactory, product=product()
    ),
    "product.ProductImage": lambda: _of(
        ProductImageFactory, product=product(), is_main=False
    ),
    "product.ProductRelation": lambda: [
        ProductRelation.objects.create(from_product=source, to_product=other)
        for source in [product()]
        for other in [product() for _ in range(4)]
    ],
}

#: The list of each in the API, where it has one.
URLS = {
    "product.ProductCategory": "product-category-list",
    "blog.BlogCategory": "blog-category-list",
    "blog.BlogTag": "blog-tag-list",
    "tag.Tag": "tag-list",
    "country.Country": "country-list",
    "region.Region": "region-list",
    "pay_way.PayWay": "payway-list",
    "product.Attribute": "product-attribute-list",
    "product.AttributeValue": "product-attribute-value-list",
    "product.ProductImage": "product-image-list",
}


def _in_the_api(model: Any, pks: list[Any]) -> list[Any]:
    client = APIClient()
    client.force_authenticate(UserAccountFactory(admin=True))
    rows, pages = [], 1
    while len(rows) % 100 == 0 and pages < 9:
        response = client.get(
            reverse(URLS[model._meta.label]), {"page_size": 100, "page": pages}
        )
        assert response.status_code == 200, response.content
        rows += response.json()["results"]
        pages += 1
    key = "".join(
        word.title() if i else word
        for i, word in enumerate(model._meta.pk.name.split("_"))
    )
    return [row[key] for row in rows if row[key] in pks]


def _in_the_admin(model: Any, pks: list[Any]) -> list[Any]:
    request = RequestFactory().get("/")
    request.user = UserAccountFactory(admin=True)
    changelist = admin.site._registry[model].get_changelist_instance(request)
    return [
        pk
        for pk in changelist.get_queryset(request).values_list("pk", flat=True)
        if pk in pks
    ]


@pytest.mark.parametrize(
    "to",
    [[0, 1, 2, 3], [3, 1, 2, 0], [9, 0, 40, 12], [1, 0, 1, 0], [5, 5, 5, 5]],
    ids=["dense", "dense-moved", "gaps", "ties", "all-tied"],
)
@pytest.mark.parametrize("label", LISTS)
def test_every_reader_has_one_order(label, to):
    rows = LISTS[label]()
    model = type(rows[0])
    set_places(rows, to)
    if issubclass(model, TreeModel):
        model.objects.rebuild()
    pks = [row.pk for row in rows]
    wanted = sorted(pks, key=lambda pk: (to[pks.index(pk)], pk))

    default = model._default_manager.filter(pk__in=pks)
    assert list(default.values_list("pk", flat=True)) == wanted
    if model in admin.site._registry:
        assert _in_the_admin(model, pks) == wanted
    if label in URLS:
        assert _in_the_api(model, pks) == wanted


@pytest.mark.parametrize(
    "to", [[2, 0, 7, 5], [1, 0, 1, 0], [5, 5, 5, 5]], ids=str
)
@pytest.mark.parametrize(
    "factory", [ProductCategoryFactory, BlogCategoryFactory]
)
def test_the_tree_and_the_places_say_one_order(factory, to):
    """The API's list goes by the tree, the parent's detail and the admin by
    the places. Each row is saved to its place, as MPTT moves it, and the tree
    is then numbered anew, as after a deletion of many."""
    parent = factory()
    rows = _of(factory, parent=parent)
    model = type(rows[0])
    wanted = [
        row.pk
        for _place, row in sorted(
            zip(to, rows, strict=True), key=lambda pair: (pair[0], pair[1].pk)
        )
    ]
    client = APIClient()
    client.force_authenticate(UserAccountFactory(admin=True))
    name = URLS[model._meta.label].replace("-list", "-detail")
    for row, place in reversed(list(zip(rows, to, strict=True))):
        row = model.objects.get(pk=row.pk)
        row.sort_order = place
        row.save(update_fields=["sort_order"])

    for _ in range(2):
        by_tree = model.objects.filter(parent=parent).order_by("lft")
        assert list(by_tree.values_list("pk", flat=True)) == wanted
        assert _in_the_api(model, wanted) == wanted
        assert _in_the_admin(model, wanted) == wanted
        detail = client.get(reverse(name, args=[parent.pk])).json()
        assert [child["id"] for child in detail["children"]] == wanted
        assert_tree_is_whole(model)
        model.objects.rebuild()


class TestANewRow:
    @pytest.mark.parametrize("label", LISTS)
    def test_goes_last_in_its_own_list(self, label):
        rows, others = LISTS[label](), LISTS[label]()

        first = places(rows)[0]
        assert first is not None
        assert places(rows) == [first + i for i in range(4)]
        if type(rows[0]).ordering_scope not in ((), ("parent",)):
            assert places(others) == places(rows) == [0, 1, 2, 3]

    def test_after_a_gap_and_with_one_query(self):
        rows = LISTS["tag.Tag"]()
        set_places(rows, [0, 3, 7, 7])
        new = Tag()

        with CaptureQueriesContext(connection) as queries:
            new.save()

        assert new.sort_order == 8
        assert [
            query["sql"].split()[0]
            for query in queries
            if "SAVEPOINT" not in query["sql"]
        ] == ["SELECT", "INSERT"]

    def test_keeps_a_place_it_brings(self):
        LISTS["tag.Tag"]()

        assert CountryFactory(num_regions=0, sort_order=42).sort_order == 42
        assert TagFactory(sort_order=0).sort_order == 0

    def test_keeps_the_place_typed_on_the_add_page(self):
        rows = LISTS["tag.Tag"]()
        client = Client()
        client.force_login(
            UserAccountFactory(admin=True), backend=PLATFORM_STAFF_BACKEND_PATH
        )

        typed = client.post(
            reverse("admin:tag_tag_add"),
            {"label": "Pinned", "active": "on", "sort_order": "0"},
        )
        blank = client.post(
            reverse("admin:tag_tag_add"),
            {"label": "Appended", "active": "on", "sort_order": ""},
        )

        assert typed.status_code == 302, typed.content
        assert blank.status_code == 302, blank.content
        pinned = Tag.objects.get(translations__label="Pinned")
        appended = Tag.objects.get(translations__label="Appended")
        assert pinned.sort_order == 0
        assert appended.sort_order == places(rows)[3] + 1

    def test_a_new_row_in_a_section_stays_between_two_old_ones(self):
        switch_every_feature_on()
        item = product()
        first = ProductHighlight.objects.create(product=item, text="First")
        second = ProductHighlight.objects.create(product=item, text="Second")
        client = Client()
        client.force_login(
            UserAccountFactory(admin=True), backend=PLATFORM_STAFF_BACKEND_PATH
        )
        url = reverse("admin:product_product_change", args=[item.pk])

        response = submit_change_page(
            client,
            f"{url}?language=el",
            **{
                "highlights-TOTAL_FORMS": "3",
                "highlights-INITIAL_FORMS": "2",
                "highlights-0-sort_order": "0",
                "highlights-1-sort_order": "2",
                "highlights-2-product": str(item.pk),
                "highlights-2-text": "Middle",
                "highlights-2-sort_order": "1",
            },
        )

        assert response.status_code == 302, response.context_data["errors"]
        saved = list(item.highlights.all())
        assert [row.safe_translation_getter("text") for row in saved] == [
            "First",
            "Middle",
            "Second",
        ]
        assert [row.sort_order for row in saved] == [0, 1, 2]
        assert [saved[0].pk, saved[2].pk] == [first.pk, second.pk]


class TestAnotherList:
    def test_a_row_given_to_another_goes_last_there(self):
        here = LISTS["product.AttributeValue"]()
        there = LISTS["product.AttributeValue"]()
        there[3].delete()
        moved = here[1]

        moved.attribute = there[0].attribute
        moved.save()

        assert places(here) == [0, 3, 2, 3]
        assert places(there) == [0, 1, 2, None]

    def test_also_when_only_the_parent_is_saved(self):
        rows = LISTS["blog.BlogCategory"]()
        below = [BlogCategoryFactory(parent=rows[0]) for _ in range(2)]

        below[0].parent = rows[1]
        below[0].save(update_fields=["parent"])
        rows[3].parent = rows[0]
        rows[3].save(update_fields=["parent"])

        assert places([*below, rows[3]]) == [0, 1, 2]
        assert_tree_is_whole(BlogCategory)

    def test_a_save_of_something_else_keeps_the_place(self):
        rows = LISTS["product.AttributeValue"]()
        set_places(rows, [0, 5, 5, 9])
        row = type(rows[0]).objects.get(pk=rows[2].pk)

        row.active = False
        row.save()
        row.save(update_fields=["active"])

        assert places(rows) == [0, 5, 5, 9]


class TestADeletion:
    @pytest.mark.parametrize("label", LISTS)
    def test_touches_no_other_row(self, label):
        rows = LISTS[label]()
        before = places(rows)

        type(rows[0])._base_manager.get(pk=rows[1].pk).delete()

        assert places(rows) == [before[0], None, *before[2:]]

    @pytest.mark.parametrize(
        "factory", [ProductCategoryFactory, BlogCategoryFactory]
    )
    @pytest.mark.parametrize(
        "going", [[0, 1], [2, 4, 8], [0, 3, 5], [3, 4, 5], [9]], ids=str
    )
    def test_of_many_from_the_list_keeps_the_tree(self, factory, going):
        """Django's "Delete selected" does not ask the rows."""
        roots = [factory() for _ in range(3)]
        children = [
            factory(parent=root)
            for root in (roots[0], roots[2])
            for _ in range(3)
        ]
        below = [factory(parent=children[0]) for _ in range(2)]
        rows = [*roots, *children, *below]
        model = type(rows[0])
        client = Client()
        client.force_login(
            UserAccountFactory(admin=True), backend=PLATFORM_STAFF_BACKEND_PATH
        )

        response = client.post(
            reverse(
                f"admin:{model._meta.app_label}_{model._meta.model_name}"
                "_changelist"
            ),
            {
                "action": "delete_selected",
                "post": "yes",
                "_selected_action": [rows[i].pk for i in going],
            },
        )

        assert response.status_code == 302, response.content
        assert not model.objects.filter(
            pk__in=[rows[i].pk for i in going]
        ).exists()
        assert_tree_is_whole(model)

    def test_of_a_region_by_the_platform_when_it_is_gone(self):
        """The platform's own deletion does not ask the row either
        (``tenant.deletion``)."""
        region = LISTS["region.Region"]()[0]
        older_page = Region.objects.get(pk=region.pk)
        platform = RegionAdmin(Region, platform_admin_site)
        platform.delete_model(None, region)

        with pytest.raises(AlreadyGone):
            platform.delete_model(None, older_page)


class TestPutInOrder:
    def test_writes_only_the_rows_that_move(self):
        """A gap is no reason to write the others."""
        rows = [TagFactory() for _ in range(9)]
        rows[0].delete()
        left = rows[1:]
        before = places(left)

        with CaptureQueriesContext(connection) as queries:
            Tag.put_in_order([left[7].pk, left[6].pk])

        assert places(left) == [*before[:6], before[7], before[6]]
        assert len([q for q in queries if q["sql"].startswith("UPDATE")]) == 2

    def test_a_part_of_a_list_shares_out_its_spots(self):
        """What a page of a long list, or a filtered one, shows."""
        rows = [*LISTS["tag.Tag"](), *LISTS["tag.Tag"]()]
        set_places(rows, [0, 0, 2, 5, 5, 5, 9, 30])
        a, b, c, d, e, f, g, h = rows

        put = Tag.put_in_order([g.pk, b.pk, e.pk])

        shown = Tag.objects.filter(pk__in=[row.pk for row in rows])
        assert list(shown) == [a, g, c, d, b, f, e, h]
        assert places([a, g, c, d, b, f, e, h]) == list(range(8))
        assert put == {row.pk: i for i, row in enumerate(shown)}

    def test_rows_of_several_lists_each_in_its_own(self):
        here = LISTS["product.AttributeValue"]()
        there = LISTS["product.AttributeValue"]()
        untouched = LISTS["product.AttributeValue"]()
        set_places(untouched, [4, 4, 8, 9])

        type(here[0]).put_in_order(
            [there[3].pk, here[1].pk, there[0].pk, here[0].pk]
        )

        assert places(here) == [1, 0, 2, 3]
        assert places(there) == [3, 1, 2, 0]
        assert places(untouched) == [4, 4, 8, 9]

    @pytest.mark.parametrize("under", [False, True], ids=["roots", "children"])
    @pytest.mark.parametrize("before", [[0, 1, 2, 3], [2, 2, 5, 9]], ids=str)
    def test_a_category_moves_in_the_tree_too(self, under, before):
        parent = ProductCategoryFactory() if under else None
        rows = _of(ProductCategoryFactory, parent=parent)
        for row in rows[:2]:
            ProductCategoryFactory(parent=row)
        for order in itertools.permutations(rows):
            set_places(rows, before)
            ProductCategory.objects.rebuild()

            ProductCategory.put_in_order([row.pk for row in order])

            assert places(list(order)) == [i for i in range(4)]
            assert_tree_is_whole(ProductCategory)


class TestADragInTheList:
    @pytest.fixture
    def client(self) -> Client:
        client = Client()
        client.force_login(
            UserAccountFactory(admin=True), backend=PLATFORM_STAFF_BACKEND_PATH
        )
        return client

    @staticmethod
    def posts(rows: list[Any], shown: list[int]) -> dict[str, Any]:
        """What the page of *rows* posts once each has its number on it."""
        posts: dict[str, Any] = {
            "form-TOTAL_FORMS": len(rows),
            "form-INITIAL_FORMS": len(rows),
            "_save": "Save",
        }
        for i, (row, number) in enumerate(zip(rows, shown, strict=True)):
            posts[f"form-{i}-{row._meta.pk.name}"] = row.pk
            posts[f"initial-form-{i}-sort_order"] = row.sort_order
            posts[f"form-{i}-sort_order"] = number
        return posts

    def test_on_the_second_page(self, client):
        """The page counts from 0 again."""
        rows = [*LISTS["country.Country"](), *LISTS["country.Country"]()]
        before = Country.objects.count() - len(rows)

        response = client.post(
            reverse("admin:country_country_changelist") + "?p=2",
            self.posts(rows[4:], [1, 2, 3, 0]),
        )

        assert response.status_code == 302, response.content
        assert places(rows) == [before + i for i in (0, 1, 2, 3, 5, 6, 7, 4)]

    def test_a_row_deleted_meanwhile_does_not_come_back(self, client):
        rows = LISTS["tag.Tag"]()
        posts = self.posts(rows, [3, 1, 2, 0])
        model_admin = admin.site._registry[Tag]
        save = type(model_admin)._save_formset

        def deleted_first(self, request, formset):
            Tag.objects.filter(pk=rows[1].pk).delete()
            save(self, request, formset)

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(type(model_admin), "_save_formset", deleted_first)
            response = client.post(reverse("admin:tag_tag_changelist"), posts)

        assert response.status_code == 302, response.content
        assert places(rows) == [3, None, 2, 0]


def test_the_blog_s_categories_through_the_api():
    rows = LISTS["blog.BlogCategory"]()
    set_places(rows, [0, 0, 4, 9])
    below = [BlogCategoryFactory(parent=rows[1]) for _ in range(2)]
    client = APIClient()
    client.force_authenticate(UserAccountFactory(admin=True))

    response = client.post(
        reverse("blog-category-reorder"),
        {
            "categories": [
                {"id": rows[0].pk, "sortOrder": 20},
                {"id": rows[3].pk, "sortOrder": 10},
            ]
        },
        format="json",
    )

    assert response.status_code == 200, response.content
    assert response.json()["updatedCount"] == 2
    assert places(rows) == [3, 1, 2, 0]
    assert places(below) == [0, 1]
    assert_tree_is_whole(BlogCategory)
