# myDATA XSD schemas

AADE's public myDATA **v2.0.2** XSDs, used to check what the platform sends before it sends it. Read this when
AADE publishes a new version.

They come from `v2.0.2XSDs.zip` at
https://www.aade.gr/mydata/tehnikes-prodiagrafes-ekdoseis-mydata, and are unchanged. The rest of the zip (the
response, the request and the other delivery-note methods) is not used.

`order.accounting.mydata.validator.validate_invoice_doc` checks every `InvoicesDoc` against:

- `InvoicesDoc-v2.0.2.xsd` — the document (`INVOICE_SCHEMA_FILENAME`);
- `incomeClassification-v2.0.2.xsd`, `expensesClassification-v2.0.2.xsd` —
  the namespaces it imports;
- `TransportTypes-v2.0.2.xsd`, `SimpleTypes-v2.0.2.xsd` — the types it
  includes.

`validate_delivery_return` checks the request that closes a returned parcel's movement against:

- `ConfirmDeliveryReturn-v2.0.2.xsd` — `ConfirmDeliveryReturnRequest`
  (`DELIVERY_RETURN_SCHEMA_FILENAME`), of the DeliveryNote API.

## A new AADE version

1. Replace these files with the new version's, under their new names.
2. Update `INVOICE_SCHEMA_FILENAME` and `DELIVERY_RETURN_SCHEMA_FILENAME` in
   `order.accounting.mydata.validator`.
3. Run `uv run pytest tests/unit/order/mydata/`. It builds the documents and validates them against the XSDs.
