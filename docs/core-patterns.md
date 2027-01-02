# Core base classes and patterns

The shared models, viewsets, managers, filters, permissions and admin rules of `src/core/` and each app's
admin. Read the section you need before you write a model, an endpoint, a filter, a permission or an admin
page.

## Abstract models

All in `src/core/models.py`. A domain model composes several, for example
`Product(SoftDeleteModel, TranslatableModel, TimeStampMixinModel, UUIDModel, MetaDataModel, TaggedModel)` with
`ProductTranslation(TranslatedFieldsModel, SeoTranslationModel, IndexMixin)`.

| Model | Gives |
|---|---|
| `TimeStampMixinModel` | `created_at` and `updated_at`, indexed |
| `UUIDModel` | A UUID4 for external and guest access |
| `PublishableModel` | `is_published`, `published_at`, and `PublishableManager.published()` |
| `MetaDataModel` | `metadata` and `private_metadata` JSON fields with GIN indexes |
| `SeoTranslationModel` | `seo_title`, `seo_description`, `seo_keywords` ([below](#seo-fields)) |
| `SortableModel` | A place in a list ([below](#places-in-a-list)) |
| `TreeModel` | A node of an MPTT tree ([below](#trees)) |
| `SoftDeleteModel` | `is_deleted` and `deleted_at` ([below](#soft-delete)) |
| `TranslatableModel` | django-parler's, for every model with translated texts ([below](#translated-models)) |

### SEO fields

Put them on the parler **translations** model, never on the shared row. Inherit the class on an explicit
`TranslatedFieldsModel`, or spread `**SeoTranslationModel.translated_fields()` into `TranslatedFields(...)`. The
fields are NOT NULL with `default=""` and `db_default=""`, so they can join an existing table while the release
still serving inserts without them ([migrations](migrations.md)).

### Places in a list

`sort_order` is a place among the rows that share the fields in `ordering_scope` (a category's parent, a
photo's product, a region's country; none means the whole table).

- **Only the order of places means anything.** Order by `("sort_order", "pk")`, never by the place alone
  (`tests/unit/core/test_places_in_a_list.py`), and never show a place as a rank. A deletion leaves a gap and
  two new rows can get the same place; the key settles it, so nothing locks or waits.
- A tree lists its nodes the same way: `order_insertion_by = ["sort_order", "id"]`. A new node that brings a
  place another has is the exception: it has no key yet when MPTT finds its spot, so the tree has it before
  the older one and the list after it, until `put_in_order` parts them.
- A new row without a place, or a row moved to another list, goes last there. A new row with a place keeps it.
- `put_in_order(pks)` is the one way to move rows. `pks` may be one page of the list; the other rows keep their
  spots (the admin's drag, the blog's `reorder`, the pictures of an import).

### Trees

A node that comes, goes or moves writes the tree numbers of other nodes. So such writers take turns, with one
lock per model and store, held to the commit. `save()`, `delete()` and a queryset `delete()` take it.

**Code that locks a row and may then move or delete it calls `lock_trees_of(model)` first**, or the two can wait
for each other. The API's updates and the undo of an import do. The admin's change page does for its model and
its inlines, so a post's page takes the comments' tree
(`tests/integration/core/test_tree_writers_take_turns.py`).

### Soft delete

- `SoftDeleteManager` has `.all_with_deleted()` and `.deleted_only()`. Its querysets have `.restore()` and
  `.hard_delete()`.
- A bulk `queryset.delete()` soft-deletes row by row, as `instance.delete()` does. Only `hard_delete()` removes
  rows. The behaviour is in `core.mixins.soft_delete`.

### Translated models

- `delete()` keeps the row's texts on the instance, so the admin history can name a deleted row.
- A `__str__` reads a translated text in any language and has words of its own for a row without one
  (`tests/unit/core/test_names_of_translated_rows.py`).

## API views

`BaseModelViewSet` (`src/core/api/views.py`) combines `LockObjectForUpdateMixin`, `RouterActionOverridesMixin`,
`RequestResponseSerializerMixin`, `TranslationsModelViewSet` and `PaginationModelViewSet`.

- `serializers_config` maps each action to an `ActionConfig`: its request and response serializers.
- It handles multipart translation data (`TranslationsProcessingMixin`).
- A row that another request deleted between lookup and deletion answers `404`. The count `delete()` returns
  tells, so an override of `delete()` returns it. `BaseModelAdmin` shows Django's "doesn't exist" message and
  writes no second history line.

### Lock the row before you write it

Create and update are atomic. **Every write action on the row the URL names reads it with
`get_object_for_update()` inside its transaction**, so a full-row save cannot overwrite a concurrent write.

- `BaseModelViewSet.update` does it, and an override reaches it through `super()`. So do
  `TenantAdminViewSet.update` and custom write actions such as the blog likes.
- It locks with `SELECT ... FOR NO KEY UPDATE` before `get_object()` reads. If no row matched, it locks the row
  `get_object()` found and reads it again.
- A service that saves a whole row it was handed (`builder.media_services.update_asset`) locks and re-reads it
  first.
- The lock is held through validation and file handling. A long upload in a `PATCH` delays whatever needs the
  same row, such as a settlement.

### Extra actions and URL confs

URL confs wire actions by hand (`ViewSet.as_view({"post": "create_checkout_session"})`), not through a router.
`RouterActionOverridesMixin` applies each `@action(...)` argument (`throttle_classes`, `permission_classes`,
`pagination_class`, `queryset`) as a router would. A viewset not built on `BaseModelViewSet` includes it.
`tests/unit/core/test_routes_apply_action_overrides.py` fails for a route that drops one.

### Action config

- `ActionConfig` (`src/core/api/action_config.py`): per-action serializers and OpenAPI metadata.
- `crud_config()`: the shorthand for the standard CRUD mapping.
- `create_schema_view_config()`: builds `@extend_schema` decorators from the model's verbose names.
- The shared translations field is `TranslatedFieldExtended` (`src/core/utils/serializers.py`).

## Managers and querysets

In `src/core/managers/`. ViewSets call `Model.objects.for_list()` or `.for_detail()` by action.

| Classes | Use for |
|---|---|
| `OptimizedManager`, `OptimizedQuerySet` | Override `for_list()` and `for_detail()` with `select_related` and `prefetch_related` |
| `TranslatableOptimizedManager`, `TranslatableOptimizedQuerySet` | Parler models; adds `with_translations()` |
| `TreeTranslatableManager`, `TreeTranslatableQuerySet` | MPTT plus parler (categories) |

## Filters

In `src/core/filters/`.

- `TimeStampFilterMixin`, `UUIDFilterMixin`, `SortableFilterMixin`, `MetaDataFilterMixin` (`core.py`). Each is a
  real `FilterSet`, because django-filter silently drops plain-class mixins.
- `CamelCaseFilterMixin` converts query parameter names. Bases: `CamelCaseTimeStampFilterSet`,
  `CamelCasePublishableTimeStampFilterSet` (`camel_case_filters.py`).
- `DaysFilter` (`days.py`): a "last N days" window, a whole number from 0 to `MAX_WINDOW_DAYS`. Anything else is a
  `400`, so the date it reaches back to exists. A plain `NumberFilter` hands over a `Decimal`, which
  `timedelta` refuses.

## Pagination

`?pagination_type=` selects `pageNumber` (default), `cursor` or `limitOffset` (`src/core/pagination/`). All
answer `{links, count, total_pages, page_size, page_total_results, results}`, and all but `cursor` add
`page`.

## Reading input

### Numbers from a request

Use `parse_id` (a positive record id), `parse_count` (0 or more) from `src/core/utils/ids.py`, or `parse_size`
(`sizes.py`) for a number from a query string, form, header or remote answer. Never `isdigit()` then `int()`:
`"²".isdigit()` is true, and `int()` raises on more than 4300 digits.

They return `None` for a bad value; the caller answers `400`, or ignores a malformed header. `parse_size`
saturates, since a length past every limit is over each of them.

### Default translation

Mix `RequiredDefaultTranslationMixin` into a `TranslatableModelSerializer` and set
`required_translation_field`. It requires the `PARLER_DEFAULT_LANGUAGE_CODE` translation with that field
filled; other languages stay optional. Never hardcode a language code: the default is `el` and the set can
change.

### Email addresses

One mailbox has one form (`src/core/utils/email.py`). ASCII letters fold, and so does the case of a domain's
letters. Any other difference before the `@` is another mailbox.

- Fold with `fold_mailbox`, never `str.lower` or `casefold`, which turn some non-ASCII letters into ASCII ones.
- Compare in the database with `email__same_mailbox`, never `__iexact`. The unique index
  `user_sub_unique_guest_mailbox_topic` uses the same `AsciiLower`.
- `core.signals.address` stores a domain with non-ASCII letters lower-cased (`normalise_address`), as allauth
  and Django store accounts. `str.lower` runs on the domain as one string, since a Greek sigma's small form
  depends on its neighbours.
- `queryset.update()` and `bulk_create` send no signal. Pass them only addresses already stored, or blank.
- A key derived from an address (`emails.optout.address_hash`) hashes `fold_mailbox`.
- `UserAccount.clean()` normalises too, so the admin forms check "taken" in the form that is saved
  (`tests/unit/core/test_stored_addresses.py`).

## Permissions

`src/core/api/permissions.py`.

- **`request.user.is_staff` alone is never an authorization signal.** On a store it is a customer row. The
  platform API's `IsPlatformOperator` (`src/tenant/views.py`) accepts it only with `is_superuser` and a platform
  staff session.
- `IsOwnerOrAdmin` and `IsOwnerOrAdminOrGuest` check `user`, `owner` or `created_by`. The staff bypass is
  `tenant.membership.is_store_staff`, and it applies only where the view names the action in `staff_actions`.
  Elsewhere a platform identity is a visitor ([staff identity](api-staff-identity.md)).
- Store-scoped write routes use `StoreStaffModelPermissions`.
- `IsOwnerOrAdminOrGuest` also opens a guest order with `?uuid=` or a `uuid` URL argument
  (`Order.opens_for_guest`).

### Anonymous access in the OpenAPI document

A public view spells `[AllowAny]`, never `[]`. A permission of ours that can pass an anonymous caller sets
`admits_anonymous = True` (`IsOwnerOrAdminOrGuest`, `IsTenantFeatureEnabled`, `IsSettingEnabled`,
`AgentBuilderAccess`); one that needs a sign-in never does.

The schema then lists `{}` (no credentials) beside the token schemes when every permission of the action is
`AllowAny` or carries the marker. `tests/integration/core/test_public_endpoints_documented.py` checks every
operation.

## Custom fields

`ImageAndSvgField` takes images and SVG. `MeasurementField` stores a physical measurement with unit conversion.

## Admin

### Numbers typed in the admin

The marks decide, never the page's language: `24,90` and `24.90` are one price, and `1.234,50` and
`1,234.50` are both 1234.50. `1.234` and `1,234` are refused, since each can be 1234 or 1.234. A whole number
written `1.000` is refused too. The full table is in the docstring of `src/core/utils/numbers.py`.

- `admin.base.NUMBER_OVERRIDES` gives the typed fields (`src/core/forms/numbers.py`) to every whole, decimal,
  float and money column of a `BaseModelAdmin` and its inlines. A form's own decimal field uses
  `TypedDecimalField` (`tests/unit/admin/test_form_fields.py`).
- A box accepts the unclear text it showed itself (a weight of 1.234 g), so an untouched page saves.
- A from-to list filter is `admin.filters.NumberRangeFilter`, or `NumberRangeListFilter` /
  `AnnotatedRangeFilter` for an annotated value, with `whole_numbers = True` for counts. An unreadable bound shows
  no row and says why. Unfold's slider drops bad bounds, so no admin uses it.
- The B2B price list and the catalogue import follow the same rules.

### A refused form

A `clean` or save may be asked about a refused form. Read `cleaned_data` with `.get`, a relation only after its
`_id`, and a parent's rows only once it is saved (`instance._state.adding`).

- An emptied JSON box of a never-null column is the column's default (`src/core/forms/json_value.py`).
- A key people type (a country's code) is read-only once saved, since Django would insert a second row.
- An admin of rows nobody adds by hand takes `admin.mixins.NotAddedByHandMixin`, or `ReadOnlyRecordMixin` where
  nobody changes them either. Deleting is `has_delete_permission`'s.

`tests/unit/admin/test_refused_forms.py` posts an empty form to every add page.

### A change page saved over a row that moves

A form posts what it showed when it was opened, so saving an older page would undo what others wrote.
`BaseModelAdmin` judges every change page and inline field by field (`src/admin/older_page.py`). Each page sends
a keyed digest of what each box showed, in a hidden `_shown` box.

| The box | What a save does |
|---|---|
| Nobody edited it | Keeps the value the row has now; not logged as a change |
| You edited it and so did someone else | Refused. The box holds the new value, the message what you typed (long or rich text is shown to copy) |
| The row already holds what you typed | Saved, such as a second click on Save |
| The page sends no `_shown` | Refused for every value that differs from now |

- Boxes that mean one thing together (a net quantity and unit) go in the form's `judged_together`.
- A deleted inline row stays deleted; it is refused only if edited here. Deleting a rewritten row, or "Clear"
  of a replaced file, asks once.
- The row is locked from before the form reads it to the commit (`admin.mixins.RowLockedOnSaveAdmin`). Order
  and carrier admins lock the order first (`shipping.admin_locks`). An admin whose model has writers that
  take another lock first names it in `lock_first` (a post's series, redirects, a membership's store).
- A list with editable cells sends what each showed, and each such list has one editable cell.
- `admin.bulk.update_each` locks its rows before reading, since a save's history row copies the whole object.

**Whole sections (inlines)** can appear or vanish while a page is open (the courier's, a feature's
`FeatureInline`).

- One that appeared is not judged or saved.
- One that vanished is never saved. Anything entered in it, a chosen file included, refuses the save once with
  one message (`src/admin/gone_sections.py`).
- An admin whose `get_inlines` adds sections names them in `possible_inlines()` (`OrderAdmin`), and one that
  overrides `get_form` passes `change` on.
- A read-only section says nothing in `_shown`.

A message names a row (a customer, a category) only to someone who may view its model
(`OlderPageForm.may_see`). A new admin or field needs nothing:
`tests/unit/admin/test_older_page_of_every_admin.py` opens every change page and fails for a widget whose
untouched box counts as an edit. Widgets that rewrite their value in the browser (TinyMCE, JSON forms) are
compared in `older_page._plain`.

Not covered: forms filled by code, chosen files, hidden boxes, the blocks of a newsletter campaign (the whole
save is refused, `RefusedWholeForm`), and the history's "Revert" page.

### The admin on a phone

Under 640 px (Unfold's `sm`) lists show rows as cards (`src/admin/cards.py`,
`src/core/templates/admin/change_list_results.html`, `src/static/css/admin.css`). It stays one table with ARIA
roles, because a browser may drop a table's meaning with its `display`.

- `card_columns` names at most four columns of `list_display`. The first is the title and must link to the
  record; a first column that links to another record needs `list_display_links`. Empty means the first four
  columns, not counting a hidden ordering column.
- `card_subtitle` adds one column under the title without its name.
- A `list_editable` column must be on the card. An override of `list_display` overrides `card_columns` too.
- `tests/unit/admin/test_cards.py` checks every registered admin.

Below 1024 px only Save sticks to the bottom. `src/static/admin/js/button_names.js` makes pointer-only
controls usable by keyboard and names icon-only buttons by icon. A new icon of Unfold's needs a line in
`src/core/templates/admin/button_names.html`; a button of ours gets its own `aria-label`.

- `admin.css` is in no cascade layer, so it beats Unfold's utilities. A phone rule goes there, never into a
  copied template.
- Card rules reach the list's rows with child selectors (`.card-list > table > ...`), because an expanded row
  can hold its own table.
- `tests/unit/admin/test_unfold_copies.py` lists the copied Unfold templates and fails when an upgrade changes
  one.

### Admin actions

- **Every action passes `permissions=[...]`:** `change` for an edit, `add` for a copy, `delete` for a deletion,
  `view` only for a named read-only one. Unfold serves list, row and detail actions at their own URLs behind
  the login and that argument alone (`tests/unit/admin/test_actions_declare_permissions.py`).
- A list, row or detail action confirms first and acts only on `POST`. Give it `dialog=ActionDialog(...)`, and the
  body answers with `admin.responses.hx_redirect`. A download or redirect is named in the admin's
  `read_actions` instead (`tests/unit/admin/test_actions_confirm.py`).
- A detail action's `has_<perm>_permission` receives the object id, a string. Look the row up by it
  (`OrderAdmin.has_confirm_payment_permission`).
- A third-party package's admin on a store site belongs to an app in
  `tenant.role_scopes.PLATFORM_ONLY_APP_LABELS` and is named in `THIRD_PARTY_ADMINS`. A URL it serves itself is
  in `THIRD_PARTY_URLS` with its check (dj-stripe: `admin.mixins.StripeMirrorModelAdmin`).

### Charts

- No option names a colour. `src/static/admin/js/chart_colors.js` reads the canvas colour
  (`canvas.chart` in `admin.css`) and each dataset's `var(--color-...)` again on every draw, so charts follow the
  theme.
- Amounts: `admin.dashboard.base.bar_chart_options(currency=True)` passes the symbol and language to
  `chart_money.js`, which formats like `admin.displays.money` (`€4.000` in Greek). `Intl` alone puts the euro
  sign after a Greek amount.
- A format Django has wrong for a language is corrected in `src/core/formats/<language>/formats.py` (the Greek
  week starts on Monday).
