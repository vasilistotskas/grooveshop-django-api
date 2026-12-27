# Order system: BoxNow

Part of the order reference. [`docs/order/index.md`](index.md) lists every file
and says which file holds each § number used here.

## 5.2 BoxNow (`src/shipping_boxnow/`)

- **REST + webhook** for tracking events.
- **The locker list** (`GET /shipping/boxnow/lockers`,
  `src/shipping_boxnow/views/locker.py`, `BoxNowLockerFilter`) serves
  active rows only and takes the exact filters `externalId` (the locker's
  BOX NOW id) and `countryCode`, with which the agent gateway resolves a
  UCP pickup destination. The list is cached (`cache_methods`) under the
  `shipping` cache surface, which every locker write purges: a saved row
  through `invalidated_by`, a sync's deactivating `update` through
  `mark_model_stale`, the order-time resync included.
- Voucher mint: same 3-phase design as ACS.
- **The HTTP layer never sends a POST or PUT a second time once it may
  have reached BoxNow** (`CARRIER_RETRY` in `src/shipping/carrier_http.py`,
  the rule both carriers share, [§5](shipping.md)): only a request that never connected,
  or a GET after a 5xx or a lost answer, is sent again. A 5xx or a timeout
  on a write is a `BoxNowRetryableError` and the caller decides. BoxNow refuses
  a second creation for one `orderNumber` with `P410` (manual v7.2, §3.4
  and §5), so a re-sent creation could only turn a parcel that exists into
  a reported refusal. The caller for the creation is the Celery task
  `create_boxnow_shipment_for_order`: it runs again on
  `BoxNowRetryableError`, `create_shipment_for_order` has released its
  claim, and the same `orderNumber` is sent again. A GET also gets no retry
  after an error of unknown timing (`other=0`).
