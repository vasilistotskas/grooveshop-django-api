# Core Base Classes and Patterns

Reference for the shared abstract models, base viewsets, managers, filters, pagination, serializer helpers, permissions, and Unfold admin action rules in `src/core/` and each app's admin (`src/*/admin.py`, or the package `src/*/admin/`).

**Abstract models** (all in `src/core/models.py`):
- `TimeStampMixinModel` — `created_at`/`updated_at` with indexes
- `UUIDModel` — UUID4 field for external/guest access
- `SeoTranslationModel` — `seo_title`, `seo_description`, `seo_keywords`, for a model's parler **translations** model (never the shared row): inherit it on an explicit `TranslatedFieldsModel`, or spread `**SeoTranslationModel.translated_fields()` into `TranslatedFields(...)`. The fields are NOT NULL with `default=""` and no `db_default`: spread onto a table that already exists, give each copy `db_default=""` (`blog.models.category`), or the release still serving during a deploy cannot insert (`docs/migrations.md`)
- `SortableModel` — `sort_order` with atomic `move_up()`/`move_down()` using `select_for_update()`
- `PublishableModel` — `is_published`/`published_at` with `PublishableManager.published()` queryset
- `MetaDataModel` — `metadata`/`private_metadata` JSONFields with GinIndex
- `SoftDeleteModel` — `is_deleted`/`deleted_at` with `SoftDeleteManager` (`.all_with_deleted()` and `.deleted_only()` on the manager, `.restore()` and `.hard_delete()` on its querysets); the queryset and manager behaviour is `core.mixins.soft_delete` (`SoftDeleteQuerySetMixin`, `SoftDeleteManagerMixin`), so a bulk `queryset.delete()` soft-deletes as `instance.delete()` does and only `hard_delete()` removes rows

Domain models compose multiple mixins, e.g. `Product(SoftDeleteModel, TranslatableModel, TimeStampMixinModel, UUIDModel, MetaDataModel, TaggedModel)` with `ProductTranslation(TranslatedFieldsModel, SeoTranslationModel, IndexMixin)`.

**Base ViewSet** (`src/core/api/views.py: BaseModelViewSet`):
- Combines `RequestResponseSerializerMixin`, `TranslationsModelViewSet`, `PaginationModelViewSet`
- Uses `serializers_config` dict mapping actions to `ActionConfig` objects (separate request/response serializers per action)
- Supports three pagination strategies via `?pagination_type=` query param: `pageNumber` (default), `cursor`, `limitOffset`
- Handles multipart translation data via `TranslationsProcessingMixin`
- Atomic transactions on create/update: every write action on the row the URL addresses reads it with `LockObjectForUpdateMixin.get_object_for_update()` inside its transaction: `BaseModelViewSet.update` (an `update` override reaches it through `super()`), `TenantAdminViewSet.update` (not a `BaseModelViewSet`) and custom write actions such as the blog likes. It locks the addressed row with a bare `SELECT … FOR NO KEY UPDATE` before `get_object()` reads it, so the full-row save cannot overwrite a concurrent write, and when the lock matched no row it locks the row `get_object()` resolved and reads it again, so a row committed after the first lock query is not read unlocked; a service that saves a whole row it was handed (`builder.media_services.update_asset`) locks the row and reads it again first. The lock is held through validation and file handling (an image upload in a PATCH), so a long upload delays a settlement that needs the same row
- URL confs wire actions by hand (`ViewSet.as_view({"post": "create_checkout_session"})`), not through a router; `RouterActionOverridesMixin` (in `BaseModelViewSet`) applies each extra action's `@action(...)` arguments — `throttle_classes`, `permission_classes`, `pagination_class`, `queryset` — the way DRF's router would. A viewset not built on `BaseModelViewSet` must include it; `tests/unit/core/test_routes_apply_action_overrides.py` fails for any route that drops an override

**Optimized Managers** (`src/core/managers/`):
- `OptimizedManager`/`OptimizedQuerySet` — Override `for_list()` and `for_detail()` for select_related/prefetch_related
- `TranslatableOptimizedManager`/`TranslatableOptimizedQuerySet` — Adds `with_translations()` for parler
- `TreeTranslatableManager`/`TreeTranslatableQuerySet` — For MPTT + Parler models (categories)
- ViewSets call `Model.objects.for_list()` or `.for_detail()` based on action

**Composable FilterSets** (`src/core/filters/`):
- Mixin-based (`src/core/filters/core.py`): `TimeStampFilterMixin`, `UUIDFilterMixin`, `SortableFilterMixin`, `MetaDataFilterMixin` — each a real `FilterSet` subclass, because plain-class mixins were silently dropped by django-filter (see the module docstring)
- `DaysFilter` (`src/core/filters/days.py`): a "last N days" window as a whole number from 0 to `settings.MAX_WINDOW_DAYS`; anything else is a 400, so the date it reaches back to exists (a plain `NumberFilter` hands the method a `Decimal`, which `timedelta` refuses). Blog trending's `days` reads the same bound
- CamelCase variants (`src/core/filters/camel_case_filters.py`): `CamelCaseFilterMixin` auto-converts query param names; bases `CamelCaseTimeStampFilterSet` and `CamelCasePublishableTimeStampFilterSet`

