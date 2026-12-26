"""Order tasks, one module per seam.

Celery's autodiscovery imports ``order.tasks`` and nothing under it, so this
package imports its modules for their ``@celery_app.task`` side effect: a
worker, beat and the task-name lock all see every task. A task module added
here is added to this import. Callers import a task from its own module
(``order.tasks.credit_receipts``, ``order.tasks.email``, ``order.tasks.mydata``,
``order.tasks.periodic``, ``order.tasks.receipts``, ``order.tasks.returns``,
``order.tasks.shipping_email``, ``order.tasks.withdrawal``), never from the package.
"""

from order.tasks import (
    credit_receipts,
    email,
    mydata,
    periodic,
    receipts,
    returns,
    shipping_email,
    withdrawal,
)

__all__ = (
    "credit_receipts",
    "email",
    "mydata",
    "periodic",
    "receipts",
    "returns",
    "shipping_email",
    "withdrawal",
)
