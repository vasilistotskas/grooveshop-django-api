"""A patch at a name's source must reach the modules that use the name.

`mock.patch("emails.send.send_email")` replaces `send_email` in the module
`emails.send`. A module that did `from emails.send import send_email` at its
top copied the name when it was imported, so the patch never reaches it:
the test calls the real function (or, under PEP 810, a `lazy from` that
first resolves inside the patch keeps the mock after the patch ends; see
`tests/utils/mock_leaks.py` and docs/testing.md, "Patching").

This test finds those patches without importing anything (no Django, no
test database), the way `test_no_impossible_import_guards.py` reads the
source: it collects every string target of `patch`, `mock.patch`,
`mocker.patch` and `monkeypatch.setattr` in `tests/` and `tests_mt/` as
`<module>.<Name>`, and every module-level `from <module> import <Name>`
(eager or `lazy`) in `src/`, and flags a target some `src/` module binds
that way. The module may be a third party's (`django.core.cache.cache`):
the copy a `from` import makes defeats a patch of Django's name as much as
a patch of ours.

`_BASELINE` is what exists today, as `(test file, target)`. It only
shrinks, as import-linter's `ignore_imports` does: fix the patch (patch the
consumer, or import the module in the consumer and call `module.name(...)`,
docs/testing.md) and delete its line. A second test fails for a line that no
longer occurs.

What this does not see: a second patch of a listed target in a file that
is already listed (the baseline is per file and target, not per call),
`patch.object(module, "name")` (the object is
resolved by the test, not by a string), a target built at run time, and a
consumer that binds the name from a re-exporting package other than the
one the test patches.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator
from pathlib import Path

from tests.utils.mock_leaks import first_party_packages

REPO_ROOT = Path(__file__).resolve().parents[3]
SRC = REPO_ROOT / "src"
TEST_ROOTS = ("tests", "tests_mt")

# BEGIN BASELINE
_BASELINE: frozenset[tuple[str, str]] = frozenset(
    {
        (
            "tests/integration/builder/test_persist_block_upgrades.py",
            "core.store_settings.store_setting",
        ),
        (
            "tests/integration/builder/test_persist_block_upgrades.py",
            "django_tenants.utils.tenant_context",
        ),
        (
            "tests/integration/cart/test_agent_token.py",
            "shipping_boxnow.client.BoxNowClient",
        ),
        (
            "tests/integration/emails/test_golden_render_domains.py",
            "django.utils.timezone.now",
        ),
        (
            "tests/integration/emails/test_golden_render_ops.py",
            "django.utils.timezone.now",
        ),
        (
            "tests/integration/emails/test_golden_render_ops.py",
            "shipping_acs.config.is_configured",
        ),
        (
            "tests/integration/emails/test_golden_render_platform.py",
            "django.urls.reverse",
        ),
        (
            "tests/integration/emails/test_ops_alerts.py",
            "shipping_acs.config.is_configured",
        ),
        (
            "tests/integration/giftcard/test_giftcard_views.py",
            "order.payments.payment.get_payment_provider",
        ),
        (
            "tests/integration/giftcard/test_giftcard_views.py",
            "tenant.membership.get_current_tenant",
        ),
        (
            "tests/integration/notification/test_notification_task_copies.py",
            "tenant.features.feature_on",
        ),
        (
            "tests/integration/order/conftest.py",
            "tenant.credentials.stripe_credentials",
        ),
        (
            "tests/integration/order/test_charge_recording.py",
            "emails.send.send_email",
        ),
        (
            "tests/integration/order/test_checkout_quote.py",
            "shipping_acs.client.AcsClient",
        ),
        (
            "tests/integration/order/test_create_via_serializer.py",
            "tenant.credentials.stripe_credentials",
        ),
        (
            "tests/integration/order/test_external_service_errors.py",
            "tenant.credentials.stripe_credentials",
        ),
        (
            "tests/integration/order/test_foreign_currency_payment.py",
            "emails.send.send_email",
        ),
        (
            "tests/integration/order/test_foreign_currency_payment.py",
            "order.payments.payment.get_payment_provider",
        ),
        (
            "tests/integration/order/test_foreign_currency_payment.py",
            "order.payments.payment.get_payment_provider_class",
        ),
        (
            "tests/integration/order/test_foreign_currency_payment.py",
            "order.payments.payment.registered_provider_codes",
        ),
        (
            "tests/integration/order/test_one_checkout_total.py",
            "tenant.credentials.stripe_credentials",
        ),
        (
            "tests/integration/order/test_one_payable_link.py",
            "django.utils.timezone.now",
        ),
        (
            "tests/integration/order/test_one_payable_link.py",
            "tenant.credentials.stripe_credentials",
        ),
        (
            "tests/integration/order/test_online_payment_hold.py",
            "emails.send.send_email",
        ),
        (
            "tests/integration/order/test_online_payment_hold.py",
            "tenant.credentials.stripe_credentials",
        ),
        (
            "tests/integration/order/test_order_attribution.py",
            "tenant.credentials.stripe_credentials",
        ),
        (
            "tests/integration/order/test_order_confirmation.py",
            "order.payments.payment.get_payment_provider",
        ),
        (
            "tests/integration/order/test_order_legal_acceptance.py",
            "tenant.credentials.stripe_credentials",
        ),
        (
            "tests/integration/order/test_order_meta_client_ip.py",
            "tenant.credentials.stripe_credentials",
        ),
        (
            "tests/integration/order/test_overcharge.py",
            "emails.send.send_email",
        ),
        (
            "tests/integration/order/test_payment_after_cancel.py",
            "emails.send.send_email",
        ),
        (
            "tests/integration/order/test_payment_landed_without_webhook.py",
            "emails.send.send_email",
        ),
        (
            "tests/integration/order/test_payment_landed_without_webhook.py",
            "tenant.credentials.stripe_credentials",
        ),
        (
            "tests/integration/order/test_payment_status_poll.py",
            "order.payments.payment.get_payment_provider",
        ),
        (
            "tests/integration/order/test_payment_status_poll.py",
            "tenant.credentials.stripe_credentials",
        ),
        (
            "tests/integration/order/test_pickup_order_address.py",
            "django.core.cache.cache",
        ),
        (
            "tests/integration/order/test_pickup_order_address.py",
            "shipping_acs.config.is_configured",
        ),
        (
            "tests/integration/order/test_refund_attempts.py",
            "order.payments.payment.get_payment_provider",
        ),
        (
            "tests/integration/order/test_refund_cancel_and_status.py",
            "order.payments.payment.get_payment_provider",
        ),
        (
            "tests/integration/order/test_refund_order_errors.py",
            "order.payments.payment.get_payment_provider",
        ),
        (
            "tests/integration/order/test_refund_webhook_and_cancel_cascade.py",
            "order.payments.payment.get_payment_provider",
        ),
        (
            "tests/integration/order/test_service_order.py",
            "order.payments.payment.get_payment_provider",
        ),
        (
            "tests/integration/order/test_service_payment_flow.py",
            "order.payments.payment.get_payment_provider",
        ),
        (
            "tests/integration/order/test_settle_paid_providers.py",
            "emails.send.send_email",
        ),
        (
            "tests/integration/order/test_settled_payment_status_guard.py",
            "order.payments.payment.get_payment_provider",
        ),
        (
            "tests/integration/order/test_specimen_receipt.py",
            "order.accounting.mydata.service.submit_document",
        ),
        (
            "tests/integration/order/test_stripe_amount_vs_order.py",
            "emails.send.send_email",
        ),
        (
            "tests/integration/order/test_stripe_order_first.py",
            "emails.send.send_email",
        ),
        (
            "tests/integration/order/test_stripe_order_first.py",
            "tenant.credentials.stripe_credentials",
        ),
        (
            "tests/integration/order/test_stripe_refund_made.py",
            "order.payments.payment.get_payment_provider",
        ),
        (
            "tests/integration/order/test_view_order_order.py",
            "order.payments.payment.get_payment_provider",
        ),
        (
            "tests/integration/order/test_view_order_order.py",
            "tenant.credentials.stripe_credentials",
        ),
        (
            "tests/integration/order/test_viva_dispute_lifecycle.py",
            "emails.send.send_email",
        ),
        (
            "tests/integration/order/test_viva_payment_requires_amount_and_currency.py",
            "emails.send.send_email",
        ),
        (
            "tests/integration/order/test_viva_webhook_verification.py",
            "emails.send.send_email",
        ),
        (
            "tests/integration/pay_way/test_exclusion_country.py",
            "shipping_acs.config.is_configured",
        ),
        (
            "tests/integration/pay_way/test_filter_by_shipping_kind.py",
            "shipping_acs.config.is_configured",
        ),
        (
            "tests/integration/pay_way/test_filter_endpoint_kind_only.py",
            "shipping_acs.config.is_configured",
        ),
        (
            "tests/integration/product/pricing/test_api.py",
            "django.utils.timezone.now",
        ),
        (
            "tests/integration/product/pricing/test_price_records.py",
            "django.utils.timezone.now",
        ),
        (
            "tests/integration/promotion/test_gift_parcel_size.py",
            "tenant.membership.tenant_plan_allows",
        ),
        (
            "tests/integration/promotion/test_public_offers.py",
            "tenant.membership.get_current_tenant",
        ),
        (
            "tests/integration/shipping/test_carrier_unavailable.py",
            "shipping_acs.client.AcsClient",
        ),
        (
            "tests/integration/shipping/test_carrier_unavailable.py",
            "shipping_boxnow.client.BoxNowClient",
        ),
        (
            "tests/integration/shipping/test_pickup_point_lists_purge.py",
            "core.cache.invalidation.mark_surface_stale",
        ),
        (
            "tests/integration/shipping/test_product_shipping_view.py",
            "shipping_acs.client.AcsClient",
        ),
        (
            "tests/integration/shipping_acs/test_address_validation.py",
            "shipping_acs.client.AcsClient",
        ),
        (
            "tests/integration/shipping_boxnow/test_api.py",
            "shipping_boxnow.client.BoxNowClient",
        ),
        (
            "tests/integration/shipping_boxnow/test_locker_writers_take_turns.py",
            "shipping_boxnow.catalogue.sizes_exist",
        ),
        (
            "tests/integration/shipping_boxnow/test_order_create_with_boxnow.py",
            "tenant.credentials.stripe_credentials",
        ),
        (
            "tests/integration/shipping_boxnow/test_webhook_endpoint.py",
            "django_tenants.utils.schema_context",
        ),
        (
            "tests/integration/shipping_boxnow/test_webhook_endpoint.py",
            "django_tenants.utils.tenant_context",
        ),
        (
            "tests/integration/tenant/test_legal_identity.py",
            "tenant.legal_identity.merchant_legal_identity",
        ),
        (
            "tests/integration/tenant/test_offboarding.py",
            "django_tenants.utils.schema_context",
        ),
        (
            "tests/integration/tenant/test_plan_flag_enforcement.py",
            "tenant.membership.get_current_tenant",
        ),
        (
            "tests/integration/tenant/test_provisioning_gaps.py",
            "django_tenants.utils.tenant_context",
        ),
        (
            "tests/integration/tenant/test_provisioning_gaps.py",
            "tenant.credentials.stripe_credentials",
        ),
        (
            "tests/integration/tenant/test_tenant_lifecycle.py",
            "tenant.celery.dispatch_on_commit",
        ),
        (
            "tests/integration/user/test_data_export_download.py",
            "user.services.gdpr.get_export_location",
        ),
        (
            "tests/integration/user/test_export_cleanup_stranding.py",
            "user.services.gdpr.get_export_location",
        ),
        (
            "tests/integration/user/test_gdpr_erasure_completeness.py",
            "user.services.gdpr.get_export_location",
        ),
        (
            "tests/integration/user/test_knox_revoke_on_password_change.py",
            "channels.layers.get_channel_layer",
        ),
        (
            "tests/unit/admin/dashboard/test_alert_counters.py",
            "shipping_acs.config.is_configured",
        ),
        (
            "tests/unit/b2b/test_services.py",
            "tenant.membership.tenant_plan_allows",
        ),
        (
            "tests/unit/contact/test_attachment_api.py",
            "tenant.celery.dispatch_on_commit",
        ),
        (
            "tests/unit/core/cache/test_nuxt_purge.py",
            "tenant.membership.bound_tenant",
        ),
        (
            "tests/unit/core/management/test_backfills_reach_suspended_stores.py",
            "recommendation.presets.seed_recommendation_slots",
        ),
        (
            "tests/unit/devtools/test_demo_account.py",
            "core.cache.invalidation.mark_surface_stale",
        ),
        (
            "tests/unit/devtools/test_demo_account.py",
            "devtools.demo_price_history.seed_price_history",
        ),
        (
            "tests/unit/devtools/test_demo_account.py",
            "page_config.content_pages.tenant_document_context",
        ),
        (
            "tests/unit/devtools/test_demo_account.py",
            "shipping_acs.config.is_configured",
        ),
        (
            "tests/unit/devtools/test_demo_store.py",
            "django_tenants.utils.tenant_context",
        ),
        ("tests/unit/devtools/utils/test_profiler.py", "django.db.connection"),
        (
            "tests/unit/giftcard/test_purchase_lifecycle.py",
            "emails.send.send_email",
        ),
        (
            "tests/unit/giftcard/test_purchase_payment_reversals.py",
            "emails.send.send_email",
        ),
        (
            "tests/unit/meili/test_apply_settings_command.py",
            "django_tenants.utils.tenant_context",
        ),
        ("tests/unit/meili/test_batching.py", "meili._client.client"),
        ("tests/unit/meili/test_index_provisioning.py", "meili._client.client"),
        ("tests/unit/meili/test_task_branches.py", "meili._client.client"),
        ("tests/unit/meili/test_tasks.py", "meili._client.client"),
        ("tests/unit/order/test_agent_payment.py", "emails.send.send_email"),
        (
            "tests/unit/order/test_agent_payment.py",
            "tenant.credentials.stripe_credentials",
        ),
        (
            "tests/unit/order/test_payment.py",
            "tenant.credentials.stripe_credentials",
        ),
        (
            "tests/unit/order/test_payment_amount.py",
            "tenant.credentials.stripe_credentials",
        ),
        ("tests/unit/order/test_payment_events.py", "redis.Redis"),
        (
            "tests/unit/order/test_payment_tenant_metadata.py",
            "tenant.credentials.stripe_credentials",
        ),
        (
            "tests/unit/search/test_blog_gate.py",
            "tenant.membership.get_current_tenant",
        ),
        (
            "tests/unit/shipping/test_zone_cache_invalidation.py",
            "core.cache.invalidation.mark_surface_stale",
        ),
        (
            "tests/unit/shipping_acs/test_cod_received_outside_acs.py",
            "shipping_acs.config.is_configured",
        ),
        (
            "tests/unit/shipping_acs/test_cod_remittance_visibility.py",
            "shipping_acs.config.is_configured",
        ),
        (
            "tests/unit/shipping_acs/test_dynamic_pricing.py",
            "django.core.cache.cache",
        ),
        (
            "tests/unit/shipping_acs/test_dynamic_pricing.py",
            "shipping_acs.client.AcsClient",
        ),
        (
            "tests/unit/shipping_acs/test_payout_reconciliation.py",
            "shipping_acs.config.is_configured",
        ),
        (
            "tests/unit/shipping_acs/test_retired_voucher_shipped_order.py",
            "shipping_acs.config.is_configured",
        ),
        (
            "tests/unit/shipping_acs/test_service_ttl_claim.py",
            "channels.layers.get_channel_layer",
        ),
        (
            "tests/unit/shipping_acs/test_voucher_hold.py",
            "shipping_acs.config.is_configured",
        ),
        (
            "tests/unit/shipping_boxnow/test_client.py",
            "django.core.cache.cache",
        ),
        (
            "tests/unit/shipping_boxnow/test_client_error_mapping.py",
            "django.core.cache.cache",
        ),
        (
            "tests/unit/shipping_boxnow/test_locker_catalogue.py",
            "core.cache.invalidation.mark_surface_stale",
        ),
        (
            "tests/unit/shipping_boxnow/test_locker_catalogue.py",
            "django.core.cache.cache",
        ),
        (
            "tests/unit/shipping_boxnow/test_locker_catalogue.py",
            "tenant.celery.run_for_all_tenants",
        ),
        (
            "tests/unit/shipping_boxnow/test_orphan_parcel.py",
            "django.core.cache.cache",
        ),
        (
            "tests/unit/shipping_boxnow/test_poll_tracking_batch.py",
            "django.core.cache.cache",
        ),
        (
            "tests/unit/shipping_boxnow/test_webhook_signature.py",
            "hmac.compare_digest",
        ),
        (
            "tests/unit/tenant/test_allauth_adapter.py",
            "django_tenants.utils.schema_context",
        ),
        (
            "tests/unit/tenant/test_locale_legal_guard.py",
            "django_tenants.utils.schema_exists",
        ),
        (
            "tests/unit/tenant/test_locale_legal_guard.py",
            "django_tenants.utils.tenant_context",
        ),
        (
            "tests/unit/tenant/test_switch_purges_store_pages.py",
            "core.cache.nuxt.is_configured",
        ),
        (
            "tests/unit/tenant/test_usersessions_middleware.py",
            "django_tenants.utils.schema_context",
        ),
        ("tests/utils/fake_stripe.py", "tenant.credentials.stripe_credentials"),
        (
            "tests/utils/stripe_refunds.py",
            "tenant.credentials.stripe_credentials",
        ),
        (
            "tests_mt/test_acs_voucher_hold_isolation.py",
            "shipping_acs.config.is_configured",
        ),
    }
)
# END BASELINE


def _module_name(path: Path) -> str:
    parts = path.relative_to(SRC).with_suffix("").parts
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


def _source_modules() -> dict[str, Path]:
    """Every module of the first-party packages, by dotted name."""
    packages = first_party_packages()
    return {
        _module_name(path): path
        for path in SRC.rglob("*.py")
        if path.relative_to(SRC).parts[0] in packages
    }


def _is_type_checking(test: ast.expr) -> bool:
    match test:
        case ast.Name(id="TYPE_CHECKING") | ast.Attribute(attr="TYPE_CHECKING"):
            return True
    return False


def _module_level_from_imports(tree: ast.Module) -> Iterator[ast.ImportFrom]:
    """Every `from x import y` that runs when the module is imported.

    That is the ones in `if`, `try`, `with` and loops at the top of the
    module, not those in a function or class body, and not those under
    `if TYPE_CHECKING:`, which never run.
    """
    stack: list[ast.AST] = list(tree.body)
    while stack:
        node = stack.pop()
        if isinstance(
            node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef
        ):
            continue
        if isinstance(node, ast.ImportFrom):
            yield node
            continue
        if isinstance(node, ast.If) and _is_type_checking(node.test):
            stack.extend(node.orelse)
            continue
        stack.extend(
            child
            for child in ast.iter_child_nodes(node)
            if isinstance(child, ast.stmt | ast.excepthandler | ast.match_case)
        )


def _bound_names(
    source: str, module: str, *, is_package: bool
) -> set[tuple[str, str]]:
    """`(source module, name)` of each module-level from-import of `source`
    (a module called `module`)."""
    package = module if is_package else module.rpartition(".")[0]
    bound = set()
    for node in _module_level_from_imports(ast.parse(source)):
        if node.level:
            base = package.split(".")
            base = base[: len(base) - (node.level - 1)]
            origin = ".".join([*base, *([node.module] if node.module else [])])
        else:
            origin = node.module or ""
        bound.update((origin, alias.name) for alias in node.names)
    return bound


def _patch_aliases(tree: ast.Module) -> set[str]:
    """Names `patch` is imported under (`from unittest.mock import patch as p`)."""
    return {
        alias.asname
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module == "unittest.mock"
        for alias in node.names
        if alias.name == "patch" and alias.asname
    }


def _is_patch_call(func: ast.expr, aliases: set[str]) -> bool:
    match func:
        case ast.Name(id=name):
            return name == "patch" or name in aliases
        case ast.Attribute(attr="patch", value=ast.Name(id="mock" | "mocker")):
            return True
        case ast.Attribute(
            attr="patch",
            value=ast.Attribute(attr="mock", value=ast.Name(id="unittest")),
        ):
            return True
        case ast.Attribute(attr="setattr", value=ast.Name(id="monkeypatch")):
            return True
    return False


def _patch_targets(source: str) -> list[str]:
    """Every literal string target a patch call of `source` names."""
    tree = ast.parse(source)
    aliases = _patch_aliases(tree)
    return [
        node.args[0].value
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and _is_patch_call(node.func, aliases)
        and node.args
        and isinstance(node.args[0], ast.Constant)
        and isinstance(node.args[0].value, str)
    ]


def _bindings() -> set[tuple[str, str]]:
    """`(module, name)` that some module of `src/` binds with a module-level
    `from <module> import <name>`."""
    bindings = set()
    for module, path in _source_modules().items():
        bindings |= _bound_names(
            path.read_text(encoding="utf-8"),
            module,
            is_package=path.name == "__init__.py",
        )
    return bindings


def _patch_calls() -> list[tuple[str, str, str]]:
    """`(test file, module, name)` of every patch call with a dotted string
    target, in `tests/` and `tests_mt/`."""
    calls = []
    for root in TEST_ROOTS:
        for path in sorted((REPO_ROOT / root).rglob("*.py")):
            relative = path.relative_to(REPO_ROOT).as_posix()
            for target in _patch_targets(path.read_text(encoding="utf-8")):
                module, _, name = target.rpartition(".")
                if module:
                    calls.append((relative, module, name))
    return calls


def flagged_calls() -> list[tuple[str, str]]:
    """`(test file, target)` of each patch call whose name a module of
    `src/` binds at module level, once per call."""
    bindings = _bindings()
    return [
        (file, f"{module}.{name}")
        for file, module, name in _patch_calls()
        if (module, name) in bindings
    ]


def test_no_new_patch_is_defeated_by_a_module_level_import():
    flagged = set(flagged_calls())
    assert flagged, (
        "No patch was found at all: the detector is broken, not the tests."
    )

    new = sorted(flagged - _BASELINE)

    assert not new, (
        "These patches name a name that a module of src/ imports at its "
        "top with `from <module> import <name>`, so the patch at the "
        "source never reaches that module (and under `lazy from` can leak "
        "into it). Patch the name where it is looked up (the consumer), or "
        "import the module in the consumer and call `module.name(...)` "
        "(docs/testing.md, 'Patching'):\n  "
        + "\n  ".join(f"{file}: {target}" for file, target in new)
    )


def test_the_baseline_lists_only_patches_that_still_exist():
    gone = sorted(_BASELINE - set(flagged_calls()))

    assert not gone, (
        "These baseline lines no longer occur: the patch was fixed or "
        "removed. Delete them from _BASELINE so the list only shrinks:\n  "
        + "\n  ".join(f"{file}: {target}" for file, target in gone)
    )


def test_the_detector_reads_a_seeded_offender():
    bound = _bound_names(
        "from emails.send import send_email\n"
        "from . import signals\n"
        "from .models import Order as O\n"
        "from ..core import util\n"
        "try:\n"
        "    from a import b\n"
        "except ImportError:\n"
        "    from c import d\n"
        "if flag:\n"
        "    lazy from e import f\n",
        "order.service",
        is_package=False,
    )

    assert bound == {
        ("emails.send", "send_email"),
        ("order", "signals"),
        ("order.models", "Order"),
        ("core", "util"),
        ("a", "b"),
        ("c", "d"),
        ("e", "f"),
    }
    assert _patch_targets(
        'patch("x.y.Z")\n'
        'mock.patch("x.y.A", new=1)\n'
        '@mocker.patch("x.y.B")\n'
        "def t(): ...\n"
        'monkeypatch.setattr(\n    "x.y.C",\n    1,\n)\n'
        'unittest.mock.patch("x.y.D")\n'
    ) == ["x.y.Z", "x.y.A", "x.y.B", "x.y.C", "x.y.D"]


def test_the_detector_leaves_legitimate_code_alone():
    bound = _bound_names(
        "from typing import TYPE_CHECKING\n"
        "import emails.send\n"
        "if TYPE_CHECKING:\n"
        "    from emails.send import send_email\n"
        "def f():\n"
        "    from emails.send import send_email\n"
        "class K:\n"
        "    from emails.send import send_email\n",
        "order.service",
        is_package=False,
    )

    assert bound == {("typing", "TYPE_CHECKING")}
    assert (
        _patch_targets(
            'patch.object(mod, "x")\n'
            'client.patch("/api/v1/x")\n'
            'self.client.patch("/api/v1/y")\n'
            "patch(target)\n"
            'monkeypatch.setattr(obj, "name", 1)\n'
            'mock.patch.dict("x.y.Z", {})\n'
        )
        == []
    )


def test_a_package_resolves_relative_imports_from_itself():
    bound = _bound_names(
        "from . import signals\nfrom .models import X\n",
        "order.models",
        is_package=True,
    )

    assert bound == {
        ("order.models", "signals"),
        ("order.models.models", "X"),
    }