**Numbers from a request** (`src/core/utils/ids.py`, `sizes.py`): `int()` raises `ValueError` for a decimal string of more than 4300 digits, and `str.isdigit()` is true for `²`, so a number read from a query string, a form, a header or a remote answer goes through `parse_id` (a positive record id), `parse_count` (0 or more) or `parse_size` (a byte count that saturates, since a length past every limit is over each of them), never through `isdigit()` and `int()`. They return `None` for what is no such number; the caller answers 400 (or ignores a malformed header).

**Pagination** (`src/core/pagination/`): `PageNumberPaginator`, `CursorPaginator`, `LimitOffsetPaginator` — all return consistent envelope: `{links, count, total_pages, page_size, page_total_results, page, results}`

**Action config** (`src/core/api/action_config.py`; the shared serializer field `TranslatedFieldExtended` is in `src/core/utils/serializers.py`):
- `ActionConfig` dataclass — per-action request/response serializer + OpenAPI metadata
- `crud_config()` — shorthand for standard CRUD serializer mapping
- `create_schema_view_config()` — auto-generates `@extend_schema` decorators from model verbose names

**Translation validation** (`src/core/api/serializers.py`): `RequiredDefaultTranslationMixin` — mix into a `TranslatableModelSerializer` and set `required_translation_field` to require the `settings.PARLER_DEFAULT_LANGUAGE_CODE` translation (with that field non-empty); other locales stay optional. Never hardcode a language code (e.g. `if "en" in value`) — the default is `el` and the locale set can change.

**Custom fields**: `ImageAndSvgField` (images + SVG), `MeasurementField` (physical measurements with unit conversion)

**Permissions** (`src/core/api/permissions.py`): `IsOwnerOrAdmin`, `IsOwnerOrAdminOrGuest` — checks `user`, `owner`, or `created_by` fields; the staff bypass is `tenant.membership.is_store_staff` (a provenance-stamped platform identity with a staff role in the current tenant, or a superuser). `request.user.is_staff` is never an authorization signal on its own — on a tenant-schema row it is customer residue (see `IsPlatformSuperuser`); the platform API's `IsPlatformOperator` (`src/tenant/views.py`) accepts it only together with `is_superuser` and a platform staff session. Store-scoped write routes use `StoreStaffModelPermissions`. **Anonymous access in the OpenAPI document:** a public view spells its permission `[AllowAny]`, never `[]`, and a permission class of ours whose `has_permission` can answer True without a signed-in user (`IsOwnerOrAdminOrGuest`, the feature gates `IsTenantFeatureEnabled` and `IsSettingEnabled`, `AgentBuilderAccess`) sets `admits_anonymous = True`. `core.api.permissions.admits_anonymous` is true when every permission of the view's action is `AllowAny` or carries the marker, and `core.api.schema.AutoSchema.get_auth` then adds `{}` (no credentials) beside the token schemes, as drf-spectacular does itself for `AllowAny`; a class that requires a sign-in never sets it, and a view that lists it beside `IsAuthenticated` stays credentialed. `tests/integration/core/test_public_endpoints_documented.py` holds every operation of the document to it. `IsOwnerOrAdminOrGuest` additionally handles guest orders: when `obj.user is None`, it verifies `request.query_params.get("uuid") == str(obj.uuid)`.

**Admin actions** (`src/*/admin.py`, or the package `src/*/admin/`): every action passes `permissions=[...]` in its decorator: `change` for an edit, `add` for a copy, `delete` for a deletion, `view` only for a named read-only one. Unfold serves list, row and detail actions at URLs of their own, behind the admin login and that argument alone; `tests/unit/admin/test_actions_declare_permissions.py` fails for an action without one. A list, row or detail action confirms first and acts only on a POST: give it `dialog=ActionDialog(...)` (Unfold then runs the body only for the posted form, and the body answers with `admin.responses.hx_redirect`), or, if it is a download or a redirect, name it in its admin's `read_actions` (the ACS voucher download is one that also stamps the label as printed); `tests/unit/admin/test_actions_confirm.py` fails for any other. A detail action's `has_<perm>_permission` receives the object id (a string), never the object: look the row up by it (`OrderAdmin.has_confirm_payment_permission`). A package's admin on the store site belongs to an app in `tenant.role_scopes.PLATFORM_ONLY_APP_LABELS` and is named in that test's `THIRD_PARTY_ADMINS`; a URL it serves itself is named in `THIRD_PARTY_URLS` with its check (dj-stripe's: `admin.mixins.StripeMirrorModelAdmin`).
