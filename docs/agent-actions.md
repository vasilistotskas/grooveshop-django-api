# Agent actions

The writes a store's staff member may let their AI app make through the
store's staff MCP server (`/mcp/admin`, served by the agent gateway). Each
write is an **action** declared once in Django; the gateway reads the
catalogue and offers every action as an MCP tool, so a new write is a
Django-only change. An action either writes or, if it only finds data, reads
(`Action.read_only`).

Source: `src/agent/actions/` (`registry.py`, `areas.py`, `schema.py`,
`run.py`, `proposals.py`, `views.py`, `serializers.py`, `inputs.py`,
`paging.py`, `names.py`, and the area modules: `blog.py`, `blog_reads.py`,
`catalog_reads.py`, `catalog_taxonomy.py`, `order_reads.py`,
`promotion_reads.py`, `reviews.py`), `src/agent/enum.py`, `AgentChange` in `src/agent/models.py`,
its admin in `src/agent/admin.py` (the page of a proposal
in `src/agent/proposal_page.py`), `role_has_permission` in
`src/agent/staff.py` and `StaffAgentWriteThrottle` in
`src/agent/throttles.py`. Tests: `tests/unit/agent/actions/`,
`tests/integration/agent/actions/` and
`tests/integration/agent/test_agent_change_admin.py`. The design is
django#986, django#987 and django#988 (epic django#985). The code wins over
this page.

## An action

`agent.actions.registry.Action`, a frozen keyword-only dataclass:

