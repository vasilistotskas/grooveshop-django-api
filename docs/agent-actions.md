# Agent actions

The writes, and a few reads, that a store's staff member may let their AI app make through the store's staff
MCP server (`/mcp/admin`, served by the agent gateway). Read this before you add or change an action, its
endpoints, or the approval of a proposal. What each action takes and refuses is in
[the action catalogue](agent-actions-catalogue.md).

Each action is declared once in Django. The gateway reads the catalogue and offers every action as an MCP
tool, so **a new write is a Django-only change**. An action either writes or, if it only finds data, reads.

| File | What it does |
|---|---|
| `src/agent/actions/registry.py`, `areas.py` | `Action`, the registry and the list of actions |
| `src/agent/actions/<area>.py`, `inputs.py`, `product_inputs.py`, `paging.py`, `names.py` | the actions and their shared input rules |
| `src/agent/actions/schema.py` | the tool's input schema |
| `src/agent/actions/run.py`, `views.py`, `serializers.py` | running an action |
| `src/agent/actions/proposals.py` | proposing and approving |
| `src/agent/models.py` (`AgentChange`), `admin.py`, `proposal_page.py` | the record and its admin |
| `src/agent/staff.py`, `throttles.py` | scopes and `role_has_permission`, the write throttle |

Tests: `tests/unit/agent/actions/`, `tests/integration/agent/actions/` and
`tests/integration/agent/test_agent_change_admin.py`.

## An action

`agent.actions.registry.Action` is a frozen, keyword-only dataclass.

