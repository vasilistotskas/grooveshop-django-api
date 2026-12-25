# Two exports of a real WooCommerce

`el.csv` (Greek, decimal comma) and `en.csv` (English, decimal point, with the fields of other
plugins) are what WooCommerce 11.4.1 on WordPress 7.2 exported on 25 December 2026. The
products are ours, written in `make.php` for the cases of django#1254; no merchant's data.
WooCommerce's own sample files are GPL-3.0-or-later and are not copied here.

To make them again, in a throwaway WordPress with WooCommerce and WP-CLI: run
`wp eval-file make.php` with the language `el` active, once with `STEP=options` before the
first time, then `export.php` with `OUT` (the file name, written to `/gen`), `SEP` (the decimal
mark) and `META` (1 for the fields of other plugins) in the environment, for each language
(`wp site switch-language`).
