"""A store with one product, a clock and its offers: what the tables of
``docs/offered-prices.md`` are told with."""

from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from unittest.mock import patch

from product.factories import ProductFactory
from product.factories.category import ProductCategoryFactory
from product.models import ProductCategory
from product.models.product import Product
from product.pricing import service
from product.tasks import reevaluate_price_episodes
from promotion import offer_sync
from promotion.enum import BenefitType, PromotionTrigger, TargetScope
from promotion.factories.promotion import (
    PromotionCodeFactory,
    PromotionFactory,
)
from promotion.models import Promotion, PromotionCode
from vat.models import Vat

OPENED = datetime(2026, 3, 1, 10, 0, tzinfo=UTC)


class Shop:
    """One product at 12.40, and a clock."""

    DAY = timedelta(days=1)

    def __init__(self) -> None:
        self.now = OPENED
        self.parent = ProductCategoryFactory()
        self.category = ProductCategoryFactory(parent=self.parent)
        self.vat = Vat.objects.get_or_create(value=Decimal(24))[0]
        # The seeded one is as old as the test database, by the real clock.
        Vat.objects.update(updated_at=self.now)
        self.vat.refresh_from_db()
        self.pk = 0
        self.has_promotions = True

    def opens(self) -> None:
        self.pk = self.makes().pk

    def makes(self, **fields: Any) -> Product:
        return ProductFactory(
            **{
                "active": True,
                "category": self.category,
                "vat": self.vat,
                "price": Decimal("10.00"),
                "discount_percent": Decimal(0),
                "stock": 5,
                "num_images": 0,
                "num_reviews": 0,
                **fields,
            }
        )

    @property
    def product(self) -> Product:
        return Product._base_manager.get(pk=self.pk)

    def days(self, count: int) -> None:
        """Days pass, with the sweep of the windows and the nightly one."""
        self.now += timedelta(days=count)
        offer_sync.refresh_window_changes()
        reevaluate_price_episodes()

    def passes(self, **time: int) -> None:
        """Time passes, and no worker comes."""
        self.now += timedelta(**time)

    def save(self, **changes: Any) -> None:
        product = self.product
        for name, value in changes.items():
            setattr(product, name, value)
        product.save(update_fields=list(changes))

    def runs(
        self,
        on: str = "",
        *,
        of: Product | ProductCategory | None = None,
        without: ProductCategory | None = None,
        **fields: Any,
    ) -> Promotion:
        """An automatic promotion on the product (or another, *of*), on
        "category" (or another, *of*) or "parent", or on the whole order, switched on once its
        scope is set, as staff do in one save."""
        scope = {
            "": TargetScope.ORDER,
            "product": TargetScope.PRODUCTS,
        }.get(on, TargetScope.CATEGORIES)
        promotion = PromotionFactory(
            **{
                "trigger": PromotionTrigger.AUTOMATIC,
                "target_scope": scope,
                "benefit_type": BenefitType.PERCENTAGE,
                "is_active": False,
                **fields,
            }
        )
        if on == "product":
            promotion.products.set([of or self.product])
        elif on:
            promotion.categories.set([of or getattr(self, on)])
        if without:
            promotion.excluded_categories.set([without])
        promotion.is_active = True
        promotion.save()
        return promotion

    def percent(self, value: int, on: str = "", **fields: Any) -> Promotion:
        return self.runs(on, benefit_value=Decimal(value), **fields)

    def amount(
        self, value: int, on: str = "product", **fields: Any
    ) -> Promotion:
        return self.runs(
            on,
            benefit_type=BenefitType.FIXED_AMOUNT,
            benefit_value=Decimal(value),
            **fields,
        )

    def code(
        self,
        value: int = 20,
        on: str = "",
        code: dict[str, Any] | None = None,
        **fields: Any,
    ) -> PromotionCode:
        promotion = self.percent(
            value, on, trigger=PromotionTrigger.CODE, **fields
        )
        return PromotionCodeFactory(promotion=promotion, **(code or {}))

    def sells_at_half_for_ten_minutes(self) -> None:
        """With a code whose beginning and end are noted and which no run has
        recorded."""
        with patch.object(offer_sync, "_mark"):
            promotion = self.code(50).promotion
            self.passes(minutes=10)
            promotion.is_active = False
            promotion.save()
        self.passes(minutes=1)


@contextmanager
def a_run_ends_between_the_reads() -> Generator[None]:
    """Whoever reads what was offered and the price records of a product
    finds that a run over every product ended after the first of the two."""
    ended = False

    def then_a_run_ends(read):
        def reads(*args):
            nonlocal ended
            found = read(*args)
            if not ended:
                ended = True
                reevaluate_price_episodes()
            return found

        return reads

    with patch.multiple(
        service,
        load_offer_timeline=then_a_run_ends(service.load_offer_timeline),
        _load_histories=then_a_run_ends(service._load_histories),
    ):
        yield
    assert ended