| Field | Meaning |
|---|---|
| `name` | the MCP tool name, `^[a-z][a-z0-9_]{1,63}$`, unique. Never one of the gateway's own tool names, which would leave the action out |
| `title`, `description` | `gettext_lazy` text, in the request's language |
| `scope` | the consent scope: a write scope (`STAFF_WRITE_SCOPES`) or a read scope |
| `permission` | `app_label.codename` the person's role must hold, read through `TenantRolePermissionBackend`, never `has_perm`: its superuser shortcut would open every store |
| `tier` | `A` draft (changes nothing customers see), `B` live, `C` outward. A applies at once; B and C are [proposed](#proposals) |
| `input_serializer`, `output_serializer` | DRF serializers; the input gets no request in its context |
| `run` | `run(user, validated_data)`, the service call. It never takes the request, so a proposal applied later runs the same call |
| `destructive_hint`, `idempotent_hint` | required MCP annotations: may change or remove what exists; calling it again has no further effect. The audit record does not count as an effect |
| `read_only` | a read: needs a read scope and a `view_*` permission of that scope's app, is tier A, not destructive, idempotent, has no `audit_fields`, writes no `AgentChange`, returns plain data |
| `audit_fields` | the input fields recorded on the change: ids only |
| `current_state` | required for B and C: what the action would overwrite, as JSON (see [stale values](#a-value-changed-since-is-refused)) |
| `effects` | B or C: sentences on the proposal page about what else follows, such as a review's words. Not part of the digest |
| `publishes` | B or C, required when shoppers will see something hidden until now: every value an AI app may have written unapproved. Shown in full and part of the digest (`inputs.texts_to_publish`) |
| `features` | store features it needs. While one is off it is missing from the catalogue and a call answers that feature's 404 |

`Registry` checks every declaration when it is built and refuses, listing every problem: a bad or duplicate
name; an unknown scope, or a read scope on a write; a permission out of form or outside the scope's apps; a
tier above the scope's ceiling; an unknown feature; an audit field that is not an id field or reads another
source; B or C without `current_state`, or A with one; and, for B or C, an input field type the checks do not
know. A test checks that every action's permission exists.

### Input rules for tier B and C

The input is stored while a person decides and applied later, so, at any depth (nested serializers and list
items), the registry refuses:

| Refused | Why |
|---|---|
| a read-only field (`SerializerMethodField`, `read_only=True`) | takes no input, yet would be stored, unchecked |
| a write-only field | the proposal keeps what the serializer represents, which leaves it out |
| an optional nullable field with no default | DRF represents it as null when omitted, setting a value nobody asked for |
| a `CharField`, `ListField` or `many=True` serializer with no `max_length`; a `DictField`, `JSONField` or `ManyRelatedField` | what a proposal stores must be bounded. Several ids are a `ListField` of `PrimaryKeyRelatedField` with a `max_length` |
| a `ListField` with no typed `child` | the default child takes anything |
| a relation not found by primary key (`SlugRelatedField`, …) | a stored id names the same object even if renamed |
| any type not in `CHECKED_FIELDS` | nothing would check what it stores |

parler-rest's `TranslatedFieldsField` is refused, so an action that may be proposed takes texts through
`inputs.texts_input`, and a long id list through `inputs.BoundedListField`, which refuses an oversized list
before looking any id up. A tier A action stores no input, so none of this applies to it.

**Texts per language** (`inputs.texts_input(model, names)`): one optional object per language of
`settings.LANGUAGES`, each text bounded by its column's length or `STAFF_AGENT_TEXT_MAX_LENGTH` (100000),
with the column's validators. An unknown language, an unknown text name and a language with no text are
refused, never dropped. Rich and plain text are turned into what a save would store before proposing, so the
person approves what is written. A text that would save as empty is refused (`saved_empty`).

## Scopes

Each write scope is bound to an area in `agent.staff.STAFF_WRITE_SCOPES`: the apps whose permissions an action
may name and the highest tier. The consent page describes each scope, and a test holds this table to it.

| Write scope | Permission | Apps | Ceiling | Actions |
|---|---|---|---|---|
| `admin:builder:write` | `builder.change_builderdocument` | `builder` | A | none here: the gateway's builder tools (drafts and previews, never publish) |
| `admin:blog:write` | `blog.change_blogpost` | `blog` | B | blog posts |
| `admin:catalog:write` | `product.change_product` | `product`, `tag` | B | products, categories, tags |
| `admin:reviews:write` | `product.change_productreview` | `product` | C | approve or reject a review. The ceiling is for an answer to a review, which has no action (the service is `product.review_answers.answer_review`, [review answers](review-answers.md)) |
| `admin:orders:write` | `order.change_order` | `order` | C | status and tracking, which email the customer |
| `admin:promotions:write` | `promotion.change_promotion` | `promotion` | B | promotions |

Reads use read scopes, such as `admin:blog:read` (`blog.view_blogpost`) and `admin:promotions:read`.

- **Every area's scopes exist at once**, ahead of its actions, so a connected staff member connects again once,
  not once per area. A scope with no action opens nothing.
- **Tokens keep the scopes of their consent** (`allauth.idp.oidc`), a refresh too. To get a new scope, disconnect
  the AI app and connect it again; until then its actions are missing and a call answers
  `403 scope_not_granted`.
- **Adding a scope** needs entries in `STAFF_SCOPE_PERMISSIONS`, `STAFF_SCOPE_DISPLAY` and `STAFF_WRITE_SCOPES`,
  and a migration that widens registered staff clients (like `0085_staff_clients_action_scopes`);
  `tests/unit/tenant/test_staff_clients_scope_migrations.py` fails without one.
- **Adding an area:** add its module's `ACTIONS` to the tuple in `areas.py`, which is built with no import side
  effects. The page builder is not in the registry: the gateway's builder tools call the builder's own routes.

## The input schema

`agent.actions.schema.input_schema` turns the input serializer into the tool's `inputSchema` (JSON Schema
2020-12) with drf-spectacular, the generator of `schema.yml`: its `AutoSchema` outside a view, the camel-case
hook, `$ref` to `$defs` (a self-nesting serializer refers to `#`), and OpenAPI 3.0 exclusive bounds made numeric.

- The root is always `type: "object"`, as MCP requires; an input with no fields is
  `{"type": "object", "additionalProperties": false}`.
- **An input declares no nullable field:** OpenAPI's `nullable` means nothing to a JSON Schema validator, so an
  optional field is left out, never sent as null.
- The inputs stay out of `schema.yml` (the run body is a free-form object), so adding an action never changes
  the contract the storefront and gateway are generated from. `tests/unit/agent/actions/test_schema.py` holds
  this.

## Endpoints

All sit on the store host behind `StaffAgentTokenAuthentication` ([API staff identity](api-staff-identity.md))
and the store's `STAFF_AI_ACCESS_ENABLED` switch: off, they answer 404.

| Route | What it does |
|---|---|
| `GET /api/v1/agent/staff/actions` (`listAgentStaffActions`) | the catalogue the caller may use |
| `POST /api/v1/agent/staff/actions/<name>` (`runAgentStaffAction`) | runs a write |
| `POST /api/v1/agent/staff/actions/<name>/read` (`readAgentStaffAction`) | runs a read |
| `GET /api/v1/agent/staff/proposals/<id>` (`getAgentStaffProposal`) | how a proposal stands |

### The catalogue

`{version, actions: [{name, title, description, tier, scope, destructiveHint, idempotentHint, readOnlyHint, inputSchema}]}`.

- An action is listed when its scope is on the token, its features are on, and the role holds the scope's and
  the action's permissions.
- The three hints are the action's own, under MCP names, so the gateway passes them on as annotations. No rule
  ties them to the tier: a live action can be purely additive.
- `version` is the first 16 hex characters of the sha256 of the whole catalogue (every action) in the request's
  language. `actionsVersion` on `GET /api/v1/agent/staff/me` carries the same value, so the gateway can key its
  tool cache. The catalogue is built once per language and process.

### Running a write

The body is the tool call's arguments, JSON only. In order:

| Check | Answer |
|---|---|
| no such action, or it is a read | 404 `unknown_action` |
| a store feature is off | the feature's 404 `not_found` |
| the scope is not on the token | 403 `scope_not_granted` |
| the role lacks the scope's or the action's permission | 403 `permission_denied` |
| the input serializer refuses | 400 with `code` and `fields` ([error contract](error-contract.md)) |
| tier B or C and the app already has `STAFF_AGENT_WAITING_PROPOSALS_LIMIT` proposals waiting for its person in this store | 409 `too_many_proposals` |
| tier B or C and `current_state` refuses the target | its error, such as 409 `post_is_draft`; nothing proposed |
| the service's own error | passes through, such as 409 `revision_conflict` |

Tier A applies and answers **200** `{action, tier, state: "applied", change, result}`. Tier B or C is only
proposed and answers **202** `{action, tier, state: "proposed", change, expiresAt, adminUrl}`: `change` is the
proposal's id and `adminUrl` its page in the store's admin (on the API host). **No route a token reaches applies,
confirms or declines a proposal.**

Throttles: `StaffAgentThrottle` (`agent_staff`) and `StaffAgentWriteThrottle` (`agent_staff_write`), per staff
member and store; the catalogue has the first only. The write budget fails closed: with Redis down a run answers
503 `temporarily_unavailable`.

### Running a read

Same arguments and input validation as a write, and the same first refusals (404 `unknown_action`, the
feature's 404, 403 `scope_not_granted`, 403 `permission_denied`). It answers 200 `{action, result}`.

It is a route of its own because the write's body carries a change record and maybe a 202, which a read has not,
and loosening that body would break generated consumers. The gateway picks the route from `readOnlyHint`. Each
route refuses the other kind (404 `unknown_action`), and a read spends only `StaffAgentThrottle`.

### A proposal's state

`{action, tier, state, change, expiresAt, decidedAt, adminUrl}`, with `state` one of `proposed`, `applied`,
`declined`, `expired`. A waiting proposal past its time reads expired, with `decidedAt` = `expiresAt`, before the
sweep marks it (`AgentChange.effective_status`, one reading of the clock). `expiresAt` is never null.

Read-only, with the read throttle. Only the staff member whose app made it, through that same app (OAuth client
id), finds it. A tier A change, any other caller and any other store get 404 `unknown_proposal`.

## The record

`run_action` runs `action.run` and writes the `AgentChange` in one `transaction.atomic()`, so a service error
leaves neither. `AgentChange` (store schema) holds the action, tier and state, `staff_id` (a `StaffActor`), the
app's name and OAuth client id, the target's model label and primary key, and the ids of the `audit_fields`
(`input_ids`, read before the service runs, stored as JSON). A decided change keeps no input text. Proposals also use
`input`, `expected_state`, `expires_at`, `decided_by_id`, `decided_at`.

- Each run, proposal and decision logs one line on `agent.actions.run` or `agent.actions.proposals`, with
  `action`, `tier`, `staff_id`, `agent_client_id`, `outcome` (`applied`, `proposed`, `declined`, `failed`), `code`
  on failure, `change` and `target` on success, and `duration_ms`. **Never the input.**
- Rows are kept as long as the admin history (`ADMIN_LOG_RETENTION_DAYS`, 730; `0` keeps all).
  `agent.tasks.purge_expired_agent_changes` (beat entry `purge-expired-agent-changes`) deletes nightly in every
  store, suspended ones included.

## Proposals

A tier B or C action never runs on the AI app's word. `proposals.propose` records an `AgentChange` in state
`proposed`: the input as the serializer represents it once validated (snake case, so unknown keys are not
stored), the audit ids, a digest of `current_state`, and `expires_at`.

- `expires_at` is `AGENT_PROPOSAL_TTL_MINUTES` after now (60; 10 to 10080). A person needs time to read, and a
  proposal waits on a state read when it was made.
- Only B or C is proposed or applied: `propose` refuses A, and `apply` answers 404 `unknown_action` for a stored
  row that names one.
- **The stored input must be stable.** `propose` validates it again and takes the digest and ids from that, and it
  must represent back to exactly what is stored. A validator that changes an already validated value, or refuses
  it the second time, means the action is defective: `ImproperlyConfigured` (500), nothing stored.
- `apply` holds a waiting proposal to the same rule with the action as it is now. If a deploy changed the
  serializer so the input no longer represents back to itself, it answers 409 `proposal_stale` and leaves the
  proposal. An input that no longer validates is a 400.
- **Waiting proposals are bounded** per store, staff member and app: `STAFF_AGENT_WAITING_PROPOSALS_LIMIT` (50,
  env). Decided or expired ones do not count. The count and insert are one step, under an advisory lock
  (`core.db.locks.held_across_calls`).

### The person decides in their own admin session

Never through the AI app's token: `apply` and `decline` refuse an AI app's user (403 `person_required`) on any
route. A decided proposal always has its `input` cleared, so what an app wrote is kept only while someone can
still read and decide.

**Approve** (`proposals.apply`) runs `run` as the approver (`decided_by`), in one transaction with the row locked,
after checking:

1. the proposal still waits and is not overdue, and the action exists;
2. the store's `staff_ai_access` and the action's features are on (404 saying which), so switching AI access off
   stops every waiting proposal;
3. the approver holds the action's permission;
4. the **proposer** could still make the change: active, `is_staff`, with an active membership in this store
   (`store_staff_problem`) and the scope's and action's permissions (403 `proposer_not_allowed`);
5. the AI app is still connected for the proposer (403 `app_not_connected`): a live token of that OAuth client
   whose only resource is this store's `/mcp/admin`, so disconnecting the app stops its proposals;
6. one of those tokens still holds the scope (403 `scope_not_granted`);
7. the input still validates and reads back as stored;
8. the state matches. Reading it locks rows, which can wait, so expiry is checked again after the lock, before
   comparing: past it the proposal is marked expired and refused, and nothing runs.

- **Declined** by **Decline** (`proposals.decline`), by a person who may make that change (the action's
  permission, or anyone once the action is gone).
- **Expired** when `expires_at` passes. `expire_agent_proposals` (beat entry `expire-agent-proposals`, every
  five minutes, every store) marks them,
  recording `decided_at` as `expires_at`; `apply` refuses an overdue one whether or not the sweep ran.

### A value changed since is refused

`current_state` is read when the proposal is made and again inside the approving transaction; different digests
answer 409 `proposal_stale`. Only the digest is kept, never values.

- It takes no user and answers the same for the proposer, whoever opens the page and the approver. It may raise
  an `APIException` for a target the action no longer applies to.
- A value under an input field's name, at any depth, is shown in the admin beside the proposed one.
- Times are kept to the microsecond.
- It **locks the rows it reads** (`select_for_update`) so nothing changes them before `run`; an action that only
  adds returns `{}`.
- `run` saves with `update_fields`, or re-reads the row under the lock, so it never writes back stale fields.

### The admin list of AI changes

`AgentChangeAdmin` (sidebar Settings, "AI Changes") lists every change and proposal, read-only, filtered by
state, tier, store user (a deleted one stays a choice), AI app (one per OAuth client id, named as it last named
itself) and date.

- State shows `effective_status`, so an overdue proposal reads Expired before the sweep, in the list and the
  filter.
- **Approve** and **Decline** are on the change's page, not the list (Unfold cannot check permission per row), while
  it waits, for a person holding `agent.change_agentchange` and the action's permission (or only
  `agent.change_agentchange` to decline once the action is gone).
- The page never writes the row: no Save, and a posted form is 405, because a form saved during an approval would
  write old values back. Only the actions change rows, and they lock them.
- A refused approval says why and changes nothing. A service error shows its detail, a `ValidationError` its
  messages, an `IntegrityError` only that the change conflicts with stored data.
- What a waiting proposal asks is shown only to holders of the action's permission, and only while it can still
  be decided. A proposal whose action was removed can only be declined.
- `proposal_page.py` shows it value by value: field labels, a relation by name and id, the value now from
  `current_state`, long text or markup as changed parts (`<ins>`, `<del>`) with added and removed link and image
  addresses (hosts in ASCII, so look-alikes show), invisible and direction characters printed, a cleared value as
  "(empty)", images shown, everything escaped. An input or target that no longer applies is shown with why.
- A store-user filter value that is not an id answers the list's `?e=1` page.
- Staging's anonymiser empties every stored input and blanks every digest: a digest of a small value can be
  guessed.