| Field | Meaning |
|---|---|
| `name` | The MCP tool name: `^[a-z][a-z0-9_]{1,63}$`, unique. |
| `title`, `description` | `gettext_lazy` text, served in the request's language. |
| `scope` | The consent scope it needs: for a write, a write scope, a key of `STAFF_WRITE_SCOPES` (and of `STAFF_SCOPE_PERMISSIONS`); for a read, a read scope (`read_only` below). |
| `permission` | `app_label.codename`, which the person's role must hold, read through `TenantRolePermissionBackend` (never `has_perm`, whose superuser short-circuit would open every store). |
| `tier` | `Tier.A` (draft: changes nothing customers see), `Tier.B` (live) or `Tier.C` (outward). Fixed per action. It decides how the action runs: A applies at once, B and C are proposed and the person confirms them in the admin (below); the gateway reads what the action does from the two hints below. |
| `input_serializer`, `output_serializer` | DRF serializers. The input gets no request in its context. |
| `run` | `run(user, validated_data)`: the service call; a write returns the model it changed, a read the data it found. It never takes the request, so a proposal applied later runs the same call. |
| `destructive_hint` | MCP `ToolAnnotations.destructiveHint`: `True` when the action may change or remove what exists (overwrite a value, hide, delete), `False` when it only adds (creates a draft). Required: only the action knows. |
| `idempotent_hint` | MCP `ToolAnnotations.idempotentHint`: `True` when calling it again with the same arguments has no further effect on the store (setting a value), `False` when each call adds (creating a draft). Required. The `AgentChange` record each run leaves is the audit trail, not an effect of the action. |
| `read_only` | `True` for a **read**: it finds data and changes nothing. A read needs a read scope (`admin:<area>:read`) and a `view_*` permission of that scope's own app, is always tier A (so it is never proposed), is not destructive and is idempotent, has no `audit_fields`, writes no `AgentChange`, and returns plain data for its `output_serializer` instead of a model. It is run at `POST .../actions/<name>/read`. Default `False`. |
| `audit_fields` | The input fields recorded on the change: id fields only. |
| `effects` | `effects(validated_data) -> Iterable[str]`, for tier B or C: what else follows from the change, or what the person must read to decide (a review's words). Shown as sentences under the values on the proposal's page; read there only, no part of the digest. Refused for A and reads. |
| `publishes` | `publishes(validated_data) -> Iterable[(label, value)]`, for tier B or C: required when it shows shoppers something hidden until now. Everything of it an AI app may have written without approval. The proposal's page shows it in full, addresses included, and it is part of the digest. `inputs.texts_to_publish` gives a row's texts. Refused for A and reads. |
| `current_state` | `current_state(validated_data) -> Mapping`: what a tier B or C action would overwrite, as JSON (a price, a status), nothing when it only adds. It takes no user: it is read for the proposer, for whoever opens the proposal in the admin and for the approver, and answers the same for each. It may refuse (an `APIException`) a target the action no longer applies to, which then is neither proposed nor applied. Required for B and C, refused for A. A value under an input field's name, at any depth of a nested input, is shown beside the proposed one in the admin. See "Proposals". |
| `features` | The store features (`tenant.features.STORE_FEATURES`) it needs; empty by default. While one is off, the action is missing from the catalogue and a call answers the feature's own 404. |

`Registry` checks every declaration when it is built and refuses, naming
every problem at once: a bad or duplicate name, an unknown or read scope, a
permission out of form or outside its scope's apps, a tier above its
scope's ceiling, an unknown store feature, an audit field that is no id field
(`PrimaryKeyRelatedField`, `IntegerField`, `UUIDField`, or a
`ManyRelatedField` or `ListField` whose child is one)
or reads another source, a tier B or C action without a `current_state` and
a tier A action with one, and, for tier B or C, an input field of a type
these checks do not know (`CHECKED_FIELDS`; below). A read has its own checks (`_read_problems`): a
read scope, a `view_*` permission of that scope's app, tier A, not
destructive, idempotent, and no `audit_fields` or `current_state`. A test
checks that every action's permission exists as a `Permission` row.

A tier B or C action's input is stored while a person decides it and is
applied later, so its input serializer is held to more, at any depth
(nested serializers and the items of a list):

- no read-only field (a `SerializerMethodField`, or any field with
  `read_only=True`): it takes no input, yet what it represents would be
  stored with the proposal, where none of these checks reach it;
- no write-only field: a proposal keeps what the serializer represents of
  the validated input, which leaves a write-only field out;
- no optional nullable field without a default (`allow_null=True`,
  `required=False`, no `default`): DRF represents it as null when it was
  left out, so the stored input would set a value the AI app did not ask
  to change;
- no `CharField` (or subclass), `ListField` or `many=True` nested
  serializer without a `max_length`, no `DictField` or `JSONField`, and no
  `many=True` relation (`ManyRelatedField`, which takes any number of ids):
  what a proposal stores is bounded, so several objects are a `ListField`
  of a `PrimaryKeyRelatedField` with a `max_length`;
- no `ListField` without a typed `child`: its default child (DRF's
  `_UnvalidatedField`) takes any item, a mapping or text of any length,
  inside the bounded list;
- no relation found by anything but its primary key (`SlugRelatedField`,
  `HyperlinkedRelatedField` or any other `RelatedField` that is not a
  `PrimaryKeyRelatedField`): the stored id names the same object when the
  proposal is applied, whatever was renamed since.

A tier A action applies at once and stores no input, so none of these
apply to it.

A field of any other type than the ones `CHECKED_FIELDS` lists is refused
too: nothing would check what it stores. parler-rest's
`TranslatedFieldsField` is one (a proposal cannot even read it back), so an
action that may be proposed takes texts through `inputs.texts_input`, and a
list of ids that may be long through `inputs.BoundedListField`, which refuses
an oversized list before it looks any id up.

**Texts per language** (`inputs.texts_input(model, names)`): one optional
object per language of `settings.LANGUAGES`, each text optional and bounded by
its column's length, or by `STAFF_AGENT_TEXT_MAX_LENGTH` (100000 by default)
where the column has none, with the column's validators. A language the
platform does not have (`settings.LANGUAGES`), a text name that is none of
`names` and a language with no text are refused, never dropped. Rich and
plain text are turned into what a save would store (`stored_rich_text`,
`normalize_plain_text`) before the proposal is stored, so the person approves
what is written; a text that would be saved empty is refused
(`saved_empty`).

Each write scope is bound to its area in `agent.staff.STAFF_WRITE_SCOPES`
(`WriteScope`): the app labels whose permissions an action under it may
name, and the highest tier any of them may have. The consent page
describes a scope; this table holds every action to that description. A
test checks that the `:write` scopes and the table agree and that each
scope's own permission lies in its area.

| Scope | Permission | Apps | Ceiling | Planned actions |
|---|---|---|---|---|
| `admin:builder:write` | `builder.change_builderdocument` | `builder` | A | none here: the gateway's builder tools (drafts and previews, never a publish) |
| `admin:blog:write` | `blog.change_blogpost` | `blog` | B | the blog actions below; editing a published post is B (django#1039) |
| `admin:catalog:write` | `product.change_product` | `product`, `tag` | B | django#989, the categories and tags of django#990 |
| `admin:reviews:write` | `product.change_productreview` | `product` | C | the reviews of django#990 (a reply reaches the customer) |
| `admin:orders:write` | `order.change_order` | `order` | C | django#991 (a status change emails the customer) |
| `admin:promotions:write` | `promotion.change_promotion` | `promotion` | B | django#992 |

The read scopes the writes lean on, `admin:blog:read` (`blog.view_blogpost`)
and `admin:promotions:read` (`promotion.view_promotion`), are declared with
them, and their reads are read actions (below).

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
| `create_post` | A | `blog.add_blogpost` | Creates a post as a draft: its texts by language (`title` required in each language given, `subtitle` as the excerpt, `body`, the SEO fields), and optionally a `category`, `tags` (active ones, at most `MAX_TAGS_PER_POST`), a `level` (1 easy, 2 medium, 3 advanced) and a `cover`. |
| `update_draft_post` | A | `blog.change_blogpost` | Changes a draft: only what is given. A `level` is set, not removed: a person removes one in the admin. `tags` replaces the post's tags; a language the post lacks is added. A post that is published or scheduled is refused: 409 `post_is_published`. |
| `update_published_post` | B | `blog.change_blogpost` | The same input and rules for a published or scheduled post, proposed for a person to approve. A draft is refused: 409 `post_is_draft`. |

- **Nothing publishes.** No input can set `is_published`, `published_at` or
  `featured` (a field the serializer does not declare is dropped), so there
  is no way to publish: a person does it in the admin. A draft is not in
  search (`BlogPostTranslation.meili_filter`) and every public read hides it.
- **Editing live text is tier B.** `update_published_post` is a proposal a
  person approves; `update_draft_post` applies at once. Both write through one
  function that reads the post again under a row lock and refuses the state
  that is not theirs, so a draft published meanwhile, or a post returned to
  draft, is left as it is. Its `current_state` (`blog.published_post_now`)
  holds what the input names: the texts given, the category, the level, the
  tags and the cover, so an edit of one of those made in the admin since answers 409
  `proposal_stale`, and an edit of anything else does not. It refuses a draft
  itself (`post_is_draft`), so nothing is proposed for one. The post stays
  published, with its author and category. Only the texts the input names are
  written (`inputs.save_texts`): saving a whole translation row would
  normalise its other columns again.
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
  so), the staff API (a 400 with `fields`) and scheduling. A published post,
  live or scheduled, cannot drop either on save, and deleting its
  `BlogAuthor` or `BlogCategory` (a category also when its parent is deleted,
  `CASCADE`) returns it to a draft (`is_published=False`, keeping
  `published_at`) in the same transaction (`pre_delete` receivers in
  `src/blog/signals.py`). Each post is saved, so a live one leaves search and
  the caches like any unpublished post.
- **Texts.** Title, subtitle, body and the SEO fields, through
  `inputs.texts_input`. `create_post` needs a title in every language it
  gives. Both updates refuse a title given with nothing visible in it and need
  one for a language the post does not have yet (400 `title_required` under `translations`); a
  language the post has keeps its title when the input leaves it out. A post
  deleted between the check of the input and the locked read answers the 400
  an unknown `post` gets (`does_not_exist`).
- Body HTML goes through the same `RichTextField` policy as the admin: markup
  it would drop is refused (400), never silently lost.
- The `AgentChange` record keeps `category`, `tags`, `cover` and, for either
  update, `post`: ids, never the text.
- **Reads** are read actions under `admin:blog:read` (`blog.view_blogpost`),
  behind the blog plan:

  | Action | What it does |
  |---|---|
  | `list_posts` | `{count, results}` of posts, most recently changed first: id, slug, title, `state` (`draft`, `scheduled` or `published`), category, dates. Inputs: `state`, `search` (title or address, at most `SEARCH_MAX_LENGTH` characters), and the paging every list read takes (below). |
  | `get_post` | One post: the same fields plus the texts of every language, tags, `level` and the cover path. An unknown id is a 400 on `post`, as for a write. |

  A post's category and tags are ids from `list_blog_categories` and
  `list_blog_tags`, below.

### The ids the writes take, and one object in full

Read actions, run at `POST .../actions/<name>/read`. An area's reads need its
store feature; orders have none. A name per language is
`translations: {"el": {...}, "en": {...}}`, the shape the writes take.

**Paging** (`paging.py`): every list takes `limit` (at most
`STAFF_AGENT_LIST_LIMIT`, its default) and `offset` (at most `OFFSET_MAX`)
and answers `{count, results}`.

| Action | Scope, permission, feature | What it answers |
|---|---|---|
| `list_blog_categories` | `admin:blog:read`, `blog.view_blogcategory`, `blog` | The tree: `id`, `parentId`, names. |
| `list_blog_tags` | `admin:blog:read`, `blog.view_blogtag`, `blog` | The active tags: `id`, names. |
| `list_product_categories` | `admin:catalog:read`, `product.view_product`, `catalogue` | The tree, hidden ones included: `id`, `parentId`, `active` (its own switch), names. |
| `list_product_tags` | the same | `id`, `active`, labels. |
| `list_brands` | the same | `id`, `name`. |
| `list_vat_rates` | the same | `id`, `value` (percent). |
| `get_product` | the same | Texts, ids (`category`, `brand`, `tags`, `vat`), `sku`, `slug`, `gtin`, `mpn`, `price` (before VAT), `discountPercent`, `finalPrice` (with VAT and the discount), `effectivePrice` (an automatic promotion included; null until computed), `stock`, `active`, `imagePaths`. Never the cost price (`product.manage_cost_price` is the owner's). A deleted product is a 400 on `product`. |
| `get_order_next_statuses` | `admin:orders:read`, `order.view_order` | `status` and `nextStatuses`: the moves `ALLOWED_TRANSITIONS` (`order.lifecycle.service`) admits, kept to processing, shipped, delivered and completed. |
| `list_promotions` | `admin:promotions:read`, `promotion.view_promotion`, `promotions` | Newest first: name, `state` (draft, scheduled, live or ended: `Promotion.state`), benefit, scope, window. |
| `get_promotion` | the same | All of the above, the description, the products and categories it names and excludes (each list as `{ids, count}`, at most `STAFF_AGENT_LIST_LIMIT` ids, deleted products left out), its conditions and limits, and the newest coupon codes no customer is named on (at most `STAFF_AGENT_LIST_LIMIT`, with `codeCount`). A personal code is only counted (`personalCodeCount`). |

A registry read takes a permission of its scope's own app only, so tags and
VAT rates are read under `product.view_product`. A name never repeats one of
the gateway's own tools, which would leave the action out.

### Product categories, tags and reviews (`catalog_taxonomy.py`, `reviews.py`)

| Action | Tier | Permission, feature | What it does |
|---|---|---|---|
| `create_category` | A | `product.add_productcategory`, `catalogue` | A **hidden** category, optionally under `parentCategory`; a name in every language given. |
| `update_category_texts` | B | `product.change_productcategory`, `catalogue` | Name, description, footer text, SEO texts, only those named (`inputs.save_texts`). |
| `set_category_active` | B | `product.change_productcategory`, `catalogue` | Shows or hides it. Hiding takes its subcategories off the storefront too (`CategoryQuerySet.active_branch`), but its products stay on sale: they have their own switch. The page counts both. Showing it publishes its texts (`publishes`). |
| `create_tag` | B | `tag.add_tag`, `catalogue` | A tag is live once it exists. |
| `rename_tag` | B | `tag.change_tag`, `catalogue` | Its labels; a language left out keeps its label. |
| `moderate_review` | B | `product.change_productreview`, `product_reviews` | `approve` or `reject`, through `ProductReviewQuerySet.moderate` as the admin's buttons. The page shows the rating and the customer's words; a rating or comment changed since answers 409 `proposal_stale`. |

The catalogue actions are under `admin:catalog:write`, the review one under
`admin:reviews:write`. Moving a category in the tree and deleting anything
stay in the admin.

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

They all sit on the store host behind `StaffAgentTokenAuthentication`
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
| No such action, or a read (it has its own route, below) | 404 `unknown_action` |
| A store feature it needs is off | the feature's 404 `not_found` |
| The scope is not on the token | 403 `scope_not_granted` (connect the app again) |
| The role lacks the scope's or the action's permission | 403 `permission_denied` |
| The input serializer refuses the body | 400 with `code` and `fields` (`docs/error-contract.md`) |
| A tier B or C action, and the AI app already has `STAFF_AGENT_WAITING_PROPOSALS_LIMIT` proposals waiting for its person in this store | 409 `too_many_proposals` (decide some in the admin or let them expire) |
| A tier B or C action's `current_state` refuses the target | its own error, for example 409 `post_is_draft`; nothing is proposed |
| The service's own error | passes through unchanged, for example 409 `revision_conflict` |

A tier A action then applies and answers 200:
`{action, tier, state: "applied", change: <uuid>, result: <output>}`. A tier
B or C action is only proposed and answers **202**:
`{action, tier, state: "proposed", change: <uuid>, expiresAt, adminUrl}`,
where `change` is the proposal's id and `adminUrl` the page of the change in
the store's admin (on its API host). The link is the plain page: the person
signs in as usual, and decides the proposal there, in their own session. No
route a token reaches applies, confirms or declines a proposal.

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
the change and, for a tier B or C action, a 202 proposal; a read has neither, and
loosening that body would break the consumers generated from it. The gateway
picks the route from `readOnlyHint`, one rule for every read. The arguments are
a nested JSON object, so they are posted, as for a write, rather than squeezed
into a query. Each route refuses the other kind (404 `unknown_action`), so the
write route can never run a read nor a read route a write, and a read can never
reach the proposal branch. A read spends `StaffAgentThrottle` only: the write
budget is for writes.

### `GET /api/v1/agent/staff/proposals/<id>` (`getAgentStaffProposal`)

How a proposal stands, so the AI app can tell the person what happened:
`{action, tier, state, change, expiresAt, decidedAt, adminUrl}`, with `state`
one of `proposed`, `applied`, `declined` or `expired` (a waiting proposal past
its time is reported expired, with `decidedAt` its `expiresAt`, before the
sweep has marked it; both come from one reading of the clock,
`AgentChange.effective_status`, so a read at the boundary never reports a
waiting proposal that has already ended). `expiresAt` is never null: every proposal has one (a
check constraint, `agent_change_proposal_expires`). Read-only, with the read
throttle. Only a tier B or C change is a proposal, and only the staff member
whose AI app made it, through that same app (its OAuth client id), finds it:
a tier A change, any other caller, and any other store get 404
`unknown_proposal`.

## The record

`agent.actions.run.run_action` runs `action.run` and writes the
`AgentChange` in one `transaction.atomic()`: a service error leaves neither
the change nor its record. `AgentChange` (store schema) holds the action, its
tier and state, the staff member's id (`staff_id`, read through
`tenant.staff_actors.StaffActor`), the AI app's name and OAuth client id,
the target's model label and primary key, and the ids the input named
(`input_ids`, the `audit_fields`, read before the service runs and stored
as JSON: an integer key as a number, a UUID as text). A decided change
keeps no input text. Its other fields (`input`, `expected_state`,
`expires_at`, `decided_by_id`, `decided_at`) are a proposal's, below.

Each run, proposal and confirmation also logs one line on the logger of
its module (`agent.actions.run`, `agent.actions.proposals`), with
`extra={"fields": ...}` (`core.logging.JsonFormatter`): `action`, `tier`,
`staff_id`, `agent_client_id`, `outcome` (`applied`, `proposed`, `declined`
or `failed`), `code` on a failure, `change` and `target` on success, and
`duration_ms`. Never the input. A proposal refused inside `propose` (the
waiting limit, a defective action) logs its `failed` line too.

`AgentChange` rows are kept as long as the store's admin history, under
the same store setting, `ADMIN_LOG_RETENTION_DAYS` (730 days; `0` keeps
every row): `agent.tasks.purge_expired_agent_changes`, fanned out to every
store, suspended ones included, by
`tenant.tasks.fanout_purge_expired_agent_changes` (beat entry
`purge-expired-agent-changes`, nightly), deleting through
`core.retention.delete_in_batches`.

## Proposals

A tier B or C action never runs on the AI app's word. The run endpoint
validates its input and then `proposals.propose` records an `AgentChange` in
state `proposed`: the input as the serializer represents it once validated
(snake case, so what the person reads is what will be applied, and an
unknown key at any depth is not stored; the registry refuses the fields
that would not read back as they were given, above), the ids the action
declares, a digest of what `current_state` returned, and `expires_at`, the
store setting `AGENT_PROPOSAL_TTL_MINUTES` after now (60 by default; from 10,
`MIN_PROPOSAL_TTL_MINUTES`, so a person has time to read it, to 10080, a
week, `MAX_PROPOSAL_TTL_MINUTES`: a proposal waits on a state read when it was
made). Only a tier B or C action is ever
proposed or applied: `propose` refuses a tier A one, and `apply` answers 404
`unknown_action` for a stored row that names one, so a draft or a read can
never become a proposal. Nothing else happens until the person decides.

`propose` validates the stored input once more and takes the digest and the
ids from that result, so the proposal and its apply read exactly the same
data: what was stored, validated by the same serializer. The stored input
must be a fixed point of that validation: validated again, it must
represent back to exactly what is stored. A validator that changes a value
it already returned (one that adds one, say) would have the person approve
one value and `apply` write another, so `propose` raises
`ImproperlyConfigured` naming the action (a 500: the action is defective)
and stores nothing. So does a second validation that refuses what the
first produced (a validator that lifts 10 to 11 under a maximum of 10): the
request was valid, the action is not.

`apply` holds a waiting proposal to the same rule with the action as it is
now: if a deploy has changed its input serializer so that the stored input
no longer represents back to itself, applying it would write a value the
person did not read, so it is refused with 409 `proposal_stale` and the
proposal is left as it was (an input that no longer validates at all is
its 400, as before).

**Waiting proposals are bounded.** One staff member's AI app (matched on
`staff_id` and its OAuth client id) may have at most
`STAFF_AGENT_WAITING_PROPOSALS_LIMIT` proposals waiting in a store (an
environment setting, `src/settings/domain.py`, 50 by default); past it the
run endpoint answers 409 `too_many_proposals` and records nothing. A
proposal decided or past its `expires_at` no longer counts, whether the sweep
has marked it or not. The count and the insert are one step: `propose` takes
a transaction-scoped advisory lock for that store, person and app
(`core.db.locks.held_across_calls`) before counting.

