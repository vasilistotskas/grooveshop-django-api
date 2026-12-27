"""A section of a change page that went while the page was open
(``admin.gone_sections``): what was entered in it is told once, and the rest
of the page is saved. The courier's section of an order is tested in
``tests/integration/shipping/test_admin_order_row_lock.py``."""

from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
from unittest.mock import patch

import pytest
from django.contrib import admin as django_admin
from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils.html import escape
from django.utils.translation import override

from admin.features import StoreFeatures
from admin.gone_sections import SECTION_GONE, SECTION_GONE_TO_COPY
from admin.older_page import FILES_AGAIN, MOVED
from blog.admin.quiz import BlogQuizQuestionInline
from blog.factories.comment import BlogCommentFactory
from blog.factories.post import BlogPostFactory
from product.admin.category import ProductCategoryImageInline
from product.admin.product_inlines import ProductHighlightInline
from product.factories.category import ProductCategoryFactory
from product.factories.product import ProductFactory
from product.models.highlight import ProductHighlight
from product.models.product import Product
from tests.utils.admin_forms import browser_posts
from tests.utils.admin_pages import (
    open_page,
    page_of,
    row_of,
    save_page,
    signed_in,
)
from tests.utils.store_settings import switch_store_settings
from user.factories import UserAccountFactory
from user.models import UserAccount

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _in_english():
    with override("en"):
        yield


@pytest.fixture
def client():
    return signed_in()


@pytest.fixture
def commented():
    """A post with a comment, and the store's comments on."""
    _comments(on=True)
    post = BlogPostFactory()
    return post, BlogCommentFactory(post=post, approved=False)


def _comments(*, on: bool) -> None:
    switch_store_settings(
        BLOG_ENABLED=True,
        BLOG_COMMENTS_ENABLED=on,
        CUSTOMER_ACCOUNTS_ENABLED=True,
    )


def _highlight(product: Product) -> ProductHighlight:
    with override("el"):  # the language of the page's tab
        return ProductHighlight.objects.create(product=product, text="One")


@contextmanager
def _gone(row, section: type) -> Generator[None]:
    """The page of *row* without *section*."""
    page = django_admin.site._registry[type(row)]
    rest = [inline for inline in page.inlines if inline is not section]
    assert len(rest) == len(page.inlines) - 1
    with patch.object(type(page), "get_inlines", return_value=rest):
        yield


@contextmanager
def _without(*denied: str) -> Generator[None]:
    """The person does not hold these permissions, whatever their role."""
    asked = UserAccount.has_perm

    def has_perm(self, perm, obj=None):
        return perm not in denied and asked(self, perm, obj)

    with patch.object(UserAccount, "has_perm", has_perm):
        yield


def _refusals(response) -> list[str]:
    assert response.status_code == 200
    return response.context["adminform"].form.non_field_errors()


def test_an_entry_in_a_feature_that_was_switched_off(client, commented):
    post, comment = commented
    page = open_page(client, post)
    at = row_of(page, "comments", comment.pk)
    comment.delete()
    _comments(on=False)

    refused = save_page(client, post, page, **{f"{at}-approved": "on"})

    assert _refusals(refused) == [
        SECTION_GONE % {"section": "Blog Comments", "entered": "Approved: Yes"}
    ]
    again = browser_posts(refused)
    assert "comments-TOTAL_FORMS" not in again
    assert client.post(page_of(post), again).status_code == 302


def test_a_section_the_plan_only_showed(client, commented):
    """Off the plan the rows are there to read. The last one goes, and the
    section with it: nobody typed anything."""
    post, comment = commented
    may_modify = StoreFeatures.may_modify
    with patch.object(
        StoreFeatures,
        "may_modify",
        lambda self, feature: (
            feature != "blog_comments" and may_modify(self, feature)
        ),
    ):
        page = open_page(client, post)
    assert "comments-TOTAL_FORMS" in page
    comment.delete()
    _comments(on=False)

    assert client.post(page_of(post), page).status_code == 302


def test_a_row_that_may_only_be_deleted_is_deleted(client):
    """The page says what such a row showed: it cannot be edited, and still
    be asked about when a colleague rewrote it."""
    product = ProductFactory(num_images=0, num_reviews=0)
    row = _highlight(product)
    with patch.object(
        ProductHighlightInline, "has_change_permission", return_value=False
    ):
        page = open_page(client, product)
        at = row_of(page, "highlights", row.pk)
        saved = client.post(page_of(product), {**page, f"{at}-DELETE": "on"})

    assert saved.status_code == 302
    assert not product.highlights.exists()


