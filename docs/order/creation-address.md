# Order system: delivery-address rules

Part of the order reference. [`docs/order/index.md`](index.md) lists every file
and says which file holds each § number used here.

## 3.3 Delivery-address rules (`src/country/address.py`)

Every address write is checked against the order's country row before
an order or saved address exists, so a courier never receives an
address it cannot place (prod order #316: street "1", street number
"70300", a non-numeric postcode, rejected by `ACS_Create_Voucher`).

- **Postcode**: normalised (trimmed, upper-case, whitespace collapsed to
  one space) and full-matched (ASCII) against
  `Country.postal_code_pattern`. The pattern and `postal_code_example`
  are Google's Address Data Service `zip` / first `zipex`, seeded by
  `src/country/migrations/0011_country_postal_code_format.py` and editable
  in the Country admin. A blank pattern means only "required".
- **Street** must contain a letter; **street number** must not itself
  match the country's postcode pattern (4+ characters).
- **One street line** (#641). Order creation takes `street` without
  `streetNumber` (or with it blank) as one line whose number follows the
  street, the Greek and Cypriot form, and `split_street_line` splits it,
  so the order stores both columns the ACS voucher, invoices and myDATA
  read. A wrong number sends the parcel elsewhere, which is worse than
  asking for it again, so the rules are explicit:
  1. The line is normalised: NFC, every Unicode space a plain space,
     typographic dashes `-`, a range written with spaces one number
     ("12 - 14" -> "12-14").
  2. It ends in the house number: one to three ASCII digits, at most one
     letter, which may be written apart ("12 Α"), and an optional second
     number after `-` or `/`. A longer number is a year or a postcode
     ("Ηρώων 1940", "Εγνατίας 54622"), and a number written first ("12 Main
     St") is never read.
  3. A comma is allowed only directly before the number ("Ερμού, 12");
     a comma or a semicolon elsewhere ("Ερμού 12, όροφος 3", "Εγνατίας 12,
     546 22") refuses the line.
  4. A floor, flat, door or bell word (`UNIT_MARKERS`: όροφος, ισόγειο,
     υπόγειο, διαμέρισμα, κτίριο, πόρτα, κουδούνι, γραφείο and the others,
     their short forms and Latin spellings; compared without accents, case
     or dots) refuses the line: the number after it is not the house's
     ("Ερμού, όροφος 3").
  5. A word that only says "number" (`NUMBER_MARKERS`: αρ., αριθμός, Νο,
     No, nr) is dropped from the street ("Ερμού αρ. 12" -> "Ερμού", "12").
     What is left does not end in a kind of street (`STREET_KINDS`: "Οδός
     25" is a street's name) or in a word that counts something else
     (`COUNTED_WORDS`: "Τ.Θ. 40", "Τ. Θ. 40", "PO Box 40", "χλμ. 12"). A
     street whose whole name ends in a kind of street is named in
     `STREETS_NAMED_WITH_A_KIND` ("Ιερά Οδός 265" splits).
  6. The street holds no number but one that is a part of its name: a day
     (1 to 31) before a month in the genitive, demotic ones included ("28η
     Οκτωβρίου 15", "17 Νοέμβρη 9"); a year anywhere but at the start
     ("Πλατεία 1821 5"); and, at the start of the name or right after a
     kind of street, a genitive ordinal or a count before a genitive plural
     ("2ας Μεραρχίας 14", "Λεωφόρος 62 Μαρτύρων 100").
  7. The street has a letter and ends in one, in an abbreviation's dot
     after one ("Main St. 12") or in a year.

  The storefront takes a typed line apart by the same rules
  (`app/utils/streetNumber.ts`) and splits a few lines this side refuses
  ("Ερμού 12 και 14").

  A line it cannot split is a 400 with `fields.street` code
  `street_number_missing`, and any error of a split number is reported on
  `street`: the caller sent no number field. A sent `streetNumber` is used as sent. The agent
  gateway sends the UCP and ACP destination's single street line this way.
- **Address line 2** (#641). `addressLine2` is optional free text for what
  the street line does not hold (a flat, a floor, a building; UCP's
  `extended_address`), kept on `Order.address_line_2` apart from the
  customer's notes. It prints under the street on the receipt and the
  order emails, and the ACS voucher carries it in `Delivery_Notes`
  ([§5.1](shipping-acs.md)). `Order.full_address` (`fullAddress`, the one
  line the order pages print) has it after the street and its number
  ("Ερμού 12, 3ος όροφος, 10563 Αθήνα"). A saved address
  (`UserAddress.address_line_2`, `/user/address`) keeps one too, so
  checkout prefills it.
- **A street with no number.** The storefront stores the words
  `country.address.NO_STREET_NUMBER` ("χωρίς αριθμό") as the number: a home
  delivery refuses a blank one, and the courier's voucher prints the field.
  What the customer reads leaves them out (`Order.customer_street_line`,
  `customer_billing_street_line` and `full_address`: the order emails and
  `fullAddress`). The voucher, myDATA, the store's new-order email, the
  admin and the buyer's address on a printed document keep the field as
  stored.
- **A pickup-point order is delivered to the point** (#642). For
  `shippingKind=pickup_point` the buyer's `street`, `streetNumber`, `city`
  and `zipcode` are not required and not kept: `OrderCreateFromCartSerializer.
  _deliver_to_pickup_point` stores the point's address from the carrier's
  catalogue (`ShippingCarrierInterface.address_of_pickup_point`: the BOX
  NOW locker, the exact ACS station and branch) as the order's delivery
  address, its number split from the street line by `split_street_line`
  where it splits; where it does not, `street_number` stays empty, which
  `Order.street_number` (`blank=True`), `Order.clean()` and
  `OrderWriteSerializer` allow for a pickup order only, so the admin saves
  it and a client can send back the empty number `GET` gave it. That one
  snapshot is what the receipt, the ACS voucher and the order page read,
  and the owner cannot write over it: `OrderWriteSerializer` refuses a
  change to any of `Order.SHIPPING_ADDRESS_FIELDS` (the one list of the
  delivery-address fields, so a new one is locked too) with
  `order_field_locked`; a change of point is staff work. Name, email and
  phone stay required; the
  region rule does not apply: the order keeps no region, floor, location
  type or address line 2 of the buyer's, and `ShippingChoice.of` prices a
  pickup delivery without a region, so the quote, the cart digest and the
  order agree. The
  point must be deliverable (`deliverable_pickup_point`): in the catalogue,
  active (a sync keeps a withdrawn point's row and marks it inactive) and in
  the order's country; one in another country is a 400
  `pickup_point_in_another_country`, which no resync can change. A point
  the catalogue misses or holds withdrawn (BOX NOW's widget is live data,
  the catalogue syncs daily at 02:00) is looked for once more:
  `pickup_points.pickup_point_address` resyncs that carrier's catalogue
  through its scheduled sync's own path (`refresh_pickup_points`:
  `sync_lockers`, `sync_stations` for the order's country). It runs last in
  `OrderCreateFromCartSerializer.validate`, after every cheaper refusal and
  outside any transaction or lock, and only where the store delivers that
  kind in that country (`active_rate`). At most one resync per store and
  carrier runs in `PICKUP_POINT_RESYNC_GUARD_SECONDS` (600 s); inside it a
  miss is refused at once. The guard and the order-create throttles share
  the default cache (Redis). While it is down from the start of a request,
  the fail-closed throttles (`OrderCreateThrottle`, `OrderCreateAnonThrottle`)
  refuse it before the point is read: a 503 `temporarily_unavailable` with
  no `Retry-After` (`core.middleware.strict_cache`). Only when Redis fails
  mid-request, after the throttles counted it, does the guard's `cache.add`
  raise (`REDIS_UNAVAILABLE`, logged as a warning): no resync runs, the
  point is not judged, and the order is a 503
  `pickup_point_check_unavailable` with `Retry-After` and no field error
  (`PickupPointCheckUnavailableError`, mapped in `OrderViewSet.create`;
  [error contract](../error-contract.md)). Neither creates an order. The
  request waits for the resync at most
  `PICKUP_POINT_RESYNC_TIMEOUT_SECONDS` (5 s, under the agent gateway's 10
  s): the sync runs on a daemon thread of its own, which sets the store's
  schema, logs its own failure and closes its own connection; the guard is
  taken before it starts, so a request arriving while a sync past its
  deadline still runs starts no other. Past the deadline the order is
  refused while the sync goes on, so the next order finds the point. On a
  store on BOX NOW's live network the locker the resync creates is sized
  from the store's last catalogue; one the catalogue does not name yet is
  refused as `pickup_point_size_unknown`
  ([BOX NOW](shipping-boxnow.md)). A point the resync does not hold either, a resync
  that fails or passes its deadline (logged), is a 400
  `pickup_point_unknown` on the carrier's location field (`boxnowLockerId`,
  `acsStationExternalId`); no point at all is `pickup_point_required`. The
  carriers' `validate_order_payload` apply the same rule
  (`pickup_point_errors`). The buyer's address is never used instead. An
  invoice to a pickup point names the
  company's address (`billingStreet`), since "same as delivery" would copy
  the point's. A retail receipt needs no buyer address (Law 4308/2014 art.
  12 par. 2; the former EUR 50 rule was deleted by Law 5222/2025 art. 238
  par. 2).
- **Region**: required exactly when the country has any (`Country.
  has_regions`, an `Exists(Region…)` annotation `for_list()`/
  `for_detail()` add — never a prefetch, so the storefront's country
  picker can decide whether to show the region field per country
  without an extra query); when given, it must belong to the selected
  country. A `region_id` with no such region is a 400 `region_invalid` and
  one of another country `region_country_mismatch`, both on `regionId`
  (`address_rules.region_errors`), from order creation and from the quote
  body, which skips it for a pickup delivery;
  never a foreign key the database refuses.
  A region the store's home deliveries skip while they reach the rest of
  its country (its shipping zones, [§5.5](shipping-zones.md)) is a 400
  `region_not_served` on `regionId` at order creation; a saved address
  there is `region_not_served` on `region` (`country_not_served` on
  `country` where no home delivery reaches the country), and one kept from
  before reads `shippable: false`.
  `src/country/migrations/0012_seed_iso_countries.py` seeds the
  full ISO 3166-1 list, most of which have no seeded regions at all —
  a region could no longer be unconditionally required at the
  serializer-field level (`UserAddressWriteSerializer.region` and
  `OrderCreateFromCartSerializer.region_id` are both optional; this
  validator is what actually enforces it, per-country).
- Applied in `OrderCreateFromCartSerializer.validate` (always; an
  unknown `country_id` is a field error), `OrderWriteSerializer` and
  `UserAddressWriteSerializer` (`address_update_errors`), and
  `Order.clean()` / `UserAddress.clean()` (`model_address_errors`, the
  admin). The last three judge the address only when the write changes
  `country`, `region`, `street`, `street_number` or `zipcode`, so an
  unrelated edit of an old record is not blocked by an address that
  predates the rules.
- **A placed order's data changes only through `order.edit_rules`** (#1105).
  The one module every write of an existing order calls: the API's
  `OrderWriteSerializer` (a customer or staff, `PUT`/`PATCH`) and the admin's
  change form, which reaches it through `Order.clean()`
  (`edit_rules.model_errors`, the stored row against what the form set; the
  form's own required-field errors are added to a lock's, never replace it).
  A new path that edits a placed order calls these functions and copies none
  of their rules. The answer is the same everywhere: `order_field_locked`
  on the field (a 400 with that `code` from the API, a form error with that
  code in the admin), each with a translated message.
  - `locked_field_errors`: the **country and region** never change (the
    shipping cost and the VAT were priced for them; message "the shipping
    cost and VAT were priced for it"). **Every other delivery field** is
    locked for everyone, at every order status, once the order has a **live
    courier voucher or a request for one in flight**: the delivery-address
    fields (`Order.SHIPPING_ADDRESS_FIELDS`: street, number, line 2, city,
    postcode, floor, location type) and the carrier and the delivery method
    (`shipping_provider`, `shipping_kind`). The voucher and the receipt
    issued with movement indication are built from the address as it was
    when the voucher was requested, and the carrier is not told of a later
    edit, so staff are not offered one: the message says to cancel the
    voucher first (or contact the courier), then change it. The carrier is
    locked with the address because the paths that find the order's
    shipment (the voucher cancel) do so through its provider.
  - What counts is `ShippingService.has_live_voucher(order)`, which asks
    **every registered carrier's shipment of the order**, never only the one
    the provider names now
    (`ShippingCarrierInterface.has_live_voucher(shipment)`, which follows from
    the carrier's `voucher(shipment)`, from the shipment row alone). ACS: a voucher number on a shipment that is not canceled
    (ACS keeps the number of a canceled voucher on its row, which is why this
    is not `holds_the_parcel`), or a request that may have reached ACS: a
    mint claim is out (`metadata.mint_started_at`) or its outcome is unknown
    (`voucher_request_unknown_at`). **A local cancel does not release a
    request still outstanding**: a canceled shipment with a claim or an
    unknown outcome stays locked, because ACS may still hold a voucher the
    row does not know; the staff actions that settle the request (adopt the
    voucher, request again, close) clear the marker and so release it. A
    request the voucher hold keeps back (`voucher_request_held_at`) was never
    sent and locks nothing. BOX NOW: a parcel that is not canceled, or a
    creation in flight or uncertain (`mint_started_at`,
    `creation_uncertain_at`, both cleared once the outcome is known), or a
    **staff check** (`staff_check_at`, see below), which holds the lock even
    on a canceled shipment. Cancelling the voucher releases the lock; a
    shipment row checkout wrote before any voucher exists, an order with no
    carrier shipment and the merchant's own flat-rate delivery are not
    locked. A change is a value that differs from the stored one: sending
    the stored value back changes nothing. Everything else on the order
    (name, phone, notes) stays editable.
  - **BOX NOW staff check and unresolved parcels.** Two things keep the
    lock on a BOX NOW shipment, canceled or not, until staff release it.
    (1) Paths that end a creation without knowing whether BOX NOW holds a
    parcel (the settling sweep that finds parcels it cannot take over,
    `not_taken_over`, or whose lookup BOX NOW refuses with a non-retryable
    answer) stamp `metadata.staff_check_at` (`BoxNowMintClaims`,
    `shipping_boxnow.services.claims`) instead of clearing their markers into
    silence. (2) A parcel the metadata names and nothing has dealt with
    (`BoxNowMintClaims.holds_an_unresolved_parcel`): an entry of
    `minted_after_cancel` (a parcel created after the shipment was canceled)
    with no `canceled_at_boxnow`, from the moment it is recorded, so the
    interval while the cancel call runs, a failed cancel and a worker that
    stopped before it are all locked; and any `orphan_delivery_requests`
    entry (a second parcel a race minted), so canceling the saved parcel
    does not unlock the order. Staff release it in the admin with the
    shipment's **Release the delivery lock** action (after checking BOX NOW's
    portal): it clears the stamp and marks those entries `staff_resolved_at`
    (`BoxNowMintClaims.release_delivery_lock`), except a `minted_after_cancel`
    entry whose cancel is still running (younger than the mint-claim TTL, the
    one `BoxNowCancellation` waits on before a reissue), which it leaves and
    says so. A failed remote cancel records the same parcel in both lists, so
    it counts parcels by `parcel_id`, once each. It reports how many parcels it
    resolved and whether the order is still locked (the order-wide
    `has_live_voucher`: a live parcel or another carrier's voucher still locks
    it), and its dialog says only that the check ends, never that the delivery
    becomes editable. **Create BoxNow parcel now** is refused while any such
    parcel is unresolved, pointing to the release; it clears the staff check
    alone, and a parcel that is then persisted clears it too. The refusal is
    judged again under the shipment lock, inside the reissue reset
    (`reset_shipment_for_reissue`, any unresolved entry, not only a cancel in
    flight), and at the creation claim (`create_shipment_for_order`), so a
    creation already dispatched, or a parcel recorded after the admin read the
    shipment, never mints over an unresolved parcel
    (`BoxNowUnresolvedParcelError`, with no BOX NOW call).
  - **One row lock for the check and the write.** The carrier paths write a
    voucher (and stamp a claim) under the order row's lock
    (`shipping.locks`). The API's `PUT`/`PATCH` holds it from before the
    order is read (`LockObjectForUpdateMixin`). The admins hold it the same
    way (`shipping.admin_locks.OrderRowLockedAdmin`): the order's change form
    and the ACS and BOX NOW shipment change forms (the shipment's own order)
    open **their own outer transaction** on a POST, take the order row's
    `FOR NO KEY UPDATE` lock and then the order's carrier shipment rows
    (`shipping.locks.lock_order_and_shipments`, the order first), and only
    then let Django open its nested transaction and read the object; the
    locks last to the outer commit. If the courier changed while the page
    was open, an untouched shipment section follows the current courier
    without a word. Edits to the section of the courier that went refuse
    the save once and are quoted; saving again keeps the current shipment
    and applies the order's own edits, subject to the same voucher locks
    (`docs/core-patterns.md`, "A change page saved over a row that moves").
    A shipment form (its page and its inline)
    saves only the columns it changed, so what a carrier path wrote on the
    row meanwhile (a staff check, an orphan parcel, a claim) is never written
    back stale (a money field is saved with its currency column). A
    request that stamps its claim waits for the save, and one that stamped it
    first is seen by the form. The carrier paths build their request from the
    order they read **under** that lock (the minting phase rebinds
    `order = shipment.order` after `lock_with_order`), so an edit that
    committed while the mint waited is what is sent.
  - **A shipment's order and destination.** A booked shipment's `order` is
    read-only in both shipment admins once it exists, so a save cannot move a
    voucher to another order. The shipment's own destination fields (ACS
    `delivery_kind`, `station_destination`, `station_destination_external_id`,
    `station_branch_destination`; BOX NOW `locker`, `locker_external_id`: each
    model's `DESTINATION_FIELDS`) are locked by the same rule as the order's
    address (`edit_rules.shipment_destination_errors`, `order_field_locked`,
    same message), on the shipment page and in the order's inline alike
    (`shipping.admin_locks.DestinationLockedForm`). A shipment that locks the
    delivery is **not deleted**: a `pre_delete` receiver on both shipment
    models (`shipping.signals.refuse_deleting_a_live_shipment`) refuses a
    `delete()` and a queryset's `delete()`, and the shipment admins withdraw
    the delete permission for such a row, which also stops the bulk action. A
    deletion that reaches the row from its order is not judged there. The
    receiver judges under the order's and its shipments' row locks, the order
    first (`lock_order_and_shipments`), so a claim cannot commit between its
    check and the DELETE.
  - **Nor is the order deleted** (#1484) while the same rule locks its
    delivery. `Order.delete()` is the one door: `DELETE /order/{id}`, the only
    caller (the admin offers none, and erasure and retention keep the row), and
    a queryset's `delete()` go through it. It judges under the same locks
    (`edit_rules.deletion_refusal`) and raises `OrderNotDeletableError`; the API
    answers 409 `order_has_voucher` and says what to do first: cancel the
    voucher, wait for the courier's answer, or settle a request whose outcome is
    unknown (a lost answer, a worker that stopped). An order whose parcel the
    courier has taken stays: its cash, its return and its receipt are still to
    come. So no voucher is left behind, and none comes back for a deleted
    order. A request that was not sent yet ends with the order:
    `Order.ships_nothing` holds for a deleted one, for the queued task, a
    request ACS held, the buttons of the shipment's page and the "voucher
    missing" list. `lock_with_order` still finds the order, for the courier's
    late report on the canceled parcel, which is recorded and moves nothing
    (`shipping.followed_parcel.order_follows`).
  - **The lock wins over a required-field error.** Clearing a required
    delivery field (`street`, `city`, `zipcode`) of a locked order answers
    `order_field_locked`, not the field's own `required`/`blank`: the admin
    form (`OrderChangeForm`) and `OrderWriteSerializer.to_internal_value`
    replace that error with the refusal `validate()` gives (the lock's, and a
    pickup-point order's own reason over it, `edit_rules.delivery_errors`).
    Without a voucher the field of an order delivered to the buyer keeps its own error, and
    a pickup-point order's cleared address answers the point's reason.
  - `pickup_point_address_errors`: the delivery address of a pickup-point
    order is its point's, so the API refuses a write over it (the admin does
    not: a change of point is staff work, and the voucher lock still
    applies to it).
  - `document_errors` (admin): when a save changes `document_type` or a
    billing field, it is judged by **checkout's own rule**
    (`order.checkout.billing.invoice_details`, one function): an invoice
    needs a Greek VAT number that normalises (the `EL` prefix is stripped and
    the number stored without it), then the company, tax office and activity;
    its billing address is copied from the delivery address, or, for a pickup
    point, must be named on its own (`billing_*`). A receipt carries none of
    it. Checkout alone also applies the `b2b_invoicing` feature gate; an edit
    of a placed order does not. The billing country is normalised as checkout does
    (uppercase, two letters), and a billing address copied from a delivery
    address longer than the billing field it lands in (city 100, street
    number 50, postcode 20) is a field error. A save that leaves these fields
    alone is not judged. The owner's API cannot write them at all.
  - Outside these rules by design: GDPR erasure and the staging anonymiser
    rewrite the address.
- Carrier code calls `normalize_postcode(value)` and
  `postcode_matches(country, value)`.
- The storefront applies the same rules inline from the same country row
  (`shared/utils/postalCode.ts`); only the normalisation and the two
  street rules are mirrored in code, and they must stay in lockstep.
- **Countries and regions are public, shared rows; what uses them is not.**
  `country` and `region` are in `SHARED_APPS` only (their tables exist
  once, in `public`; a store's `search_path` falls through to them), and
  `tenant.role_scopes.REFERENCE_DATA_APP_LABELS` gives stores `view` on
  them and nothing else. Orders, saved addresses, shipping rates and
  pay-way exclusions are in each store's own schema. So deleting one is
  refused when ANY store's rows point at it
  (`src/tenant/reference_guard.py`): the admin lists the stores on its
  confirmation page (`tenant.deletion.PublicReferenceDataDeletionMixin`)
  and a `pre_delete` receiver in `src/tenant/signals.py` refuses every other
  path. A country is also refused when a store uses one of its regions,
  because the regions go with it. Soft-deleted orders count (the foreign
  key is still there); simple-history rows do not. Deleting a row nobody
  uses works from the platform admin. Both ends of a store's use are
  found from the models' own reverse relations, hidden ones included, so
  a new model with a foreign key to `Country` is covered without a list
  to update.

### Greek regions (ISO 3166-2:GR) and postcode prefixes

Greece has 14 regions, coded as ISO 3166-2:GR: the 13 administrative regions
`GR-A` to `GR-M` and Mount Athos, `GR-69`. Their codes, el/en names, sort order
and postcode prefixes are one list, `src/region/data/greece.py`, which the data
migration, `seed_data.py` and the demo accounts read.

- **`Region.postcode_prefixes`** holds the postcode starts a region covers. It
  is read-only in the region API (`postcodePrefixes`) and editable in the
  platform admin. Only Greece's regions have any.
- **The match rule** (`region_for_postcode`): strip the spaces, require five
  digits, take the longest entry they start with. A two-digit entry covers
  every postcode starting with it; an exact five-digit entry beats it
  (`63086` and `63087`, Mount Athos, inside Central Macedonia's `63`).
- **Ambiguity**: a postcode serving villages of two regions is listed under
  both, so it matches twice and names no region: nothing is filled in and the
  shopper chooses. These are `25004`, `27061`, `33056`, `35010`, `43150`,
  `44200` and `47040`. A postcode no entry covers names no region either.
- **Sources**, checked against each other with no mismatch: ISO 3166-2:GR
  (Wikipedia, Debian iso-codes, CLDR); Eurostat GISCO postal code points 2020,
  2024 and 2025; the Hellenic Post (ELTA) branch list; el.wikipedia's postcode
  list. © European Union - GISCO, 2024, postal code point dataset, Licence
  CC-BY-SA 4.0.

**The migration (`region` `0014_iso_greek_regions`)** replaced the twelve
non-ISO rows of `0009` (`GR-4` to `GR-17`) in one release. It runs in the public
schema and repoints, in every schema, each column a foreign key names on
`region_region` (read from `pg_constraint`, so a table added later is found),
plus zone history, then deletes the old rows. «Αιγαίο» (`GR-12`)
merged two regions: an order takes the region of its postcode, and the
migration raises, listing schema, table and row id, when one names no single
region. A saved address or an account (a profile hint) whose postcode names none
loses its region instead, counted and logged at WARNING, so it never blocks a
deploy. A zone holding it holds North and South Aegean instead; its history row
keeps the original link-row id on both. A zone holding Central Macedonia also
gains Mount Athos (`GR-69`), whose postcodes were Central Macedonia's until now.

The migration reads its own frozen copy of the data
(`src/region/migrations/_iso_greek_regions_data.py`: codes, names, the
old-to-new mapping, postcode prefixes and the match rule), never
`region.data.greece`. Editing `region.data.greece` changes what the app and
`seed_data.py` use, and the databases that have not run `0014` yet still get
the frozen copy; no database row changes either way. A later change to the
list needs a data migration of its own, with its own copy of what it needs.
