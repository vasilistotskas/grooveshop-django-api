# GrooveShop Django API

[![CI](https://github.com/vasilistotskas/grooveshop-django-api/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/vasilistotskas/grooveshop-django-api/actions/workflows/ci.yml)
[![Coverage](https://raw.githubusercontent.com/vasilistotskas/grooveshop-django-api/badges/coverage.svg)](https://github.com/vasilistotskas/grooveshop-django-api/actions/workflows/ci.yml)

The headless, multi-tenant e-commerce backend of GrooveShop: a Django 6 and
Django REST Framework API with the store admin, background jobs and real-time
notifications.

GrooveShop runs many stores on one platform. Each store is a PostgreSQL schema
(django-tenants) resolved from the request host. This API is the system of
record: the Nuxt storefront proxies its `/api/...` calls here, the agent gateway
reaches it over REST, and the storefront's TypeScript types and Zod schemas are
generated from the OpenAPI `schema.yml` committed in this repository. See the
[platform architecture](https://docs.grooveshop.space/dev/platform/architecture)
for how the services fit together. The developer docs are behind basic auth.

## Features

- **Catalogue**: products with translations, categories (trees), images, tags,
  reviews, favourites, stock with atomic reservations, EU Omnibus prior-price
  tracking, and product recommendations.
- **Checkout and orders**: carts, guest and signed-in checkout, order and
  payment state machines, transactional email, and turnover and profit reports.
- **Payments**: Viva Wallet (primary), Stripe through dj-stripe, and cash on
  delivery. Credentials live on each store's tenant row.
- **Shipping**: a carrier abstraction with ACS and BoxNow integrations.
- **Marketing**: a rule-based promotion engine with coupons, gift cards with a
  ledger, loyalty points and tiers, a B2B wholesale program with VIES
  validation and group pricing, newsletters, Meta Conversions API events, and
  server-side Google Analytics 4 and Google Ads purchases.
- **Search**: Meilisearch product and blog search with Greeklish
  transliteration at index time, facets and search analytics.
- **Content**: a blog, merchant-editable storefront layouts and navigation,
  store-editable storefront texts, and the storefront page builder (versioned
  documents and releases).
- **Accounts**: Knox token auth, django-allauth headless (Google and Facebook
  sign-in, MFA, WebAuthn and passkeys), and allauth as the OAuth 2.1 / OIDC
  provider for AI agents that call `/api/v1/agent/*` through the agent gateway.
- **Multi-tenancy**: provisioning, plans and billing, per-store feature
  switches and settings, staff roles, and encrypted per-store secrets.
- **Real-time**: WebSocket notifications over Django Channels, authenticated by
  a single-use ticket.
- **Admin**: a Django Unfold store admin and a separate platform admin.
- **Translations**: Greek (default) and English through django-parler; which
  locales a store serves is set per store.

## Tech stack

- Python 3.15, Django 6, Django REST Framework, managed with uv
- ASGI only: Gunicorn with Uvicorn workers in production, Uvicorn locally;
  Django Channels for WebSockets
- PostgreSQL 18 with django-tenants (schema per store)
- Redis (cache, Channels layer, WebSocket tickets)
- Celery with a RabbitMQ broker; `src/scheduler/` for schedules
- Meilisearch
- drf-spectacular for the OpenAPI schema
- Django Unfold for the admin

## Getting started

Prerequisites: Python 3.15, [uv](https://docs.astral.sh/uv/), Docker, and
Node.js for the admin's stylesheet.

```bash
# Backing services: PostgreSQL, Redis, RabbitMQ, Meilisearch, Mailpit,
# pgAdmin and RedisInsight
docker compose -f infra.compose.yml up -d

cp .env.example .env            # then fill in the values
uv sync --locked --all-extras --dev
uv run python manage.py migrate # django-tenants: migrates every schema
```

The admin's stylesheet is built, not committed. With Node.js installed:

```bash
npm ci
npm run build   # after a pull too; `npm run dev` rebuilds it while you edit
```

Every request needs a tenant, resolved from its host. Create the platform row
and a local store:

```bash
uv run python manage.py bootstrap_platform --domain platform.localhost
uv run python manage.py tenant_create --name "Local store" --slug local \
  --schema local --domain localhost --owner-email you@example.com
uv run python manage.py seed_all --schema local   # optional sample data
```

To clear sample data first, use `seed_all --schema local --reset`, or name apps
with `--reset-apps tag,product,order`.

- **A reset deletes rows permanently**, including rows you added yourself.
- It empties this project's own apps that live in store schemas alone. Accounts
  and how they sign in, the tables all stores share and installed packages' rows
  stay.
- What belongs to a deleted row goes with it, in other apps too: an order takes
  its shipments.
- The command refuses, before it deletes anything: the public schema, an app
  that stays, a list missing an app whose rows depend on a named one (it says
  which to add), and a store with
  [orders the demo tools must keep](docs/order/creation-records.md).
- `--apps` selects which factories run after the reset. Answering "no" to
  `--reset` runs none.

Run the API (HTTP and WebSocket on port 8000), and the Celery worker and beat
when you need background jobs:

```bash
export PYTHONPATH=src   # the apps are imported from src/ by their bare names
uv run uvicorn asgi:application --reload
uv run celery --app core worker --queues celery,meilisearch --loglevel=info
uv run celery --app core beat --loglevel=info
```

`manage.py runserver` is not the dev server: it serves no WebSocket.

`docker compose up -d --build` runs the whole stack in containers instead
(`docker-compose.yml` includes `infra.compose.yml` and `app.compose.yml`), and
builds the stylesheet each time it starts.

Fill the search indexes for a store with
`uv run python manage.py meilisearch_sync_all_indexes --tenant local`. Every
`meilisearch_*` command except the server-wide `meilisearch_enable_experimental`
takes `--tenant <schema>` or `--all-tenants`; see
[the command reference](docs/search/management-commands.md).

The API is served under `/api/v1/`. Swagger UI is at
`/api/v1/schema/swagger-ui`, ReDoc at `/api/v1/schema/redoc`, and the health
check at `/api/v1/health`.

## Common commands

```bash
uv run python manage.py compilemessages        # once, before the tests: .mo files are not in git
uv run pytest                                  # tests/, in parallel
uv run pytest tests/unit/path/to/test_file.py::test_name
uv run pytest tests_mt -n 0                    # multi-tenant lane
uv run ruff check --fix && uv run ruff format  # lint and format
uv run ty check                                # type check
uv run pre-commit run --all-files

uv run python manage.py makemigrations
uv run python manage.py spectacular --color --file schema.yml   # OpenAPI schema
uv run python manage.py makemessages -l el -l en                # translations
```

Tests need Redis and their own PostgreSQL server (`test_db`, port 5433) from
`infra.compose.yml`; `.env` does not choose it. Read
[docs/testing.md](docs/testing.md) before writing a test that commits or touches
settings, seeds or the cache.

## Project layout

Every Django app, the settings package (`src/settings/`) and the `asgi`
package are in `src/`, which is on the Python path: an import names the app,
never `src`
(`from order.checkout.service import ...`). `manage.py`, the Dockerfiles, the tooling
configuration, `tests/` and `docs/` stay at the repository root, and
`src/urls/__init__.py` mounts every app under `api/v1/`.

| Area | Apps |
|---|---|
| Shared infrastructure | `core`, `devtools`, `admin`, `emails`, `scheduler`, `releases` |
| Multi-tenancy | `tenant` |
| Catalogue | `product`, `tag`, `recommendation`, `videos` |
| Checkout and orders | `cart`, `order`, `pay_way`, `vat`, `country`, `region` |
| Shipping | `shipping`, `shipping_acs`, `shipping_boxnow` |
| Marketing | `promotion`, `giftcard`, `loyalty`, `b2b`, `meta_capi`, `ga4_mp`, `google_ads_dm`, `newsletter` |
| Content | `blog`, `page_config`, `texts`, `builder`, `forms`, `contact`, `redirects` |
| Search | `search`, `meili`, `indexnow` |
| Accounts and real-time | `user`, `notification`, `agent` |

[docs/app-map.md](docs/app-map.md) says what each app owns. [AGENTS.md](AGENTS.md)
describes the base classes, patterns and conventions.

## Deployment and release

- CI (`.github/workflows/ci.yml`) runs a Trivy scan, Ruff, `ty`, a check that
  the committed `schema.yml` matches the code, a migration replay, the test
  shards, the multi-tenant lane and a coverage gate ([docs/ci.md](docs/ci.md)).
- A separate API contract workflow fails a pull request that breaks the
  schema's clients that are live in production or staging; an accepted break
  is a dated line in `api-contract/ignore.txt`.
- On `main`, python-semantic-release cuts the version, changelog and GitHub
  release from Conventional Commits (`feat` is a minor; `fix`, `perf` and
  `refactor` are patches).
- A published release builds the Docker image and pushes it to Docker Hub
  (`gro0ve/grooveshop-django-api`) and GHCR.
- Deployment is GitOps: the image tag is pinned in
  grooveshop-infrastructure (private) and Argo CD syncs it to the K3s
  cluster. A PreSync hook runs the migrations
  before the new pods roll, so a migration may only add. Removing or renaming
  takes two releases ([docs/migrations.md](docs/migrations.md)).

## Documentation

- [`docs/`](docs/): the deep reference for this service (orders, emails,
  search, pricing, the page builder, migrations, testing and more). It is
  published on the docs site under
  [/dev/django/reference](https://docs.grooveshop.space/dev/django/reference/)
  (basic auth).
- [docs.grooveshop.space](https://docs.grooveshop.space): the public admin guide
  for store owners (Greek and English), and the developer docs under `/dev`
  (basic auth).
- Live demo store: [demo.grooveshop.space](https://demo.grooveshop.space)
- [SECURITY.md](SECURITY.md) for reporting a vulnerability.

## Related repositories

- [grooveshop-storefront-ui-node-nuxt](https://github.com/vasilistotskas/grooveshop-storefront-ui-node-nuxt): Nuxt server-rendered storefront for every store
- [grooveshop-media-stream](https://github.com/vasilistotskas/grooveshop-media-stream): NestJS image processing and caching service
- [grooveshop-agent-gateway](https://github.com/vasilistotskas/grooveshop-agent-gateway): Go gateway for AI agents (MCP, UCP, ACP), catalogue feeds and the storefront chat
- grooveshop-infrastructure (private): Kubernetes manifests deployed by Argo CD
- [grooveshop-docs](https://github.com/vasilistotskas/grooveshop-docs): the documentation site at docs.grooveshop.space

## Licence

Source-available under the [PolyForm Strict License 1.0.0](LICENSE.md): you may use it for noncommercial purposes; you may not distribute it or make changes or new works based on it. Commercial use needs a separate licence from the author.