**The person decides in their own signed-in admin session, never through the
AI app's token.** `apply` and `decline` refuse an AI app's user themselves
(403 `person_required`, `tenant.staff_actors.agent_client`), whatever route
reached them. A proposal ends in one of three states, always with its
`input` cleared, so the text an AI app wrote is kept only while someone can
still read and decide on it:

- **applied**, by **Approve** on the change's page in the admin
  (`proposals.apply`). It runs `run` as the approver, who is `decided_by`,
  after checking, inside one transaction with the row locked: the proposal is
  still waiting and not overdue, the action exists, the store's
  `staff_ai_access` feature and the store features the action needs are on
  (`proposals.features_on`, the check the catalogue uses; either off is a 404
  that names which, "AI changes are switched off for this store" or "the
  feature this change needs is switched off", so switching AI access off
  stops every waiting proposal), the person holds the action's own
  permission (`has_perm`, as their role was loaded for this request), the
  **proposer** could still make the change through their AI app (403
  `proposer_not_allowed` otherwise: their account resolves in the public
  schema, is active and `is_staff` and holds an active membership in this
  store, `agent.staff_auth.store_staff_problem`, the check the app's token is
  held to on every call, and their role holds the scope's and the action's
  permissions, `registry.role_allows`, as the run endpoint asks), the AI app
  is still connected to this store for the proposer (403 `app_not_connected`
  otherwise: `agent.staff_auth.connected_scopes`, the live access and refresh
  `allauth_idp_oidc.Token` rows of that OAuth client for that person, read in
  the public schema, whose one resource is this store's `/mcp/admin`, the
  resource the token authentication requires; live as allauth judges it,
  `Token.is_valid`, so disconnecting the app, which deletes its tokens, stops
  its waiting proposals) and one of them still holds the action's scope (403
  `scope_not_granted`, the run endpoint's code for the same thing, when the
  person connected the app again without it), the stored input still
  validates (and still reads back as stored) and the state it would change
  is the one recorded. Reading that state locks its rows, which can wait,
  so the expiry is checked again once they are locked, before the state is
  compared and before `run`: past it, the proposal is marked expired in the
  same transaction (input cleared) and refused, and nothing runs, even when
  the state also changed meanwhile.
  The row then holds the target and the ids, as a tier A change does.
