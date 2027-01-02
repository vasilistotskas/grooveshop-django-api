# Two exports of a real WooCommerce

`el.csv` and `en.csv` are what WooCommerce 11 on WordPress 7 exports. Read this before you change them or make
them again.

| File | Language and decimal mark | Fields of other plugins |
|---|---|---|
| `el.csv` | Greek, comma | no |
| `en.csv` | English, point | yes |

The products are ours, written in `make.php` for the catalogue import's cases, with no merchant's data.
WooCommerce's own sample files are GPL-3.0-or-later and are not copied here. The tests that read them are in
`tests/integration/product/catalogue/` and `tests/unit/product/catalogue/test_woocommerce.py`.

## Make them again

Work in a throwaway WordPress with WooCommerce and WP-CLI, with the language `el` active for steps 1 and 2.

1. Before the first time, set the shop options:

   ```bash
   STEP=options wp eval-file make.php
   ```

2. Make the products:

   ```bash
   wp eval-file make.php
   ```

3. Export once for each language (`wp site switch-language`). Set `OUT` (the file name, written to `/gen`),
   `SEP` (the decimal mark) and `META` (`1` for the fields of other plugins).

   ```bash
   OUT=el.csv SEP=, META=0 wp eval-file export.php
   ```
