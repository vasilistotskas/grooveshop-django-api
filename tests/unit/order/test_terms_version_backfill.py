"""Migration 0135 fills ``Order.terms_version`` from the acceptance rows.

The orders placed before the field existed hold their acceptance rows and
no pointer; the confirmation reads the pointer alone from this release on.
Runs the migration's own function against the current models, which hold
every field it reads.
"""

from __future__ import annotations

import importlib

import pytest
from django.apps import apps

from order.checkout.legal_acceptance import OrderLegalAcceptanceService
from order.factories.order import OrderFactory
from order.models import Order
from page_config.models import LegalDocumentVersion
from tests.utils.legal import checkout_acceptance

pytestmark = pytest.mark.django_db

_migration = importlib.import_module(
    "order.migrations.0135_order_terms_version_backfill"
)


def _placed_before_the_pointer(*languages: str, language_code: str) -> Order:
    """An order placed (and resumed) in *languages*, as the release before
    the pointer left it: its acceptance rows, and no pointer."""
    order = OrderFactory(num_order_items=0)
    for language in languages:
        OrderLegalAcceptanceService.record(order, checkout_acceptance(language))
    Order.objects.filter(pk=order.pk).update(
        terms_version=None, language_code=language_code
    )
    return Order.objects.get(pk=order.pk)


def _terms(language: str) -> LegalDocumentVersion:
    return LegalDocumentVersion.objects.get(
        page__slug="terms", language_code=language
    )


def _filled(order: Order) -> LegalDocumentVersion | None:
    _migration.fill_terms_version(apps, None)
    order.refresh_from_db()
    return order.terms_version


def test_an_order_takes_its_terms_row():
    order = _placed_before_the_pointer("en", language_code="en")

    assert _filled(order) == _terms("en")


def test_the_row_in_the_orders_language_wins_over_a_later_one():
    """English, Greek, then English again: the Greek row is the latest by
    time, the order's language is that of its last placement."""
    order = _placed_before_the_pointer("en", "el", "en", language_code="en")

    assert _filled(order) == _terms("en")


def test_an_order_whose_language_matches_no_row_takes_its_latest():
    order = _placed_before_the_pointer("el", "en", language_code="de")

    assert _filled(order) == _terms("en")


def test_an_order_without_rows_keeps_no_pointer():
    order = OrderFactory(num_order_items=0)

    assert _filled(order) is None


def test_an_order_with_a_pointer_keeps_it():
    order = OrderFactory(num_order_items=0)
    OrderLegalAcceptanceService.record(order, checkout_acceptance("el"))
    OrderLegalAcceptanceService.record(order, checkout_acceptance("en"))
    Order.objects.filter(pk=order.pk).update(terms_version=_terms("el"))

    assert _filled(order) == _terms("el")
