# Page builder: documents, validation and references

This page describes the stored models, a document's shape, the storefront's catalogue, what a save
checks, translations, references and the theme. Read it before changing what a document may hold or
how it is validated.

| File | What it does |
|---|---|
| `src/builder/models.py` | The models |
| `src/builder/validation.py` | Checks a document |
| `src/builder/storefront.py`, `src/builder/short_form.py` | Read the catalogue |
| `src/builder/references.py`, `src/builder/windows.py` | What a document points at |
| `src/builder/contrast.py` | The theme's colour contrast |

Related: [`anchors.md`](anchors.md) (a page's working part) and [`upgrades.md`](upgrades.md) (block
versions). The code wins over this page.

## The model

| Model | Holds |
|---|---|
| `BuilderDocument` | `kind` (`theme`, `group`, `template`, `page`) and a unique `key` (`theme`, `group:<name>`, `template:<name>`, `page:<slug>`; `models.kind_of_key`). The `draft`, its per-language overlay `draft_i18n`, `draft_revision` (the `If-Match` token), `published_revision`, `draft_catalogue_hash`, `updated_by_staff_id`, `updated_by_agent` |
| `BuilderVersion` | An immutable snapshot (`data`, `i18n`), numbered per document, with derived `block_types` (`type@version`, GIN-indexed), `refs`, `catalogue_hash`, `content_hash` (sha256 of the canonical encoding) and `size_bytes` |
| `BuilderRelease` | Immutable: a rising `number` and a map `{document key: version id}`. The only thing the public storefront reads |
| `BuilderReference` | What the **current** release points at (kind, target, document, node path), rebuilt at every release, so the product, category and page admins can say where a thing is used |
| `BuilderPageText` | Plain text of each released page or template per served language, for store search ([`brain.md`](brain.md)) |

- Only pages are deleted (softly). The other kinds are fixed keys.
- `published_revision` is the revision the current release carries, and empty when unknown. A draft at
  another revision has unpublished changes.
- `updated_by_agent` names the AI app that last saved the draft, and is empty when a person did. It is
  the `agent` of document responses and conflict bodies.
- A version's `kind` is `checkpoint` (a named save), `publish` or `restore` (with `restored_from`, the
  number restored). `agent` names the AI app that made it, as a snapshot of the app's name. `assistant`
  marks a change kept from the editor's assistant.
- A publish is the previous release's map with the published keys repointed. A rollback is a new release
  with an older map (`rolled_back_from`). Releases are never deleted.
- A person's autosave creates no version. An AI app's save does, and so does a kept assistant change
  ([`publishing.md`](publishing.md), "AI apps" and "The editor's assistant"). Restoring lands as a draft.
- Staff are public-schema identities, so every actor column is a plain id read through `StaffActor`.

## A document

```json
{
  "settings": {"seoTitle": "..."},
  "sections": {
    "hero_1": {
      "type": "hero@2",
      "disabled": false,
      "settings": {"title": "..."},
      "blocks": {"slide_1": {"type": "slide@1", "settings": {}}},
      "blockOrder": ["slide_1"]
    }
  },
  "order": ["hero_1"]
}
```

- Ids match `[A-Za-z0-9_-]{1,64}` and are unique across the document, because the overlay addresses
  nodes by id. `order` and `blockOrder` list every child exactly once.
- `settings` is the document's own (a page's SEO fields), optional. The catalogue declares it per kind
  (`documentKinds`: `{schema, translatable, refs?}`). A kind with no root takes none
  (`document_settings_not_allowed`).
- The overlay addresses document settings with the reserved node id `@document`
  (`i18n[locale]["@document"]["/seoTitle"]`), and the public read localises them.
- A kind with a root takes that overlay even when the draft has no `settings`, because the editor drops
  an empty one and a store may write the English title first. It is checked against the root schema
  over no settings, and the read answers the translation alone.

## The catalogue is the storefront's

The storefront declares each block once and serves the result per store:
`GET {NUXT_INTERNAL_BASE_URL}/api/builder/catalogue?schema=<schema>` answers
`{hash, blocks: [...]}` with `ETag: "<hash>"`. The base URL helper and `StorefrontUnavailable` are
`src/core/storefront.py`, shared with `texts`.

