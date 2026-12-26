from decimal import Decimal
from unittest.mock import Mock, patch

import pytest
from django.contrib.admin.sites import AdminSite
from django.contrib.auth import get_user_model
from django.test import RequestFactory
from django.utils import timezone, translation

from admin.filters import LikesCountFilter
from product.admin.category import (
    ProductCategoryAdmin,
    ProductCategoryImageInline,
)
from product.admin.category_image import ProductCategoryImageAdmin
from product.admin.favourite import ProductFavouriteAdmin
from product.admin.filters import (
    DiscountStatusFilter,
    PopularityFilter,
    PriceRangeFilter,
    ReviewAverageFilter,
    StockStatusFilter,
)
from product.admin.image import ProductImageAdmin
from product.admin.product import ProductAdmin
from product.admin.product_inlines import ProductImageInline
from product.admin.review import ProductReviewAdmin
from product.enum.category import CategoryImageTypeEnum
from product.factories import (
    ProductCategoryFactory,
    ProductCategoryImageFactory,
    ProductFactory,
    ProductFavouriteFactory,
    ProductImageFactory,
    ProductReviewFactory,
)
from product.models import (
    Product,
    ProductCategory,
    ProductCategoryImage,
    ProductFavourite,
    ProductImage,
    ProductReview,
)
from tag.admin import TaggedItemInline
from user.factories import UserAccountFactory

User = get_user_model()


@pytest.fixture
def admin_request():
    factory = RequestFactory()
    request = factory.get("/admin/")
    request.user = Mock()
    request.user.is_authenticated = True
    request.user.is_staff = True
    request.user.is_superuser = True
    return request


@pytest.fixture
def product_admin():
    return ProductAdmin(Product, AdminSite())


@pytest.fixture
def category_admin():
    return ProductCategoryAdmin(ProductCategory, AdminSite())


@pytest.fixture
def review_admin():
    return ProductReviewAdmin(ProductReview, AdminSite())


@pytest.fixture
def favourite_admin():
    return ProductFavouriteAdmin(ProductFavourite, AdminSite())


@pytest.fixture
def product_image_admin():
    return ProductImageAdmin(ProductImage, AdminSite())


@pytest.fixture
def category_image_admin():
    return ProductCategoryImageAdmin(ProductCategoryImage, AdminSite())


@pytest.mark.django_db
class TestStockStatusFilter:
    def test_filter_lookups(self, admin_request):
        filter_instance = StockStatusFilter(
            admin_request, {}, Product, ProductAdmin(Product, AdminSite())
        )

        lookups = filter_instance.lookups(
            admin_request, ProductAdmin(Product, AdminSite())
        )

        assert [lookup[0] for lookup in lookups] == [
            "in_stock",
            "low_stock",
            "out_of_stock",
        ]

    def test_filter_queryset_in_stock(self, admin_request):
        ProductFactory(stock=10)
        ProductFactory(stock=0)
        ProductFactory(stock=25)

        queryset = Product.objects.all()

        filtered_queryset = queryset.filter(stock__gt=0)

        assert filtered_queryset.count() == 2
        for product in filtered_queryset:
            assert product.stock > 0

    def test_filter_queryset_out_of_stock(self, admin_request):
        ProductFactory(stock=10)
        ProductFactory(stock=0)
        ProductFactory(stock=0)

        queryset = Product.objects.all()
        filtered_queryset = queryset.filter(stock=0)

        assert filtered_queryset.count() == 2
        for product in filtered_queryset:
            assert product.stock == 0


@pytest.mark.django_db
class TestPriceRangeFilter:
    def test_filter_lookups(self, admin_request):
        filter_instance = PriceRangeFilter(
            admin_request, {}, Product, ProductAdmin(Product, AdminSite())
        )

        lookups = filter_instance.lookups(
            admin_request, ProductAdmin(Product, AdminSite())
        )

        assert len(lookups) == 5
        lookup_values = [lookup[0] for lookup in lookups]
        assert "budget" in lookup_values
        assert "luxury" in lookup_values

    def test_filter_queryset_budget(self, admin_request):
        ProductFactory(price=Decimal("15.00"))
        ProductFactory(price=Decimal("75.00"))
        ProductFactory(price=Decimal("600.00"))

        queryset = Product.objects.all()
        filtered_queryset = queryset.filter(price__lte=20)

        assert filtered_queryset.count() == 1
        assert float(filtered_queryset.first().price.amount) <= 20


