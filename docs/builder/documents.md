# Page builder: documents, validation and references

## The model

- `BuilderDocument`: `kind` (`theme`, `group`, `template`, `page`) and a
  unique `key` (`theme`, `group:<name>`, `template:<name>`, `page:<slug>`;
  `models.kind_of_key`). `draft` (the working copy), `draft_i18n` (the
  per-language overlay), `draft_revision` (the `If-Match` token),
  `published_revision` (the revision the current release carries, empty when
  unknown: a draft with another revision has unpublished changes),
  `draft_catalogue_hash`, `updated_by_staff_id`. Only pages are deleted
  (soft); the other kinds are fixed keys.
- `BuilderVersion`: an immutable snapshot (`data`, `i18n`), numbered per
  document, with the derived `block_types` (`type@version`, GIN-indexed, so
  the documents that use a block type can be found), `refs`,
  `catalogue_hash`, `content_hash` (sha256 of the canonical encoding) and
  `size_bytes`. `kind` is `checkpoint` (a named save), `publish` or `restore` (a
  restored version; `restored_from` is the number it restores, `null` for
  every other kind). `agent` names the AI app that made the version for
  `created_by_staff_id` (the app's OAuth client name at the time, a snapshot,
  since a client can be renamed or deleted); empty when the person made it.
- `BuilderRelease`: immutable, a monotonic `number` and a map
  `{document key: version id}`. It is the only thing the public storefront
  reads. A publish is the previous release's map with the published keys
  repointed; a rollback is a new release with an older map
  (`rolled_back_from`). Releases are never deleted.
- `BuilderReference`: what the CURRENT release points at (kind, target,
  document, node path), rebuilt on every release, so the product, category
  and page admins can say where a thing is used.
- `BuilderPageText`: plain text of each released page or template per served
  language, rebuilt on every release from the pinned catalogue and indexed in
  Meilisearch for store brain search (`docs/builder/brain.md`).

A person's autosaves never create versions; an AI app's draft saves do, and
so does a person's save of a change kept from the editor's assistant
(`docs/builder/publishing.md`, "AI apps" and "The editor's assistant"). Restoring a version always lands
as a draft. Staff are public-schema identities, so every actor column is a plain
id read through `StaffActor`.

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

`settings` is the document's own settings (a page's SEO fields), optional,
declared per kind of document by the catalogue's `documentKinds`
(`{page|template|theme|group: {schema, translatable, refs?}}`, inside the
catalogue `hash`). A kind the catalogue gives no root takes no `settings`
(`document_settings_not_allowed`). The overlay addresses them with the
reserved node id `@document` (`i18n[locale]["@document"]["/seoTitle"]`), and the
public read answers each document's `settings` already localised. A kind with a
root takes that overlay even when the draft has no `settings` (the editor drops
an empty one, and a store may write the English title before the Greek one): it
is checked against the root's schema over no settings, and the read answers the
translation alone.

Ids match `[A-Za-z0-9_-]{1,64}` and are unique across the whole document
(the overlay addresses nodes by id). `order` and `blockOrder` list every
child exactly once.

## The catalogue is the storefront's

The storefront declares each block once and serves the result per store:
`GET {NUXT_INTERNAL_BASE_URL}/api/builder/catalogue?schema=<schema>` answers
`{hash, blocks: [...]}` with `ETag: "<hash>"` (`src/builder/storefront.py`; the
base URL helper and `StorefrontUnavailable` are `src/core/storefront.py`, shared
with `texts`). A process keeps its copy and revalidates with `If-None-Match`
every `BUILDER_CATALOGUE_REVALIDATE_SECONDS`. **When the storefront does not
answer, nothing is saved** (`503 storefront_unavailable`): the same rule as
the texts catalogue, whether or not a copy is held, so a save is never
checked against a build the storefront may no longer serve.

The storefront may write the catalogue in a **short form**
(`src/builder/short_form.py`). `$defs` holds each shape that many settings
share, once, by a name with no meaning of its own, and a block's `schema`
writes `{"$ref": "#/$defs/<name>"}` in its place: alone in its object, where
JSON Schema puts a schema (a value of `properties`, `items`,
`additionalProperties`, `propertyNames`, an entry of `anyOf`, `oneOf` or
`allOf`), and never inside a shape or a `documentKinds` root. `childGroups`
holds lists of block types by name, and `@<name>` in `children.allowed` stands
for the whole list. `full_blocks` writes both out before a block is parsed, so
`BlockDefinition` and all that reads it know one form; `Catalogue.payload`
keeps the body as it came. A name that stands for nothing, a `$ref` anywhere
else, a group that lists a type the catalogue does not have, and one of the two
keys without the other are catalogue bugs, refused when the catalogue is read:
a setting whose shape is unknown would be saved unchecked. Both forms of one
build have the same `hash`.

