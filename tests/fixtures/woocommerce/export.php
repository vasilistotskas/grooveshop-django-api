<?php
include_once WC_ABSPATH.'includes/admin/class-wc-admin-exporters.php'; include_once WC_ABSPATH.'includes/export/class-wc-product-csv-exporter.php';
foreach(['includes/admin/class-wc-admin-brands.php','includes/class-wc-brands-import-export.php'] as $f) if(file_exists(WC_ABSPATH.$f)) include_once WC_ABSPATH.$f;
if(class_exists('WC_Brands_Admin',false)) new WC_Brands_Admin();
update_option('woocommerce_price_decimal_sep', getenv('SEP'));
$x=new class extends WC_Product_CSV_Exporter { function text(){ $this->set_limit(500); $this->enable_meta_export(getenv('META')==='1'); $this->prepare_data_to_export(); $rows=$this->get_csv_data(); return chr(239).chr(187).chr(191).$this->export_column_headers().$rows; } };
file_put_contents('/gen/'.getenv('OUT'), $x->text());
