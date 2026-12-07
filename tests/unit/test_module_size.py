"""No module is longer than about 1,000 lines without a reason.

A module that long holds more than one concern: people and agents read
it in pieces, edit one part without seeing the rest, and patch the wrong
name. So a module of ``src/``, ``tests/`` or ``tests_mt/`` over
``MAX_LINES`` is split by responsibility (django#976; a test module
follows the module it tests), or it says in its docstring why it is one
unit, in a paragraph that starts ``One unit:`` (a data catalogue, one
model, one list of settings). Migrations are generated, never written by
hand, so they are not measured.

``_WAITING`` lists the modules over the limit on the day this test was
written, each waiting for its #976 split. It only shrinks: the PR that
splits a module, or gives it its ``One unit:`` paragraph, deletes its
line, and an entry that no longer applies fails until it is deleted.
Never add one.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
ROOTS = ("src", "tests", "tests_mt")
MAX_LINES = 1000
ONE_UNIT = "One unit:"

_WAITING = frozenset(
    {
        "src/admin/dashboard/store/widgets.py",
        "src/builder/services.py",
        "src/cart/views/cart.py",
        "src/devtools/demo_account.py",
        "src/devtools/demo_blog.py",
        "src/devtools/demo_catalogue.py",
        "src/devtools/demo_store.py",
        "src/devtools/management/commands/seed_all.py",
        "src/order/accounting/credit_allocation.py",
        "src/order/accounting/invoicing.py",
        "src/order/accounting/mydata/service.py",
        "src/order/admin/order.py",
        "src/order/checkout/quote.py",
        "src/order/checkout/service.py",
        "src/order/emails.py",
        "src/order/inventory/stock.py",
        "src/order/lifecycle/service.py",
        "src/order/models/order.py",
        "src/order/payments/payment.py",
        "src/order/payments/payment_ledger.py",
        "src/order/refunds/service.py",
        "src/order/serializers/order.py",
        "src/order/tasks/fiscal.py",
        "src/order/views/order.py",
        "src/order/webhooks/stripe.py",
        "src/order/webhooks/viva.py",
        "src/product/models/product.py",
        "src/settings/store_settings.py",
        "src/shipping/services.py",
        "src/shipping_acs/admin.py",
        "src/shipping_acs/carrier.py",
        "src/shipping_acs/services.py",
        "src/shipping_acs/tasks.py",
        "src/shipping_boxnow/services.py",
        "src/tenant/admin.py",
        "src/tenant/models/tenant.py",
        "src/user/admin.py",
        "tests/integration/admin/test_action_permissions.py",
        "tests/integration/builder/test_agent_writes.py",
        "tests/integration/order/test_checkout_quote.py",
        "tests/integration/order/test_credit_allocation.py",
        "tests/integration/order/test_credit_invariants.py",
        "tests/integration/order/test_mydata_lifecycle.py",
        "tests/integration/order/test_receipt_with_movement.py",
        "tests/integration/order/test_refund_by_lines.py",
        "tests/integration/order/test_stock_manager.py",
        "tests/integration/order/test_viva_webhook_verification.py",
        "tests/unit/builder/test_block_upgrades.py",
        "tests/unit/builder/test_validation.py",
        "tests/unit/core/test_patch_targets_reach_their_consumers.py",
        "tests/unit/devtools/test_demo_account.py",
        "tests/unit/devtools/test_demo_store.py",
        "tests/unit/shipping_acs/test_service.py",
        "tests/unit/shipping_acs/test_voucher_hold.py",
        "tests/unit/shipping_acs/test_voucher_request_unknown.py",
        "tests/unit/shipping_boxnow/test_orphan_parcel.py",
        "tests/unit/shipping_boxnow/test_service.py",
    }
)


def _modules() -> list[Path]:
    return sorted(
        path
        for root in ROOTS
        for path in (REPO_ROOT / root).rglob("*.py")
        if "migrations" not in path.relative_to(REPO_ROOT).parts
    )


def _lines(path: Path) -> int:
    return len(path.read_text(encoding="utf-8").splitlines())


def _says_one_unit(path: Path) -> bool:
    docstring = ast.get_docstring(ast.parse(path.read_text(encoding="utf-8")))
    return any(
        paragraph.lstrip().startswith(ONE_UNIT)
        for paragraph in re.split(r"\n\s*\n", docstring or "")
    )


def _over_the_limit() -> set[str]:
    return {
        path.relative_to(REPO_ROOT).as_posix()
        for path in _modules()
        if _lines(path) > MAX_LINES and not _says_one_unit(path)
    }


def test_no_module_is_over_the_limit_without_a_reason():
    unexplained = sorted(_over_the_limit() - _WAITING)
    assert not unexplained, (
        f"Over {MAX_LINES} lines: split it by responsibility, or say why it "
        f"is one unit in a docstring paragraph starting {ONE_UNIT!r}: "
        f"{unexplained}"
    )


def test_the_waiting_list_only_holds_modules_still_waiting():
    settled = sorted(_WAITING - _over_the_limit())
    assert not settled, (
        f"No longer over the limit, or now explained: delete from _WAITING: "
        f"{settled}"
    )
