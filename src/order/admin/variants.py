from order.enum.withdrawal import OrderWithdrawalStatus
from order.models.history import OrderHistory, OrderItemHistory
from order.models.invoice import MyDataStatus

# ── Local (single-app) TextChoices variant maps ────────────────────────
# ``OrderHistoryChangeType``/``OrderItemHistoryChangeType``/
# ``MyDataStatus`` only exist in this app, so their colour maps live
# here rather than in the shared ``admin.displays`` vocabulary.

ORDER_HISTORY_CHANGE_TYPE_VARIANT: dict[str, str] = {
    OrderHistory.OrderHistoryChangeType.STATUS: "info",
    OrderHistory.OrderHistoryChangeType.PAYMENT: "success",
    OrderHistory.OrderHistoryChangeType.SHIPPING: "primary",
    OrderHistory.OrderHistoryChangeType.CUSTOMER: "warning",
    OrderHistory.OrderHistoryChangeType.ITEMS: "danger",
    OrderHistory.OrderHistoryChangeType.ADDRESS: "warning",
    OrderHistory.OrderHistoryChangeType.NOTE: "default",
    OrderHistory.OrderHistoryChangeType.REFUND: "default",
    OrderHistory.OrderHistoryChangeType.CHARGEBACK: "danger",
}

ORDER_ITEM_HISTORY_CHANGE_TYPE_VARIANT: dict[str, str] = {
    OrderItemHistory.OrderItemHistoryChangeType.QUANTITY: "info",
    OrderItemHistory.OrderItemHistoryChangeType.PRICE: "success",
    OrderItemHistory.OrderItemHistoryChangeType.REFUND: "danger",
    OrderItemHistory.OrderItemHistoryChangeType.OTHER: "default",
}

MYDATA_STATUS_VARIANT: dict[str, str] = {
    MyDataStatus.NOT_SENT: "default",
    MyDataStatus.PENDING: "info",
    MyDataStatus.SUBMITTED: "primary",
    MyDataStatus.CONFIRMED: "success",
    MyDataStatus.REJECTED: "danger",
    MyDataStatus.CANCELED: "warning",
}

WITHDRAWAL_STATUS_VARIANT: dict[str, str] = {
    OrderWithdrawalStatus.SUBMITTED: "warning",
    OrderWithdrawalStatus.ACCEPTED: "info",
    OrderWithdrawalStatus.REJECTED: "danger",
    OrderWithdrawalStatus.REFUNDED: "success",
}