- **A `P410` on creation takes over the parcel BoxNow already holds**
  (`BoxNowShipmentCreation._take_over_existing_parcel`). The first request of
  a creation whose answer was lost (a read timeout, a 5xx, a worker that
  died before phase 3) did create the parcel, so the retry's `P410` is
  answered by looking the order up: `GET /api/v1/parcels?orderNumber=`
  ("Return only parcels related to this order number", manual v7.2,
  §6.5.3, p. 45; `BoxNowClient.get_parcel_info(order_number=...)`; never
  `q`, which is P417 for a server account, §5, p. 22). The lookup asks
  once per payment mode, because `paymentMode` has "Default value:
  prepaid" (§6.5.3; the OpenAPI file's `PaymentMode`), and reads every
  page through `pagination.next` ("Token to use to get to the next
  page"). Exactly one parcel that is not `canceled`, has no cancel
  requested (`cancelationRequested`) and is `new` is taken over, and only
  when it was created for this shipment's terms: the same locker
  (`destination.locationId`), `paymentMode` and, for `cod`,
  `amountToBeCollected`. Staff may change the locker and dispatch again,
  and BoxNow's parcel still goes to the old one. Its id is saved as
  `parcel_id`, the state `new`, the order gets the tracking number, and
  `metadata["adopted_parcel"]` records it (id and state only: the row also
  carries the recipient's contact details, which stay out of
  `metadata`). The documented row has no delivery-request id
  (the OpenAPI file's `DeliveryRequest` schema has none), so
  `delivery_request_id` stays empty and phase 1 treats a `parcel_id` as
  "already created". No such parcel (none listed, only canceled ones, one
  past `new`, more than one live, one whose cancel was requested, one
  created for other terms) is the usual `P410` refusal and creation alert,
  its message naming what the lookup found. A lookup that fails is
  that failure: a `BoxNowRetryableError` retries the task, a refusal or an
  answer with no parcel list alerts. A row's `state` is read through
  `BoxNowParcelState.from_webhook_event`, which takes both spellings the
  sources give (the OpenAPI file's `canceled`, the manual's `cancelled`).
- **A parcel created for a shipment cancelled meanwhile is cancelled at
  BoxNow** (`BoxNowShipmentCreation._persist_parcel`). A cancel made once the
  claim's TTL ran out can land while BoxNow is still answering the
  creation. Phase 3 then keeps the row CANCELED (no `parcel_id`, no
  tracking number), records the parcel under
  `metadata["minted_after_cancel"]`, releases the lock and cancels it at
  BoxNow by id (`_cancel_parcel_minted_after_cancel`). The entry gets
  `canceled_at_boxnow`, or `cancel_error` when BoxNow refuses or does not
  answer; in that case the parcel is also recorded under
  `metadata["orphan_delivery_requests"]` and an ERROR is logged, for ops
  to reconcile. The same holds for a parcel taken over after `P410`.
  While an entry has no outcome and is younger than
  `_MINT_CLAIM_TTL_SECONDS`, "Create BoxNow parcel now" refuses to reset
  the row (`_cancel_at_boxnow_in_flight`): the new creation would answer
  `P410` and take over the parcel that cancel is about to cancel.
- **A canceled shipment gets no parcel from a creation dispatched before
  the cancel** (`BoxNowShipmentCreation.create_shipment_for_order`, phase
  1). The creation task is the one route to BoxNow's delivery request (the
  order-placed and payment paths, the "Create BoxNow parcel now" button and
  the deferred redispatch all queue it), and a delayed task, a retry or a
  redelivery can run after staff canceled the shipment while the order
  stays active (`_cancel_for_a_canceled_order` reads the order's status,
  never the shipment's). On the locked row, a shipment that is CANCELED
  with no parcel is returned unchanged: no claim (`mint_started_at`) is
  stamped, BoxNow is not called and no credential is required. Otherwise
  a parcel would be created behind a canceled shipment, which the order's
  delivery-address lock reads as holding none (`has_live_voucher`, §3.3
  of `creation-address.md`), so the address could be changed while the
  parcel was being created. The task answers `shipment_canceled` with no
  `parcel_id`, logs at INFO, does not retry and sends no creation alert:
  staff canceled it on purpose and nothing is broken. The guard reads
  after the unresolved-parcel refusal, so a parcel BoxNow may still hold
  still reaches staff with its release remedy. The way to ship the order
  again is the reissue above: "Create BoxNow parcel now" resets the
  CANCELED row to `pending_creation` first (`reset_shipment_for_reissue`),
  so the creation it dispatches passes the guard. On an order still
  awaiting its online payment the button resets the CANCELED row and
  dispatches nothing: the payment's own dispatch creates the parcel, and
  the message says so. Without the reset that dispatch would meet the
  guard and create nothing. The button reads the payment and resets
  under the order's row lock (`shipping.locks.lock_with_order`), which
  every payment settlement holds until it commits and dispatches: a
  payment that landed first reads as paid, so the button resets and
  dispatches itself, and one that lands meanwhile waits for the reset,
  so its creation finds `pending_creation`. Read without the lock, a
  payment whose creation ran between the button reading "unpaid" and the
  reset met the guard, and the reset then left a row nothing created. A
  canceled order, or one whose payment went back, is refused with the
  canceled-or-refunded message whatever its payment status. Recording the cancel (`_record_cancel`) also
  clears a mint claim older than `_MINT_CLAIM_TTL_SECONDS` (a worker that
  stopped; the key stays, set to `None`): nothing else would, since the
  shipment is never created for again and no sweep reads it. A younger claim
  is a creation in flight, which its phase 3 settles.
- **Environment is per tenant.** `Tenant.box_now_live_mode` says whether
  the tenant's keys are BoxNow production keys (on) or stage keys (off,
  the default). `BoxNowClient` maps it to the platform's
  `BOXNOW_PRODUCTION_*` or `BOXNOW_STAGE_*` API and location hosts
  (settings/env; both sets are always present). BoxNow stage and
  production keys only authenticate against their own API, so a showcase
  store can run on stage keys beside a real store on production. The OAuth
  token cache key carries the environment. After flipping the flag, run
  the locker sync again: stage and production lockers are different sets.
- **A deployment named `staging` can never reach the production API.**
  Staging mirrors the production tenant rows, flag included;
  `BOXNOW_LIVE_MODE_ALLOWED` is off when `SYSTEM_ENV=staging`, and
  `BoxNowClient` raises `BoxNowConfigError` for a live tenant there
  instead of booking a real parcel. Webhook verification reads only the
  tenant's `webhook_secret` and is unaffected. Migration `tenant` 0054
  set the flag from what the platform URL did before: on the production
  deployment every tenant that has BoxNow keys is live, anywhere else
  every tenant is off.
- "Create BoxNow parcel now" (shipment detail action) re-dispatches a
  row left in `pending_creation` by a business error, once its data is
  fixed — the counterpart of ACS's "Issue ACS voucher now". On a
  `canceled` parcel it first archives the dead parcel to
  `metadata["previous_parcels"]` and resets the row
  (`BoxNowCancellation.reset_shipment_for_reissue`), because a cancelled parcel
  keeps its `delivery_request_id` and creation returns an existing
  shipment unchanged; it refuses when the order itself is cancelled.
  BoxNow's `orderNumber` is still the order id, so BoxNow answering the
  new request with `P410` (duplicate) raises the usual creation alert: the
  lookup that follows a `P410` finds only the canceled parcel, which is
  never taken over. The manual says it will: `orderNumber` "must be unique
  for each request" (API Manual v7.2, §3.4, p. 10), and P410 is "Order
  number conflict. You are trying to create a delivery request for order
  ID that has already been created. Choose another order ID." (§5, p. 21),
  with no exception for a canceled request. Not yet tried on stage.
- **A `canceled` parcel event leaves the order alone**
  ([§2.1](state-machines.md)): the
  shipment is recorded CANCELED, and an order still PENDING / PROCESSING
  behind it needs follow-up ([§2.3](state-machines.md)) until staff re-issue
  the parcel or
  cancel the order. The event is the same whoever canceled the parcel
  (the shipment admin, an order cancel, BoxNow support at the store's
  request: "For other instances please refer to care@boxnow.gr", §3.7,
  p. 15); the webhook guide says partners "receive notifications for all
  parcel status changes and events" (p. 1), so a cancel made through the
  API is expected to arrive as one too (not yet verified on stage).
- **A shipment with no `parcel_id` is asked about before it cancels.**
  A creation never sent (no `metadata["mint_started_at"]` and no
  `metadata["last_error"]`: an unpaid order, a store without credentials)
  cancels locally with no API call. One that was sent may have created a
  parcel whose answer was lost, so `cancel_shipment` first looks the
  order up by `orderNumber` (every payment mode, every page), with no row
  lock held, and then: nothing live there (none, or only `canceled` ones)
  cancels locally; a parcel whose cancel was only requested counts as
  live; exactly one live `new` parcel is cancelled at BoxNow by its id (`POST /api/v1/parcels/{id}:cancel`, the only cancel the
  manual has, §3.7 and §6.5.2) and its id is saved on the row; one live
  parcel past `new`, or several, is refused (`BoxNowAPIError`). A lookup
  that fails refuses the cancel as the error it is (a
  `BoxNowRetryableError` for no answer), never as "nothing there": a
  customer is told to try again or to contact the store, and a staff
  cancel goes on with the order and leaves the error in
  `shipment_cancel` and the order's history note
  ([§7.1](cancel.md)). A creation in flight (a claim younger than
  `_MINT_CLAIM_TTL_SECONDS`) refuses at once with a
  `BoxNowBusyError`; a staff order cancel records nothing for that
  refusal and stays pending ([§7.1.2](cancel.md)). The row is read again
  under its lock after the
  lookup: a creation that saved a parcel meanwhile sends the cancel down
  the usual path, and a claim taken meanwhile refuses.
- **An empty lookup is trusted only once an uncertain creation has
  settled.** A creation that fails after its request may have
  reached BoxNow (a `BoxNowRetryableError`: a read timeout, a dropped
  connection, a 5xx; or an error the client does not classify) stamps
  `metadata["creation_uncertain_at"]` when it releases its claim, so the
  evidence outlives the claim. So does a `P410` whose take-over saves no
  parcel (nothing listed yet, only canceled ones, a lookup that fails):
  it proves BoxNow holds a request under the `orderNumber`, possibly from
  a worker that died between the POST and phase 3 and left no stamp. Not
  when everything BoxNow lists is a canceled parcel this shipment recorded
  before "Create BoxNow parcel now" reset it (`previous_parcels`): that is
  the documented reissue conflict, with a known cause, and stamping it
  would block a cancel of a shipment that was never created
  (`_conflict_is_a_reissue`). A canceled parcel the shipment never
  recorded still stamps. Only a parcel ends it: one saved
  (`_persist_parcel`, every branch) or one the cancel finds by
  `orderNumber`. A refusal of a later request does not: it proves only
  that this request created nothing, not that the earlier one whose
  answer was lost did not, and nothing documents that BoxNow checks `P410`
  before an auth or a validation answer (the token call even answers a 5xx
  with `BoxNowAuthError`). Otherwise the stamp simply ages out. While the
  stamp is younger than
  `BOXNOW_CREATION_SETTLE_SECONDS` (settings/env, default 600), a cancel
  whose lookup lists nothing live refuses with a `BoxNowBusyError`
  (a customer is told to try again; a staff cancel goes on with the
  order, records nothing and stays pending until the creation has
  settled, [§7.1.2](cancel.md)) instead of a local cancel;
  after it, the lookup is authoritative. The creation task's own retries
  refresh the stamp, and their `P410` take-over usually saves the parcel
  first. **Measured on BoxNow's stage environment:** a parcel
  is listed by `GET /api/v1/parcels?orderNumber=` in the first lookup,
  under 0.1 s after `POST /api/v1/delivery-requests` answers (4 of 4;
  the POST itself took 0.2 to 0.5 s). So the listing adds no delay of its
  own. What the settle time still has to cover cannot be measured from
  outside: how long BoxNow may go on with a request whose answer we gave
  up on (`BOXNOW_HTTP_TIMEOUT`). The 600 s default, twice the mint claim's
  TTL, is kept as a generous bound on that; the sweep below settles the
  rest.
- **A canceled order never gets a live parcel.** A staff or system order
  cancel goes on when the courier step is refused
  (`ShipmentCancellation.cancel_attached_shipment` never raises): while a creation
  of uncertain outcome settles, or one is in flight, and while BoxNow gives
  no answer (the cancel stays pending and is asked again,
  [cancel §7.1.2](cancel.md)). The order's status is
  that cancel's durable record, and the creation reads it at both ends.
  Before phase 1, a canceled order's shipment with no parcel is not
  created: `create_shipment_for_order` runs `cancel_shipment` instead
  (`_cancel_for_a_canceled_order`), which cancels a parcel BoxNow lists,
  refuses with a `BoxNowBusyError` while the creation settles (the task
  retries) and cancels locally once the lookup is authoritative or when no
  creation was sent. In phase 3, `_persist_parcel` treats an order that
  stopped shipping meanwhile (`Order.ships_nothing`: canceled, deleted, or
  its payment refunded in full) like a shipment canceled meanwhile: the row is recorded
  CANCELED, the parcel goes to `metadata["minted_after_cancel"]` and is
  cancelled at BoxNow. It locks the order row first
  (`shipping.locks.lock_with_order`), so an order cancel still in its
  transaction is waited for and then seen.
- **A parcel that goes another way gets no new one**
  (`shipping.voucher_requests.may_request`, [§5](shipping.md)). An earlier
  creation of uncertain outcome is not sent again for it either: the
  sweep below settles it, and a claim whose worker stopped is handed to the sweep with the same stamp.
- **A sweep settles creations that stayed uncertain.** The
  creation task's retries back off for about 30 seconds, far inside
  `BOXNOW_CREATION_SETTLE_SECONDS`, and the tracking poll only reads
  shipments with a `parcel_id`, so nothing else asks BoxNow again.
  `settle_uncertain_boxnow_creations` (every 15 minutes, fanned out per
  tenant by `tenant.tasks.fanout_settle_uncertain_boxnow_creations`,
  suspended stores included) runs
  `BoxNowUncertainCreation.settle_uncertain_creation` for each shipment with no
  parcel whose `creation_uncertain_at` is older than the settle time and
  whose creation is not in flight:
  - an order that ships nothing (`Order.ships_nothing`: canceled, deleted, or its
    payment refunded in full, which leaves it PROCESSING): its shipment is
    cancelled as a canceled order's creation would
    (`_cancel_unsent_shipment`): a parcel BoxNow lists is cancelled there
    and recorded, none is a local cancel. A refund's cancel leaves a staff
    note on the order: a refund that fails or is reversed makes it payable
    again, and only "Create BoxNow parcel now" creates its parcel then. An
    order whose refund was reversed before the cancel is left for the next
    run, which settles it as a live order's creation. A refusal is reported
    (`report_cancel_refused`: an ERROR line and a staff note on the order, for a
    deleted one the email `ops.voucher_not_canceled`)
    and ends the uncertainty wherever it is met, by the sweep or by the
    creation task (`_cancel_unsent_shipment` ends it), so it is
    reported once;
  - a live order: under the creation's own claim, the order is looked up by
    `orderNumber`. One live `new` parcel created for this shipment's terms
    is saved (`_persist_parcel`); nothing listed settles it as not created,
    the stamp is cleared and staff get the creation alert ("Create BoxNow
    parcel now"), unless the creation task already alerted them about the
    last failure (`last_error["staff_alerted"]`, written by
    `record_staff_alerted` and dropped when a new attempt takes the claim); anything else is handed to staff with what
    BoxNow lists. A lookup BoxNow refuses (a deterministic answer) ends
    the uncertainty and alerts staff at once; one BoxNow does not answer is
    left for the next run, with no escalation after N runs: an outage
    resolves by itself and every BoxNow task meets it. The client counts as
    no answer a 5xx, a timeout and a 429 from the token endpoint as well as
    from the API (`BoxNowRetryableError`); only a real refusal of the
    credentials (401, 403, 400 `invalid_client`) is a `BoxNowAuthError`.
    That one says nothing about a parcel either: the shipment keeps its
    stamp, the run stops (the store's other shipments would fail the same
    way) and staff hear once per `BOXNOW_CREDENTIALS_ALERT_INTERVAL_SECONDS`
    (`alert_credentials_refused`); the shipments settle by themselves once
    the credentials work again. A canceled order's cancel that meets it in
    the creation task is reported as that cancel and keeps its stamp.
    Before acting on anything but a take-over (which re-reads the order
    itself), the order is read again under its lock, and the decision and
    the settle (claim and stamp cleared) are one locked step
    (`_settle_unless_canceled`), so no cancel lands between them: one
    canceled while BoxNow answered goes to the canceled-order branch.
  - **A parcel BoxNow may hold keeps the order's delivery locked.** A
    take-over refused (`not_taken_over`) and a lookup BoxNow refuses clear
    their claim and uncertain stamp but stamp `metadata["staff_check_at"]`
    (`BoxNowMintClaims`). A parcel minted after a cancel is locked from the
    moment `_persist_parcel` records its `minted_after_cancel` entry until
    BoxNow accepts the cancel (`canceled_at_boxnow`), whether the cancel
    fails, is still running or its worker stopped; a parcel a race minted
    beside the saved one (`orphan_delivery_requests`) stays locked after the
    saved one is canceled (`BoxNowMintClaims.holds_an_unresolved_parcel`).
    `has_live_voucher` honours all of them even on a canceled shipment (§3.3
    of `creation-address.md`). Staff release them with the shipment's
    **Release the delivery lock** action once they have checked BoxNow (it
    marks the entries `staff_resolved_at`, except a parcel whose cancel is
    still running, which keeps the reissue guard above; one parcel recorded
    in both lists counts once). "Create BoxNow parcel now" is refused while
    such a parcel is unresolved and clears only the staff check; persisting a
    parcel clears the stamp. The reissue reset and the creation claim refuse
    it again under the shipment lock with `BoxNowUnresolvedParcelError`, so
    nothing mints over an unresolved parcel; the creation task answers
    `unresolved_parcel`, alerts staff with the release as the remedy and does
    not retry.
  The creation task names a canceled order's outcome as a cancel: status
  `order_canceled` (or `shipment_canceled`, also for a shipment canceled
  before the creation ran) instead of "created", and a
  refused cancel (`BoxNowCancelRefusedError`) is reported as the cancel it
  is, never with the creation alert, whose remedy would be wrong. ACS does
  not have this case: a voucher request of unknown outcome is never
  cancelled or re-sent automatically, it waits for staff (§5.1 of
  `shipping-acs.md`).
- **A rate limit is waited out, not multiplied.** A 429 from BoxNow
  (the token endpoint or the API) is a `BoxNowRetryableError` carrying
  `retry_after`: BoxNow's `Retry-After` (seconds or an HTTP-date), or
  `BOXNOW_RATE_LIMIT_DEFAULT_SECONDS` without one, at most
  `BOXNOW_RETRY_AFTER_MAX_SECONDS`. Every BoxNow task's retry
  (`tasks.BoxNowTask`, for `autoretry_for` and `self.retry` alike) waits at
  least that long. The client also records the wait for the store
  (`BoxNowClient.rate_limited_for`): until it is over the tracking poll
  dispatches nothing, a poll already dispatched makes no call (the next
  batch polls it again), and the settle sweep skips its run; a sweep run
  that meets a 429 stops there.
- **Lock order: the order, then the shipment** ([§5](shipping.md)).
  Every BoxNow path that locks both takes them through
  `shipping.locks.lock_with_order`: the creation's phase 1,
  `_persist_parcel`, the settle sweep, the webhook and the tracking poll,
  so no two of them wait on each other the other way round
  (`TestEveryPathLocksTheOrderFirst` and `TestTheSweepLocksTheOrderFirst`
  fail for any path that goes back to a joined
  `select_for_update().select_related("order")`). `cancel_shipment` locks
  the shipment alone, and an order cancel calls it after its own
  transaction has committed ([§7.1.2](cancel.md)), so it never runs under
  the order's lock.
- **The tracking poll asks in the shipment's payment mode.**
  `sync_shipment_state` calls `GET /api/v1/parcels?parcelId=` with
  `paymentMode` set to the shipment's `payment_mode`. Both BoxNow sources
  give the parameter a default of `prepaid` (the OpenAPI file's
  `PaymentMode` schema, which the query parameter references; API Manual
  v7.2, §6.5.3) and neither exempts a `parcelId` query, so a call naming
  no mode would, as documented, not list a cash-on-delivery parcel: its
  states would never reach the shop. Naming the mode the parcel was
  created with is right either way. **Tried on stage:** for
  a COD parcel, `parcelId` and `orderNumber` lookups naming no mode both
  listed it, `paymentMode=cod` listed it, and `paymentMode=prepaid` did
  not. So stage does not apply the documented default and the filter
  itself works; the documents say otherwise, and production was not
  tried, so the poll names the mode.
- **An expired parcel is still polled**, every `RETURNING_PARCEL_POLL_HOURS`
  (6) until `RETURNED_PARCEL_WATCH_DAYS` (60) after its last event: it is on
  its way back to the store, and a lost `returned` webhook would hide its
  return receipt ([§7.4](fiscal-return-receipts.md)). Every other final state
  ends the polling.
- **One cancel rule**: `BoxNowCancellation.can_cancel_shipment`. A shipment
  with no `parcel_id` can cancel (the paragraph above says how); a parcel
  cancels only while it is `new` (BoxNow answers P420
  otherwise); an already `canceled` one, sent to BoxNow or not, is a no-op
  that changes nothing, `cancel_requested_at` and the
  `metadata["cancellations"]` log included (BoxNow: "Canceling a canceled
  parcel has no effect", §3.7, p. 15). `cancel_shipment`,
  the order's `canBeCanceled` and the shipment admin's two cancel
  actions ("Cancel parcels via BoxNow API" on the list, "Cancel parcel
  via BoxNow API" on the detail page) all read it, so the admin skips or
  refuses exactly what the service would refuse.
- "Download voucher PDFs (zip)" (shipment list action) returns the
  archive `BoxNowLabels.fetch_labels_zip` builds: one cached
  `fetch_label_bytes` call per parcel, a shipment with no parcel left
  out, a label that fails reported and the rest still bundled (the
  counterpart of `AcsDocuments.fetch_labels_pdf`).
- **The compartment size is derived from the products' dimensions**
  (`src/shipping_boxnow/packing.py`). `Product.length` / `width` / `height`
  are nullable `Distance` fields (stored in metres, edited in cm, mm, m or
  inch next to the weight in the product admin; not in the API, nothing
  outside the server reads them). Limits are `COMPARTMENT_LIMITS_CM`
  (`src/shipping_boxnow/enum/compartment_size.py`), BOX NOW's published sizes
  (https://boxnow.gr/en/faq): Small H8, Medium H17, Large H36, all W45 x
  L60 cm. The FAQ also lists a Mini (H8 x W24 x L60); the partner API has
  no value for it (manual v7.2, error P406: "one of required sizes 1, 2 or 3
  (Small, Medium or Large)", and the OpenAPI spec 1.68, both under
  `boxnow.gr/media/hidden/`), so it is booked as Small. The
  20 kg weight limit stays on `ShippingRate.max_weight_grams`. The rule is
  conservative, never undersizing: each unit lies on its smallest side
  (height = smallest dimension), its other two sides must fit W45 x L60,
  and units are stacked (no side-by-side packing), so the parcel's height
  is the sum of the units' heights; the answer is the smallest size whose
  height holds the stack. Dimensions compare at millimetre precision
  (metres are floats). `create_shipment_row` stores the result on
  `BoxNowShipment.compartment_size`, which goes out as
  `items[].compartmentSize`.
  **The checkout supplies no size** (the server owns it; a client that
  sends `boxnowCompartmentSize` is ignored, not rejected).
  **Products without dimensions** get the store's
  `BOXNOW_DEFAULT_COMPARTMENT_SIZE` setting (1 = Small by default, 2 and 3
  allowed, validated). A cart with some measured and some unmeasured items
  takes the larger of the derived size and that setting; with every item
  measured the derived size wins. The free gifts a cart is entitled to
  (`promotion.engine.benefits.gift_pairs`) are added to the cart's lines everywhere the
  parcel is weighed or sized (the quote, order verification and creation,
  the shipment row, the options flag, the locker search), because they become
  physical order lines. A gift the engine leaves out (sold out) adds nothing;
  one lost to a later stock race only makes the booked size larger.
- **Each locker's compartment sizes and availability come from BOX NOW's
  public locker catalogue**, not the partner API: its destinations carry
  neither, and its `requiredSize` filter returns the same lockers for every
  size (checked on production). The catalogue is the file BOX NOW's own map
  widget reads, `BOXNOW_LOCKER_CATALOGUE_URL` per country
  (`BOXNOW_LOCKER_CATALOGUE_COUNTRIES`): a JSON object of locker id to
  `address, id, lat, lng, postalCode, probability, sizes, title`. **BOX NOW
  documents neither the file nor its shape**; they are the widget's
  internals, the same data its official picker filters on, and the question
  to BOX NOW is open. `shipping_boxnow.catalogue` therefore validates it
  strictly (`CATALOGUE_SCHEMA`); on any fetch or shape failure it logs an
  ERROR naming the country and keeps the stored sizes. The hourly
  `sync-boxnow-locker-catalogue` task (`sync_boxnow_locker_catalogue`) sets
  `BoxNowLocker.compartment_sizes` and `availability_probability` of the
  active lockers: **a locker lists a size by exact membership**, as the
  widget's `acceptLocker.js` does (a bigger compartment is not assumed to
  take a smaller parcel), and one the catalogue lacks is **unknown**: empty
  sizes, its ids logged at WARNING. `limitedAvailability` is
  `probability < BOXNOW_LIMITED_AVAILABILITY_BELOW` (0.87, the widget's
  threshold), false when unknown.
  **Sizes exist only for BOX NOW's live network.** The catalogue describes
  production lockers; a store on BOX NOW's stage environment
  (`Tenant.box_now_live_mode` off, read through `box_now_credentials()`)
  holds stage ids, a different id space whose numbers collide with
  production's (stage 5 and production 5 are different lockers, found on
  the demo store). So `shipping_boxnow.catalogue.sizes_exist()`
  gates everything below: the sync resets a stage store's lockers to
  unknown instead of applying the file, and the `compartmentSize` filter,
  the quote's size and the order refusal do not apply to it (its lockers
  list no sizes and no locker is refused for one). A live store still
  refuses a locker whose sizes are unknown.
  `GET /shipping/boxnow/lockers` takes `compartmentSize` (1 to 3) and
  returns `compartmentSizes` and `limitedAvailability` per locker;
  `POST /cart/quote` names the cart's `compartmentSize` on a BOX NOW pickup
  option (null elsewhere, and on a store that is not live). **Order
  creation on a live store refuses a locker that does not list the cart's
  size** with 400 `pickup_point_too_small` on `boxnowLockerId`, and one
  whose sizes are not known with `pickup_point_size_unknown`
  (`ShippingCarrierInterface.assert_pickup_point_fits` raising a
  `shipping.interfaces.PickupPointUnfit`, run in the locked quote; the
  quote answers the same codes).
  A locker is unknown only until the catalogue names it: each store keeps
  the last catalogue it applied for `BOXNOW_LOCKER_CATALOGUE_KEEP_SECONDS`
  (3 hours, `remember_catalogues`), and a partner sync that creates lockers
  (the daily one, the admin button, the resync an order for a locker the
  table lacks runs) applies it again at once
  (`apply_remembered_catalogues`), so a locker BOX NOW added is sized
  before the next hourly run when the catalogue already lists it.
- **The locker writers take turns** (`src/shipping_boxnow/locks.py`,
  `writing_lockers`). The partner sync's batches and its absence update,
  the catalogue's `bulk_update` and the stage-store reset each write many
  `BoxNowLocker` rows in one transaction, in an order of their own, and
  the daily sync and the hourly catalogue both run at 02:00: PostgreSQL
  killed the catalogue as a deadlock five nights of seven (django #896).
  Every such transaction first takes the store's advisory lock
  (`core.db.locks.held_across_calls`, keyed by the schema), so the second
  writer waits for the first one's commit: one sync batch, or one
  country's changed lockers for the catalogue (the whole network the
  first time a store applies it). The locker admin's bulk delete takes
  the lock too, and a catalogue with nothing to change takes none. A wait that
  outlasts the statement timeout raises `LockWaitRanOut`, which both tasks
  (`sync_boxnow_lockers`, `apply_boxnow_locker_catalogue`) retry with
  backoff instead of dropping the run until its next schedule. The one
  exception is the catalogue a sync applies at its end: the sync's
  absences are committed by then (the task runs outside any transaction), so a retry would count them twice, and
  the sync logs the wait and leaves the new lockers to the hourly run.
- **A locker is withdrawn after N daily syncs without it**, not at the
  first absence: the partner list churns by a few percent a day.
  `BoxNowLocker.consecutive_absent_syncs` counts the absences, a locker the
  partner returns is reactivated and reset, and
  `BOXNOW_LOCKER_ABSENT_SYNCS_BEFORE_DEACTIVATION` (3: about 48 hours at the
  daily 02:00 sync; derive it again when that cadence changes) deactivates
  it. A partner list that is empty or smaller than
  `BOXNOW_LOCKER_SYNC_MIN_FRACTION` of the active lockers is an error
  response: ERROR logged, no counter moved, nothing deactivated.
- **A cart that fits no compartment is refused at checkout**, next to the
  weight cap: `ShippingRates.assert_available(items=...)` asks the
  adapter (`ShippingCarrierInterface.assert_parcel_fits`, no limit by
  default) and a `ShippingParcelTooLargeError` becomes the 400
  `invalid_order_data` ("The cart is too large for the selected shipping
  method.") on `shippingProviderCode` from order creation, and the quote
  answers it as `shipping_parcel_too_large`. `/shipping/options` finds the cart the
  way every cart endpoint does (`X-Cart-Id`, or the signed-in user's
  cart; `CartService`) and flags each option the cart does not fit with
  `exceeds_parcel_size`, by the same `assert_parcel_fits` rule. The option
  is still listed. With no cart, or an unknown one, it is always false.
  The response varies by cart, so a shared cache in front of this route
  must not serve it across carts.
  `POST /shipping/boxnow/lockers/nearest` (the closest-locker lookup)
  derives its `requiredSize` the same way, from the cart at `X-Cart-Id`
  (the store default when there is none) and refuses a cart that fits no
  compartment with 400 `parcel_too_large`; the body names no size. BoxNow's own refusal (P422 address not found, P423 no
  locker near it) is a 400 with BoxNow's `code`. BoxNow giving no answer
  (a `CarrierUnavailableError`: a 5xx, a timeout, a connection or auth
  failure, no credentials) is a 503 `carrier_unavailable`
  (`shipping.api_errors.CarrierUnavailable`) whose `detail` is written for
  a client; the error text goes to the log. The agent gateway reads
  only the status, so an outage never reads as "no locker nearby". The
  storefront's locker picker is its own, filtered by the quote's
  `compartmentSize`; it needs no partner id, which the store
  config (`tenant/resolve`) therefore does not carry. The partner id stays
  on the tenant for this API's own BoxNow calls. The same 503 answers an outage on ACS address
  validation and on every staff cancel endpoint: the carriers' own
  (`cancelBoxNowShipment`, `cancelAcsShipment`) and the order's
  provider-agnostic `shipment_cancel` (`src/order/views/order/fulfilment.py`), all
  through
  `shipping.api_errors.unanswered`.
  A refusal raised here with no carrier call because the same work is
  already running (`shipping.exceptions.CarrierBusyError`: `BoxNowBusyError`
  for a creation or cancel in flight or a creation still settling,
  `AcsBusyError` for a voucher mint or cancel in progress) is a 409
  `carrier_request_in_progress` (`shipping.api_errors.CarrierBusy`) whose
  `detail` is the refusal's own text, which says what to wait for.
  `CarrierBusyError` is a `CarrierUnavailableError`, so Celery retries it
  and a customer cancel still answers `courier_unreachable`.
- **BoxNow is on only when its credentials and warehouse are set**: client
  id, secret, partner id and warehouse id
  (`shipping_boxnow.services.common.missing_credentials`, one rule for
  `is_configured` and the parcel creation). The warehouse goes out as
  `origin.locationId` and is never replaced by a stand-in; a store that
  left one empty has BoxNow hidden at checkout, and a parcel for an order
  placed before that raises `BoxNowConfigError` naming the field.
  `box_now_notify_phone` is optional (BoxNow's integration manual, §4.4
  "Request a delivery", asks for the sender's name only): it is sent as
  `origin.contactNumber` when set and omitted otherwise.
- Webhook handler: `BoxNowTracking.apply_webhook_event` — idempotent on
  `webhook_message_id`.
- The webhook view (`src/shipping_boxnow/views/webhook.py`) answers 400 (BoxNow
  does not retry) to any body it cannot read as a JSON object: bytes that are
  not UTF-8 (decoded strictly first, RFC 8259 §8.1 — `json.loads` on bytes
  would sniff UTF-16/32, while the signed-data extractor walks the raw bytes),
  invalid JSON, JSON nested past the decoder's stack, or valid JSON that is not
  an object (`[]`, `"x"`, `null`), rather than raising inside the
  unauthenticated view and answering 500, which BoxNow retries.