- A process keeps its copy and revalidates with `If-None-Match` every
  `BUILDER_CATALOGUE_REVALIDATE_SECONDS`.
- **While the storefront does not answer, a write that validates a document is refused**
  (`503 storefront_unavailable`), even with a copy held, so nothing is checked against a build the
  storefront may no longer serve.
- The icons (`icons` and `iconSets`) are described in [`icons.md`](icons.md).

### The short form

The storefront may write the catalogue in a short form (`short_form.py`):

- `$defs` holds each shape many settings share, once. A block's `schema` writes
  `{"$ref": "#/$defs/<name>"}` in its place, alone in its object, only where JSON Schema puts a schema
  (a value of `properties`, `items`, `additionalProperties`, `propertyNames`, an entry of `anyOf`,
  `oneOf`, `allOf`), and never inside a shape or a `documentKinds` root.
- `childGroups` holds lists of block types, and `@<name>` in `children.allowed` stands for one.
- `full_blocks` writes both out before a block is parsed, so the rest of the code reads one form.
  `Catalogue.payload` keeps the body as it came, and both forms have the same `hash`.
- A missing name, a `$ref` elsewhere, a group listing an unknown type, or only one of the two keys is a
  catalogue bug, refused when read, because an unknown shape would save a setting unchecked.

A catalogue with neither key is still read as the long form. **While the storefront serves the short
form (`v3.423.0` and later), do not roll Django back below `v3.364.0`,** the first release that reads
it. `tests/fixtures/builder/catalogue-forms/` holds one catalogue in both
forms, and `tests/unit/builder/test_short_form.py` holds them equal.

### What a block carries

| Field | Meaning |
|---|---|
| `type`, `version`, `accepts`, `upgrade` | Identity and versions ([`upgrades.md`](upgrades.md)) |
| `schema` | A closed JSON Schema (draft 2020-12) of its `settings`. `contentMediaType: "text/html"` marks rich text |
| `translatable`, `refs`, `linkRefs`, `data` | Pointers within `settings` (`*` is every element of a list). `data` is [`data.md`](data.md) |
| `limits` | `maxBlocks`, `maxPerTemplate` |
| `children` | `allowed`, `maxDepth` |
| `kinds` | `section`, `block` |
| `static`, `groups`, `templates`, `anchorOf`, `feature`, `deprecated` | Optional |

The catalogue itself also says:

