# API staff identity

How a store operator gets API access to their own store, and how the platform tells staff from customers.
Read this before you add a route that staff use, change who may call one, or record which staff member
did something. The admin's second factor, sign-in limits and password reset are in
[staff sign-in](staff-sign-in.md).

| File | What it does |
|---|---|
| `src/tenant/staff_api.py` | `POST /api/v1/platform/auth/login` and `logout` |
| `src/tenant/api_tokens.py`, `models/staff_token.py` | the `StaffBearer` token |
| `src/tenant/membership.py` | `is_store_staff`, `outside_staff_surface`, `owns_rows_here` |
| `src/core/api/permissions.py` | the permission classes |
| `src/agent/staff.py`, `staff_auth.py` | tokens for a staff member's AI app |
| `src/tenant/staff_actors.py` | staff ids stored on store rows |

## Getting a token

`POST /api/v1/platform/auth/login` on the **platform host** (`tenant.urls_public`) mints a token;
`.../auth/logout` ends it. The client sends `Authorization: StaffBearer <token>`.

- The endpoint calls `PlatformStaffBackend.authenticate_staff()` and mints only for a platform superuser or
  the holder of an active staff-capable membership, after the second factor
  ([staff sign-in](staff-sign-in.md)).
- The storefront's headless login can never mint one: a different URLconf and backend, and
  `PlatformStaffBackend.authenticate()` is deliberately inert.
- Revoke by deactivating the membership and clearing `is_staff`, plus deleting the token. `is_staff` is
  re-checked on every request, so clearing it works on outstanding tokens at once.
- The token is a `PlatformStaffToken` in the **public** schema. Customer tokens (`knox_authtoken`) are per
  tenant, so they cannot be replayed across stores.

## Token scopes

| Scope | Minted by | Rules |
|---|---|---|
| `api` | the platform login | renewed by use, up to the absolute age cap; any staff route the role allows. It is a sign-in of its own: admin sessions ending leaves it. It ends at expiry, its logout, a password or authenticator change, or revocation |
| `builder` | the page builder's ticket exchange ([signing in to the editor](builder/sign-in-and-defaults.md)) | never renewed; works only on the `builder` routes and the `whats-new-summary` route, and only while the admin session it was opened from exists |

## Who may do what

Authorization comes from the caller's role in the **current tenant**, through the admin's own policy
(`tenant.auth_backends.TenantRolePermissionBackend` with `tenant.role_scopes`).

| Permission class | Use |
|---|---|
| `StoreStaffModelPermissions` | store-scoped writes on a model (Django model permissions, plus `view` on reads). Object scoping stays in the querysets |
| `StoreStaffChangePermission` | a custom action, gated on the model's `change` permission |
| `IsStoreStaff` | routes that map to no model, such as search analytics |
| `IsPlatformSuperuser` | platform-wide surfaces only |

**Never trust `is_staff` or `is_superuser` on a tenant-schema user**, which rules out DRF's `IsAdminUser`.
Those rows are the store's customers, and on a customer-token request `request.user` is always one of them.

**Membership alone is not enough either.** `UserTenantMembership.user` is a foreign key to
`public.user_useraccount`. A tenant-schema user would be compared by primary key (or email) with whatever
public row shares it. So the staff backends stamp a user loaded from `public` with
`PLATFORM_IDENTITY_ATTR`, and every decision keys off that stamp.

"Store staff" (`tenant.membership.is_store_staff`) is a platform superuser, or a stamped identity with a
staff-capable membership in the current tenant. `UserAccount.has_perm`, `has_module_perms` and the
`get_*_permissions` methods answer only for a platform identity, so a customer row's flags and stored grants
confer nothing (`tests_mt/test_platform_superuser_is_schema_aware.py`).

A stamped identity with no such role in the store it is on is **not signed in there at all**
(`lacks_store_access`): its public id would be taken for the customer with the same number.

## Staff surfaces: where a store takes a platform identity

A store's customer routes read only customers' own rows. On a store a platform identity, by admin session
or `StaffBearer`, signs in only on a **staff surface** (`tenant.membership.outside_staff_surface`):

- a view one of whose permission classes is `staff_only`, or
- an action the view names in `staff_actions`: the mixed ones where staff read or change any customer's rows.

