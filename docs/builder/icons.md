# Page builder: icons

The storefront's catalogue lists icons twice, for two rules: one for a block's icon setting, one for
a blog category's icon. Read this before changing either check.

| File | What it does |
|---|---|
| `src/builder/icons.py` | The check of a block's icon setting |
| `src/builder/stored.py` | The names a stored page already holds |
| `src/builder/validation.py`, `src/builder/storefront.py` | The `unknown_icon` problem, and reading the catalogue |
| `src/blog/icons.py` | The rule for a blog category's icon |

The code wins over this page.

| Catalogue key | What it lists | Who is held to it |
|---|---|---|
| `icons` (required) | The icons stores use most, `[{name, labels}]` | A blog category's icon, and the upgrade of a block's old free-text icon |
| `iconSets` | Every name that exists, by set: `{"lucide": ["zap", ...]}` | Each icon setting of a block |

## A block's icon setting

Its schema says `format: "builder-icon"`, next to the shape of a name (`pattern`, `maxLength`).

- `i-<set>-<name>` exists when `<name>` is listed under `<set>` in `iconSets`.
- A set lists its older and retired names too, so updating the set takes no name away from a page.
- Every path that validates a document has the check: editor and AI app saves, live preview, named
  save, publish, schedule, share link, seeds and `persist_block_upgrades`.
- A name with a line break after it is refused. The schema's `pattern` alone would let it through.
- A catalogue without `iconSets` checks no name. One with another shape is a catalogue bug, refused
  when the catalogue is read.

An unknown name is the problem `unknown_icon`, at the setting's pointer, with `params` `{icon}`. Its
sentence names up to five names that share a word with it, for an AI app that invented one. A text
without the shape of a name is `invalid_settings` only.

Keep an icon setting out of any `anyOf`, or the refusal names the wrong place.
`tests/unit/builder/test_icons.py` holds the pinned catalogues to this, and to naming only existing
icons in their presets, defaults and default pages.

### What a page already holds stays

Only a name that a save brings in is refused. `stored.kept_of` reads the names of the stored
document, and each may stay, move or be used again on that page:

- a save of another change, a named save, a publish, a schedule, a share link, a live preview;
- the draft an AI app's write replaces (`_keep_before_ai`);
- `persist_block_upgrades`.

`restore_version`, `discard_draft` by a person, `publish_version`, a due schedule and `rollback` copy a
version without looking at its icons. A page that lost the name, or a new page, cannot take it again.
The storefront draws the element without its icon.

## A blog category's icon

`icons` gives each name as a store saves it (`i-fa6-solid-robot`), with the editor's label in every
language of `settings.LANGUAGES` (`CatalogueIcon`, `Catalogue.icon`). It is the storefront's one list
(`shared/builder/icons.ts`, `BUILDER_ICONS`). A name or language without a label is a catalogue bug,
refused when the catalogue is read.

The API's write serializer and the admin form apply one rule, `check_icon`:

| A category's icon | The write |
|---|---|
| Unchanged or cleared | Not checked, so an icon that left the list blocks no other edit |
| Changed, and not in `icons` | Refused, `unknown_icon` (400 on the API) |
| Changed, and the storefront does not answer | Refused, `storefront_unavailable` (503 on the API, a field error in the admin). It is never saved without the icon |

- The admin offers icons by their label in the admin's language. A regional variant such as `en-us`
  reads its language's label.
- A form opened with no catalogue shows the saved icon as unchangeable, and the rest still saves.

The upgrade step that moved icon settings onto the list (`icon`, `src/builder/upgrade_steps.py`) checks
a stored name against `icons`, not against the block. So a block whose schema has no icon setting any
more still upgrades. The storefront's own step does the same.
