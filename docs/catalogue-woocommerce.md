# Importing a WooCommerce product export

A shop that moves here uploads the file from WooCommerce's own **Products → Export**. This page says
how that file becomes rows of our columns. Read it before you change `src/product/catalogue/woocommerce/`.

It is part of the catalogue import ([catalogue files](catalogue-files.md)). `sources.opened` recognises
the file and passes on a `Table` with our columns, so the checks, pictures, Apply, undo and download
never know where a file came from.

| File | What it does |
|---|---|
| `src/product/catalogue/sources.py` | recognises the export; raises `Asks` until the questions have answers |
| `woocommerce/headings.py` | the column headings, in English and Greek, and the units |
| `woocommerce/gathered.py` | the first read: variable products, tax classes, attributes |
| `woocommerce/rows.py` | turns each row into our columns, with the warnings |
| `woocommerce/values.py` | list cells, numbers, dates, descriptions |

The facts about the file come from WooCommerce's exporter
(`includes/export/class-wc-product-csv-exporter.php`) and from real exports in
`tests/fixtures/woocommerce`.

## When a file counts as a WooCommerce export

The headings must include `Type`, at least one of `ID` or `SKU`, and at least two headings that only
WooCommerce writes (`headings.is_export`).

- WooCommerce writes headings in the language of the user who exports. A heading with no translation
  stays in English, so each column is found by its English or Greek name.
- In another language the columns are unknown. Export again with the WordPress profile in English or
  Greek.

## What is asked

The file does not say everything, and nothing is guessed. The first check stops at the status
`ASKING`, and the page shows the questions with nothing chosen:

- whether the prices include VAT;
- the VAT rate of each tax class, and of the products without tax;
- the language of the texts;
- which attribute is the brand, or that none is (only when the file has no brands).

Whether categories and attributes may be created starts as chosen at the upload. `imports.answer`
saves the answers and queues the check again.

An import waiting for answers holds up no other. Like one waiting for Apply, it is purged after a
week. The file is read twice, because a variation can come before its variable product.

## What each row becomes

| In the file | Here |
|---|---|
| `simple` | a product |
| `variable` | a variant group with its name, and no product |
| `variation` | a product of that group |
| `grouped`, `external`, `virtual`, `downloadable`, a plugin's type | not imported, with the reason. It is not an error, and Apply skips it |
| a variable product with no importable variation | not imported, with the reason |

A variation takes from its variable product whatever it leaves empty: texts, category, brand, tags,
pictures, weight, sizes, low stock amount, tax class `parent`, and attributes that no variation chooses
by.

## What each column becomes

| WooCommerce | Here |
|---|---|
| `ID` | `external_reference` `woo:<id>`, filled only where the product has none, so a link to an ERP stays |
| `Published` | not published: hidden, and so are the variations of a hidden product. Published: `active` is left alone, so a new product follows the upload's choice |
| `Visibility in catalog` | other than visible: a warning. A product here is shown or hidden |
| `Regular price` | `price_gross` or `price`, by the answer. There is no thousands mark, so `1,250` is 1.25 |
| `Sale price` and its dates | `discount_percent`, rounded to a hundredth, while the sale is on, else 0. A discount here has no dates, and the page says both |
| `Stock` | the number; below 0 becomes 0, with a warning |
| `Categories`, `Brands` | the first of the deepest paths; for a brand its last name. Other paths are named in a warning |
| `Description` | the short description first. `\n` is a line break, and paragraphs are made as WordPress makes them. Shortcodes, markup we do not publish and pictures on the old site are named |
| `Images` | the first `CATALOGUE_IMPORT_MAX_PICTURES_OF_ROW`. Pictures that variations share are fetched and counted once |
| `GTIN, UPC, EAN, or ISBN` | `gtin` when valid, else a warning |
| `Weight`, `Length`, `Width`, `Height` | kilograms and centimetres, by the unit in the heading |
| `Cost of goods` | `cost_price`, for an owner only. If both a variation and its product have one, none is taken: the file does not say whether they add up |

Empty stock means WooCommerce does not count it:

- the product's stock is left as it is, and a new product starts with 0, with a warning;
- a product that is out of stock there but has stock here is reported;
- a variation that shares its product's stock also has an empty cell. With a number on the variable
  product, each variation gets that number, with a warning to share it out.

Any other column with content is named on the page with the number of its rows: the ones we have no
place for, such as upsells or shipping class, and other plugins' `Meta: …` columns.

## Re-importing and other systems

- The same file again changes nothing.
- Two shops moved into one store share the numbers `woo:<id>`. Where the SKUs differ the rows are
  errors. A product without a SKU is found by its number alone, so read the preview carefully.
- **Another shop system** needs a package beside `woocommerce/`, a value in `CatalogueSource` and a
  branch in `sources.opened`. The asking step already exists.