- **declined**, by **Decline** on the same page (`proposals.decline`); nothing
  is changed. Only a person who may make that change themselves
  (`proposals.may_decline`: the action's own permission, or anyone once the
  action is gone) declines it, the same check the admin's button makes.
- **expired**: when `expires_at` has passed. `expire_agent_proposals`
  (beat entry `expire-agent-proposals`, every five minutes, fanned out by
  `tenant.tasks.fanout_expire_agent_proposals`) marks them so the list
  shows what can still be decided, and `apply` refuses an overdue
  proposal whether the sweep has run or not. Whoever marks it records
  `decided_at` as its `expires_at`, the moment it ended.

**A value changed since is refused, never overwritten.** `current_state` is
read when the proposal is made and again inside the transaction that applies
it, and the proposal is refused (409 `proposal_stale`) when the two digests
differ. Only the digest is kept, never the values, which may be text the
store would not want repeated. It is taken with times to the microsecond
(Django's JSON encoder cuts them to the millisecond, which would hide a
change within one). A `current_state` must lock the rows it reads
(`select_for_update`) so nothing changes them between the check and `run`;
an action that only adds returns `{}`. An action's `run` must also save with
`update_fields`, or re-read the row under the lock, so it never writes back
fields it read before another change: a whole-row save would put them back.
The input is validated again at apply time, so a serializer changed by a
deploy since refuses an old proposal instead of running it.

