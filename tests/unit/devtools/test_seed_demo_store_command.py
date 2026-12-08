"""``manage.py seed_demo_store``: the production guard, the demo opt-in
and the step table."""

from __future__ import annotations

import inspect
from io import StringIO
from types import SimpleNamespace

from django.core.management.base import CommandError
from django.test import TestCase

from devtools.management.commands import seed_demo_store


class TestProductionGuard(TestCase):
    """``seed_demo_store`` ships in the production image.

    ``devtools`` is an installed app, so the command is present on every
    pod including production. The only thing standing between a typo'd
    ``--schema`` and a live store's catalogue being overwritten is
    ``_guard``, whose verdict comes from classifying the tenant's
    hostnames. Nothing else re-checks it, so the classifier is
    load-bearing and gets tested like it — against real hostnames.
    """

    # Real hostnames, not invented ones: the bug this class exists for
    # was a marker that matched a LIVE tenant, and only real hosts can
    # catch that class of mistake.
    LIVE_HOSTS = (
        "webside.gr",
        "api.webside.gr",
        # Tenant #2 — live since 2026-08-28 on a platform subdomain
        # while its own domain is pending.
        "fyteia.grooveshop.space",
        "api.fyteia.grooveshop.space",
        "www.fyteia.grooveshop.space",
        # Its first-level API host (tenant_urls.derive_api_domain).
        "api-fyteia.grooveshop.space",
        # Substrings of a marker inside a live name must not count.
        "stagingear.gr",
        "mylocalhosting.gr",
        "localhost.example.gr",
    )

    NON_PRODUCTION_HOSTS = (
        "staging.webside.gr",
        "api-staging.webside.gr",
        "tenant2-staging.webside.gr",
        "platform-staging.grooveshop.space",
        "localhost",
        "shop.localhost",
        "shop.local",
        "shop.invalid",
        "STAGING.Webside.GR",
    )

    @staticmethod
    def _looks_non_production(domain: str) -> bool:
        return seed_demo_store.is_non_production_domain(domain)

    def test_no_marker_matches_a_live_hostname(self):
        for host in self.LIVE_HOSTS:
            with self.subTest(host=host):
                self.assertFalse(
                    self._looks_non_production(host),
                    f"{host} is a LIVE storefront but the marker list "
                    f"classifies it as safe to seed over",
                )

    def test_every_non_production_hostname_still_matches(self):
        for host in self.NON_PRODUCTION_HOSTS:
            with self.subTest(host=host):
                self.assertTrue(
                    self._looks_non_production(host),
                    f"{host} is not production but the guard would "
                    f"refuse to seed it",
                )

    def test_guard_refuses_a_tenant_with_one_live_domain(self):
        # One unmarked domain is enough: a tenant reachable on a live
        # host is a live store regardless of what else points at it.
        with self.assertRaises(CommandError) as caught:
            self._run_guard(["staging.webside.gr", "webside.gr"])

        self.assertIn("looks like production", str(caught.exception))
        self.assertIn("webside.gr", str(caught.exception))

    def test_guard_allows_a_fully_marked_tenant(self):
        self._run_guard(["staging.webside.gr", "api-staging.webside.gr"])

    def test_guard_refuses_a_tenant_without_domains(self):
        # No hostname means no evidence either way; unknown is not safe.
        with self.assertRaises(CommandError) as caught:
            self._run_guard([])

        self.assertIn("no TenantDomain rows", str(caught.exception))

    def test_guard_refuses_on_live_payments_even_with_safe_domains(self):
        # Defence in depth: a tenant taking real card payments is live
        # whatever its hostnames say.
        with self.assertRaises(CommandError) as caught:
            self._run_guard(["staging.webside.gr"], viva_live=True)

        self.assertIn("viva_wallet_live_mode", str(caught.exception))

    def test_force_overrides_but_names_every_signal(self):
        # --force is the documented escape hatch; it must still print
        # what it is overriding so the operator sees the store name.
        command = self._run_guard(["webside.gr"], force=True)

        self.assertIn("webside.gr", command.stdout.getvalue())

    def _run_guard(self, domains, *, viva_live=False, force=False):
        command = seed_demo_store.Command()
        command.stdout = StringIO()
        command._guard(
            SimpleNamespace(
                schema_name="demo", viva_wallet_live_mode=viva_live
            ),
            list(domains),
            force=force,
        )
        return command


class TestDemoOptIn(TestCase):
    """``is_demo`` is the sanctioned way past the hostname guard.

    The public demo store runs on ``demo.grooveshop.space`` — a
    production host with no non-production marker — so the guard has to
    let it through somehow. It must be THIS way and not ``--force``:
    ``--force`` is a blanket override that would equally unlock
    webside.gr, while the flag is set per tenant, in the admin, on a
    row that takes no real orders.
    """

    def test_demo_flag_lets_a_production_hostname_through(self):
        command = seed_demo_store.Command()
        command.stdout = StringIO()

        command._guard(
            SimpleNamespace(
                schema_name="demo", viva_wallet_live_mode=False, is_demo=True
            ),
            ["demo.grooveshop.space"],
            force=False,
        )

        self.assertIn("is_demo", command.stdout.getvalue())

    def test_demo_flag_lets_a_domainless_tenant_through(self):
        command = seed_demo_store.Command()
        command.stdout = StringIO()

        command._guard(
            SimpleNamespace(
                schema_name="demo", viva_wallet_live_mode=False, is_demo=True
            ),
            [],
            force=False,
        )

        self.assertIn("is_demo", command.stdout.getvalue())

    def test_flag_defaults_off_so_a_real_tenant_is_unaffected(self):
        # getattr(..., False) is what protects every tenant row that
        # predates the field, and the model default keeps new ones safe.
        with self.assertRaises(CommandError):
            command = seed_demo_store.Command()
            command.stdout = StringIO()
            command._guard(
                SimpleNamespace(
                    schema_name="webside", viva_wallet_live_mode=False
                ),
                ["webside.gr"],
                force=False,
            )

    def test_demo_flag_does_not_override_live_payments(self):
        # A showcase must never be taking real money; if it somehow is,
        # that is the signal to trust over the label.
        with self.assertRaises(CommandError) as caught:
            command = seed_demo_store.Command()
            command.stdout = StringIO()
            command._guard(
                SimpleNamespace(
                    schema_name="demo", viva_wallet_live_mode=True, is_demo=True
                ),
                ["demo.grooveshop.space"],
                force=False,
            )

        self.assertIn("viva_wallet_live_mode", str(caught.exception))


class TestStepTable(TestCase):
    """``STEPS`` lists the step functions themselves.

    ``handle`` calls each as ``step()`` inside the tenant's schema, so a
    step that asks for an argument (``ensure_acp_token`` takes the
    tenant and is run apart) would die part-way through, after some of
    the store has already been rewritten.
    """

    def test_every_step_takes_no_arguments(self):
        asking = [
            label
            for label, step in seed_demo_store.STEPS
            if inspect.signature(step).parameters
        ]
        self.assertEqual(asking, [])

    def test_labels_are_unique(self):
        labels = [label for label, _ in seed_demo_store.STEPS]
        self.assertEqual(sorted(labels), sorted(set(labels)))

    def test_the_cache_purge_runs_last(self):
        """Its entire value is being after every writer.

        Moved up by one place, it evicts keys that the steps below it
        then re-populate from the pre-seed data, and the store keeps
        serving what it had — which is how eight blog posts existed for
        hours behind a ``/blog`` that said "no articles yet".
        """
        self.assertEqual(seed_demo_store.STEPS[-1][0], "cache-purge")