def test_a_deletion_marked_in_a_section_that_went(client):
    product = ProductFactory(num_images=0, num_reviews=0)
    row = _highlight(product)
    page = open_page(client, product)
    at = row_of(page, "highlights", row.pk)

    with _gone(product, ProductHighlightInline):
        refused = client.post(page_of(product), {**page, f"{at}-DELETE": "on"})

    [refusal] = _refusals(refused)
    assert "Delete: Yes" in refusal
    assert product.highlights.exists()


def test_a_refusal_names_only_what_the_person_may_see(client, commented):
    post, comment = commented
    other = UserAccountFactory(first_name="Eleni", last_name="Papadaki")
    page = open_page(client, post)
    typed = {f"{row_of(page, 'comments', comment.pk)}-user": str(other.pk)}
    comment.delete()
    _comments(on=False)

    seen = save_page(client, post, page, **typed)
    with _without("user.view_useraccount", "user.change_useraccount"):
        hidden = save_page(client, post, page, **typed)

    section = {"section": "Blog Comments"}
    assert _refusals(seen) == [
        SECTION_GONE % {**section, "entered": f"User: {other}"}
    ]
    assert _refusals(hidden) == [
        SECTION_GONE % {**section, "entered": f"User: {other.pk}"}
    ]


def test_a_box_on_the_page_names_only_what_the_person_may_see(client):
    first, mine, theirs = ProductCategoryFactory.create_batch(3)
    product = ProductFactory(category=first, num_images=0, num_reviews=0)
    page = open_page(client, product)
    Product.objects.filter(pk=product.pk).update(category=theirs)

    with _without(
        "product.view_productcategory", "product.change_productcategory"
    ):
        refused = save_page(client, product, page, category=str(mine.pk))

    assert refused.status_code == 200
    assert refused.context["adminform"].form.errors["category"] == [
        MOVED % {"typed": mine.pk, "now": theirs.pk}
    ]


def test_nothing_is_read_of_a_section_the_person_may_not_change(
    client, commented
):
    post, comment = commented
    page = open_page(client, post)
    at = row_of(page, "comments", comment.pk)
    comment.delete()
    _comments(on=False)

    with _without("blog.change_blogcomment"):
        saved = save_page(client, post, page, **{f"{at}-approved": "on"})

    assert saved.status_code == 302


def test_a_new_row_in_a_section_of_the_product(client):
    """The product's own ``get_form`` takes part like any other."""
    product = ProductFactory(num_images=0, num_reviews=0)
    page = open_page(client, product)
    typed = {
        **page,
        "highlights-TOTAL_FORMS": "1",
        "highlights-0-text": "Made in Greece",
        "highlights-0-sort_order": "0",
    }

    with _gone(product, ProductHighlightInline):
        refused = client.post(page_of(product), typed)
        [refusal] = _refusals(refused)
        saved = client.post(page_of(product), browser_posts(refused))

    assert "Made in Greece" in refusal
    assert saved.status_code == 302
    assert not product.highlights.exists()


@pytest.mark.parametrize("beside", [False, True])
def test_a_file_chosen_in_a_section_that_went_is_named(client, beside):
    """A file chosen elsewhere on the page has a box to choose it again in."""
    category = ProductCategoryFactory()
    page = open_page(client, category)
    images = ProductCategoryImageInline.model
    typed = {
        **page,
        "images-TOTAL_FORMS": "1",
        "images-0-image_type": images._meta.get_field("image_type").default,
        "images-0-active": "on",
        "images-0-image": SimpleUploadedFile("summer.png", b"a photo"),
    }
    if beside:
        typed["elsewhere"] = SimpleUploadedFile("other.png", b"a photo")

    with _gone(category, ProductCategoryImageInline):
        refused = client.post(page_of(category), typed)

    refusal, *rest = _refusals(refused)
    assert "Image: summer.png" in refusal
    assert rest == ([str(FILES_AGAIN)] if beside else [])


def test_long_entries_are_one_message_to_copy_from(client):
    post = BlogPostFactory()
    page = open_page(client, post)
    explanation = "Because <b>it is</b> so. " * 80
    typed = {
        **page,
        "quiz_questions-TOTAL_FORMS": "1",
        "quiz_questions-0-question": "Which one?",
        "quiz_questions-0-option_1": "This",
        "quiz_questions-0-option_2": "That",
        "quiz_questions-0-correct_option": "2",
        "quiz_questions-0-explanation": explanation,
    }

    with _gone(post, BlogQuizQuestionInline):
        refused = client.post(page_of(post), typed)

    [refusal] = _refusals(refused)
    assert refusal.startswith(SECTION_GONE_TO_COPY % {"section": "Quiz"})
    for words in ("Which one?", "This", "That", explanation.strip()):
        assert f": {escape(words)}" in refusal
    assert "<b>" not in refusal
    assert refusal in refused.content.decode()