Everywhere else the request is a visitor's: a public read answers as to anyone, and a route that needs a
sign-in answers 401, token or not. **A view that declares nothing takes no platform identity**, so a new
route starts closed. Inside a declared action, "mine" (the caller's cart, "I liked it") answers none for a
platform identity (`owns_rows_here`).

Only a real session or token on a store shows this rule: `tests/` runs on the public schema, where it is
off, and `force_authenticate` skips the authenticators. `tests_mt/test_customer_routes_read_customers_rows.py`
calls every API route and pins which ones take a platform identity. Opening or closing one changes that list.

### Customer account views take customers only

`urls.CUSTOMER_IDENTITY_VIEWS` (allauth's headless API and pages, the store's OIDC provider) accept only the
store's customers, whatever a platform identity's role:

- `CustomerAccountsMiddleware` serves a platform staff session as a visitor there. The session is left, so the
  admin stays signed in; a customer signing in on top replaces it.
- The headless `X-Session-Token` strategy (`core.api.tokens.SessionTokenStrategy`) resolves no platform staff
  session and answers 410.
- The editor's image upload takes a platform identity only, and `UserAccount` refuses to save or delete one
  outside the public schema.

## Why the token is built this way

| Choice | Reason |
|---|---|
| `PlatformStaffToken` subclasses `knox.models.AbstractAuthToken` in the shared-only `tenant` app | `KNOX_TOKEN_MODEL` swaps one model and cannot add one. A SHARED-only app puts the table and its user FK in `public` by structure |
| Its own keyword, `StaffBearer` | knox raises on an unknown token once the keyword matches, and DRF stops on a raise, so two authenticators cannot share `Bearer` |
| The class extends `BoundedTokenAuthentication` | it inherits the absolute-age cap. It looks up in `public`, stamps the identity, re-checks `is_staff`, and sets `customer_tokens = False`, so a store with customer accounts off still accepts it |

## AI apps: the platform's OAuth issuer

An AI app a staff member connects gets its own credential. `allauth.idp.oidc` is in `SHARED_APPS` too, and on
the platform host it issues access tokens to platform identities, each bound to one store's `/mcp/admin`
(`src/agent/staff.py`). A store's own issuer keeps issuing to its customers.

- `agent.staff_auth.StaffAgentTokenAuthentication` accepts such a token on the store host: public-schema
  lookup, bound to this store, active staff with a membership, all re-read on every call.
- It stamps `PLATFORM_IDENTITY_ATTR` and `AGENT_CLIENT_ATTR` (the app's OAuth client name, or its id; read it
  with `tenant.staff_actors.agent_client`). Its scopes map to `tenant.role_scopes`
  (`STAFF_SCOPE_PERMISSIONS`), and the role is read through `TenantRolePermissionBackend`, never `has_perm`, so a
  superuser's AI app holds their store role and no more.
- It is accepted on `/api/v1/agent/staff/*` and on the page builder's staff routes (`builder.views.base.StaffView`,
  `StaffListView`, `builder.media_api`). There it comes **first** in the authentication classes, because the
  customer authentication claims every `Bearer` and refuses one it does not know.
- The builder routes need the store's `staff_ai_access` switch (404 otherwise) and
  `agent.staff_auth.AgentBuilderAccess`: `admin:builder:read` or `write` to read, `admin:builder:write` for anything
  else. The app can edit drafts, check a publish and share a short-lived preview, credited to it. It only
  reads the media library and **never publishes** ([publishing](builder/publishing.md), "AI apps").

## Staff members named on store rows

A staff member is a **public** account, while the rows they act on live in the store's schema, whose
`user_useraccount` holds shoppers. A foreign key would point the staff id at the wrong table: PostgreSQL
would reject an unknown id or, when a shopper holds it, **show the shopper as the actor**
(`tests_mt/test_staff_actor_resolution.py`). So these columns are plain ids (`src/tenant/staff_actors.py`).
**A new column that records a staff member uses `StaffActor`, never a foreign key to `UserAccount`.**

- `x_id` is a nullable `BigIntegerField`; `x` is a `StaffActor` that resolves it in `public`: the account, `None`
  when empty, or an `UnknownActor` (renders empty, keeps the pk) for a deleted one.
- Use `prefetch_related("x")`, not `select_related`; one public query resolves a page.
  `BaseModelAdmin.staff_actor_fields` does it for changelists and datasets.
- Only a stamped identity is stored (`staff_id`). A shopper's action leaves the column empty.
- simple_history models use `history_user_id_field` with `history_user_getter` / `history_user_setter`.
- `StockLog` keeps both: `performed_by` is the shopper behind a reservation, `performed_by_staff_id` the staff
  member, and `StockLog.actor` is whichever is set.
- The covered columns are every `StaffActor()` attribute (`rg 'StaffActor\(\)' src/`) and every simple_history
  `history_user` that sets `history_user_id_field`.
- A column converted from a foreign key migrates Django's state only and drops the constraint in store
  schemas (`tenant.migration_helpers.drop_actor_fk`), as `admin.log_actors` does for `django_admin_log`.

## The store team admin

Staff identities are shared by every store, so anything on a store host that lists accounts would list the
whole platform. The team page (`UserTenantMembershipAdmin`) offers a store role no chooser of accounts:

- **Adding a person** is by exact email (`StoreTeamMemberForm`): it must match one existing platform account
  (ASCII case aside), bound to the served store. Nothing is listed or suggested; an unknown address gets one
  message. It only confirms that an address the caller knows holds an account.
- **The list** has no store column, filter or search box on a store host: a join to the user table would show
  that store's shoppers. The member is read from public (`UserTenantMembership.member`).
- The platform console keeps the account and store pickers.
- A role is always chosen: no default, `STAFF`, `ADMIN` or `OWNER` (`TenantMembershipRole`).

**A store must keep one active owner.** `UserTenantMembership` enforces it in `save()` (demote,
deactivate, move), `delete()`, `clean()` and the bulk `QuerySet.delete()`/`update()`, locking the tenant row so
two owners cannot demote each other at once. A store with no active owner is not blocked from other edits.
Deleting a whole store or a platform identity is not blocked, and deactivating the owner's account
(`UserAccount.is_active`) is not a membership change, so not covered.

## Consequences

Store operators hold two credentials: a customer account in their store (if they shop there) and a platform
staff identity. Administrative permissions come from role, not a blanket superuser check, and the storefront
can never obtain a staff token.
