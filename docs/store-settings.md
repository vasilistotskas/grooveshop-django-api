# Store settings

The per-store values an owner edits in the admin: how code reads them, how a client gets them, and how
they are validated. Read this before you add a setting or change its shape. The `*_ENABLED` switches that
turn features on are in [store features](store-features.md).

| File | What it does |
|---|---|
| `src/settings/store_settings.py` | `EXTRA_SETTINGS_DEFAULTS`: every setting, its default, validator and admin text |
| `src/core/store_settings.py` | `store_setting`, `store_settings`, `PUBLIC_SETTING_KEYS` |
| `src/core/store_setting_shapes.py` | structured settings and the typed public response |
| `src/core/setting_validators.py` | validators of plain numbers |
| `src/tenant/settings_metadata.py` | copies each validator path into every store's row |
| `src/admin/store_settings.py`, `src/admin/setting_texts.py` | the admin list and its texts |

## Reading a setting

Read it only through `core.store_settings.store_setting`, or `store_settings` for several at once. A store
with no row reads the value declared in `EXTRA_SETTINGS_DEFAULTS`, the one place a default lives,
including whether a gate fails open or closed. An undeclared name raises.

## What a client gets

`GET /api/v1/settings/public` returns every public key, resolved the same way, so a client has no default
of its own. The response has:

| Part | Holds |
|---|---|
| `settings` | every public value as a string |
| `values` | each plain setting typed, as its declaration types it, such as `giftCardMinAmount: number` |
| one key per structured setting | `announcementBar`, `authPanel`, `fundingBanner`, `storeOffices`, `businessHours` |

- **No feature or preference switch is public** (`PUBLIC_SETTING_KEYS`, enforced by
  `tests/integration/core/test_settings_public_api.py`). A client reads a switch from `TenantConfig`.
- **A new public setting gets its typed field by being declared.** A type with no field raises at import.
  Only the exceptions are written down (`_FIELD_OVERRIDES`: coordinates and return fees).
- Two keys are derived, not stored:
  - `withdrawalPeriodDays`, the period an order placed now records (from `RETURN_WINDOW_DAYS`);
  - `withdrawalTakesGiftCards`, true when gift cards are on or the store has a paid gift card purchase.
    The switch alone would hide the right of someone who bought before the store stopped.

## Structured settings

`ANNOUNCEMENT_BAR`, `AUTH_PANEL`, `FUNDING_BANNER`, `STORE_OFFICES` and `BUSINESS_HOURS` are serializers
in `STRUCTURED_SETTINGS`. One class validates the admin's save, is the schema of the typed key, and
produces the value served. `null`, or `[]` for offices, means nothing is configured.

- **Strict.** An unknown key, a wrong type (`"true"`, `5` for text) or a snake_case key is refused. Stored
  keys are camelCase, as served.
- **A stored value that is not its shape fails the request** (500 `settings_unavailable`). It is never
  served as something else.
- `manage.py check_store_settings` runs in PreSync, after `migrate_schemas`, and fails the deploy when any
  store holds a value its validator refuses. A shape change ships with a data migration of the stored
  values.

To add one, write a serializer, a registry row, a field on `PublicSettingsSerializer` and an example in
`tests/integration/core/test_public_settings_typed.py`. The storefront generates its parser from
`schema.yml`.

## Validators

A setting's `"validator"` is a dotted path to a function. A structured setting's is a one-line call to
`is_valid_structured`. A plain number's lives in `core.setting_validators`, and
`tests/unit/core/test_setting_validators.py` fails for a number setting without one.

**A new validator function ships one release before its path is attached.**
`sync_setting_metadata` writes the path into every store's row during PreSync, before the new pods roll.
The old pods import it on every save and raise `ValueError` when it is missing, so attaching it in the
same release fails every save until the rollout ends.

1. Release N adds the function.
2. Release N+1, once N is in production, names it on the declaration.

A path never moves once attached, so validators live in modules named for their purpose, such as
`loyalty.setting_validators`.

## What the shop owner reads

Beside each default are `subject`, `label`, `help`, `unit`, `none`, `choices` and `example` (the head of
`src/settings/store_settings.py` says what each is). They are in English, with Greek in the catalogue, and
never reach a store's row, so a text changes with its release.

- Write the text from the code that **reads** the setting.
- State the range the validator accepts, and what a wrong value costs: a tax duty, money, a deletion, a
  customer's consent.
- `tests/unit/admin/test_setting_texts.py` fails for a setting without a label, help or subject in both
  languages.

## The settings list in the admin

The settings are one list by subject, with each value in words and one box on a setting's own page. Nobody
adds or deletes one: a setting the code does not declare is read by nothing.

- The `platform` subject (demo accounts, some technical limits) is hidden from a store's own team, in the
  list, the search and the change page.
- Likewise the store profile (`TenantAdmin`) leaves out every field not in `TENANT_SELF_EDITABLE_FIELDS`,
  except its plan and the `display_*` rows made for it.
- An alert names a setting by the same text as the list, and never one its reader cannot open.
- The list and the ⌘K palette search with `setting_texts.matching_names`: names, texts, subjects and code
  names, in every admin language, ignoring case and accents, and Greek typed in Latin letters.
