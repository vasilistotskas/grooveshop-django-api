"""How the admin saves a product while the shop goes on selling.

The change page and the history's "revert" page are the two forms that save a
whole product row, from a page that was opened earlier. Both save through
here.
"""

from __future__ import annotations

from django.core.exceptions import PermissionDenied
from simple_history.admin import SimpleHistoryAdmin

from admin.mixins import RowLockedOnSaveAdmin
from order.enum.stock_log_reason import StockLogReason
from order.inventory.stock import StockManager
from product.models.product import Product
from product.news import stock_moves_first

#: Columns that visits and tasks move, and no form holds. The revert page
#: saves the version of then, with their values of then: a view count that
#: goes back, a low-stock alert that is sent a second time. The price columns
#: (``PRICING_DERIVED_FIELDS``, ``OFF_SALE_FIELDS``) need no care here:
#: ``Product.save`` works them out from the row as it is.
MOVED_BY_THE_SHOP = ("view_count", "click_score", "low_stock_alert_sent")


class ProductSavingMixin(RowLockedOnSaveAdmin, SimpleHistoryAdmin):
    def history_form_view(
        self, request, object_id, version_id, extra_context=None
    ):
        """The "revert" page. It gives a product its texts and settings of
        then, not the stock, which is counted now (``ProductForm``). Saving it
        asks for the change permission, as its button does."""
        if request.method != "POST":
            return super().history_form_view(
                request, object_id, version_id, extra_context
            )
        if self.revert_disabled(request):
            raise PermissionDenied
        with self.row_locked(object_id):
            return super().history_form_view(
                request, object_id, version_id, extra_context
            )

    def save_model(self, request, obj, form, change):
        """The stock goes through ``StockManager``, which writes its one log
        row; the rest is saved over the row as it is now."""
        stored = Product._base_manager.filter(pk=obj.pk).first()
        if stored is None:
            super().save_model(request, obj, form, change)
            return
        for name in MOVED_BY_THE_SHOP:
            setattr(obj, name, getattr(stored, name))
        stock, obj.stock = obj.stock, stored.stock

        def move_stock() -> None:
            StockManager.set_stock(
                obj.pk,
                stock,
                reason_code=StockLogReason.MANUAL_ADJUSTMENT,
                performed_by=request.user,
            )
            obj.stock = stock

        stock_first = stock_moves_first(
            obj, was_on_sale=stored.is_purchasable, stock=stock
        )
        if stock_first:
            move_stock()
        super().save_model(request, obj, form, change)
        if not stock_first:
            move_stock()
