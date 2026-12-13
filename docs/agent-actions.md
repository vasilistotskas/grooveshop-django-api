# Agent actions

The writes a store's staff member may let their AI app make through the
store's staff MCP server (`/mcp/admin`, served by the agent gateway). Each
write is an **action** declared once in Django; the gateway reads the
catalogue and offers every action as an MCP tool, so a new write is a
Django-only change. An action either writes or, if it only finds data, reads
(`Action.read_only`).

Source: `src/agent/actions/` (`registry.py`, `areas.py`, `schema.py`,
`run.py`, `views.py`, `serializers.py`, and one module per area, `blog.py`), `src/agent/enum.py`, `AgentChange` in
`src/agent/models.py`, `role_has_permission` in `src/agent/staff.py` and
`StaffAgentWriteThrottle` in `src/agent/throttles.py`. Tests:
`tests/unit/agent/actions/` and `tests/integration/agent/actions/`. The
design is django#986 (epic django#985). The code wins over this page.

## An action

`agent.actions.registry.Action`, a frozen keyword-only dataclass:

| Field | Meaning |
|---|---|
| `name` | The MCP tool name: `^[a-z][a-z0-9_]{1,63}$`, unique. |
| `title`, `description` | `gettext_lazy` text, served in the request's language. |
| `scope` | The consent scope it needs: a write scope, a key of `STAFF_WRITE_SCOPES` (and of `STAFF_SCOPE_PERMISSIONS`). |
| `permission` | `app_label.codename`, which the person's role must hold, read through `TenantRolePermissionBackend` (never `has_perm`, whose superuser short-circuit would open every store). |
| `tier` | `Tier.A` (draft: changes nothing customers see), `Tier.B` (live) or `Tier.C` (outward). Fixed per action. It decides how the action runs (only A applies at once); the gateway reads what the action does from the two hints below. |
| `input_serializer`, `output_serializer` | DRF serializers. The input gets no request in its context. |
| `run` | `run(user, validated_data)`: the service call; a write returns the model it changed, a read the data it found. It never takes the request, so a change applied later (django#987) runs the same call. |
| `destructive_hint` | MCP `ToolAnnotations.destructiveHint`: `True` when the action may change or remove what exists (overwrite a value, hide, delete), `False` when it only adds (creates a draft). Required: only the action knows. |
| `idempotent_hint` | MCP `ToolAnnotations.idempotentHint`: `True` when calling it again with the same arguments has no further effect on the store (setting a value), `False` when each call adds (creating a draft). Required. The `AgentChange` record each run leaves is the audit trail, not an effect of the action. |
| `read_only` | `True` for a **read**: it finds data and changes nothing. A read needs a read scope (`admin:<area>:read`) and a `view_*` permission of that scope's own app, is always tier A (so it is never proposed), is not destructive and is idempotent, has no `audit_fields`, writes no `AgentChange`, and returns plain data for its `output_serializer` instead of a model. It is run at `POST .../actions/<name>/read`. Default `False`. |
| `audit_fields` | The input fields recorded on the change: id fields only. |
| `features` | The store features (`tenant.features.STORE_FEATURES`) it needs; empty by default. While one is off, the action is missing from the catalogue and a call answers the feature's own 404. |

`Registry` checks every declaration when it is built and refuses, naming
every problem at once (a read has its own checks, `_read_problems`, above): a bad or duplicate name, an unknown or read scope, a
permission out of form or outside its scope's apps, a tier above its
scope's ceiling, an unknown store feature, an audit field that is no id field
(`PrimaryKeyRelatedField`, `IntegerField`, `UUIDField`, or a
`ManyRelatedField` whose child is one)
or reads another source, and **any tier but A**: tiers B and C need the
proposal flow of django#987, which removes that guard. A test checks that
every action's permission exists as a `Permission` row.

Each write scope is bound to its area in `agent.staff.STAFF_WRITE_SCOPES`
(`WriteScope`): the app labels whose permissions an action under it may
name, and the highest tier any of them may have. The consent page
describes a scope; this table holds every action to that description. A
test checks that the `:write` scopes and the table agree and that each
scope's own permission lies in its area.

| Scope | Permission | Apps | Ceiling | Planned actions |
|---|---|---|---|---|
| `admin:builder:write` | `builder.change_builderdocument` | `builder` | A | none here: the gateway's builder tools (drafts and previews, never a publish) |
| `admin:blog:write` | `blog.change_blogpost` | `blog` | B | the blog actions below; editing a published post is B (django#987) |
| `admin:catalog:write` | `product.change_product` | `product`, `tag` | B | django#989, the categories and tags of django#990 |
| `admin:reviews:write` | `product.change_productreview` | `product` | C | the reviews of django#990 (a reply reaches the customer) |
| `admin:orders:write` | `order.change_order` | `order` | C | django#991 (a status change emails the customer) |
| `admin:promotions:write` | `promotion.change_promotion` | `promotion` | B | django#992 |

The read scopes the writes lean on, `admin:blog:read` (`blog.view_blogpost`)
and `admin:promotions:read` (`promotion.view_promotion`), are declared with
them; their reads are read actions, the blog's above (django#988); #992 and #993 add the rest.

Every area's scopes are declared at once, ahead of their actions
(`src/tenant/migrations/0085_staff_clients_action_scopes.py` widens the
registered staff clients to the whole list, as `0081` did for the builder),
so connected staff connect again once, not once per area. A scope whose
actions have not shipped opens nothing: the catalogue lists only the
actions `REGISTRY` holds.

`REGISTRY` (`src/agent/actions/areas.py`, apart from `registry.py` because an
area imports `Action` from it) is built from an explicit tuple, with no
import side effects. An area adds its module's `ACTIONS` (`agent/actions/<area>.py`)
to it with its first write. A scope added later needs its entries in `STAFF_SCOPE_PERMISSIONS`,
`STAFF_SCOPE_DISPLAY` and `STAFF_WRITE_SCOPES` and a migration like `0085`
(`tests/unit/tenant/test_staff_clients_scope_migrations.py` fails without
one). The page builder is not in the registry: the gateway's builder tools
call the builder's own staff routes.

## The actions on offer

### Blog (`src/agent/actions/blog.py`, scopes `admin:blog:write` and `admin:blog:read`, store feature `blog`)

| Action | Tier | Permission | What it does |
|---|---|---|---|
| `create_post` | A | `blog.add_blogpost` | Creates a post as a draft: its texts by language (`title` required in each language given, `subtitle` as the excerpt, `body`, the SEO fields), and optionally a `category`, `tags` (active ones, at most `MAX_TAGS_PER_POST`) and a `cover`. |
| `update_draft_post` | A | `blog.change_blogpost` | Changes a draft: only what is given. `tags` replaces the post's tags; a language the post lacks is added. A post that is published or scheduled is refused: 409 `post_is_published`. |

- **A draft only.** Neither input can set `is_published`, `published_at` or
  `featured` (a field the serializer does not declare is dropped), so there
  is no way to publish: a person does it in the admin. A draft is not in
  search (`BlogPostTranslation.meili_filter`) and every public read hides it.
- **Editing live text is tier B.** `update_published_post` waits for
  proposals (django#987); `update_draft_post` re-reads the post under a row
  lock and refuses it once published.
- **The cover is a library image.** `cover` is the id of a `MediaAsset`
  (`builder`); its file is copied to the post's own image, so deleting the
  asset later leaves the cover. An AI app never fetches an image from a link
  (owner's decision, 12 Dec 2026).
- **No author.** `BlogAuthor` belongs to a store account and an AI app acts
  for a platform identity, so a draft has no author, and neither category nor
  tags are required. Nothing publishes such a draft: `BlogPost.save` refuses
  `is_published` without an author and a category
  (`refuse_publication_without_author_or_category`; the storefront parses both
  as required on every post, so a post without either answered a 422 for the
  blog). Every publication goes through that save: the admin form (its fields
  are required), the bulk action (leaves incomplete drafts as drafts and says
  so), the staff API (a 400 with `fields`) and scheduling. Only a post already
  live (`BlogPost.objects.published()`) may still be saved whatever it lacks,
  so a deleted author or category freezes nothing on live posts; a scheduled
  post is not live yet and cannot drop either on save, and deleting its
  `BlogAuthor` or `BlogCategory` returns it to a draft (`is_published=False`,
  keeping `published_at`) in the same transaction (`pre_delete` receivers in
  `src/blog/signals.py`).
- Body HTML goes through the same `RichTextField` policy as the admin: markup
  it would drop is refused (400), never silently lost.
- The `AgentChange` record keeps `category`, `tags`, `cover` and, for an
  update, `post`: ids, never the text.
- **Reads** are read actions under `admin:blog:read` (`blog.view_blogpost`),
  behind the blog plan:

  | Action | What it does |
  |---|---|
  | `list_posts` | `{count, results}` of posts, most recently changed first: id, slug, title, `state` (`draft`, `scheduled` or `published`), category, dates. Inputs: `state`, `search` (title or address, at most `SEARCH_MAX_LENGTH` characters), `limit` (at most `STAFF_AGENT_LIST_LIMIT`), `offset` (at most `OFFSET_MAX`). |
  | `get_post` | One post: the same fields plus the texts of every language, tags and the cover path. An unknown id is a 400 on `post`, as for a write. |

  Categories and tags arrive with django#993.

## Scopes are fixed at consent

allauth (`allauth.idp.oidc`) gives every token the scopes of its request,
and a refresh keeps the original token's scopes. A staff member who
connected their AI app before the area scopes existed holds none of them:
they disconnect and connect it again once to grant them. Until then the
area's actions are missing from their catalogue, and a call to one answers
`403 scope_not_granted`.

The agent gateway still names its own list of staff scopes
(`internal/adminmcp/identity.go` in `grooveshop-agent-gateway`), so an AI
app is asked for the area scopes only once the gateway reads the list from
Django (gateway#275).

## The input schema

`agent.actions.schema.input_schema` turns the input serializer into the
tool's `inputSchema`, a JSON Schema 2020-12 document, with drf-spectacular,
the generator of `schema.yml`:

- `AutoSchema.resolve_serializer(serializer, "request")` on an inspector
  set up outside a view (its own `ComponentRegistry`, method `POST`, a view
  whose serializer context is empty);
- the camel-case hook `schema.yml` runs, so the properties carry the names
  the request body uses;
- `#/components/schemas/X` becomes `#/$defs/X`, and the nested serializers
  are attached as `$defs`; a serializer that nests itself refers to the root
  as `#`;
- OpenAPI 3.0's boolean `exclusiveMinimum`/`exclusiveMaximum` (what
  drf-spectacular writes for a decimal's digit limit) become 2020-12's
  numeric bounds, as drf-spectacular does itself for OpenAPI 3.1.

The root is always `type: "object"`, which MCP requires of a tool's
`inputSchema` (2026-07-28); an input with no fields becomes
`{"type": "object", "additionalProperties": false}`, the shape MCP
recommends for a tool without parameters.

An action's input declares **no nullable field**: OpenAPI 3.0's `nullable`
means nothing to a JSON Schema validator, so an optional field is left out,
never sent as null. `tests/unit/agent/actions/test_schema.py` holds every
action to it and pins the drf-spectacular calls above.

The individual inputs stay out of `schema.yml`: the run endpoint documents
its body as a free-form object, so adding an action never changes the API
contract the storefront and the gateway are generated from.

## Endpoints

Both sit on the store host behind `StaffAgentTokenAuthentication`
(`docs/api-staff-identity.md` for staff identities) and the store's
`STAFF_AI_ACCESS_ENABLED` switch: off, they answer 404.

### `GET /api/v1/agent/staff/actions` (`listAgentStaffActions`)

`{version, actions: [{name, title, description, tier, scope, destructiveHint,
idempotentHint, readOnlyHint, inputSchema}]}`. The three hints (`readOnlyHint` is true for a read) are the action's own, served
under their MCP names so the gateway passes them on as the tool's
annotations unchanged. No rule ties them to the tier: per the MCP
definitions a live (B) or outward (C) action can still be purely additive,
such as creating a tag shoppers see.
An action is listed when its scope is on the token, its store features are
on, the role holds the scope's permission and the role holds the action's
own permission.

`version` is the first 16 hex characters of the sha256 of the whole
catalogue (every action, whatever the caller may use) in the request's
language. The same value is `actionsVersion` on `GET /api/v1/agent/staff/me`,
which the gateway reads for every token, so it can key its tool cache
without fetching the catalogue. The catalogue is built once per language and
process.

### `POST /api/v1/agent/staff/actions/<name>` (`runAgentStaffAction`)

The body is the tool call's arguments, JSON only. In order:

| Check | Answer |
|---|---|
| No such action | 404 `unknown_action` |
| A store feature it needs is off | the feature's 404 `not_found` |
| The scope is not on the token | 403 `scope_not_granted` (connect the app again) |
| The role lacks the scope's or the action's permission | 403 `permission_denied` |
| The input serializer refuses the body | 400 with `code` and `fields` (`docs/error-contract.md`) |
| The service's own error | passes through unchanged, for example 409 `revision_conflict` |

A tier A action then applies and answers 200:
`{action, tier, state: "applied", change: <uuid>, result: <output>}`.

The run's throttles are `StaffAgentThrottle` (`agent_staff`) and
`StaffAgentWriteThrottle` (`agent_staff_write`), per staff member and store;
the catalogue has the first only. The write budget fails closed: while Redis
is unreachable a run answers 503 `temporarily_unavailable`
(`core.api.throttling`).

### `POST /api/v1/agent/staff/actions/<name>/read` (`readAgentStaffAction`)

Runs a **read** action (`readOnlyHint` true in the catalogue). The arguments are
the tool call's JSON, as for a write, and are validated by the action's input
serializer, so a refusal has the same 400 body with `code` and `fields`; the
refusals before that are the write route's, in the same order (404
`unknown_action`, the feature's 404, 403 `scope_not_granted`, 403
`permission_denied`). It answers 200 `{action, result}`: no `change` and no
`state`, which mean nothing for a read, so the write route's body is unchanged.

Why a route of its own, and a POST: the write route's body carries a record of
the change and, with proposals (django#987), a 202; a read has neither, and
loosening that body would break the consumers generated from it. The gateway
picks the route from `readOnlyHint`, one rule for every read. The arguments are
a nested JSON object, so they are posted, as for a write, rather than squeezed
into a query. Each route refuses the other kind (404 `unknown_action`), so the
write route can never run a read nor a read route a write, and a read can never
reach the proposal branch. A read spends `StaffAgentThrottle` only: the write
budget is for writes.

## The record

`agent.actions.run.run_action` runs `action.run` and writes the
`AgentChange` in one `transaction.atomic()`: a service error leaves neither
the change nor its record. `AgentChange` (store schema) holds the action, its
tier and state, the staff member's id (`staff_id`, read through
`tenant.staff_actors.StaffActor`), the AI app's name and OAuth client id,
the target's model label and primary key, and the ids the input named
(`input_ids`, the `audit_fields`, read before the service runs and stored
as JSON: an integer key as a number, a UUID as text). Never the input's text, so the staging
anonymiser lists it as not personal.

Each run also logs one line on `agent.actions.run`, with `extra={"fields":
...}` (`core.logging.JsonFormatter`): `action`, `tier`, `staff_id`,
`agent_client_id`, `outcome` (`applied` or `failed`), `code` on a failure,
`change` and `target` on success, and `duration_ms`.

`AgentChange` rows are kept as long as the store's admin history, under
the same store setting, `ADMIN_LOG_RETENTION_DAYS` (730 days; `0` keeps
every row): `agent.tasks.purge_expired_agent_changes`, fanned out to every
store, suspended ones included, by
`tenant.tasks.fanout_purge_expired_agent_changes` (beat entry
`purge-expired-agent-changes`, nightly), deleting through
`core.retention.delete_in_batches`.

## Proposals (django#987)

Tiers B and C will record a proposed change in `run.py`'s tier branch from
the raw input (`serializer.initial_data`) and answer 202, to be applied when
the person confirms. Until then the registry refuses to declare them.
