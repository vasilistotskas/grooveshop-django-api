# Catalogue files

Staff export the store's products to Excel or CSV, change them in a spreadsheet and import the file again.
An import changes existing products and creates new ones, with their categories, brands, attributes, variant
groups, tags and pictures. It also reads a WooCommerce export as it is. Read this before you change
`src/product/catalogue/` or add a column.

| Where | What |
|---|---|
| `cells.py`, `columns.py`, `names.py` | how a value is written and read; the one list of columns; how names are matched |
| `rows.py`, `files.py`, `jobs.py` | an export: its rows, the XLSX and CSV, its life |
| `reading.py`, `sources.py`, `woocommerce/` | an uploaded file as rows of our columns |
| `checking.py`, `related.py`, `checked.py`, `notices.py`, `settling.py`, `groups.py` | what each row would do, and what only the whole file shows |
| `imports.py`, `making.py`, `locks.py`, `changes.py`, `relations.py` | an import's life and its one writer |
| `pictures.py`, `fetching.py`, `pauses.py`, `arranging.py` | pictures |
| `given_back.py`, `purging.py` | the files an import gives back; cleanup |
| `undoing.py`, `undoing_names.py`, `undoing_pictures.py`, `uses.py` | undo |
| `src/product/admin/catalogue_*.py` | the buttons, export page, questions and import page |

The modules are in `src/product/catalogue/`.

## The columns

`columns.py: COLUMNS` drives the export, the import and the file's instructions, so a new column is one
entry. A key is English and never changes. A translated text has a column per language of
`settings.LANGUAGES` (`name_el`, `name_en`). **Change what a key means or how it is written, and raise
`CONTRACT_VERSION`.**

| Column | Rule |
|---|---|
| `sku`, `external_reference`, `gtin`, `mpn` | texts, so `00123` keeps its zeros |
| `price`, `price_gross` | `price` is without VAT and before discount; `price_gross` is it with VAT. `effective_price`, `prior_price` and `reduction_started_at` are in no file ([pricing](product-pricing.md)) |
| `net_quantity`, `net_quantity_unit` | both or neither. The unit is a code (`g`, `ml`, `m2`), read however typed. `1.500` can be 1500 or 1.5, so it is refused unless it is what the product has |
| `stock_exported` | the stock when the file was made, to tell a merchant's change from sales |
| yes or no | `1` or `0`, because spreadsheets translate TRUE |
| lists (`tags`, `images`, `image_alt_*`, `highlights_*`) | `\|` between values. An empty place keeps the n-th value on the n-th picture. The main picture is first |
| `category`, `attributes` | `Home > Kitchen`; `Colour: Red \| Blue; Size: M`. A `>`, `\|`, `:`, `;` or `\` inside a name follows a `\` |

- Categories, attributes and tags are named in the **store's** language, or another's when they have no name
  there.
- `#12` means the row with that id. The export writes it for variant groups, unnamed groups and where a name
  does not pick out one row (two categories of one path). A name that looks like `#12` is written `\#12`.
- A value read back is the value written, except what no spreadsheet keeps: a line break is `\n` and a
  character XML cannot hold is dropped (`cells.plain`). In names and list values every run of spaces and line
  breaks is one space.

Not exported: related products, loyalty points, counters, reviews, wholesale prices, manufacturer and safety
information, price-drop alerts, and soft-deleted products.

## The two formats

| | XLSX | CSV |
|---|---|---|
| Layout | Products, Instructions and Lists sheets in the asker's language, and a hidden `_meta` (contract version, languages, store, time) | UTF-8 with BOM, `;` between cells, decimal comma (with `,` a Greek spreadsheet breaks columns and dates) |
| Long text | a cell holds 32,767 characters. A longer text leaves its cell empty, and the job's page says how many | kept |
| Formulas | | `admin.export.csv_cell` puts an apostrophe before a formula, and a second before a text that already has one, so `read_csv_text` returns the original |

A spreadsheet that opens and saves a CSV changes it: codes lose leading zeros, Excel shortens long numbers to
`5,20E+12`, turns `10-12` into a date and cuts long text. XLSX keeps them.

## An export

Both product-list actions (selected, or all that the list shows with its search and filters) make a
`CatalogueJob` with the product ids of that moment and open its page.

1. `product.tasks.export_catalogue` claims the row and writes a temporary file, counting each chunk.
2. `jobs._store` moves it to `catalogue/<uuid>.<format>` in the store's private folder and marks the job
   READY under the row lock.
