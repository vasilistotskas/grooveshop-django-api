# Store-editable texts

A store changes the wording of its own storefront, per language, from one editor page in its admin. Read
this before you change `src/texts/` or add another text surface.

| File | What it does |
|---|---|
| `src/texts/models.py` | `TextOverride` |
| `src/texts/storefront.py` | asks the storefront what can be edited and whether a value is valid |
| `src/texts/validation.py`, `src/texts/services.py` | the refusals, and the only writer |
| `src/texts/editor.py`, `src/texts/admin.py`, `src/texts/areas.py` | the editor page |
| `src/texts/views.py` | the public read |
| `src/texts/cache_surfaces.py`, `src/tenant/signals.py` | what a save invalidates |

## What is stored

`TextOverride(surface, namespace, key, language, value, updated_by_staff_id)` in each store's own schema
(`texts` is a tenant app), unique on `(surface, namespace, key, language)`, with history.

- Only edited texts have a row. Otherwise the storefront's default applies.
- `namespace` and `key` are the storefront's own ids, so nothing here is a foreign key.
- `surface` is `storefront`, the only value of `TextSurface`.
- The staff member is a platform identity, so it is a plain id read through `updated_by_staff`.

## What can be edited

The storefront's locale files and component `<i18n>` blocks are the one source of every text. Django keeps
no copy of the list or the message syntax. It asks the storefront at `NUXT_INTERNAL_BASE_URL`.

| Call | Answer |
|---|---|
| `GET /api/texts/catalogue?schema=<schema>` | `{hash, locales, entries}`; each entry `{namespace, key, defaults, placeholders, locked}` |
| `POST /api/texts/validate` with `{namespace, key, locale, value, schema}` | 200 `{ok: true}`, or 422 `{ok: false, code, detail}` |

- The catalogue holds only what that store's design renders. Django keeps a copy per process and
  revalidates it with `If-None-Match` every `TEXTS_CATALOGUE_REVALIDATE_SECONDS`.
- **No fallback.** When the storefront cannot answer, no new value is saved (`storefront_unavailable`) and
  the editor says so. A reset only deletes rows, so it still happens.

## Saving

`src/texts/services.py` is the only writer. The admin has no add or change form.

1. The user needs `texts.change_textoverride`: a store's ADMIN and OWNER. STAFF see the editor read-only
   (`src/tenant/role_scopes.py`: `STORE_SETTINGS_APP_LABELS`, `STAFF_READ_ONLY_APP_LABELS`). Reset deletes a row but needs the same permission.
2. The value is normalised (CRLF to LF, trimmed). A blank is refused (`value_blank`), except in a
   language the text has no default in and no override, which is skipped. More than `TEXTS_MAX_VALUE_LENGTH`
   characters is refused (`value_too_long`).
3. The storefront decides `unknown_key`, `locked_key`, `syntax_error` and `placeholder_mismatch`. A
   language the storefront does not have is `unsupported_language`.

- Each refusal is a Django `ValidationError` with that code and a message in the admin's language.
- A value equal to the default removes the override.
- A save is all or nothing across languages.
- Restore validates the old value again, since the storefront may have changed.

A save bumps the store's `Tenant.cache_generation` and purges the `store_texts` cache surface: the
storefront's copy of the overrides (handler `textOverrides`), every rendered page, the tenant config and, through those, the
Cloudflare edge.

## Public read

`GET /api/v1/texts/overrides?language=<code>` (open to all) returns `{namespace: {key: text}}` for the
current store. The body is not camelCased, because the keys are the storefront's ids. A language the
storefront does not serve is `400 invalid_language`.

- It reads only the database and the cache, **never the storefront**. Every storefront render asks for
  it, so a slow storefront pod must not break text delivery.
- It is cached under `texts:overrides:<cache_generation>:<language>`, so a save is visible at once. A cold read is one query.
- The storefront ignores a key it locks or no longer has when it merges. Django filters neither.

## The editor

`/admin/texts/textoverride/` (sidebar: Content, "Storefront Texts"):

- search across key, defaults and the store's wording in every language;
- filters: area (`src/texts/areas.py` maps namespaces to names), "changed only", "missing a translation";
- for each text, the original above the store's version per language, placeholders as insertable chips,
  a character count and validation while typing;
- a link to the storefront page, reset to the original, change history and one-click restore;
- locked texts listed but disabled.

A text locked **after** a store reworded it keeps its row, which no shopper reads (`editor.live_overrides`).
The editor shows the platform's wording, says the old one is no longer used and offers only to remove it.
It is not counted as changed or translated, and search still finds it by the old wording.

## Working on the editor

It uses htmx fragments and Unfold components only. Unfold ships htmx 4, which differs from older versions:

- An attribute reaches child elements only when written `…:inherited`, such as `hx-headers:inherited` for
  the CSRF header on a row.
- A `from:` selector with a space is quoted, such as `from:'find select'`.
- Every status but 204 and 304 is swapped. An endpoint that must not replace its target answers 200 with
  `HX-Retarget` (`_unavailable_response`).