- `reservedSegments`: first path segments no custom page can take (the storefront's routes and locales,
  the gateway's paths, every page type a static route renders). `pageSlugPattern`: the shape of one
  that can. With `templates` they decide whether a store may make a page (`Catalogue.takes_page`).
- `templatesWithoutAddress`: the `templates` no route renders by itself, such as one every blog post
  draws. The key is required.
- `templateDefaults`, `templateAccepts`, `groupAnchors` and the other anchor keys
  ([`anchors.md`](anchors.md)).

**`linkRefs` is required on every block and every `documentKinds` root,** `[]` for none, because a
catalogue that left it out would index no link. A link pointer cannot equal, lie under or hold a
`translatable` pointer. `tests/unit/builder/test_real_catalogue.py` holds the pinned catalogue to
`linkRefs` being exactly the settings its schema marks `x-builder-link`.

### Elements

The elements the storefront generates from Nuxt UI (`badge`, `separator`, `alert`, `avatar` and others)
are blocks of kind `block`. An update of Nuxt UI that takes something from one raises its version
([`upgrades.md`](upgrades.md)).

- An `alert` takes up to three `button` children. `badge`, `separator` and `avatar` take none, and none of
  these four has a part.
- A section places an element by listing it in `children.allowed`. One at the top level is
  `not_a_section`.
- These four name a record only as a picture (`/src` of `avatar`, `/avatar/src` of the others): a media
  reference that renders empty when the asset is gone, so a publish refuses a missing one.
- `tests/unit/builder/test_catalogue_elements.py` holds the pinned catalogues to this.

### Fixed parts (`static`)

`static` names a block's fixed parts by slot, such as `{"primaryButton": "button"}`
(`BlockDefinition.static_children`). Each slot holds one node of its block, with an id derived from
the parent's (`storefront.static_child_id`):

- `<parentId>-<slot>` while that fits in 64 characters.
- Else a 64-bit FNV-1a hash of the parent id as 16 hex digits, `<hash>_<slot>`. The storefront's
  `staticChildId` follows the same rule.
- A plain id always holds `-` and a hashed one never does, so neither can name the other's part.

So an upgrade that makes a part, the editor and validation reach the same id, and its translations stay
keyed to it.

- A part may be hidden (`disabled`), never removed. It needs no place in `children.allowed`, which lists
  what a merchant may add.
- A slot is a short camelCase name (`STATIC_SLOT`) naming a block of kind `block` with no parts of its
  own.
- Parts count toward the parent's `maxBlocks`, `BUILDER_MAX_BLOCKS_PER_NODE` and their block's
  `maxPerTemplate`. A block whose limits leave no room for its parts, or whose preset makes more
  children than fit beside them, is a catalogue bug, refused when read.

## A page's anchor

Pages that do something, and the footer, have a working part that a stored document must hold exactly
once. See [`anchors.md`](anchors.md), which also covers "The footer's".

## What a save checks

`validation.py` collects every problem as `{path, code, message}`, with `path` a JSON pointer into what
was sent. On the wire it is `{path, code, message, document, params}` (`Issue.as_dict`), with `null`
`document` and `params` when there are none. A refusal is `400 invalid_document` with
`BuilderDocumentInvalidError {detail, code, errors: PublishProblem[]}`, and a failed schedule's
`failure` is the same list. `reference_not_found` carries `params` `{kind, target}`, and the anchor
codes `{type, template}`. Codes are stable:

| About | Codes |
|---|---|
| Shape | `invalid_document`, `invalid_key`, `order_mismatch`, `invalid_node_id`, `duplicate_node_id`, `unknown_template`, `unknown_group`, `document_settings_not_allowed`, `document_too_large`, `too_many_sections`, `too_many_blocks`, `max_depth_exceeded` |
| The page's address | `page_address_not_served` |
| The catalogue | `invalid_block_type`, `unknown_block_type`, `unknown_block_version`, `block_version_outdated`, `not_a_section`, `not_a_block`, `child_not_allowed`, `block_not_allowed_here`, `static_child_missing`, `static_child_type`, `block_limit_exceeded`, `invalid_settings` (at the setting's pointer), `unknown_icon` ([`icons.md`](icons.md)) |
| Data settings | `invalid_data_value`, `unknown_filter`, `too_many_ids`, `too_many_queries` ([`data.md`](data.md)) |
| The working part | `anchor_missing`, `anchor_hidden`, `anchor_repeated`, `section_not_accepted` ([`anchors.md`](anchors.md)) |
| This store | `feature_disabled`, `unknown_feature`, `invalid_reference`, `reference_not_found` (publish only), `unsupported_markup` |
| Translations | `unknown_locale`, `unknown_node`, `untranslatable_setting`, `unknown_setting`, `invalid_i18n` |

A release also checks a page's forms, which a save does not ([`forms.md`](forms.md), "What stops a
release").

### The rules behind some codes

- **Page address.** On the first save of a `page:<slug>`, a new one or a deleted one brought back, the
  slug must be one lowercase segment of letters, digits and hyphens (`pageSlugPattern`), not in
  `reservedSegments` or `templates`. A page under a page type's name would be read in place of the
  template. `tests/unit/builder/test_page_address_parity.py` runs `Catalogue.takes_page` over the
  storefront's `page-address-cases.json`.
- **Placement.** A top-level section of a `group:<name>` document names that group in `groups`, or is in
  the catalogue's `groupAccepts`. The theme takes sections naming `theme`. In a `template:<name>` or
  `page:` document a block with `templates` must list the template (a page is the template `page`). A
  block with neither list is allowed anywhere but a group that does not list it.
- **Version.** A write accepts only the current version of a block. Older is `block_version_outdated`,
  newer `unknown_block_version`, whatever `accepts` says. Old published versions keep working because
  the storefront upgrades them when it renders.
- **Feature.** `feature_disabled` refuses a block **introduced** while its feature (a name in
  `tenant.features.STORE_FEATURES`) is off. A node the stored document holds under the same type stays,
  and the storefront skips it.
- **Rich text** the sanitiser would lose is refused. The rest is stored sanitised.

### Blocks the storefront no longer has

A published version is never pruned, so history can hold a block the storefront dropped. It draws nothing, and
the editor marks that version as one it cannot open. So `restore_version`, `discard_draft`,
`publish_version`, `rollback` (for pages it would change) and a due schedule refuse it with
`unknown_block_type`. It is judged like a missing anchor: suspected against the pinned catalogue,
decided by the storefront's answer (`services/review.py: stored_issues`). The order in which a block is
retired is in [`publishing.md`](publishing.md).

Where such a version also holds a block with a newer version, `persist_block_upgrades` leaves it as it is
and says so, unless a release holds it or a publish waits for it.

### Limits

Limits come from settings: `BUILDER_MAX_SECTIONS_PER_DOCUMENT`, `BUILDER_MAX_BLOCKS_PER_NODE`,
`BUILDER_MAX_DEPTH`, `BUILDER_MAX_DOCUMENT_BYTES`, `BUILDER_MAX_PAGES`,
`BUILDER_UNRELEASED_CHECKPOINTS_KEPT` and `BUILDER_UNRELEASED_AGENT_CHECKPOINTS_KEPT`. A block's own
`limits` can only tighten them. `BUILDER_MAX_DEPTH` is 8 levels with the section as the first, so a card
in a tab in a layout is level 5, and a button in its footer level 7.

## How a stored block reaches its version

Steps written in the storefront, run by both services, and `persist_block_upgrades` on stored documents:
see [`upgrades.md`](upgrades.md).

## Translations

`i18n[locale][node id][pointer] = value`, where `pointer` is a JSON pointer in the node's `settings` that
the block's `translatable` names (`/title`, `/items/0/label`).

- A pointer may name a whole array or object (`/bullets`). The overlay value replaces it and is checked
  against its sub-schema.
- Structure is never per language, and the default language is never in the overlay.
- A missing entry falls back to the default content.
- An overlay value is validated by the node's schema over the merged settings, and reported at the
  overlay's pointer.

## References, not copies

A setting in `refs` holds an id:

| Kind | Holds |
|---|---|
| `product`, `category` | A numeric id, active |
| `page` | A page key: the store's `page:<key>` or the `template:<key>` of a fixed page type, draft or released |
| `contentPage` | A ContentPage slug, in any state |
| `blogCategory`, `blogPost` | A blog category id, or a published post's id |
| `media` | A `MediaAsset` id |
| `topic` | An active newsletter topic, for a newsletter band. It has no page, so no link points at one |
| `promotion` | An offer whose code a page may show |

A menu is a `group:<slot>` document, never a reference.

- A draft may point at something gone. **A publish refuses it** (`reference_not_found`) with the pointer.
- After a publish a target can still go. The storefront renders the block empty.
- `references.used_by(kind, target)` says where a thing is used.

### Offers

A button that copies a code stores `{kind: "copyCode", promotion: <id>}`, never a code.
`references._promotions` allows only a live coupon (`trigger` CODE) below its total usage limit with a
code any shopper may be told (`PromotionQuerySet.with_public_code`). An offer with only personal,
single-use, used-up, switched-off or orphaned codes is `reference_not_found` at publish, at scheduling,
when a schedule is due, and at the release of a stored version.

Django never returns a code for a reference. The storefront reads it from the public offers list
(`GET promotion`), which applies the same rule. So a page whose offer ended, was deleted or became
personal shows no code, and cannot be published again until the button names another offer.

### Pages without an address

A `page` reference cannot name a page type in `templatesWithoutAddress`, because no address would show
it. `references._pages` is that one rule: the link search never offers it, `link-labels` marks a stored
link `active: false` with no label, and publishing it is `reference_not_found`. Rollback is not checked,
as for any reference, and restoring into the draft checks nothing.

The search, labels and checks need the catalogue, so without it they answer
`503 storefront_unavailable`. A due schedule waits instead ([`publishing.md`](publishing.md),
"Scheduled publishing").

### Links

A setting in `linkRefs` holds `{href}` (external), `{route}` (a fixed route) or `{ref: {kind, id}}`. The
catalogue's schema checks the first two. Only `{ref}` points at our data, and its kind is in the value,
so validation checks that `id` has the shape of `kind` (unknown is `invalid_reference`) and records it
like any reference. A link is not translatable: it resolves to the viewer's language, so an overlay
value on it is `untranslatable_setting`.

### Windows on the page (`src/builder/windows.py`)

A button may open a `modal` or `slideover` of its own document:
`{kind: "openWindow", window: <node id>}`. The catalogue marks such a setting with `x-builder-node`, the
types the node may be.

- The node must be in the same document, of a listed type, and must not contain the button.
- A hidden or empty window counts as there. The storefront draws no button for it, and the editor says
  why, so a store can hide a window and still publish.
- A missing window saves, but publish, check, schedule and release refuse it with
  `reference_not_found`, `params` `{kind: "window", target}`.
- Each document is judged alone, so a menu cannot open a window of a page around it.

### A theme keeps its contrast (`src/builder/contrast.py`)

The catalogue declares pairs of theme colours that must keep a WCAG 2.2 contrast
(`documentKinds.theme.contrast`): `{id, foreground, background, min, severity, label}`. Each side is:

| Form | Meaning |
|---|---|
| A pointer | An RFC 6901 pointer into the theme's root settings |
| A literal | `#RRGGBB` |
| `{mix, toward, percent, space?}` | CSS `color-mix(in <space>, <mix>, <toward> <percent>%)`, `space` `"oklab"` (default) or `"srgb"` |
| `{pointer, fallback}` | A colour the theme may leave unset: the one at `pointer`, else `fallback`, what the design paints. It may sit inside a mix |

- `label` names the rule in every language of `settings.LANGUAGES`. The catalogue is the one place a rule
  is named, and the editor reads it there. Other keys, such as the editor's `fix`, are not read.
- The rules read stored colour scales. The only derived colour is a mix: `contrast.mix_oklab` (CSS Color 4
  matrices, clipped to sRGB, 8 bits) or `contrast.mix_srgb` (sRGB channels, rounded half up), both held to
  the storefront's `mixes` vectors.
- **Saving never refuses for contrast.** The editor shows every rule.
- **A release blocks on the `error` rules** (`validation.check_before_release`, used by publish,
  `publish/check` and scheduling). The problem is `insufficient_contrast` with `document: "theme"`, the
  rule's pointer side as `path` (an optional colour's own pointer; the foreground when both are pointers;
  `/settings` when neither is) and `params` `{rule, ratio, min, label-<language>...}`, and a message
  naming the rule in the request's language. The names in every
  language let a kept failure be worded again later (the scheduled publish email). The ratio is compared
  unrounded.
- **A rule that points at no colour is a catalogue bug**, answered `503 invalid_catalogue`, never a
  pass. Only an optional colour may be absent. A malformed rule, or one not named in every language, is
  refused when read.
- Rolling back or republishing a stored version is not judged again.

`tests/fixtures/builder/contrast-cases.json`, copied from the storefront, holds the ratios, boundary cases
and four whole themes. The storefront runs the same file.

### Where a store's theme document comes from

The storefront owns what a theme is. Django resolves no preset and does no colour maths.

- Provisioning's `theme` step installs `documentKinds.theme.defaults` of the store's catalogue view as
  the theme document, validated like a publish, in its own release
  (`builder.seeding.install_theme_defaults`). A catalogue without defaults installs nothing.
- A catalogue that cannot be fetched or read fails the step at ERROR. The store has no theme document,
  `seeding_failures` names `theme` to the operator, and re-running provisioning finishes it. A store with
  a theme is left alone.
- The platform's `Theme` release does not count as an editor's work, so `seed_with_content` still applies.
