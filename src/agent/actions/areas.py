"""The actions on offer: every area's, in one explicit tuple.

An area adds its module's ``ACTIONS`` here with its first write or read.
Kept out of ``registry`` because an area imports ``Action`` from it.
"""

from __future__ import annotations

from agent.actions import (
    blog,
    blog_reads,
    catalog_products,
    catalog_reads,
    catalog_taxonomy,
    order_reads,
    orders,
    promotion_reads,
    promotions,
    reviews,
)
from agent.actions.registry import Registry

REGISTRY = Registry(
    (
        *blog.ACTIONS,
        *blog_reads.ACTIONS,
        *catalog_products.ACTIONS,
        *catalog_reads.ACTIONS,
        *catalog_taxonomy.ACTIONS,
        *order_reads.ACTIONS,
        *orders.ACTIONS,
        *promotion_reads.ACTIONS,
        *promotions.ACTIONS,
        *reviews.ACTIONS,
    )
)