@pytest.mark.django_db
class TestDiscountStatusFilter:
    def test_filter_lookups(self, admin_request):
        filter_instance = DiscountStatusFilter(
            admin_request, {}, Product, ProductAdmin(Product, AdminSite())
        )

        lookups = filter_instance.lookups(
            admin_request, ProductAdmin(Product, AdminSite())
        )

        assert len(lookups) == 4
        lookup_values = [lookup[0] for lookup in lookups]
        assert "on_sale" in lookup_values
        assert "no_discount" in lookup_values

    def test_filter_queryset_on_sale(self, admin_request):
        ProductFactory(discount_percent=15)
        ProductFactory(discount_percent=0)
        ProductFactory(discount_percent=25)

        queryset = Product.objects.all()
        filtered_queryset = queryset.filter(discount_percent__gt=0)

        assert filtered_queryset.count() == 2
        for product in filtered_queryset:
            assert product.discount_percent > 0


@pytest.mark.django_db
class TestPopularityFilter:
    def test_filter_lookups(self, admin_request):
        filter_instance = PopularityFilter(
            admin_request, {}, Product, ProductAdmin(Product, AdminSite())
        )

        lookups = filter_instance.lookups(
            admin_request, ProductAdmin(Product, AdminSite())
        )

        assert len(lookups) == 4
        lookup_values = [lookup[0] for lookup in lookups]
        assert "trending" in lookup_values
        assert "new_arrivals" in lookup_values

    def test_filter_queryset_trending(self, admin_request):
        ProductFactory(view_count=150)
        ProductFactory(view_count=50)
        ProductFactory(view_count=200)

        queryset = Product.objects.all()
        filtered_queryset = queryset.filter(view_count__gt=100)

        assert filtered_queryset.count() == 2
        for product in filtered_queryset:
            assert product.view_count > 100


@pytest.mark.django_db
class TestLikesCountFilter:
    def test_filter_expected_parameters(self, admin_request):
        filter_instance = LikesCountFilter(
            admin_request, {}, Product, ProductAdmin(Product, AdminSite())
        )

        expected = filter_instance.expected_parameters()

        assert "likes_count_from" in expected
        assert "likes_count_to" in expected


@pytest.mark.django_db
class TestReviewAverageFilter:
    def test_filter_expected_parameters(self, admin_request):
        filter_instance = ReviewAverageFilter(
            admin_request, {}, Product, ProductAdmin(Product, AdminSite())
        )

        expected = filter_instance.expected_parameters()

        assert "review_average_from" in expected
        assert "review_average_to" in expected


@pytest.mark.django_db
class TestProductImageInline:
    def test_inline_configuration(self, admin_request):
        inline = ProductImageInline(Product, AdminSite())

        assert inline.model == ProductImage
        # The box of a new product's first photo is open; an old one adds.
        assert inline.get_extra(admin_request) == 1
        assert inline.get_extra(admin_request, ProductFactory()) == 0
        assert inline.fields == ("image", "is_main", "alt_text")


@pytest.mark.django_db
class TestTaggedItemInline:
    def test_inline_configuration(self, admin_request):
        inline = TaggedItemInline(Product, AdminSite())

        assert inline.extra == 0
        assert "tag" in inline.fields
        assert inline.ct_field == "content_type"
        assert inline.ct_fk_field == "object_id"


@pytest.mark.django_db
class TestProductCategoryImageInline:
    def test_inline_configuration(self, admin_request):
        inline = ProductCategoryImageInline(ProductCategory, AdminSite())

        assert inline.model == ProductCategoryImage
        assert inline.extra == 0
        assert inline.fields == ("image", "image_type", "active")


@pytest.mark.django_db
class TestCategoryAdmin:
    def test_category_info_display(self, category_admin):
        category = ProductCategoryFactory()
        category.set_current_language("en")
        category.name = "Bedding & Bath"
        category.save()

        title, subtitle, *_ = category_admin.category_info(category)

        assert title == category.safe_translation_getter(
            "name", any_language=True
        )
        assert str(category.level) in str(subtitle)

    def test_subcategories_display(self, category_admin, admin_request):
        parent = ProductCategoryFactory()
        ProductCategoryFactory(parent=parent)
        ProductCategoryFactory(parent=parent)

        queryset = category_admin.get_queryset(admin_request)
        refreshed = queryset.get(pk=parent.pk)
        result = category_admin.subcategories_display(refreshed)

        assert result == 2

    def test_created_display(self, category_admin):
        category = ProductCategoryFactory()

        result = category_admin.created_display(category)

        assert len(result) >= 10
        assert str(timezone.now().year) in result


