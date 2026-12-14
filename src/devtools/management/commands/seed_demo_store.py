"""Seed a non-production tenant with demo content and configuration.

    manage.py seed_demo_store --schema demo

Why this is code and not admin clicks:
``grooveshop-infrastructure/scripts/staging-refresh.sh`` DROPS the staging
database and restores production over it, so anything entered by hand is gone
at the next refresh. This command is step 9 of that script.

What it does NOT do, deliberately:

* **No third-party credentials.** ACS, BoxNow, Meta CAPI, the chat
  provider key and the social-login OAuth apps are per-environment
  secrets and never live in version control. The features that need
  them stay dark until an operator supplies them.
* **Leaves three settings OFF.** ``MYDATA_ENABLED`` talks to the Greek
  government's live e-invoicing endpoint and must never arm from a
  prod-data clone. ``ACS_DYNAMIC_PRICING_ENABLED`` calls
  ``ACS_Price_Calculation`` on every shipping quote — with placeholder
  ACS credentials that is a guaranteed 403 on the checkout hot path,
  and the code already falls back to the flat price, so enabling it
  buys nothing. ``viva_wallet_live_mode`` must stay false anywhere
  that is not production.
* **Does not touch prod-cloned rows** beyond assigning a brand to
  brand-less products and, when the ``"settings"`` step runs, minting
  the ACP token (below).

One credential it does create: when the ``"settings"`` step runs,
``devtools.demo_store.store.ensure_acp_token`` mints the demo tenant's
own ACP bearer token. It is a first-party credential, not a third-party
one, written on the ``Tenant`` row in the ``public`` schema (outside the
tenant schema) and never rotated if one already exists. On a staging
refresh this token is minted here, not supplied by ``staging-tenant-credentials``.

The tenant guard is deliberately conservative: a schema whose domains
all look like staging/local hosts, or an explicit ``--force``. Demo
products in a live catalogue is not a recoverable mistake.
"""

from __future__ import annotations

import re
from collections.abc import Callable

from django.core.management.base import BaseCommand, CommandError
from django_tenants.utils import schema_context

from devtools.demo_store import catalogue, pages, purge, store
from tenant.models import Tenant, TenantDomain

# Hostnames that never belong to a live store. Matching is anchored
# on whole labels and reserved suffixes — a substring test once let
# ``stagingear.gr``-style production names through, and the platform's
# own apex (``grooveshop.space``) is deliberately NOT a marker: tenants
# are sold subdomains of it (``fyteia.grooveshop.space`` has been live
# since 2026-08-28), so any rule keyed on it unlocked real stores.
_STAGING_LABEL = re.compile(r"(?:[a-z0-9-]+-)?staging(?:-[a-z0-9-]+)?")
_NON_PRODUCTION_SUFFIXES = (
    ".localhost",
    ".local",
    ".invalid",
    ".test",
    ".example",
)


def is_non_production_domain(domain: str) -> bool:
    """True only for hosts that cannot be a live store."""
    host = domain.strip().lower().rstrip(".")
    if host == "localhost" or host.endswith(_NON_PRODUCTION_SUFFIXES):
        return True
    return any(_STAGING_LABEL.fullmatch(label) for label in host.split("."))


# (label, step function) — ordered by dependency: brands before products
# (products reference them), products before reviews/tags/price lists.
STEPS: tuple[tuple[str, Callable[[], dict[str, int]]], ...] = (
    ("settings", store.seed_settings),
    ("brands", catalogue.seed_brands),
    ("categories", catalogue.seed_categories),
    ("products", catalogue.seed_products),
    ("category-images", catalogue.seed_category_images),
    ("reviews", catalogue.seed_reviews),
    # After reviews: the readers who like and comment are the same
    # reviewer accounts (`demo_reviews.ensure_reviewers` makes them for
    # either step, so this one can also run alone).
    ("blog", catalogue.seed_blog),
    # After the blog: it tags the newest posts, so run before the blog
    # step it tagged the previous run's posts and a first run left the
    # new ones untagged until a second.
    ("tags", catalogue.seed_tags),
    ("feedback", catalogue.seed_feedback),
    ("b2b", catalogue.seed_b2b),
    # Before anything a shopper touches: without an active carrier the
    # delivery step renders an empty panel.
    ("shipping", store.activate_default_carrier),
    ("pay-ways", store.seed_pay_ways),
    # After products and categories: every offer names the slugs it
    # targets and the step RAISES on one it cannot resolve, which is
    # the whole point — the rows this replaces were made by hand and
    # several had come to target deactivated products.
    ("promotions", catalogue.seed_promotions),
    # After products and promotions: it back-dates each marked-down
    # product's price history so the platform's own Omnibus evaluation
    # can announce the reduction (see `src/devtools/demo_price_history.py`).
    ("price-history", catalogue.seed_price_history),
    ("content-pages", pages.publish_content_pages),
    # After products and content pages: the pages name a product and the
    # AI-ready content page, and a release refuses a reference to nothing.
    ("pages", pages.seed_pages),
    # Before `locales`: the Tenant model refuses a locale whose legal
    # documents have no body in it, so the locale step is blocked
    # until these exist.
    ("legal-english", pages.seed_legal_english),
    # Before the account step, after everything translated: the
    # storefront 404s a locale the tenant does not list, so English
    # content is unreachable until this runs.
    ("locales", store.seed_locales),
    # The demo store's favicon, on its own primary domain.
    ("branding", store.seed_branding),
    # The topic the home page's newsletter band subscribes to.
    ("newsletter", store.seed_newsletter),
    # Before the purge: the account references products, and writing
    # the DEMO_ACCOUNT_* settings publishes credentials, so it should
    # only happen once everything it advertises exists.
    ("demo-account", store.seed_demo_account),
    # Last, and only ever last: every step above writes through the ORM
    # (some of it around the signals on purpose), so nothing invalidates
    # the two caches the storefront reads. Skip this and the seed is
    # invisible — `/blog` answered "no articles yet" for hours after
    # eight posts existed, off a handler cache recorded before the run.
    ("cache-purge", purge.purge_caches),
)