3. The staff member gets `team.catalogue_file_ready` with the page's link, never the file.

- A chunk costs the same queries whatever it holds; shared data is read once per file, and again when a chunk
  has a new category, attribute value or tag.
- The row decides at each step whether to go on, so a task delivered twice stores one file and a job the sweep
  gave up on is not finished later.
- `cleanup_catalogue_files` runs nightly in every store (suspended too): it deletes files older than
  `jobs.FILE_TTL` (7 days), keeping the rows, and fails a job untouched for `jobs.STUCK_AFTER`. A file it cannot
  delete, or whose volume is away, keeps its row for the next night.

## An import

**Nothing changes before a person has seen what would change.** Uploading only checks the file. The page shows
each new product, each change (before → after) and each name it would create; Apply is a button there.

1. **Upload** (`imports.request_import`): to the private folder. A store checks or applies one import at a time
   (a unique constraint on `CatalogueImport.is_busy`).
2. **Check** (`check_catalogue_import`): reads 500 rows at a time into `CatalogueImportRow`s: the product,
   CREATE, UPDATE, UNCHANGED or ERROR, changes and problems. Prices show without VAT, with the price with VAT
   under it. Codes repeated and variant groups are settled after the last row, and names to create become
   `CatalogueImportName` rows. Nothing else is written. It ends in REVIEW, or FAILED when the whole file is
   refused. One file is checked at a time across all stores (see [memory](#memory)); the next stays PENDING,
   says it waits, and its task comes back after `TURN_AGAIN_AFTER`.
3. **Apply** (`imports.start_applying`): refused while there are errors, unless "Skip the rows with errors" is
   ticked.
4. `apply_catalogue_import` makes the names first (`making.make_names`), then 200 rows, and queues itself for
   the next.
5. **Stop** ends it after the current product: each name and row asks first whether the import goes on. What
   was applied stays.

The file, report and rows go 7 days after upload, or after Apply; the job, counts and the names it made stay.
Nothing downloads from that moment, whenever `purging.purge` runs. Purge and Apply lock the import and read it
again, so one applied as its week ends keeps its file.

### Resuming and failures

- Each name and row is one short transaction, so a checkout never waits for a file. What is done is recorded
  on them, so a dead worker, a redelivery or a deploy goes on at the first not done.
- Products of a chunk whose worker died are indexed for search by the next (`done` counts only once a chunk's
  documents are queued), and an advisory lock lets one copy of the task apply at a time.
- `resume_catalogue_imports` (every 5 minutes) requeues one not moved for `STALLED_AFTER`, and ends it after
  `MAX_RESUMES` times in which no names were made and no row done.
- A failing name or row fails alone and the rows needing it say so. What another transaction holds is waited
  for `locks.LOCK_WAIT_MS`. Only something not about one row (database, broker, time limit) stops the chunk.

### The uploaded file

XLSX (the Products sheet, else the first) or CSV. A CSV is read by its byte-order mark, else UTF-8, else
cp1253 (what a Greek Excel saves); its separator is whichever of `;`, `,` or tab yields the most known columns
in the first non-blank row. Limits: `CATALOGUE_IMPORT_MAX_BYTES`, `_MAX_UNPACKED_BYTES`, `_MAX_ROWS`,
`_MAX_COLUMNS` (not counting the `problem` column of files an import gives back) and those for memory.

The page names unknown columns, a file another store exported (from `_meta`, so not for CSV) and a file applied
within a week. It also says what was assumed: that a file with no Products sheet has more than one, and that a
CSV was read as cp1253, which any other old encoding would be too.

A WooCommerce export is recognised by `sources.opened` and handed on as our columns. What it does not say, such as
VAT, is asked on the page ([WooCommerce import](catalogue-woocommerce.md)).

### Memory

Every store shares the worker's memory, so reading is bounded.

- openpyxl reads one row at a time (`reading._each`), and other sheet content is dropped as parsed. A part with a
  DTD is refused, since it can give cells attributes the file does not have.
- The check runs in `core.memory.at_most_more`, which lets the process take `_MAX_MEMORY_BYTES` (400 MB) of
  address space more. Past it Python raises `MemoryError` and the import is refused in words, instead of the
  kernel killing the pod's workers and redelivering the task.
- **One file is checked at a time**, because a pod runs four tasks: `_check` holds the advisory lock
  `imports.CHECK_TURN`. A dead worker frees it, and the task's soft time limit ends the check for good
  (`core.db.locks` ends the session). Waiters are served in no order. A waiting import counts as moving.
- Apply reads no file, so takes no turn; only a store with very many names nears the ceiling.

| Part | Limit |
|---|---|
| a part that is not a sheet (formats, sheet names) | `_MAX_PART_BYTES`, 1 MB |
| a row, or one text | `_MAX_ROW_BYTES`, 4 MB, and `_MAX_ROW_MARKS`, 100,000 elements and attributes (a row of formatted empty cells has 49,152) |
| cell texts held while reading | `_MAX_STRINGS_BYTES`, 60 MB, and `_MAX_STRINGS`, a million |
| rows checked and written together | `imports.CHECK_CHUNK`, 500, or `CHECK_LETTERS` |

## What a row means

- The product is found by `sku`, else `external_reference`. A deleted product, two codes naming two products and
  one product in two rows are errors. A SKU is never changed.
- **An unknown code is a new product.** It needs a name in the store's language, a price and a VAT rate the
  store has. A code of digits that a product has with more or fewer leading zeros is an error, never a second
  product; the same new code in two rows (zeros aside) is an error of both.
- A new product or category is hidden unless "Show new products in the store" was ticked; `active` = 0 hides it
  anyway. The address comes from the name when `slug` is empty.
- A missing column or empty cell changes nothing. `#CLEAR` empties what may be empty.
- **A cell that can mean two things is an error or a warning, never a guess.**
  - Errors: a code cut to `5,2E+12` (unless a product has exactly it; `2E10` is always a code), a number turned
    into a date, a formula with no saved result, `#N/A`, a text of exactly 32,767 characters.
  - Warnings: a code a spreadsheet made from a number (`123` for `00123`) is left as it is; a date-like code
    (`10-Dec`); `123` when another product has `00123`.
- `12,50` equals `12.50`. A price, stock or whole number typed `1.250` as text is an error (1250 or 1.25). A size
  or weight may have three decimals, so the row says how it was read.
- `price_gross` becomes the price at the row's VAT rate. One unchanged since export says nothing, so a file with
  both columns can be edited in either. A `price` that is really the price with VAT, and a new VAT rate beside the
  old gross, are said.
- A `stock` equal to `stock_exported` is left alone whatever sold since. A changed one is set as written, over
  those sales too; one changed on both sides warns.
- A changed stock with no `stock_exported` (a supplier file, a stocktake) is set over later sales (`sets_stock`).
  The page says so beside Apply, with the count and the column that keeps them. Until applied, each such row
  shows today's stock.
- The model's rules hold (`Product.clean`, validators, `validate_rich_text`). A text in a language needs the
  product's name in it. Texts compare as a save would store them, so cleaned HTML changes once only.

### Names of other rows

- A name is looked up in the store's language, then the others; a brand in any letter case.
- **A name several rows have is an error giving their numbers**; `#12` picks one. So is a number the store lacks,
  and any number in a file another store exported, except in `variant_group`, where it only ties rows (the page
  shows a group's title beside its number).
- A name differing only in accents or case is never matched: it is a new name, shown with the close one. So is
  a path with a part in another language. An accent typed apart is the same name (`cells.tidy`). New names are in
  the store's language.
- **What may be created** is chosen at upload: brands, tags and attribute values (on), categories and attributes
  (off). What may not is a row error. The page lists each new name once with its row count; rows with errors do
  not count, and a name only they use is not made.
- `tags` is the whole set. `attributes` gives each named attribute exactly its values (`Colour:` removes them
  all) and leaves the others.
- `highlights_<language>`: the n-th is the n-th in every language. If someone edited one language since the
  check, all are left.
- `variant_group`: `#12` is a store group. Any other text ties its rows, to the group they share or a new one;
  two groups' products under one text is an error of all of them.
- `variant_group_name_<language>` is the group title, changed once. An unchanged exported title says nothing; two
  new titles for one group are an error.
- A new attribute becomes a variant choice (`is_variant`) only when products of one group differ in it.

## Pictures

`images` holds addresses, main first; `image_alt_<language>` their texts. **Nothing is fetched before Apply**;
the preview shows before and after, how many to fetch and from which sites.

- **Added** (default): the new ones follow the product's own, and the first of the cell becomes main.
  **Replaced** ("Replace the pictures of a product"): old ones go only once every new one of the row is stored.
- An address of the store's own media is that file, never a download. Another store's is an outside address.
- A picture the product already has from that address (`ProductImage.source_url`) is not fetched unless "Fetch
  the pictures again" is ticked: then a changed one replaces it, keeping its texts where the row gives none.
  Identical bytes (`source_sha256`) are kept once.
- An empty cell changes nothing and `#CLEAR` cannot empty these. A text without a picture, or one address twice,
  is a row error. An address that can never be opened (wrong scheme or port, a password) costs that picture
  alone with a warning, as does a new picture without a text.
- **What someone does after the check stays** (`pictures_seen`): a picture or text added since, or another main
  one, is left, and the row says so.

### Fetching

`apply_catalogue_import` runs `fetching.go_on` once the rows are done. Each picture is a
`CatalogueImportPicture` (WAITING, ADDED, THERE, FAILED with reason) and one short transaction: download and
image work happen outside it, and inside it the import must still go on and the product is locked and
re-checked. So a crash resumes at the next one.

- A passing failure (timeout) is tried once more, after the others. Each try is counted before it starts, so a
  picture that kills the worker fails after the second.
- A failing picture fails alone. When a row has nothing left to wait for, `arranging.Arrangement` places them.
- A site that answers 429/503, or nothing `pauses.FAILURES` times in a row, is paused, longer each time
  (`pauses.PAUSES`); any answer, 404 too, resets the count. After the last pause its pictures fail.
- A picture always met with busy goes behind the others and fails alone after `fetching.MAX_BUSY`.
- **"Try the missing pictures again"** refetches failed and stopped ones while the rows exist and until an undo.
  Previously busy ones stay last. A shown, unapplied undo is stopped by it.
- **One store fetches at a time** on the platform (`fetching.TURN`, its own advisory lock), under the memory
  ceiling. A turn lasts `CHUNK_SECONDS`, then leaves for `PAUSE`; waiters ask every `TURN_AGAIN_AFTER`.
- **Addresses others chose** are opened only by [`safe_fetch`](safe-fetch.md). The page never says why one was
  refused ("This address cannot be opened"), or an import could probe the network. No address is logged: it may
  carry a key.

| What | Limit |
|---|---|
| new pictures in a row | `CATALOGUE_IMPORT_MAX_PICTURES_OF_ROW`, 10; more is a row error |
| new pictures in a file | `CATALOGUE_IMPORT_MAX_PICTURES`, 20,000; more refuses the file |
| bytes an import downloads | `CATALOGUE_IMPORT_MAX_PICTURES_BYTES`, 2 GB, counting failures and retries; the rest fail and are not offered again |
| free space on the shared media volume | under `CATALOGUE_IMPORT_MIN_FREE_PERCENT`, 15, no new file is stored; asked before each, and logged as an error |
| concurrent downloads, and per site | `CATALOGUE_IMPORT_PICTURES_AT_ONCE`, 4, and `_AT_ONCE_OF_SITE`, 2 |
| one picture | the [upload rule](image-uploads.md): JPEG, PNG, WebP or AVIF by content, shrunk if too large, GPS removed; no outside SVG |

Every stored file gets its own name, so no cache holds an old one.

## What is written

`changes.save_changes` locks the product and compares again. A column no longer as previewed is left, and the row
says "Changed meanwhile". Price, discount and VAT stand or fall together, also with those the row does not
change (`beside`), so a discount approved beside 10 does not apply to 30. So do highlights in every language, and
net quantity with unit.

- It saves only what changed, with `Product.save` (price records, history "catalogue import #N" and alerts as by
  hand; a product going back on sale gets stock first) and `StockManager.set_stock` (one stock log row).
  **Anything else changing these columns uses it too.**
- Hiding or showing, a new price and a new category make one price-record entry together.
- The preview warns of a discount no earlier price can stand beside, on a row changing price or showing a
  product again. A new category changes that too (`pricing.touches_price`: a promotion may cover it). A hidden
  product is judged as if shown now; each is judged with its destination category's promotions, or for a
  category still to be made, the nearest above it.
- `changes.create_product` makes new products the same way: hidden unless `active`, stock through `set_stock`. A
  failed row leaves no product.
- `making.make_names` looks again for each name, holding its `CatalogueImportName` locked: one staff made since is
  used, an ambiguous one is left and its rows fail saying why. Names are read once per 200.
- A file creates at most `CATALOGUE_IMPORT_MAX_NEW_NAMES` (10,000) brands, tags, categories, attributes and
  values, else it is refused, because every later import and export reads all names. Apply has the memory
  ceiling; a store with over `imports.MANY_NAMES` names can hit it whatever the file.

## Files an import gives back

Re-importing the original export does not undo (an unchanged `stock` and empty cells change nothing). For part
of an ended import, its page offers XLSX files of the import's own columns:

- **Values from before** (`write_before`): only what the import wrote (`wrote`), with `#CLEAR` for what was empty
  and the set stock as `stock_exported`, so later sales are warned. Categories, brands, tags and attributes are by
  number. Created products, names and group titles stay. It cannot restore an empty name, a text longer than a
  cell, or a value a spreadsheet would mangle (the `problem` column names them), and the earlier price beside a
  discount may not return, as a wrong price live for a moment is in the price history
  ([pricing](product-pricing.md)); the page says so beside Apply.
- **What was not applied** (`write_not_applied`): rows left when stopped or failed, failed rows, and columns changed
  meanwhile. A row tied to a new group names it by number. A new group title not given is on each of its rows
  here; one whose rows change nothing else is not in the file.
- **Rows with errors** (`write_errors`, from the check), as uploaded.

None holds an applied row that needs nothing: importing it again would set stock over later sales. A cell the
spreadsheet lost (a date, an unsaved formula) is empty.

## Undo

"See what an undo would change" on an ended import makes a job of kind UNDO: a `CatalogueImport` whose `undoes` is
the import and whose rows come from its rows (`undoing.plan`). It works like an import (one at a time, preview,
Apply and Stop, per-row transactions, resume, 7 days) but reads no file, so takes no turn.

- It can be asked while the import's rows exist, also after a stop or failure, and once: not after a finished
  undo, and an undo has none. After a stopped or partly failed one, a new one does the rest. While it runs, purge
  leaves the import's rows.
- Preview and Apply ask the same functions, Apply with the row locked, and Apply touches only previewed columns.
- An import with cost prices is undone by a holder of `product.manage_cost_price`.

| The import did | The undo |
|---|---|
| changed a column | restores it while the product still has the imported value, else leaves it and says so. Price, discount, VAT; highlights; quantity and unit go together |
| changed stock | takes off what it added (`quantity_delta` of its stock log row), never below 0. A stock someone set since (a log row with a reason code) stays, unless that was an import itself undone |
| added a name in a new language | deletes the translation, unless it has other texts now |
| made a product | removes it for good when nothing points at it and nobody saved it or moved its stock; else hides it. One a page shows stays |
| made a brand, tag, category, attribute, value or group | removes it after the rows when nothing uses it and nobody edited it; else leaves it and says why |
| gave a group a new title | restores the old while it has the new |
| added a picture | removes it unless someone worked on it (text, file, made main). A product the import made is then hidden, not removed |
| replaced a picture | restores it with texts and place (`pictures_before` names the file, so the unused-file sweep keeps it). While a file is missing, pictures stay |
| reordered pictures | restores the order unless someone made another |
| changed a picture's text or main one | restores while it is still as the import left it |

- **Removed, not soft-deleted:** a soft-deleted product keeps its code, and the corrected file would be refused.
  History keeps a last row.
- Rows are known by number: the import keeps `wrote_by_number` and `made_as`, so a renamed brand is still the one it
  gave. What an import without them cannot tell, its undo leaves and lists.
- "Uses" is every relation pointing at the row (`uses.used`) except its own parts (`uses._OWN`). A new foreign key
  to a product counts as a use until listed there.
- **Pages are not relations**, so `builder.uses.DocumentUses` is asked for products and categories: the current
  release, scheduled publishes and drafts (read by the storefront catalogue; an unexplained block counts as
  naming every number in it). Hidden or removed, a product would leave an empty block that cannot be republished,
  so it stays and the row names the pages, and so does one the import switched on. Apply asks while holding
  the documents (`builder.uses.hold_documents`). While the storefront does not answer, the preview is refused and
  Apply waits. Drafts are asked only when the store has any.
- Rows save under `product.news.untold`: no price-drop or back-in-stock message.
- Prices go through `Product.save` as now; the import's days stay in price records and count for the 30-day price.
- History says "undo of catalogue import #N"; the stock log reason is `catalogue_undo`.

## Who may do what

- `product.view_product` exports, sees the store's jobs and downloads. A file has cost prices only when a holder of
  `product.manage_cost_price` ticks it, and only a holder downloads it. Files are served only by
  `CatalogueJobAdmin.download_view` and the import's `report_view`.
- `product.import_catalogue` (ADMIN and OWNER) uploads, sees and applies imports. A file's cost prices are read only
  when a cost-price holder uploads it; others see that there are some, not what, and cannot download or apply it.