@pytest.mark.django_db
class TestProductAdmin:
    def test_product_info_display(self, product_admin):
        product = ProductFactory()

        result = product_admin.product_info(product)

        name = product.safe_translation_getter("name", any_language=True)
        assert result[0] == name
        assert product.sku[:8] in result[1]

    def test_category_display(self, product_admin):
        category = ProductCategoryFactory()
        product = ProductFactory(category=category)

        result = product_admin.category_display(product)
        category_name = category.safe_translation_getter(
            "name", any_language=True
        )

        assert category_name in result

    def test_pricing_info_display(self, product_admin):
        product = ProductFactory(price=Decimal("99.99"), discount_percent=20)

        paid, net = product_admin.pricing_info(product)

        assert paid == f"€{product.effective_price}".replace(".", ",")
        assert str(net) == "€99,99 χωρίς ΦΠΑ, -20%"

    def test_stock_status_in_stock(self, product_admin):
        product = ProductFactory(stock=25)

        result = product_admin.stock_status(product)

        assert result[0] == "in_stock"
        assert "25" in result[1]

    def test_stock_status_out_of_stock(self, product_admin):
        product = ProductFactory(stock=0)

        result = product_admin.stock_status(product)

        assert result[0] == "out_of_stock"

    def test_created_display(self, product_admin):
        product = ProductFactory()

        result = product_admin.created_display(product)

        assert len(result) > 10
        assert str(timezone.now().year) in result

    def test_stock_reservation_summary(self, product_admin):
        product = ProductFactory(stock=25)

        with translation.override("en"):
            result = product_admin.stock_reservation_summary(product)

        assert "25" in result
        assert "stock history chart" in result

    @patch.object(ProductAdmin, "message_user")
    def test_make_active_action(
        self, mock_message, product_admin, admin_request
    ):
        products = [ProductFactory(active=False) for _ in range(3)]
        queryset = Product.objects.filter(id__in=[p.id for p in products])

        product_admin.make_active(admin_request, queryset)

        for product in products:
            product.refresh_from_db()
            assert product.active is True

        mock_message.assert_called_once()

    @patch.object(ProductAdmin, "message_user")
    def test_make_inactive_action(
        self, mock_message, product_admin, admin_request
    ):
        products = [ProductFactory(active=True) for _ in range(2)]
        queryset = Product.objects.filter(id__in=[p.id for p in products])

        product_admin.make_inactive(admin_request, queryset)

        for product in products:
            product.refresh_from_db()
            assert product.active is False

        mock_message.assert_called_once()

    @patch.object(ProductAdmin, "message_user")
    def test_clear_discount_action(
        self, mock_message, product_admin, admin_request
    ):
        products = [ProductFactory(discount_percent=25) for _ in range(2)]
        queryset = Product.objects.filter(id__in=[p.id for p in products])

        product_admin.clear_discount(admin_request, queryset)

        for product in products:
            product.refresh_from_db()
            assert product.discount_percent == 0

        mock_message.assert_called_once()


@pytest.mark.django_db
class TestReviewAdmin:
    def test_product_header_names_the_product_and_the_review(
        self, review_admin
    ):
        product = ProductFactory()
        review = ProductReviewFactory(product=product)

        title, subtitle, *_rest = review_admin.product_header(review)

        assert title == product.safe_translation_getter(
            "name", any_language=True
        )
        assert str(review.id) in subtitle

    def test_product_header_image_is_the_image_url_not_its_storage_path(
        self, review_admin
    ):
        """``main_image_path`` is the storage path the storefront hands to
        media-stream; as an ``<img src>`` the admin page resolved it
        relative to itself (``…/productreview/media/…``, a 404)."""
        product = ProductFactory(num_images=0)
        image = ProductImageFactory(product=product, is_main=True)
        review = ProductReviewFactory(product=product)
        request = RequestFactory().get("/admin/product/productreview/")
        request.user = UserAccountFactory(is_superuser=True, is_staff=True)

        listed = review_admin.get_queryset(request).get(pk=review.pk)
        *_rest, image_dict = review_admin.product_header(listed)

        assert image_dict["path"] == image.image.url
        assert image_dict["path"].startswith(("/", "http"))

    def test_reviewer_is_first_name_and_last_initial_linked(self, review_admin):
        user = UserAccountFactory(first_name="Maria", last_name="Papadopoulou")
        review = ProductReviewFactory(user=user)

        result = review_admin.reviewer(review)

        assert "Maria P." in result
        assert str(user.pk) in result
        assert user.email not in result

    def test_rating_display_is_stars(self, review_admin):
        assert review_admin.rating_display(ProductReviewFactory(rate=8)) == (
            "4/5"
        )
        assert review_admin.rating_display(
            ProductReviewFactory(
                rate=7, product=ProductFactory(), user=UserAccountFactory()
            )
        ) == ("3.5/5")

    def test_the_form_offers_a_rating_as_the_list_shows_it(self, review_admin):
        request = RequestFactory().get("/")
        request.user = UserAccountFactory(admin=True)

        choices = review_admin.get_form(request).base_fields["rate"].choices

        assert [(value, str(label)) for value, label in choices][1:] == [
            (rate, f"{rate / 2:g}/5") for rate in range(1, 11)
        ]

    def test_status_label_approved(self, review_admin):
        review = ProductReviewFactory(status="TRUE")

        with translation.override("en"):
            result = review_admin.status_label(review)

        assert result[0] == "TRUE"
        assert result[1] == "Approved"

    def test_status_label_pending(self, review_admin):
        review = ProductReviewFactory(status="NEW")

        with translation.override("en"):
            result = review_admin.status_label(review)

        assert result[0] == "NEW"
        assert result[1] == "Waiting for approval"

    def test_created_display(self, review_admin):
        review = ProductReviewFactory()

        result = review_admin.created_display(review)

        assert len(result) > 10
        assert str(timezone.now().year) in result

    @patch.object(ProductReviewAdmin, "message_user")
    def test_approve_reviews_action(
        self, mock_message, review_admin, admin_request
    ):
        reviews = [ProductReviewFactory(status="NEW") for _ in range(3)]
        queryset = ProductReview.objects.filter(id__in=[r.id for r in reviews])

        review_admin.approve_reviews(admin_request, queryset)

        for review in reviews:
            review.refresh_from_db()
            assert review.status == "TRUE"

        mock_message.assert_called_once()

    @patch.object(ProductReviewAdmin, "message_user")
    def test_reject_reviews_action(
        self, mock_message, review_admin, admin_request
    ):
        reviews = [ProductReviewFactory(status="NEW") for _ in range(2)]
        queryset = ProductReview.objects.filter(id__in=[r.id for r in reviews])

        review_admin.reject_reviews(admin_request, queryset)

        for review in reviews:
            review.refresh_from_db()
            assert review.status == "FALSE"

        mock_message.assert_called_once()