STEP_NAMES = tuple(label for label, _ in STEPS)


class Command(BaseCommand):
    help = (
        "Seed a non-production tenant with the demo content and "
        "configuration every shipped feature needs to be visible."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--schema",
            required=True,
            help="Tenant schema to seed (e.g. demo).",
        )
        parser.add_argument(
            "--only",
            help=(
                "Run only these steps (comma-separated). "
                f"Available: {', '.join(STEP_NAMES)}"
            ),
        )
        parser.add_argument(
            "--skip",
            help="Skip these steps (comma-separated).",
        )
        parser.add_argument(
            "--force",
            action="store_true",
            help=(
                "Run even when the tenant's domains look like "
                "production. Required for any host without a "
                "staging/local marker."
            ),
        )

    def handle(self, *args, **options):
        schema = options["schema"]
        try:
            tenant = Tenant.objects.get(schema_name=schema)
        except Tenant.DoesNotExist as exc:
            raise CommandError(f"No tenant with schema {schema!r}.") from exc

        # Argument validation before the tenant guard, so a typo'd step
        # name is reported on its own rather than hidden behind a
        # --force prompt the operator then has to reason about.
        steps = self._resolve_steps(options)
        domains = list(
            TenantDomain.objects.filter(tenant=tenant).values_list(
                "domain", flat=True
            )
        )
        self._guard(tenant, domains, force=options["force"])

        self.stdout.write(
            self.style.MIGRATE_HEADING(
                f"Seeding demo store into {schema!r} ({tenant.name})"
            )
        )

        # Tenant lives in the public schema, so this runs outside the
        # schema_context below.
        if "settings" in {label for label, _ in steps}:
            self._report("acp-token", store.ensure_acp_token(tenant))

        with schema_context(schema):
            for label, step in steps:
                report = step()
                self._report(label, report)

        self.stdout.write(
            self.style.SUCCESS(
                "\nDone. One follow-up is NOT covered by this command:\n"
                "  * Meilisearch: run `manage.py "
                "meilisearch_sync_all_indexes --all-tenants` so the new "
                "products are searchable.\n"
                "The caches ARE covered — the `cache-purge` step evicts "
                "this store's keys in Django and in the storefront. If "
                "you ran with --only or --skip and left it out, the "
                "store will keep serving what it had."
            )
        )

    def _guard(self, tenant, domains: list[str], *, force: bool) -> None:
        """Refuse to seed a tenant that is not provably non-production."""
        # ``is_demo`` is an explicit per-tenant opt-in that suppresses
        # the HOSTNAME heuristic only. The public demo store runs on
        # demo.grooveshop.space — a production host with no
        # non-production marker — and the alternative would be --force,
        # a blanket override that equally unlocks webside.gr.
        #
        # It deliberately does NOT suppress the live-payments signal
        # below: a store taking real money is live whatever a label
        # says, and that signal is the more trustworthy of the two.
        is_demo = bool(getattr(tenant, "is_demo", False))

        if is_demo:
            live = []
        elif not domains:
            # No hostname to classify: a tenant created before its
            # TenantDomain rows land is unknown, not safe.
            live = ["no TenantDomain rows — cannot tell staging from live"]
        else:
            live = [
                domain
                for domain in domains
                if not is_non_production_domain(domain)
            ]
        if tenant.viva_wallet_live_mode:
            live.append("viva_wallet_live_mode=True")
        if not live:
            if is_demo:
                self.stdout.write(
                    self.style.WARNING(
                        f"{tenant.schema_name!r} is flagged is_demo — "
                        f"seeding a disposable showcase."
                    )
                )
            return
        if force:
            self.stdout.write(
                self.style.WARNING(
                    f"--force: seeding despite production signals: "
                    f"{', '.join(live)}"
                )
            )
            return
        raise CommandError(
            f"Tenant {tenant.schema_name!r} looks like production "
            f"({', '.join(live)}). Re-run with --force only if you are "
            f"certain this is not a live store."
        )

    def _resolve_steps(
        self, options
    ) -> list[tuple[str, Callable[[], dict[str, int]]]]:
        only = self._split(options.get("only"))
        skip = self._split(options.get("skip"))
        unknown = (only | skip) - set(STEP_NAMES)
        if unknown:
            raise CommandError(
                f"Unknown step(s): {', '.join(sorted(unknown))}. "
                f"Available: {', '.join(STEP_NAMES)}"
            )
        return [
            (label, step)
            for label, step in STEPS
            if (not only or label in only) and label not in skip
        ]

    @staticmethod
    def _split(raw: str | None) -> set[str]:
        if not raw:
            return set()
        return {part.strip() for part in raw.split(",") if part.strip()}

    def _report(self, label: str, report: dict[str, int]) -> None:
        if not report:
            self.stdout.write(f"  {label:16s} nothing to do")
            return
        summary = "  ".join(
            f"{key}={value}" for key, value in sorted(report.items())
        )
        changed = any(
            key not in {"unchanged", "links_unchanged"} and value
            for key, value in report.items()
        )
        style = self.style.SUCCESS if changed else self.style.HTTP_INFO
        self.stdout.write(f"  {label:16s} {style(summary)}")
