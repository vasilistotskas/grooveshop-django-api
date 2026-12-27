# The export of a WooCommerce shop

Part of the import of [`catalogue-files.md`](catalogue-files.md).

A shop that moves here uploads what WooCommerce's own **Products → Export** wrote.
`sources.opened` recognises it and hands on a `Table` with our columns, so what follows (the
checks, the names, the pictures, Apply, the undo, the files an import gives back) never knows
where a file came from. The facts are from WooCommerce's exporter
(`includes/export/class-wc-product-csv-exporter.php`), read at 11.4 and 11.5-dev, and from
real exports, `tests/fixtures/woocommerce`.

**It is one when** the first row has `Type`, `ID` or `SKU`, and two headings that only
WooCommerce writes (`headings.is_export`). WooCommerce translates its headings to the
language of who exports, and leaves in English those without a translation: a column is found
by its English or its Greek name, one table in `headings.py`. In another language the file is
one with unknown columns: export it again with the WordPress profile in English or Greek.

**What the file does not say is asked, never guessed.** The first check stops at the status
ASKING with `questions` (the tax classes found, with the number of products of each; the
attributes, when it has no brands), and the page shows them with nothing chosen: whether the
prices are with VAT, the rate of each tax class and of the products without tax, the language
of the texts, the attribute that is the brand, or that none is. Whether categories and attributes may be
created starts as it was chosen at the upload. `imports.answer` keeps the `answers` and queues
the check again. An import that waits for answers holds up no other, and goes after its week
like one that waits for Apply.

The file is read twice, as a variation can stand before the product it takes from.

| In the file | Here |
|---|---|
| `simple` | a product |
| `variable` | a variant group with its name; no product |
| `variation` | a product of that group. What it leaves empty is its variable product's: texts, category, brand, tags, pictures, weight, sizes, tax class `parent`, and the attributes that no variation chooses by |
| `grouped`, `external`, `virtual`, `downloadable`, a plugin's type, a variable product without variations in the file | a row "Not imported" (LEFT_OUT) with the reason. It is no error: Apply goes past it |
| `ID` | `external_reference` `woo:<id>`, only where the product has none (`Table.only_fills`): the link to an ERP stays |
| `Published` | 1 leaves `active` alone: a new product follows the choice of the upload. Else hidden, and so are the variations of a product that is |
| `Regular price` | `price_gross` or `price`, by the answer. WooCommerce writes no mark for thousands, so `1,250` is 1.25 and nothing is unsure |
| `Sale price` and its dates | `discount_percent` while the sale is on, else 0. We have no end date and round to a hundredth of a percent: both are said |
| `Stock` | the number; below 0 is 0. Empty is not counted there: the stock is left alone, and a new product starts with 0; one that is out of stock there and has some here is said. **A variation that shares the stock of its product has an empty cell too**: with a number on the variable product each variation gets it, with a warning to share it out |
| `Categories`, `Brands` | the first of the deepest paths; for a brand its last name. Others that are not above it are named |
| `Description` | the short one first. `\n` is a line break, and the paragraphs are made as WordPress makes them when it shows a text. Shortcodes and markup we do not publish are left out and named; pictures of the old shop are named |
| `Images` | the first `CATALOGUE_IMPORT_MAX_PICTURES_OF_ROW`; the pictures that variations share are fetched once, count once, and fail together |
| `GTIN, UPC, EAN, or ISBN` | `gtin` when it is valid, else a warning |
| `Weight (..)`, `Length (..)` | in kilograms and centimetres, by the unit in the heading |
| `Cost of goods` | `cost_price`, for an owner. With one on the variation and one on its product none is taken: the file does not say whether they add up |

Every other column that has something in it is named on the page with the number of its rows:
those we have no place for (upsells, purchase note, shipping class ...) and those of other
plugins (`Meta: ...`).

The same file again changes nothing. Two shops moved into one store share the numbers
`woo:<id>`: where the SKUs differ, the rows are errors; a product without a SKU is found by
its number alone, so look at what the preview says of it.

**Another shop system** gets a package beside `woocommerce/`, a value in `CatalogueSource` and
an `Adapter` in `sources._ADAPTERS`: whether a file is one of its own, what the whole of it shows
(with the questions it leaves open), and its rows as ours. What the adapters share is in
`adapted.py`. Its headings also go in `reading._OF_OTHERS`, for the separator of a CSV.

While the first release with it rolls out, a worker of the release before can take such a
file. It refuses it or reads the few columns it knows, and shows it before anything changes:
upload it again once the rollout has ended.
