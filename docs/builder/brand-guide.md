# Page builder: brand guide

Each store can keep a single **brand guide** (`builder.BrandGuide`) that
describes its voice, form of address, protected terms and per-language
writing rules. Source: `src/builder/models.py` (`BrandGuide`,
`FormOfAddress`), `src/builder/brand_guide.py` (validation, persistence,
history, restore and chat projection), `src/builder/views/brand_guide.py`
(staff API), `src/agent/views.py` (`AgentInternalBrandGuideView`),
`src/builder/serializers.py`, `src/builder/admin.py` (`BrandGuideAdmin`),
`src/devtools/anonymise/rules.py`. The code wins over this page.

## Model and storage

`BrandGuide` lives in each store's schema (`TENANT_APPS`), with a database
singleton constraint (`builder_brand_guide_singleton`, a unique constraint
on a constant expression) so a store can hold at most one row. Storing
every language in a single row's `languages` JSON field means one
`django-simple-history` entry (`HistoricalBrandGuide`) versions the whole
guide and a restore is atomic.

Fields:

- `form_of_address`: `formal` (εσείς, default) or `informal` (εσύ). Governs
  Greek copy.
- `never_translate`: JSON list of terms (brand names, product lines) kept
  verbatim across languages.
- `languages`: JSON object keyed by language code (`{"<lang>": {"about",
  "tone", "avoid", "examples"}}`).
- `revision`: positive integer starting at `1` on the first save and
  incremented on every save or restore (the `If-Match` / `ETag` value).
  Before any row exists, the API reports revision `0`.
- `updated_by_staff_id` / `updated_by_staff` (`StaffActor`) and
  `HistoricalRecords` with `history_user_getter` / `history_user_setter`,
  matching `texts.TextOverride`.

## Validation and caps

`src/builder/brand_guide.py` is the only writer. `validate_guide` runs
before anything is written and refuses with DRF `ValidationError` codes
(`docs/error-contract.md`):

| Field | Cap | Notes |
|---|---|---|
| `languages.<lang>.about` | 600 characters | optional |
| `languages.<lang>.tone` | 800 characters | required (non-empty) in every language of `Tenant.served_locales`; optional in other languages of `settings.LANGUAGES` |
| `languages.<lang>.avoid` | 800 characters | optional |
| `languages.<lang>.examples` | 5 items, 300 characters each | empty strings are dropped after normalisation |
| `never_translate` | 100 terms, 64 characters each | no empty terms; case-insensitive duplicates refused |

- Every language key must be in `settings.LANGUAGES` (`unsupported_language`).
- Every string is normalised: CRLF and CR become LF, leading and trailing
  whitespace is stripped.
- Unknown keys at the top level or inside a language entry are refused
  (`unknown_field`), never ignored.
- The caps are returned under `limits` in `GET builder/brand-guide` so the
  storefront editor never hardcodes them, and they bound the prompt block
  the agent gateway renders (roughly 4,000 characters per language).

## Staff API

All routes live under `/api/v1/builder/` (`src/builder/urls.py`), behind
`StaffView` / `StaffListView` (`StaffBearer` and `/mcp/admin` tokens both
reach them) with `queryset = BrandGuide.objects.none()` so
`StoreStaffModelPermissions` enforces `builder.*_brandguide`:

- `GET /api/v1/builder/brand-guide`: returns `{revision, formOfAddress,
  neverTranslate, languages, servedLanguages, limits, updatedAt,
  updatedBy}` with `ETag: "<revision>"`. When no row exists yet, returns
  defaults with `revision: 0`, `updatedAt: null`, `updatedBy: null`.
- `PUT /api/v1/builder/brand-guide` (requires `If-Match`): replaces the
  whole guide and returns the `GET` shape with the new `ETag`. Missing
  `If-Match` is `428 precondition_required`; a stale revision is `409
  revision_conflict` with `currentRevision`, `updatedBy` and `updatedAt`.
- `GET /api/v1/builder/brand-guide/history`: paginated history newest
  first (`{id, revision, updatedAt, updatedBy}`).
- `GET /api/v1/builder/brand-guide/history/<history_id>`: one historical
  snapshot in the `GET` shape (`404` if missing).
- `POST /api/v1/builder/brand-guide/history/<history_id>/restore` (requires
  `If-Match`): re-validates the snapshot against today's `served_locales`
  and writes a new revision and history row (never rewinding `revision`).
  If the snapshot no longer validates, nothing is written and `400` is
  returned.

## Permissions and AI apps

`builder` is in `STORE_SETTINGS_APP_LABELS` and `STAFF_READ_ONLY_APP_LABELS`
(`src/tenant/role_scopes.py`):

- **Store ADMIN and OWNER** may read, save and restore the brand guide.
- **Store STAFF** may read the guide and its history, and are refused
  (`403`) on `PUT` and `POST .../restore`.
- **AI apps** (`StaffAgentTokenAuthentication`) may read the guide and its
  history with `admin:builder:read` (or `admin:builder:write`). Even with
  `admin:builder:write`, both `save_guide` and `restore_guide` call
  `require_person(user)` first and refuse writes with `403
  agent_cannot_publish`.

## Store admin

`BrandGuideAdmin` (`src/builder/admin.py`) registers `BrandGuide`
view-only: add, change and delete are refused. The form, the history and
restore are the API above, used by the storefront page builder's Brand voice
panel. It is not a `SimpleHistoryAdmin`: django-simple-history's admin history page
calls `select_related()` with no fields on a model without foreign keys,
which Django deprecates.

## How AI tools read it

The agent gateway reads `GET /api/v1/builder/brand-guide` for the
editor assistant's system prompt and exposes a read-only `get_brand_guide`
tool on `/mcp/admin`. `BrandGuide` is never placed on `Tenant` or
`tenant/resolve`.

For the shoppers' chat assistant, the gateway reads
`GET /api/v1/agent/internal/brand-guide` (`AgentInternalBrandGuideView` in
`src/agent/views.py`, resolved to the store by the request host):

- Gated by `InternalTokenAuthentication` (`X-Internal-Token`); any caller
  without the shared secret gets `404`.
- Controlled by the store setting `CHAT_BRAND_GUIDE_ENABLED` (Store
  Settings, off by default). While it is off or no guide is saved, the
  route answers `200` with `{"enabled": false}` and nothing of the guide.
- When on with a saved guide, it returns `enabled: true`, `revision`,
  `formOfAddress`, `neverTranslate`, and for each language in
  `Tenant.served_locales` that has an entry: `about`, `tone` and
  `examples`. The `languages` object is emitted in the store's
  `Tenant.served_locales` order; a client that needs a deterministic order
  keeps that key order or sorts the keys itself (JSON object key order is
  not preserved by every parser, such as Go's `map`). It never returns
  `avoid`, unserved languages, `updatedAt` or `updatedBy`.
