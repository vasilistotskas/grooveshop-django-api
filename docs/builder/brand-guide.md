# Page builder: brand guide

A store keeps one **brand guide**: its voice, form of address, protected terms and per-language
writing rules, which the AI tools follow. Read this before changing the model, its limits, its
staff API or what the chat reads of it.

| File | What it does |
|---|---|
| `src/builder/models.py` | `BrandGuide`, `FormOfAddress` |
| `src/builder/brand_guide.py` | The only writer: validation, history, restore, the chat's view |
| `src/builder/views/brand_guide.py` | The staff API |
| `src/agent/views.py` | `AgentInternalBrandGuideView`, what the shoppers' chat reads |
| `src/builder/serializers.py`, `src/builder/admin.py` | Request and response shapes, the view-only admin page |
| `src/devtools/anonymise/exemptions.py` | Why a staging refresh keeps the guide |

The code wins over this page.

## What is stored

`BrandGuide` lives in each store's schema. A unique constraint on a constant
(`builder_brand_guide_singleton`) allows one row per store. All languages sit in one `languages` JSON
field, so one history entry (`HistoricalBrandGuide`) versions the whole guide and a restore is atomic.

| Field | Content |
|---|---|
| `form_of_address` | `formal` (εσείς, the default) or `informal` (εσύ). It governs Greek copy |
| `never_translate` | Terms, such as brand names and product lines, kept as written in every language |
| `languages` | `{"<lang>": {"about", "tone", "avoid", "examples"}}` |
| `revision` | Starts at 1 on the first save and grows on every save or restore. It is the `ETag` and `If-Match` value. With no row the API says `0` |
| `updated_by_staff` | The platform staff member who saved last, as on `texts.TextOverride` |

## Validation and limits

`validate_guide` runs before anything is written. It refuses with DRF `ValidationError` codes
([`error-contract.md`](../error-contract.md)).

| Field | Limit | Notes |
|---|---|---|
| `languages.<lang>.about` | 600 characters | Optional |
| `languages.<lang>.tone` | 800 characters | Required for every language in `Tenant.served_locales`, optional for the other `settings.LANGUAGES` |
| `languages.<lang>.avoid` | 800 characters | Optional |
| `languages.<lang>.examples` | 5 items of 300 characters | Empty strings are dropped |
| `never_translate` | 100 terms of 64 characters | No empty term, no duplicate ignoring case |

- A language key outside `settings.LANGUAGES` is refused (`unsupported_language`).
- Line endings become LF and surrounding whitespace is stripped.
- An unknown key, at the top level or in a language entry, is refused (`unknown_field`), never
  ignored.
- `GET builder/brand-guide` returns the limits as `limits`, so the editor does not hardcode them. They
  also bound the prompt the agent gateway builds, at about 4,000 characters per language.

## Staff API

All routes are under `/api/v1/builder/`. Staff and AI apps on `/mcp/admin` reach them, and
`StoreStaffModelPermissions` enforces `builder.*_brandguide`.

| Route | What it does |
|---|---|
| `GET brand-guide` | `{revision, formOfAddress, neverTranslate, languages, servedLanguages, limits, updatedAt, updatedBy}` with `ETag: "<revision>"`. With no row: defaults, `revision: 0`, `updatedAt` and `updatedBy` `null` |
| `PUT brand-guide` | Replaces the whole guide and returns the same shape with the new `ETag`. Needs `If-Match` |
| `GET brand-guide/history` | Paginated, newest first: `{id, revision, updatedAt, updatedBy}` |
| `GET brand-guide/history/<history_id>` | One snapshot in the `GET brand-guide` shape, or `404` |
| `POST brand-guide/history/<history_id>/restore` | Writes the snapshot as a new revision. Needs `If-Match` |

- Without `If-Match` a write is `428 precondition_required`. With a stale revision it is `409
  revision_conflict`, with `currentRevision`, `updatedBy` and `updatedAt`.
- A restore validates the snapshot against today's served languages. If it fails, nothing is written
  and the answer is `400`. The revision number never goes back.

## Who may do what

`builder` is in `STORE_SETTINGS_APP_LABELS` and `STAFF_READ_ONLY_APP_LABELS`
(`src/tenant/role_scopes.py`).

| Who | Read guide and history | Save and restore |
|---|---|---|
| Store `ADMIN` and `OWNER` | Yes | Yes |
| Store `STAFF` | Yes | No, `403` |
| AI app with `admin:builder:read` or `admin:builder:write` | Yes | No, `403 agent_cannot_publish` |

A person saves: `save_guide` and `restore_guide` call `require_person` first, whatever scope an AI
app holds.

The Django admin (`BrandGuideAdmin`) is view only. The form, history and restore are the storefront
editor's Brand voice panel. It is not a `SimpleHistoryAdmin`, because that history page calls
`select_related()` with no fields on a model without foreign keys, which Django deprecates.

## How AI tools read it

`BrandGuide` is never part of `Tenant` or `tenant/resolve`.

- **Editor assistant and `/mcp/admin`:** the agent gateway reads `GET builder/brand-guide` for the
  assistant's system prompt, and offers a read-only `get_brand_guide` tool.
- **Shoppers' chat:** the gateway reads `GET /api/v1/agent/internal/brand-guide`
  (`AgentInternalBrandGuideView`), for the store of the request host.

For the chat route:

- It needs the shared secret in `X-Internal-Token`. Any other caller gets `404`.
- The store setting `CHAT_BRAND_GUIDE_ENABLED` controls it, off by default. While it is off, or no
  guide is saved, the answer is `200 {"enabled": false}`.
- Otherwise it returns `enabled`, `revision`, `formOfAddress`, `neverTranslate` and `languages`.
- `languages` holds `about`, `tone` and `examples` for each served language the guide has, in
  `Tenant.served_locales` order. JSON key order is not kept by every parser (a Go `map` drops it), so a
  client that needs an order keeps it or sorts the keys.
- It never returns `avoid`, unserved languages, `updatedAt` or `updatedBy`.