A catalogue with neither key is the long form. It is read only because the
storefront in production still serves it while this reader ships first. It goes
once a storefront that serves the short form is live in production and staging
and the pinned copies in `src/builder/catalogues/` are in the short form too:
`full_blocks` then reads both keys as required. From the moment the storefront
serves the short form, Django is not rolled back below the release that reads
it. `tests/fixtures/builder/catalogue-forms/` holds one real catalogue in both
forms, and `tests/unit/builder/test_short_form.py` holds them equal.

Each block carries `type`, `version`, `accepts`, `schema` (a closed JSON
Schema, draft 2020-12, of its `settings`), `translatable` and `refs`
(pointers within `settings`; `*` stands for every element of a list),
`limits` (`maxBlocks`, `maxPerTemplate`), `children` (`allowed`,
`maxDepth`), `kinds` (`section`, `block`), optional `static`, `groups`,
`templates`, `anchorOf`, `feature` and `deprecated` (`anchorOf`, and the
catalogue's `templateDefaults` and `templateAccepts`: "A page's anchor"). The catalogue's own
`reservedSegments` lists the first path segments no custom page can take
(the storefront's routes, its locales, the gateway's paths and every page
type a static route renders) and `pageSlugPattern` the shape of one that
can: with `templates` they decide whether a store may make a page
(`Catalogue.takes_page`, "What a save checks").
`templatesWithoutAddress` lists those of `templates` no route renders by itself
(a template every blog post draws): no link can name one (see "References, not
copies"). The key is required, so a storefront that does not state it is
refused like any catalogue of the wrong shape. A setting whose schema says
`contentMediaType: "text/html"` is rich text. `linkRefs` (same pointer
syntax, required on every block and every `documentKinds` root, `[]` for
none) names the link settings, see "References, not copies"; a catalogue
that leaves the key out is refused, since it would index no link. A link
pointer cannot equal, lie under or hold a `translatable` pointer (`*`
counts). `tests/unit/builder/test_real_catalogue.py` holds the pinned real
catalogue to this: each `linkRefs` is exactly the settings its schema marks
`x-builder-link`.

The elements (`badge`, `separator`, `alert`, `avatar` and the others the
storefront generates from Nuxt UI) are blocks of kind `block`, each starting at
version 1; an update of Nuxt UI that takes something from one gives it the next
("How a stored block reaches its version", below). An `alert` takes up to three
`button` children; `badge`, `separator` and `avatar` take none, and none of the
four has a part. A section places an element by listing it in its
`children.allowed`; a node of one at the top level is `not_a_section`. The four
name a record only as a picture, `/src` of `avatar` and `/avatar/src` of the
others: a media reference that renders empty when the asset is gone (so a
publish refuses a missing one, like any reference).
`tests/unit/builder/test_catalogue_elements.py` holds the pinned catalogues to
this.

`static` names a block's fixed parts by slot, `{"primaryButton": "button"}`
(`BlockDefinition.static_children`): each slot holds one node of its block,
whose id is derived from its parent's (`storefront.static_child_id`):
`<parentId>-<slot>` while that fits a node id's 64 characters, else a 64-bit
FNV-1a hash of the parent id as 16 hex digits, `<hash>_<slot>` (a parent id may
be up to 64 characters; the storefront's `staticChildId` holds the same rule
and vector). A plain id always holds a `-` and a hashed one never does, so a
parent whose id happens to be some hash's 16 digits cannot name another
parent's part. An upgrade that makes the part, the editor and this validation so
reach the same id, and its translations stay keyed to it.
A part may be hidden (`disabled`), never removed, and needs no place in
`children.allowed`, which lists what a merchant may add. A slot is a short
camelCase name (`STATIC_SLOT`, so a UUID parent's part stays within a node
id's 64 characters) naming a block of kind `block` that has no parts of its
own. Parts count toward the parent's `maxBlocks`, the store's
`BUILDER_MAX_BLOCKS_PER_NODE` and their block's `maxPerTemplate`, and a block
whose limits leave no room for its parts is refused too, and so is a block
whose preset makes more children (`presets[].blocks`,
`BlockDefinition.preset_children`) than fit beside its parts under the same
cap: a node made from a preset holds both. Any of these is a catalogue bug,
refused when the catalogue is read.

The icons (`icons`, the ones stores use most, and `iconSets`, every name an icon
setting may hold): [`icons.md`](icons.md).

## A page's anchor

Every page of the storefront that does something has a **working part**, its
**anchor** (`src/builder/anchors.py`), which is a section like any other: the
product on its page, the lists of products, of the search and of the blog, the
article, the offers, the purchase of a gift card, the text on the page of a text
of the store (its terms and its privacy policy among them), the message that a
mail's or a payment's address opens, the contact form, the withdrawal the law
asks every store to offer. The catalogue has the whole list. A stored document
of the page holds its anchor **exactly once, at the top level and shown**.
The catalogue says which:

- `anchorOf` on a block: the page types whose anchor it is, one or several
  (`Catalogue.anchors`). A page has one; it is a section and nothing else and
  names no store feature.
- `templateDefaults`: the document of each such page as a store that saved none
  has it (`Catalogue.template_defaults`), which holds the anchor.
- `templatesAnchorFirst`: the pages a missing anchor is added to first
  (`Catalogue.templates_anchor_first`): the product, the post, a text of the
  store, a message and the 404. On the others it goes last.
- `templateAccepts`: the sections a page takes besides its anchor, by page; one
  that is not listed takes every section placement lets in. `message` is listed:
  its address holds a key, so it takes only sections that show the store's own
  words and promises. Any other is `section_not_accepted`. The storefront draws
  the message above them whatever the stored order, so no order is refused.

A catalogue that contradicts this (two anchors on one page, a default without
it, a page without an anchor in `templatesAnchorFirst`, a page in
`templateAccepts` that is not in `templates`, or a block name it does not have)
is refused when it is read.
`templateAccepts` is required, `{}` when no page is listed; the other keys are
optional. Without `anchorOf` no page has an anchor and
nothing below applies. Without `templatesAnchorFirst` (a storefront from before
it) no anchor is added to a page that has
sections: a guess would move them to the other side of it. A restore or a
discard that needs one is `503 storefront_unavailable`, and
`persist_block_upgrades` stops the store with nothing written.

A store cannot make a page under a page type's name (`page:contact`,
`page:product`: "What a save checks"). One stored before the name was a page
type is drawn on that page, before the template
(`published._page_document_key`), so the rule holds for both keys
(`Catalogue.anchor_of`), and the anchor may be placed in both.

**No path stores or publishes a page without it.** A save, a named save, a
publish, a schedule, a share link and a live preview validate the document
(`anchor_missing`, `anchor_hidden`, `anchor_repeated`). What copies a stored
version without validating it again is held to the anchor alone, in
`src/builder/services/review.py`:

| Path | A version from before the page had its anchor |
|---|---|
| the draft an AI's change replaces (`_keep_before_ai`) | is frozen with it, so the change is judged by what it holds itself |
| `restore_version`, `discard_draft` | gains it on the way into the draft (`whole`); a discarded draft then differs from the published version, and says so. A page never published is discarded to its anchor alone |
| `publish_version`, a due schedule | refused, `anchor_missing` |
| `rollback` | refused when it would change that page; a page the rollback leaves as it is does not stop it |
| `builder_rewrite_backups --restore` | refused while the storefront that serves needs the anchor or does not answer; only the rows it would put back count |

Whether a stored copy may lack it is judged against the pinned catalogue, so
none of these asks the storefront about a page that holds its anchor. One that
does not is then judged by the storefront's own answer, since the one that serves may still be
older than the anchor and would refuse it. With no answer the write is
`503 storefront_unavailable`, and a schedule waits. This is why Django pins a
new anchor before the storefront that has it goes live. Once the stored pages
are upgraded (below), no version lacks it.

A page stored before it had an anchor gains it from the persist run below:
`with_anchor` puts the default document's anchor where the storefront draws it
for such a page (`withPageAnchor`): before the page's sections on the pages in
`templatesAnchorFirst`, after them on the others. If the document has taken the anchor's id, the anchor gets the next
free one, and the ids of its static parts follow it.
`tests/fixtures/builder/template-cases.json` (the storefront's, copied and
pinned) holds the cases of both rules, for the storefront's `drawn` and Django's
`stored` or `refused` (`tests/unit/builder/test_anchors.py`).

### The footer's

A section group may have a working part too, which every page of the store then
has: the footer's (`footer_menu`) holds the seller's identity and contact
details, the way to withdraw, the legal texts and the consent settings, so none
of them can be lost with it. `Catalogue.anchors` names it by the group's key
(`group:footer`, `storefront.place_of`), and everything above holds for it: a
save, a publish, a schedule, a share link, a restore, a rollback and the persist
run. The catalogue says so in three keys, each absent from a storefront whose
groups have none:

- `groupAnchors`: `{footer: "footer_menu"}`. The block's own `groups` name the
  group; it is a section and nothing else and names no store feature.
- `groupDefaults`: the group's document as a store that saved none has it. A
  footer without columns of its own draws the standard links.
- `groupAccepts`: the page sections the group takes besides those whose `groups`
  name it (`Catalogue.group_takes`). They cannot name it themselves: a block with
  `groups` lives only there.

A missing one goes last, under the store's own sections. A footer stored before
this, which is that one section with its columns, is already whole: no document
is rewritten for it, and `persist_block_upgrades` gives it only to a footer that
was saved empty. The problems are worded for every page and not for one
(`errors.GROUP_MESSAGES`), with the group's key as `template` in `params`.

What a footer shows is on every page, so a change to it costs them all: a
release purges every page as any release does, and a record one of its sections
shows or links (`BuilderReference` holds `group:footer`) purges every page and
the `builderChrome` handler when it changes (`builder.data_purge`). A footer
that lists the newest posts does that at each post saved.

**Before the storefront names a new page type**, run
`manage.py builder_page_keys_taken <key> ... --all-tenants`: it lists the pages a
store made whose address the new type would take. It writes nothing.

## What a save checks

`src/builder/validation.py` collects every problem as `{path, code, message}`,
`path` being a JSON pointer into what was sent. On the wire a problem is
always `{path, code, message, document, params}` (`Issue.as_dict`, held equal
to `PublishProblemSerializer`): `document` and `params` are `null` when there
are none. A refusal that lists them is a `400 invalid_document` whose body is
`BuilderDocumentInvalidError {detail, code, errors: PublishProblem[]}`, the
third branch of the 400 `anyOf` on every operation that can raise it; a failed
schedule's `failure` is the same `PublishProblem[]`. Codes are stable:

- shape: `invalid_document`, `order_mismatch`, `invalid_node_id`,
  `duplicate_node_id`, `invalid_key`, `unknown_template` (a `template:<name>` the catalogue's `templates` does not list), `document_too_large`,
  `too_many_sections`, `too_many_blocks`, `max_depth_exceeded`;
- the page's address, on the **first save** of a `page:<slug>` (a new page, or
  a deleted one brought back; a stored page is edited whatever the catalogue
  says now): `page_address_not_served` when the page would have no address of
  its own, naming why. The slug must be one lowercase segment of letters, digits
  and hyphens (the catalogue's `pageSlugPattern`; the key pattern also takes `_`)
  that is neither in `reservedSegments` nor one of `templates`: a page under a
  page type's name would be read in place of the template, whose edits would not
  show. `tests/unit/builder/test_page_address_parity.py` runs
  `Catalogue.takes_page` over the storefront's `page-address-cases.json`, which
  its own `isCustomPageSlug` is held to, so the two rules cannot drift; the
  reserved list is read from the catalogue, never copied;
- the catalogue: `invalid_block_type`, `unknown_block_type`,
  `unknown_block_version`, `block_version_outdated`, `not_a_section`,
  `not_a_block`, `child_not_allowed`, `block_not_allowed_here`,
  `static_child_missing` (a `static` slot with no node under its id),
  `static_child_type` (a part of another block than its slot's),
  `block_limit_exceeded`, `invalid_settings` (the schema, at the setting's
  own pointer), `unknown_icon` (an icon name the save brings in that no set has,
  `params` `{icon}`: [`icons.md`](icons.md));
- the working part of the page or the footer ("A page's anchor"): `anchor_missing` (at
  `/sections`), `anchor_hidden`, `anchor_repeated` (at each one after the
  first the page draws), and `section_not_accepted` for a section the page does
  not take. Each has `params` `{type, template}`: the section and the page;
- this store: `feature_disabled` / `unknown_feature` (`block.feature` is a
  name in `tenant/features.STORE_FEATURES`; refuses a block **introduced**
  while its feature is off or unknown — a node not in the stored document or
  kept under another block type — whereas a kept node stays and the storefront
  skips it until the feature is on), `invalid_reference`,
  `reference_not_found` (publish only; `params` `{kind, target}`), `unsupported_markup` (rich text the
  sanitiser would lose; the rest is stored sanitised);
- translations: `unknown_locale`, `unknown_node`, `untranslatable_setting`,
  `unknown_setting`, `invalid_i18n`.

Placement: a top-level section of a `group:<name>` document must name that
group in `groups`, or be one the catalogue's `groupAccepts` lists for it ("The
footer's"); the theme takes sections naming `theme`; in a
`template:<name>` or `page:` document a block with `templates` must list the
template (a page is the template `page`), and a block with neither lists is
allowed anywhere except a group that does not list it.

Only the **current** version of a block is accepted on a write: the catalogue
carries one schema per block. An older version is `block_version_outdated` and a newer one
`unknown_block_version`, whatever `accepts` says (the storefront may serve
`accepts` as the current version only). Old published versions keep working
because the storefront upgrades them when it renders, and a restored old
draft is accepted as a draft; the editor upgrades it, and the save and the
publish validate it.

A draft nobody opened since its block moved, or since its page got an anchor,
would therefore be refused at publish, and a release written before a block took data settings records no
dependency rows for them. `manage.py persist_block_upgrades --tenant <schema>`
(or `--all-tenants`; `--dry-run` does it all and rolls it back) writes the
upgrades into every stored draft and version, each validated against the
store's catalogue, then rebuilds the current release's reference index; a run
that rewrote a published version does so in a new release of the same versions,
which serves the upgraded pages at once. One document that does not pass stops
its store with nothing written; a feature switched off does not count against a
document here, nor does an unknown icon it held already, but a feature the
platform does not know does. `--dry-run` first: it names each document that
would gain its working part (`template:contact gained contact_form@1`) and
counts the nodes of each older version.

**When it runs.** For a storefront release that brings a new version of a
block it is a step of the release: the lead runs it in production, the dry run
and then the run, right after that release is live there and before anything is
written against the new catalogue. An AI app's write sends the whole page back,
and this service refuses an older block anywhere in it
(`block_version_outdated`): until the run, an AI app cannot save a page that
holds one, even where it never touched that block. A run that only adds working
parts (a page's anchor, the footer's) waits until the release it follows has
proved itself: an older storefront leaves out a node newer than it knows.

**Going back to the older storefront after a run** takes two steps, and what the
run wrote decides their order:

- **A run that raised a block's version: `builder_rewrite_backups --restore <run>`
  first, then the older storefront.** The older one leaves the raised sections
  out of the published pages. The newer one upgrades what was put back as it
  reads it.
- **A run that gave pages their anchor: the older storefront first, then the
  restore.** The older one still draws these pages, but Django refuses to save
  one (`unknown_block_type`). The command refuses to restore while the
  storefront that serves needs the anchor. A storefront that sends no
  `templateAccepts` (up to v3.420.0) is refused by a Django release with #1411,
  so Django goes back with it, to the last release before #1411, and then the
  restore runs.

A run that did both has no good order, so make the run each storefront release
needs before the next one goes live.

The backup holds what the run replaced, and nothing staff saved since. A draft
saved after the run stops the whole restore, unless `--leave-changed-rows`
leaves it as it is. A page saved with its anchor or the raised version before
the run is not in the backup. Under the older storefront the save and publish
of either answer `unknown_block_type` (an anchor) or `unknown_block_version` (a
raised block) until a version from before is restored.

The command rewrites a `BuilderVersion` in place
(`src/builder/document_rewrite.py`, [the way back](media.md#a-rewrite-in-place-and-the-way-back)
): a version keeps its number and what it renders. A draft moves to a
new revision and stays published if it was, so a store is not told it has
unpublished changes.
### How a stored block reaches its version

A block's way from one version to the next is written **once, in the
storefront**, as steps that are data, and the catalogue states it with the
block:

```json
"upgrade": {"1": [
  {"do": "drop", "at": "/avatar"},
  {"do": "rename", "at": "/title", "to": "/caption"},
  {"do": "map", "at": "/variant", "values": {"subtle": "faint", "bare": null}},
  {"do": "part", "slot": "bottom", "type": "element_slot@1", "settings": {}}
]}
```

The key is the older version, the list what brings it to the one after; an empty
list only renumbers. The storefront runs the steps when it reads a page and the
editor when it opens one; `src/builder/upgrade_steps.py` runs the same ones on
what is stored, for `persist_block_upgrades`. `tests/fixtures/builder/upgrade-cases.json`,
the storefront's cases (pinned), holds both to the same answers. A node is
brought to the version the catalogue states, never past it.

| Step | What it does |
|---|---|
| `drop` | takes the setting `at` out |
| `rename` | moves `at` to `to`; what `to` holds already wins, and an empty text holds nothing |
| `map` | writes a value of `at` under its new name, or takes the setting out (`null`); a value it does not list stays |
| `set` | writes `value` where `at` has none |
| `part` | makes the static part `slot` from the settings it names, which leave the node; with `shownBy` it is disabled unless that setting was `true` |
| `icon`, `mark`, `navLink`, `productRail`, `productCategories`, `artworks` | one past change of our own blocks each, which the five above cannot say |

A setting is named by its JSON pointer, so a step reaches into an object setting
and leaves its other keys. **A step that finds nothing to work on changes
nothing:** the setting is left out, and the block draws its default.

The overlay moves with the node: each language's settings are upgraded too, and
what differs from the draft's upgraded text stays as that language's translation
(`upgrade_translations`), so a step can rename, merge or drop a translated
setting and every language reads what it read. A part takes its texts along,
keyed by the part's id. The walk upgrades a node before its children and reads
them from the upgraded node, so a part a step makes is brought to its own block's
current version too.

**A new version of a block needs no release of this service.** A new *kind* of
step does, first: add it to `upgrade_steps.py`. Until then the catalogue is read
and pages are saved as usual, and only `persist_block_upgrades` stops, with
nothing written (`does not know the upgrade step`). It stops the same way at a
step that says more or less than this release reads.

While the two services are not at the same version:

| What happens | What a store sees |
|---|---|
| The storefront's new release rolls out, or is rolled back, after a page was saved at the new version | a storefront of the older release opens the page and leaves that block out; the newer one draws it |
| This service still holds the older catalogue (up to `BUILDER_CATALOGUE_REVALIDATE_SECONDS`) | a save at the new version is `unknown_block_version`, and the next one after the catalogue is read again passes |
| An AI app adds or changes a block at the older version | `block_version_outdated`: it reads the catalogue again and writes the current one |
| An AI app saves a page that still holds an older block, before `persist_block_upgrades` ran | `block_version_outdated`, though it never touched that block: the whole page is sent back. The run ends it |
| `persist_block_upgrades` meets a catalogue without the steps | it stops with `no upgrade from`, nothing written |
| `persist_block_upgrades` ran, then the storefront goes back | restore the run's backup first (above) |

Limits come from settings, never from code paths:
`BUILDER_MAX_SECTIONS_PER_DOCUMENT`, `BUILDER_MAX_BLOCKS_PER_NODE`,
`BUILDER_MAX_DEPTH`, `BUILDER_MAX_DOCUMENT_BYTES`, `BUILDER_MAX_PAGES`,
`BUILDER_UNRELEASED_CHECKPOINTS_KEPT`, `BUILDER_UNRELEASED_AGENT_CHECKPOINTS_KEPT`. A block's own `limits` can only
tighten them. `BUILDER_MAX_DEPTH` is 8 levels, the section being the first: a
card in a tab in a layout is level 5, and a button in its footer level 7. How
many nodes a document holds is bounded by the limits per list and by its size.

## Translations

`i18n[locale][node id][pointer] = value`, where `pointer` is a JSON pointer
within the node's `settings` that the block's `translatable` names
(`/title`, `/items/0/label`). A pointer may name a whole array or object
setting (`/bullets`): the overlay value then replaces it whole and is checked
against its sub-schema. Structure is never per language. The default
language is never in the overlay. At render a missing entry falls back to
the default content. An overlay value is validated by running the node's
schema over the merged settings, and reported at the overlay's pointer.

## References, not copies

Settings the catalogue marks as `refs` hold ids: `product` and `category`
(active, numeric id), `page` (a page key: the store's `page:<key>` document or the
`template:<key>` of a fixed page type, draft or released), `contentPage` (a
ContentPage slug, in any state), `blogCategory` (a blog category id),
`media` (a `MediaAsset` id), `blogPost` (a published post's id), `topic` (the
id of an active newsletter topic: the one a newsletter band subscribes to,
`references._topics`; it has no page, so a link never points at one),
`promotion` (an offer whose code a page may show, below). A menu is a
`group:<slot>` document, never a reference.

**An offer on a page is named by its id, never by a code.** A button that
copies a code stores `{kind: "copyCode", promotion: <id>}`. `references._promotions`
says which offers may be named: live, a coupon (`trigger` CODE), below their
total usage limit, with at least one code any shopper may be told
(`PromotionQuerySet.with_public_code`). An offer whose only codes are personal,
single-use, used up, switched off or left by a deleted account is `reference_not_found`
at a publish, in a schedule when it is made and when it is due, and at the
release of a stored version. Django never answers a code for a reference: the
storefront reads it from the public offers list (`GET promotion`), which holds
the same rule. So a page whose offer ended, was deleted or was made personal
after its release, or that a rollback brings back, shows no code. That page
cannot be published again until the button names another offer.

A `page` reference cannot name a page type the store's catalogue lists under
`templatesWithoutAddress` (`template:<key>` or `page:<key>` alike): no address
would show it, and the storefront would send the visitor to the blog list
instead. `references._pages` is that one rule: the link search never offers it,
`link-labels` marks a stored link to it `active: false` with no label, and a
publish, a schedule or the release of a stored version holding one is
`reference_not_found`. A rollback to an older release is not checked, as for
any reference, and restoring a version into the draft checks nothing. So the
search, the labels and these checks need the catalogue: without it they
answer `503 storefront_unavailable` (a due schedule waits instead,
[publishing](publishing.md), "Scheduled publishing"). A draft may point at something
that no longer exists; **publish refuses it** (`reference_not_found`) with
the pointer. After a publish a target can still go away; the storefront
renders the block empty. `references.used_by(kind, target)` answers where a
thing is used.

**Links.** A setting listed in the block's `linkRefs` holds one of `{href}` (an
external address), `{route}` (a fixed route) or `{ref: {kind, id}}`, and the
catalogue's schema checks the first two. Only `{ref}` points at something of
ours, and its kind is in the data, so a static `refs` entry cannot carry it:
for each `{ref}` found at a `linkRefs` pointer, validation checks `id` has the
shape of `kind` (an unknown kind is `invalid_reference`) and records
`(kind, id, the link's own pointer)` with the other references. The version's
`refs`, the `BuilderReference` index, the publish check (`reference_not_found`)
and "where is it used" then treat it like any other reference. A link is not
translatable: it resolves to the path of the viewer's language, so an overlay
value on it is `untranslatable_setting`.

**A window of the page (`src/builder/windows.py`).** A button may open a window
(`modal`, `slideover`) of its own document: `{kind: "openWindow", window: <node
id>}`. The catalogue marks such a setting in its schema with `x-builder-node`,
the block types the node may be (`BlockDefinition.node_refs`). The target is a
node, no record, so whether it is there is settled when the document is
validated: one that is not is kept in the version's `refs` under the kind
`window`, and one that is there leaves no row. A save takes either; a publish,
its check, a schedule and the release of a stored version refuse the first as any
reference that is gone: `reference_not_found` at the setting
(`/sections/.../settings/action/window`), `params` `{kind: "window", target}`,
with a sentence of its own (`errors.FAILURE_MESSAGES`, `<code>:<kind>`).

- It is there when the document holds a node of that id and of a listed type, in
  any section, and the button does not stand in it: such a window is open
  already. This is the list the editor offers the button.
- A hidden or an empty window is there. The storefront draws no button for one,
  and the editor says why beside the button, so a store that hides a window
  for a while can still publish the page.
- Each document is judged alone: a menu or the page around an article does not
  open a window of another.
- A catalogue from before the marker names no such setting, and nothing is
  checked.


### A theme keeps its contrast (`src/builder/contrast.py`)

The catalogue declares, for the theme document, the pairs of colours that must
keep a WCAG 2.2 contrast (`documentKinds.theme.contrast`): `{id, foreground,
background, min, severity, label}`, each side an RFC 6901 pointer into the theme's
root settings, a literal `#RRGGBB`, or a colour as the page draws it mixed,
`{mix, toward, percent}` (CSS `color-mix(in oklab, <mix>, <toward>
<percent>%)`, the dark accent as text). A colour the theme may leave unset (the
ground of its bands, their ink) is `{pointer, fallback}`, alone or in a mix: the
colour at `pointer`, or, where the theme holds none, `fallback`, a pointer or a
literal: what the store's design paints then. `label` is the rule's name in every
language of `settings.LANGUAGES` (`{"el": ..., "en": ...}`). The catalogue is
the one place a rule is named: the editor's theme panel and Publish dialog read
the same `label`. A rule's other keys (the editor's `fix`) are not read. The
theme stores its colour scales, so the rules read stored colours; the one
colour derived is a mix, `contrast.mix_oklab` (OKLab with CSS Color 4's
matrices, clipped to sRGB, rounded to 8 bits), the storefront's `mixOklab`
held to the same `mixes` vectors.

- **Saving never refuses for contrast.** The editor shows every rule.
- **A release blocks on the `error` rules** (`validation.check_before_release`,
  used by `publish`, `publish/check` and scheduling): an `insufficient_contrast`
  problem with `document: "theme"`, the pointer side of the rule as `path` (an
  optional colour's own `pointer`, set or not; the
  foreground when both are pointers, `/settings` when neither is) and `params`
  `{rule, ratio, min, label-<language>...}` as strings: `rule` is the id the
  editor leads to, and the name in every language lets a kept failure be worded
  again in the language that reads it (`errors.message_for`, the scheduled
  publish email). The message names the rule by its `label` in the request's
  language. The ratio is compared unrounded.
- **A rule that points at no colour is a catalogue bug**, answered `503
  invalid_catalogue`, never a pass; only an optional colour may be absent, and a
  value there that is no `#RRGGBB` is the same bug. A malformed rule, or one not named in
  every language, is refused when the catalogue is read.
- Rolling back or republishing a stored version is not re-judged: it was valid
  when it was released.

`tests/fixtures/builder/contrast-cases.json` (the storefront's, copied and
pinned) holds the ratios, the boundary cases and four whole themes; the
storefront runs the same file.

### Where a store's theme document comes from

Django resolves no preset and does no colour maths: the storefront owns what a
theme is.

- **A new store:** provisioning's `theme` step installs
  `documentKinds.theme.defaults` of THE STORE'S catalogue view (a design's
  defaults) as its theme document, validated like a publish and released in its
  own release (`builder.seeding.install_theme_defaults`). A catalogue without
  defaults installs nothing; a catalogue that cannot be fetched or read fails
  the step at ERROR (the store has no theme document, and `seeding_failures`
  names `theme` to the operator), and re-running provisioning finishes it (a
  store with a theme is left alone). A catalogue the storefront serves and
  Django cannot read (a storefront older than the catalogue shape this release
  requires) is logged at ERROR by `fetch_catalogue` with the storefront and the
  reason; every caller then refuses. The platform's own `Theme` release does not count as work an editor
  made (`seed_with_content` still applies).


### Typed data props (`src/builder/data_sources.py`)

A block can declare a setting in the catalogue's `data` map, beside `refs`:

- `{field: "ref", kind, onMissing}`: the setting holds one record's id (a slug
  for a page), checked like a `refs` entry;
- `{field: "query", source, onEmpty, maxLimit}`: the setting holds a descriptor,
  a hand-picked list (`{mode: "picked", ids}`) or a rule
  (`{mode: "filter", ...}`, `{mode: "roots" | "children", ...}`, `{limit}`),
  for `source` in `product`, `blogPost`, `category`, `blogCategory`,
  `promotion`.

A product rule (`{mode: "filter", ...}`) takes `categories`, `ordering`
(`newest`, `mostViewed`, `mostLiked`, `topRated`, `discounted`, `priceAsc`,
`priceDesc`), `limit` and an optional `stock`: `any` (or no key) ignores
stock, `inStockFirst` puts products in stock before sold-out ones (each group
in the chosen ordering), `inStockOnly` leaves sold-out products out. Any other
value is `invalid_data_value`; a hand-picked list takes no `stock`
(`unknown_filter`). Stock does not change the facets of the list (see the
purge section below).

`data_sources.check(declaration, value)` judges a value and says what it
names. A value that is not valid yields problems and nothing else:
`invalid_data_value`, `unknown_filter` (a key the list does not have) and
`too_many_ids`, each at the pointer of the offending key; a document that
asks for more lists than the catalogue's `dataLimits.maxQueriesPerDocument`
gets `too_many_queries`. The caps (`maxPickedIds`, `maxFilterIds`,
`maxQueriesPerDocument`, `maxQueryLimit`) live in the catalogue only; a
catalogue that declares `data` without `dataLimits` is refused as unexpected.
The vocabulary is held equal to the storefront's by
`tests/fixtures/builder/data-cases.json`, copied and pinned like the other
sources (`tests/unit/builder/test_data_sources.py` runs every case).

A valid value yields two kinds of index row, both in `BuilderVersion.refs` and,
for the current release, `BuilderReference`:

- the records it names (`product`, `category`, `blogCategory`, `blogPost`,
  `topic`, `promotion`): existence-checked at publish and listed by "used on N
  pages";
- the lists it asks for, as a query kind (`queryProduct`, `queryBlogPost`,
  `queryCategory`, `queryBlogCategory`, `queryPromotion`) whose `target` is a
  facet: `*` when no filter bounds the list, `category:<id>` or `parent:<id>`
  when one does. One row per facet: a change matches any of them, which can
  over-purge and never under-purge. A facet is not a record, so it is never
  existence-checked.


### A changed record reaches the pages that show it (`src/builder/data_purge.py`)

The storefront caches a rendered page, so a product, category, post or
promotion that changes must purge the pages that show it. The index above
answers which: `documents_for` looks up the documents of the current release
that name the record (a `product` row) or ask for a list it can enter or leave
(a `queryProduct` row whose facet is `*` or one of the record's categories,
WITH its ancestors, in its old and its new value).

Receivers on `Product`, `ProductCategory`, `BlogPost`, `BlogCategory`,
`Promotion`, their translations and `PromotionCode` compute the affected documents when the
transaction commits and queue them in a per-store Redis set; the batched purge
(`core.cache.invalidation`) then sends the storefront `builderDocuments`
(document keys, at most 64 per call, `patterns` empty) through the
`builder_documents` surface, and the storefront maps a key to its own routes.
A save of `stock` or `updated_at` alone queues nothing, unless it sells the
product out or brings it back (stock crossing zero, `product.availability`): a
list that puts products in stock first or leaves sold-out ones out then shows
something else, so the save reaches the same pages a product edit does. The
index records a list's facets, not its `stock` rule, so every list is reached.
That one definition of "this stock save matters" serves both purges: the
documents here and the `products` and `sitemap_seo` cache surfaces
(`core.cache.invalidation.register_significant_save`), which are the data the
pages are rebuilt from (`builderDataProduct`), the product pages and the
listing. A `pre_save` of the product reads the stored category and stock in
one query, so a sale costs no query for either purge. In a batched purge the
surfaces that purge documents run last, so a page rendered in between never
stores the data cache that is about to go. A promotion reaches the pages that
name it, the offer lists and every page that shows a product. So does one that
enters or leaves what shoppers are told of with no save: its window opens or
closes, or its total or code usage limit is reached or freed
(`promotion.offer_sync.listing_changed`). A canceled unpaid order gives its use
back, and reaches a page only where the limit had been reached
(`promotion.signals._had_reached`): below it nothing was hidden, and such orders
are ordinary traffic. A coupon code moves no price: it reaches the pages that name
its offer and the offer lists, looked up once per transaction. A deleted record's id is read
before the commit: Django clears it from the instance when the delete returns,
and the admin's transaction commits later. A write that sends no
`post_save` (a queryset `update()` of stock, as the demo reset's restore in
`src/devtools/demo_account/reset.py: _refresh_restocked`) queues the same documents
with `data_purge.record_products`. Over-purging is safe;
under-purging is the bug, so a list is matched by ANY of its facets.
