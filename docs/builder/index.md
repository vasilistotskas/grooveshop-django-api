# Storefront page builder (`src/builder/`)

A store's theme, section groups (header, footer, ...), templates and pages are **documents**:
versioned JSON that store staff edit in the storefront's visual editor and publish together. This page
says which of the builder files to read before you change something.

- `builder` is a tenant app. Every table lives in the store's schema, with its backups, staging refresh
  and destroy.
- The editor and the block catalogue are the storefront's. Django stores, validates, versions and
  publishes.
- The code is in `src/builder/`, with the cache surfaces in `src/builder/cache_surfaces.py` and the role
  rules in `src/tenant/role_scopes.py`. The code wins over these pages.

## Which file to read

| File | Read it before changing |
|---|---|
| [`documents.md`](documents.md) | The model, a document, the storefront's catalogue, what a save checks, translations, references, the theme's contrast |
| [`anchors.md`](anchors.md) | A page's anchor (its working part) and the footer's |
| [`upgrades.md`](upgrades.md) | Block versions, `persist_block_upgrades`, going back after a run |
| [`data.md`](data.md) | A setting that names a record or asks for a list, and what purges a page when a record changes |
| [`icons.md`](icons.md) | The icon names a block's setting may hold (`iconSets`), what a page keeps, a blog category's icon |
| [`forms.md`](forms.md) | A store's forms: the blocks and settings Django reads, what stops a release, answers and their refusals, what is kept |
| [`publishing.md`](publishing.md) | Writes, what a release moves, the API and its refusals, the live preview, link pickers, share-preview links, presence, feature switches, scheduled publishing, AI apps |
| [`media.md`](media.md) | The media library, importing an image, resolving media for a draft, a rewrite in place and the way back |
| [`brand-guide.md`](brand-guide.md) | The store's brand guide: tone, form of address, never-translate terms, staff API, history, restore, AI apps |
| [`brain.md`](brain.md) | The `brain/search` and `brain/reviews` reads, `BuilderPageText` and its Meilisearch indexes |
| [`sign-in-and-defaults.md`](sign-in-and-defaults.md) | Signing in to the editor, what is copied from the storefront, a new store's pages, the demo store's pages |

A file under `docs/` may hold at most 40,000 characters (`tests/unit/test_doc_references.py`). Split one
that nears the limit on a subject, and add a row here.
