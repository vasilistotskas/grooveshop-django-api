# Page builder: icons

The storefront's catalogue states its icons twice, for two rules. Source:
`src/builder/icons.py`, `src/builder/stored.py`, `src/builder/validation.py`,
`src/builder/storefront.py`, `src/blog/icons.py`. The code wins over this page.

| Key | What it lists | Who is held to it |
|---|---|---|
| `icons` (required) | the icons stores use most, `[{name, labels}]` | a blog category's icon, and the upgrade of a block's old free-text icon |
| `iconSets` | every name that exists, by set: `{"lucide": ["zap", ...]}` | each icon setting of a block |

## An icon setting of a block

Its schema says `format: "builder-icon"` beside the shape of a name
(`pattern`, `maxLength`). `i-<set>-<name>` exists when `<name>` is listed under
`<set>` in `iconSets`, which holds a set's older and retired names too, so an
update of the set takes none away. `icons.format_checker` turns the key into a
set of whole names once per catalogue and gives it to the validator of every
block and document root, so each path that validates a document has the check:
the editor's and an AI app's saves, the live preview, a named save, a publish, a
schedule, a share link, the seeds and the persist run. A line break after a name
is no part of one: the schema's `pattern` lets it through, this check does not.

An unknown name is the problem `unknown_icon`, at the setting's own pointer, with
`params` `{icon}`. Its sentence names the icon and up to five names that share a
word with it, for the AI app that made it up. A text that has not the shape of a
name is `invalid_settings` alone.

**What a page holds stays.** Only a name a save brings in is refused.
`stored.kept_of` reads the icon names of the stored document, and each may stay,
be moved or be used again on that page. So these are never refused for a name
the page held before:

- a save of another change, a named save, a publish, a schedule, a share link, a
  live preview;
- the draft an AI app's write replaces (`_keep_before_ai`);
- `persist_block_upgrades`, which keeps nothing else.

What copies a version without validating it (`restore_version`, `discard_draft`
by a person, `publish_version`, a due schedule, `rollback`) does not look at its
icons. A page that lost the name, or a new page, cannot take it again. The
storefront draws the element without its icon.

A catalogue without `iconSets` is a storefront from before the key, and no name
is checked. One whose `iconSets` has another shape is a catalogue bug, refused
when it is read.

An icon setting is found at its own place in the settings, never inside an
`anyOf`: the refusal would name the wrong place. `tests/unit/builder/test_icons.py`
holds the pinned catalogues to that, and to naming only icons that exist in
their presets, defaults and default pages.

## A blog category's icon

`icons` gives each name as a store saves it (`i-fa6-solid-robot`) and the
editor's label for it in every language of `settings.LANGUAGES`
(`CatalogueIcon`, `Catalogue.icon`). It is the storefront's one list
(`shared/builder/icons.ts`, `BUILDER_ICONS`). A name or a language without a
label is a catalogue bug, refused when the catalogue is read.

Both writers of a category's `icon`, the API's write serializer and the admin
form, apply one rule, `check_icon` (`src/blog/icons.py`): a changed icon that is
not in `icons` is refused (`unknown_icon`, a 400 on the API), and a changed icon
while the storefront does not answer is refused because it cannot be checked
(`storefront_unavailable`, a 503 on the API, a field error in the admin, never a
silent save without it). An unchanged or cleared icon is not checked, so an icon
that left the list blocks no other edit of its category. The admin offers the
icons by their label in the admin's language (a regional variant such as `en-us`
reads its language); a form opened with no catalogue shows the saved icon
unchangeable and the rest of the form saves.

The other reader of `icons` is the upgrade step that brought an icon setting
onto the list (`icon`, `src/builder/upgrade_steps.py`). It checks a stored name
against this list and not against the block, as the storefront's does, so a block
that has since left its icon setting (`footer_column`) still upgrades._icon_names`). It checks a stored name against
this list and not against the block, as the storefront's `upgradeIconSetting`
does, so a block that has since left its icon setting (`footer_column`) still
upgrades.
