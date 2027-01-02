# Page builder: block versions and upgrades

Blocks change version. This page says how a stored node reaches the current one, when to run
`persist_block_upgrades`, and how to go back. Read it before bringing a new block version to
production, or changing the upgrade code.

| File | What it does |
|---|---|
| `src/builder/upgrade_steps.py` | What each kind of step does |
| `src/builder/block_upgrades.py` | Applies the steps to a node, a document and its translations |
| `src/builder/management/commands/persist_block_upgrades.py` | The run |
| `src/builder/document_rewrite.py` | The rewrite and its backups ([`media.md`](media.md#a-rewrite-in-place-and-the-way-back)) |

The code wins over this page.

## How a stored block reaches its version

The way from one version to the next is written **once, in the storefront**, as steps that are data,
and the catalogue states it with the block:

```json
"upgrade": {"1": [
  {"do": "drop", "at": "/avatar"},
  {"do": "rename", "at": "/title", "to": "/caption"},
  {"do": "map", "at": "/variant", "values": {"subtle": "faint", "bare": null}},
  {"do": "part", "slot": "bottom", "type": "element_slot@1", "settings": {}}
]}
```

The key is the older version, and the list brings it to the next. An empty list only renumbers. The
storefront runs the steps when it reads a page and when its editor opens one.
`upgrade_steps.py` runs the same ones on stored documents. `tests/fixtures/builder/upgrade-cases.json`,
the storefront's cases, holds both to the same answers. A node is brought to the catalogue's version,
never past it.

| Step | What it does |
|---|---|
| `drop` | Takes the setting `at` out |
| `rename` | Moves `at` to `to`. What `to` already holds wins, and an empty text holds nothing |
| `map` | Writes a value of `at` under its new name, or takes the setting out (`null`). An unlisted value stays |
| `set` | Writes `value` where `at` has none |
| `part` | Makes the static part `slot` from the settings it names, which leave the node. With `shownBy` it is disabled unless that setting was `true` |
| `icon`, `mark`, `navLink`, `productRail`, `productCategories`, `artworks` | One past change of our own blocks each, which the five above cannot express |

- A setting is named by its JSON pointer, so a step reaches into an object and leaves its other keys.
- **A step that finds nothing changes nothing.** The setting stays out, and the block draws its default.
- A translation moves with its node. Each language's settings are upgraded too, and what differs from
  the upgraded draft text stays as that language's translation (`upgrade_translations`). So a step can
  rename, merge or drop a translated setting. A part takes its texts along, keyed by its id.
- A node is upgraded before its children, which are read from the upgraded node, so a part a step
  makes reaches its own block's current version.

**A new version of a block needs no release of this service. A new kind of step does, first:** add it
to `upgrade_steps.py`. Until then the catalogue is read and pages save, and only
`persist_block_upgrades` stops, with nothing written (`does not know the upgrade step`). It stops the
same way at a step that says more or less than this release reads.

## The persist run

Django accepts only a block's current version, so a draft nobody opened since its block moved, or
since its page got an anchor, is refused at publish. A release written before a block took data
settings has no dependency rows for them.

```bash
uv run python manage.py persist_block_upgrades --tenant <schema> --dry-run
uv run python manage.py persist_block_upgrades --tenant <schema>      # or --all-tenants
```

- It writes the upgrades into every stored draft and version, each validated against the store's
  catalogue, then rebuilds the current release's reference index.
- A run that rewrote a published version ends with a new release of the same versions, so visitors get
  the upgraded pages at once.
- One document that does not pass stops its store with nothing written. Two are left as they are and
  reported instead: a deleted page's draft, and a version that no release or pending schedule holds and
  that has a block the storefront no longer has.
- A feature that is off does not count against a document, nor does an unknown icon it already holds. A
  feature the platform does not have does.
- The dry run takes every step and rolls back. It names each page that would gain its working part
  (`template:contact gained contact_form@1`) and counts the nodes of each older version.
- A version keeps its number and what it renders. A draft moves to a new revision, and stays published
  if it was.

### When to run it

- **A storefront release that brings a new version of a block:** the dry run, then the run, in
  production, right after the release is live there and before anything is written against the new
  catalogue. An AI app's write sends the whole page back and Django refuses an older block anywhere in
  it (`block_version_outdated`), so until the run an AI app cannot save a page that holds one.
- **A run that only adds working parts:** wait until the release it follows has proved itself, because
  an older storefront leaves out a node newer than it knows.

## While the two services differ

| What happens | What a store sees |
|---|---|
| The storefront's new release rolls out or is rolled back after a page was saved at the new version | The older release leaves that block out. The newer one draws it |
| Django still holds the older catalogue (up to `BUILDER_CATALOGUE_REVALIDATE_SECONDS`) | A save at the new version is `unknown_block_version`. It passes after the next read |
| An AI app adds or changes a block at the older version | `block_version_outdated`: it reads the catalogue again |
| An AI app saves a page that still holds an older block, before the run | `block_version_outdated`, though it never touched that block. The run ends it |
| `persist_block_upgrades` meets a catalogue without the steps | It stops with `no upgrade from`, nothing written |
| The run ran, then the storefront goes back | Two steps, in the order below |

## Going back after a run

What the run wrote decides the order:

| The run | Order |
|---|---|
| Raised a block's version | 1. `builder_rewrite_backups --restore <run>`. 2. Put the older storefront back. The older one leaves raised sections out of published pages, and the newer one upgrades what was put back as it reads it |
| Gave pages their anchor | 1. Put the older storefront back. 2. Restore. The older one still draws these pages, but Django refuses to save one (`unknown_block_type`). The restore is refused while the serving storefront needs the anchor |

- A run that did both has no good order. Make the run each storefront release needs before the next
  goes live.
- A storefront that sends no `templateAccepts` (`v3.420.0` and older) is refused by Django `v3.364.1`
  and later. To go back to one, put the storefront back, take Django back to `v3.364.0`, then restore.
- The backup holds what the run replaced, and nothing saved since. A draft saved after the run stops
  the whole restore, unless `--leave-changed-rows` leaves it.
- A page saved with its anchor or raised version before the run is not in the backup. Under the older
  storefront its save and publish answer `unknown_block_type` (an anchor) or
  `unknown_block_version` (a raised block) until an earlier version is restored.

The restore itself is described in [`media.md`](media.md#a-rewrite-in-place-and-the-way-back).