### The admin list of AI changes

`AgentChangeAdmin` (`src/agent/admin.py`, sidebar Settings, "AI Changes"):
every change an AI app made (tier A included, as applied) and every proposal,
read-only, filtered by state, tier, store user (`staff_id` resolved in the
public schema; an account deleted since stays a choice, "Deleted staff
account (id)"), AI app (one choice per OAuth client id, named as the app
last named itself, with the id; the name is the app's own choice) and date.

- **State is shown as a reader should see it** (`AgentChange.effective_status`,
  one reading of the clock per row and page): a proposal past its time reads
  "Expired", with its expiry as when it was decided, in the list and on its
  page, before the sweep has marked it. The state filter agrees: Proposed
  leaves such a proposal out, Expired takes it in.
- **The page of a change holds Approve and Decline** (a dialog first), while
  it is waiting and not past its time, for a person who holds
  `agent.change_agentchange` and the action's own permission.
  Unfold offers a row action only without an object (`get_actions_row` takes
  none), so a per-proposal check cannot place a button on a list row: the
  list has none, and a person opens the change.
- **The page never writes the row.** It offers no Save, and a posted form is
  refused (405): a form saved while an approval runs would write back the
  values it was opened with. Only the actions change a row, and they lock it.
- An approval that is refused (stale, expired, input invalid, a feature off,
  the proposer no longer allowed, the app disconnected, the service's error)
  says why in a message and changes nothing: apply's transaction rolls back.
  A service's API error shows its detail, a Django `ValidationError` its own
  messages, and an `IntegrityError` only that the change conflicts with data
  the store already holds, never the database's text.
- What a waiting proposal asks for is shown only to a person who holds the
  action's own permission, and only while it can still be decided (an admin
  sees that an owner-only proposal exists, not its value; nobody sees it
  once its action has been removed, or once it is past its time, swept or
  not). A proposal whose action has been removed since can only be
  declined.
- It is shown value by value (`src/agent/proposal_page.py`): the field's label (a
  nested input field by field, "Texts / Greek / Title"), the proposed
  value (a primary-key relation by the related object's name and its id, since
  two can share a name, a list of them by theirs) and, where the action's
  `current_state` returns a value under the same name, the value now, read in
  a transaction of its own since it locks the rows it reads. An integer it
  returns for a relation field is that relation's id and is named the same
  way. A long text or markup shows its changed parts only (`<ins>`, `<del>`),
  with the link and image addresses it adds and removes, each as a browser
  reads it and its host in ASCII (a look-alike letter reads as punycode).
  Invisible and direction characters are printed (`⟨U+202E⟩`, a changed line
  break as `⏎`), a cleared value reads "(empty)", and an image is shown.
  Every value is escaped. An input that no longer validates, or a
  target the action no longer applies to, is shown with why and with no
  current values.
- The store-user filter takes a staff id; any other value is a bad lookup,
  and the list answers its own `?e=1` page.
- Staging's anonymiser empties the input of every row that has one, and
  blanks the state digest of every row (`devtools.anonymise.rules`): a
  digest of a small value (a price, a status) can be checked against a
  guess. A decided change's input is already null and stays null.