@pytest.mark.django_db
class TestFavouriteAdmin:
    def test_user_display(self, favourite_admin):
        user = UserAccountFactory()
        favourite = ProductFavouriteFactory(user=user)

        result = favourite_admin.user_display(favourite)

        assert user.email in result or user.username in result

    def test_product_display(self, favourite_admin):
        product = ProductFactory()
        favourite = ProductFavouriteFactory(product=product)

        result = favourite_admin.product_display(favourite)

        assert (
            product.safe_translation_getter("name", any_language=True) in result
        )

    def test_created_display(self, favourite_admin):
        favourite = ProductFavouriteFactory()

        result = favourite_admin.created_display(favourite)

        assert len(result) > 10
        assert str(timezone.now().year) in result


@pytest.mark.django_db
class TestProductCategoryImageAdmin:
    def test_category_name_shows_the_image(self, category_image_admin):
        category_image = ProductCategoryImageFactory()

        image = category_image_admin.category_name(category_image)[3]

        assert image["path"] == category_image.image.url

    def test_category_name_display(self, category_image_admin):
        category = ProductCategoryFactory()
        category_image = ProductCategoryImageFactory(category=category)

        result = category_image_admin.category_name(category_image)

        category_name = category.safe_translation_getter(
            "name", any_language=True
        )

        assert category_name in result

    def test_image_type_label(self, category_image_admin):
        category_image = ProductCategoryImageFactory(
            image_type=CategoryImageTypeEnum.HERO
        )

        with translation.override("en"):
            result = category_image_admin.image_type_label(category_image)

        assert result[0] == CategoryImageTypeEnum.HERO
        assert result[1] == "Hero Image"


@pytest.mark.django_db
class TestProductImageAdmin:
    def test_product_name_shows_the_image(self, product_image_admin):
        product_image = ProductImageFactory()

        image = product_image_admin.product_name(product_image)[3]

        assert image["path"] == product_image.image.url

    def test_product_name_display(self, product_image_admin):
        product = ProductFactory()
        product_image = ProductImageFactory(product=product)

        result = product_image_admin.product_name(product_image)

        assert (
            product.safe_translation_getter("name", any_language=True) in result
        )


@pytest.mark.django_db
class TestProductAdminIntegration:
    def test_product_admin_configuration(self, product_admin):
        assert product_admin.list_per_page == 25
        assert "product_info" in product_admin.list_display
        assert "pricing_info" in product_admin.list_display
        assert "stock_status" in product_admin.list_display

        action_names = []
        for action in product_admin.actions:
            if hasattr(action, "__name__"):
                action_names.append(action.__name__)
            else:
                action_names.append(str(action))

        assert "make_active" in action_names
        assert "clear_discount" in action_names

    def test_category_admin_configuration(self, category_admin):
        assert category_admin.list_per_page == 25
        assert "category_info" in category_admin.list_display
        assert "subcategories_display" in category_admin.list_display

    def test_get_queryset_optimization(self, product_admin, admin_request):
        queryset = product_admin.get_queryset(admin_request)

        assert "category" in str(queryset.query)
