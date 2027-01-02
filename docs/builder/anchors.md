# Page builder: a page's anchor and the footer's

Some pages have a section they cannot lose. This page says which documents must hold it, how the
storefront's catalogue names it, and what every write does about it. Read it before changing
anchors, the footer's working part, or a page type.

| File | What it does |
|---|---|
| `src/builder/anchors.py` | `anchor_issues` (refuses) and `with_anchor` (adds a missing one) |
| `src/builder/services/review.py` | What copies a stored version checks (`whole`, `stored_issues`) |

The code wins over this page.

## A page's anchor

A page that does something has a **working part**, its **anchor**: a section like any other, such as
the product on its page, the contact form, or the withdrawal the law asks every store to offer. The
catalogue holds the whole list. A stored document of the page holds its anchor **exactly once, at the
top level and shown**.

The catalogue says which section it is:

| Key | Says |
|---|---|
| `anchorOf` on a block | The page types it is the anchor of (`Catalogue.anchors`). A page has one. It is a section only and names no store feature |
| `templateDefaults` | Each page's document as a store that saved none has it. It holds the anchor |
| `templatesAnchorFirst` | The pages where a missing anchor goes first (the product, the post, a text of the store, a message, the 404). On the others it goes last |
| `templateAccepts` | The sections a page takes besides its anchor. A page that is not listed takes every section placement allows. Any other section is `section_not_accepted` |

- `templateAccepts` is required, `{}` when no page is listed. The other keys are optional.
- The `message` page is listed, because its address holds a key: it takes only sections that show the
  store's own words and promises. The storefront draws the message above them.
- A catalogue with two anchors on one page, a default without its anchor, an anchorless page in
  `templatesAnchorFirst`, or an unknown page or block in `templateAccepts` is refused when read.
- Without `anchorOf` no page has an anchor and nothing here applies.
- Without `templatesAnchorFirst`, no anchor is added to a page that has sections, because a guess
  would move them to the other side of it. A restore or discard that needs one is
  `503 storefront_unavailable`, and `persist_block_upgrades` stops the store with nothing written.

A store cannot create a page under a page type's name (`page:contact`, `page:product`). A page stored
before the name was a page type is still drawn there, before the template
(`published._page_document_key`), so the rule holds for both keys (`Catalogue.anchor_of`).

**Before the storefront names a new page type**, run
`manage.py builder_page_keys_taken <key> ... --all-tenants`. It lists the pages a store made whose
address the new type would take, and writes nothing.

## What every path does

**No path stores or publishes a page without its anchor.** A save, named save, publish, schedule, share
link and live preview validate the document: `anchor_missing`, `anchor_hidden`, `anchor_repeated`.
Each problem has `params` `{type, template}`: the section and the page.

A path that copies a stored version without validating it is held to the anchor, and to blocks that
still exist (`services/review.py`):

| Path | A version stored before the page had its anchor |
|---|---|
| The draft an AI change replaces (`_keep_before_ai`) | Frozen with the anchor, so the change is judged by what it holds |
| `restore_version`, `discard_draft` | Gains it on the way into the draft. A discarded draft then differs from the published version. A page never published is discarded to its anchor alone |
| `publish_version`, a due schedule | Refused, `anchor_missing` |
| `rollback` | Refused if it would change that page. A page it leaves as it is does not stop it |
| `builder_rewrite_backups --restore` | Refused while the storefront that serves needs the anchor, or does not answer. Only the rows it would put back count |

Django first judges a stored copy against its pinned catalogue. Only a copy that lacks something is
then judged by the storefront's own answer, because the serving storefront may be older than the
anchor and would refuse it. With no answer the write is `503 storefront_unavailable` and a schedule
waits. So pin a new anchor in Django before the storefront that has it goes live.

A page stored before its anchor gains it from `persist_block_upgrades`
([`upgrades.md`](upgrades.md)). `with_anchor` puts the default document's anchor where the storefront
draws it. If the document already uses the anchor's id, the anchor gets the next free one, and its
static parts' ids follow. `tests/fixtures/builder/template-cases.json`, copied from the storefront,
holds the cases.

## The footer's

A section group may have a working part too, which every page then has. The footer's (`footer_menu`)
holds the seller's identity and contact details, the way to withdraw, the legal texts and the consent
settings. Its key is `group:footer`, and everything above holds for it: save, publish, schedule, share
link, restore, rollback and the persist run.

| Key | Says |
|---|---|
| `groupAnchors` | `{footer: "footer_menu"}`. The block's `groups` name the group. It is a section only and names no feature |
| `groupDefaults` | The group's document as a store that saved none has it. A footer without columns of its own draws the standard links |
| `groupAccepts` | The page sections the group takes besides those whose `groups` name it. Such a section cannot name the group, because a block with `groups` lives only there |

- The three keys are absent when the storefront's groups have no working part.
- A missing one goes last, under the store's own sections. A footer that is just that section with its
  columns is already whole. `persist_block_upgrades` adds it only to a footer saved empty.
- The problems are worded for every page (`errors.GROUP_MESSAGES`), with the group's key as `template`
  in `params`.

What a footer shows is on every page, so a change to it costs all of them. A release purges every page,
and a record one of its sections shows or links purges every page and the `builderChrome` handler when
it changes (`builder.data_purge`). A footer listing the newest posts does that at each post saved.
