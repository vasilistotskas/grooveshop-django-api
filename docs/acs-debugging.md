# Debugging ACS

How to find out what happened with ACS (the courier), and how to resolve a voucher whose request went
wrong. Read this before you debug an ACS incident or change how ACS calls are recorded or retried.

Every ACS call goes through `AcsClient._call` (`src/shipping_acs/client.py`), so everything below follows
from what it records (`src/shipping_acs/observability.py`).

The LogsQL queries are for VictoriaLogs. Add `schema:<store>` to scope one store. If your pipeline nests
the JSON under `log.`, write `log.acs_alias`.

## What is recorded

### One log line per call

Logger `shipping_acs.client`, message `ACS call <alias> outcome=<o> http_status=<n> duration_ms=<n>`.
These fields are top-level keys of the JSON log object:

| Field | Meaning |
|---|---|
| `acs_alias` | the ACS alias, such as `ACS_Issue_Pickup_List` |
| `outcome` | `ok`, `business_error`, `retryable`, `auth`, `transport`, `unexpected` |
| `duration_ms` | wall time, waiting for a request slot included |
| `http_status` | absent when no response arrived |
| `error_message` | ACS's `ACSExecutionErrorMessage`, or the value row's `Error_Message` |
| `voucher_no`, `pickup_date`, `pickup_list_no`, `reference_no`, `order_id` | identifiers in the call; omitted when absent |
| `schema` | the store |

| Outcome | Level | Means |
|---|---|---|
| `ok` | INFO | success |
| `business_error` | WARNING | ACS refused, in the envelope or the value row |
| `auth` | WARNING | HTTP 403 or 406 |
| `retryable` | WARNING | 5xx, or ACS saying it could not reach its own system |
| `transport` | WARNING | connection error, timeout or a full request cap |
| `unexpected` | ERROR | a non-JSON body, another 4xx, or a non-ACS exception |

The outcome says how the call failed, not whether ACS executed it: see
[unknown outcomes](#a-voucher-request-with-an-unknown-outcome). Credentials never reach the log or the
database.

### The call history

`AcsApiCall` (admin: **ACS API Calls**, platform superusers only, because the payload still holds the
recipient's name, address and phone).

- It stores alias, outcome, HTTP status, duration, ACS's message, the redacted and size-capped request and
  response, and the voucher, order, pickup date and reference concerned. PDF and base64 bodies are
  replaced by `<N chars omitted>`.
- A successful tracking read (`ACS_Trackingsummary`, `ACS_TrackingDetails`) is kept
  `ACS_API_CALL_POLL_RETENTION_DAYS` (14). Every other row is kept `ACS_API_CALL_RETENTION_DAYS` (90).
  `purge_expired_acs_api_calls` deletes daily.

### Pickup-list runs

`AcsPickupListRun` (admin: **ACS Pickup List Runs**, visible to store staff), one row per attempt whatever
its outcome, the admin's "Issue ACS pickup list now" included. A run skipped because another holds the lock
writes nothing.

It records the date, start time, outcome (`issued`, `adopted`, `nothing_to_issue`, `blocked_unprinted`,
`blocked_unprinted_silent`, `error`), the candidate vouchers, what ACS named unprinted, what is unprinted
locally, ACS's message, the error, the `AcsPickupList` if any and who pressed the button (empty for the
weekday 16:30 task).

### The shipment timeline

**ACS Shipments** → a shipment → **Diagnostics** → **Timeline**: row created, label printed, every
pickup-list run that had the voucher as a candidate and how it ended, the list it is on, tracking events and
the last ten ACS calls naming the voucher. The order page's ACS Shipment panel links to it.

## Common questions

### Why was no pickup list issued on date X?

1. In **ACS Pickup List Runs**, filter by pickup date. The outcome says why:

   | Outcome | What it means and what to do |
   |---|---|
   | `blocked_unprinted` | ACS named unprinted vouchers (`unprinted_vouchers_acs`). Print their labels, then **Issue ACS pickup list now** |
   | `blocked_unprinted_silent` | ACS named nothing, no list was adopted from `ACS_Get_Pickup_Lists`, and every candidate is unprinted locally (`unprinted_vouchers_local`). Same fix. It happens when a voucher stays unprinted into a later day |
   | `nothing_to_issue` | no candidate, or only dead vouchers (`check_stale_acs_shipments` owns those) |
   | `error` | read `error_message`. ACS saying nothing while a candidate is printed locally is an error on purpose |
   | no row | the task did not run (`PeriodicTask.last_run_at` of `issue-acs-pickup-list`) or lost the lock |

2. Open the call: **ACS API Calls**, alias `ACS_Issue_Pickup_List`, that date. `response` has the exact
   answer (`PickupList_No`, `Unprinted_Found`, `Error_Message`).
3. LogsQL: `acs_alias:ACS_Issue_Pickup_List pickup_date:2026-10-28`

### Is voucher V printed and on a list?

Search the voucher in **ACS Shipments**.

- `Label printed at` mirrors a print made through us. A label printed in ACS's own portal never reaches it,
  and a customer's own download never counts. With `ACS_SINGLE_DOWNLOAD_MARKS_PRINTED` off, only the bulk
  print counts.
- `Pickup list` is the manifest.
- The Timeline lists the runs that had it as a candidate, and whether ACS or the local flag called it
  unprinted.
- To ask ACS: **ACS API Calls**, search the voucher, alias `ACS_Pickup_List_Display_Voucher`.

LogsQL: `voucher_no:7227891111 | sort by (_time)`

### What did ACS answer for call Y?

In **ACS API Calls**, filter by alias, outcome and date, search the voucher or reference, and open the row:
`request_params`, `response`, HTTP status, duration. The log line has the outcome and `error_message`, not
the payloads.

LogsQL: `acs_alias:ACS_Create_Voucher outcome:business_error`

### Why did tracking stop?

1. In the shipment's Timeline, find the last tracking event and the last `ACS_Trackingsummary` and
   `ACS_TrackingDetails` calls. Failing calls show their outcome.
2. **No calls at all** means the poller skipped it:
   - the shipment is not due yet (`next_poll_at`), or `poll_acs_tracking_batch` is not running;
   - its state is delivered, canceled, lost, returned to the store or still being created;
   - its order is DELIVERED, COMPLETED, CANCELED, RETURNED or REFUNDED. Some are still followed: a return
     whose receipt still stands in myDATA, and a parcel the order replaced
     (`RETURNED_PARCEL_WATCH_DAYS`).
3. No event for `ACS_STALE_SHIPMENT_DAYS` days is reported by `check_stale_acs_shipments`. A voucher ACS
   never scanned looks like this. The Tracking tab shows `Stale alert sent` and `Last event at`.

LogsQL: `acs_alias:ACS_TrackingDetails voucher_no:<V> | sort by (_time)`

### An ACS 406 or auth storm

ACS answers 406 to overlapping calls from one account. `acs_request_slot` bounds that, and `AcsAuthError`
is retried. A storm is those failing anyway.

- Rate, over the last hour: `outcome:auth | stats by (acs_alias) count()`.
- Spread across aliases and stores means the account or IP: a wrong `AcsApiKey`, or an IP missing from ACS's
  allow-list.
- One alias or store means concurrency. Compare `duration_ms` of the neighbouring `ok` calls, since long
  calls hold the slot.
- In **ACS API Calls**, filter outcome "Auth-layer rejection".

### COD reconcile

`reconcile_acs_cod_payouts` (daily) calls `ACS_COD_Beneficiary_Info` and writes `AcsCodPayout` rows. Check
the call in **ACS API Calls**, then **ACS COD Payouts** for the rows and their reconciliation state.
`alert_unremitted_cod_payouts` reports an overdue payout.

LogsQL: `acs_alias:ACS_COD_Beneficiary_Info | sort by (_time) desc | limit 20`

## A voucher request with an unknown outcome

`ACS_Create_Voucher` has no idempotency key and no duplicate error, and no ACS call finds a voucher by our
reference before it is on a pickup list (`ACS_POD_FROM_REFERENCE_NO` needs a finalised voucher; ACS manual,
April 2026, p. 7-9 and 21-22). So a second request mints a second voucher, and the client sorts every failure
by whether the request may have reached ACS (`AcsClient._exchange`).

| Failure | Class | What the mint does |
|---|---|---|
| a connection never made (`ConnectTimeout`, or a `MaxRetryError` from a refused connection or DNS lookup), or a full request cap | `AcsRetryableError` | releases the claim, Celery retries |
| 403 or 406 | `AcsAuthError` | releases the claim, Celery retries (p. 1-2) |
| a voucher hold in force (`Not sent: …`) | `AcsVoucherRequestHeldError` | not sent: stamps `voucher_request_held_at`, sent later ([held requests](#voucher-requests-held-while-acs-is-failing)) |
| any other `ACSExecution_HasError`, or a value row `Error_Message` | `AcsAPIError` | ACS refused: releases the claim, `ops.shipment_rejected` ("fix the address") |
| any other 4xx that is not ACS's envelope | `AcsUndocumentedHttpError` | releases the claim. A held order stays held while a hold is in force; any other gets `ops.shipment_rejected` with "send the request again" |
| `ReadTimeout`, another `ConnectionError` (a dropped connection), any 5xx, a non-JSON 200, or `ACS:Error Creating Client Connection` | `AcsOutcomeUnknownError` | **unknown** |
| an unclassified exception, a 200 with neither `Voucher_No` nor `Error_Message`, or a claim older than `_MINT_CLAIM_TTL_SECONDS` (a worker died between request and save) | | **unknown** |

A read of the stations or of a tracking with an unknown result is repeated by its task. A price asked for at
the checkout falls back to the store's own rate and is kept as failed for a short time (`live_quote.py`).

### What the unknown state does

- It sets `AcsShipment.voucher_request_unknown_at`, drops the claim and keeps the claim's value as
  `metadata["unknown_request"]`, which identifies the request. Every resolution removes both.
- It notes the order, sends `ops.acs_voucher_request_unknown` once, and counts on the dashboard ("ACS voucher
  requests to check", `attention=voucher_unknown`) whatever the email switch says.
- Every later `create_voucher_for_order` (task, retry, re-dispatch, "Issue ACS voucher now") raises
  `AcsVoucherRequestUnknownError` without calling ACS. The task returns
  `{"status": "voucher_request_unknown"}`.

LogsQL: `phase:phase2_outcome_unknown` or `phase:phase1_stale_claim`.

### Resolve it

First look in the ACS portal for a voucher with `Reference_Key1` = the order id, created around
`voucher_request_unknown_at`. The call itself is in **ACS API Calls** (alias `ACS_Create_Voucher`, the order
id, outcome `transport`, `retryable` or `unexpected`, no response). Then act on the shipment:

| Action | When | What it does |
|---|---|---|
| **Adopt ACS voucher** (number) | ACS made the voucher | saves it, fetches multipart children, never calls `ACS_Create_Voucher` |
| **No voucher at ACS: request again** (note: how you checked) | ACS made none | clears the state, queues the mint once. For a shipped order with no number it asks whether the parcel is still here |
| **No voucher needed: close** (note) | the shipment is CANCELED, or the order canceled, refunded, shipped or on another tracking number | ends the check. Nothing is sent to ACS |

"Issue ACS voucher now" on such a shipment points to the action that applies.

**Adopting is refused** when any shipment carries the number (its voucher, a child, a previous or duplicate
voucher). Checks run again under the row lock.

- ACS must hold the number for the store: an `ACS_Trackingsummary` row (p. 18-19), or an open "voucher
  matching no order". One exception: a number recorded on this shipment as our own unused voucher that ACS
  refused to delete, which still needs "Confirmed by hand".
- It must be this order's. The only automatic yes is the summary's `recipient` equal to the
  `Recipient_Name` the lost request sent (without accents, case or extra spaces), while no other waiting order
  sent the same name.
- Everything else needs **Confirmed by hand** with how you checked: a different or masked name, no recipient
  (the manual's example is masked and documents no format), a number known only from a refused pickup list,
  or a shared name. The text goes on the order note, and `confirmed_by: "staff"` on the shipment.

**Request again** refuses every order in the close row, except that it allows the "shipped with no number"
case. Adopt refuses canceled and refunded orders: a sent parcel may have left under the lost voucher.

**The shipment stays counted until it is resolved**, because ACS may hold a billed voucher. When you close,
delete that voucher in one of two ways: in the ACS portal before you close, and say so in the note; or, when ACS names it, from
**ACS vouchers matching no order** after you close. That list deletes nothing while an order that may own the
voucher is unresolved, and a shipped order, or one with another tracking number, is such an order until its
check is closed.

### Late answers

- A worker's request can outlive the claim's TTL, another worker records it as unknown, and the first answer
  then arrives with a voucher. While the check is open, that answer saves its voucher and clears the flag
  (history "A late answer saved voucher …", and an order note).
- Once staff resolved the check (request again or close), or a later request is in question, the answer is
  stale. The voucher is deleted at ACS, or kept in `orphan_vouchers` when ACS refuses.
- A state with no recorded request never matches a late answer.
- One case the code cannot see: you delete a voucher in the portal without resolving the check, and the late
  answer arrives first. It saves the deleted voucher.
- Resetting a canceled shipment for a new voucher clears a flag beside a real voucher and keeps one on a
  shipment with none.

## Voucher requests held while ACS is failing

An unknown outcome of a create the store sent starts an `AcsVoucherHold` (admin: **ACS voucher holds**). The
states are in [ACS shipping](order/shipping-acs.md), section 5.1.

- While a hold is in force, no `ACS_Create_Voucher` is sent for the store. The task returns
  `{"status": "voucher_request_held"}`, the shipment gets `voucher_request_held_at`
  (`attention=voucher_held`), and **ACS API Calls** shows no create, because a request not sent is not a
  call.
- A held order needs nothing from staff. Only orders whose request was sent and lost are "to check".

**Why has a hold not ended?** Read its row: `reason` (the last failure: a lost answer, or an HTTP 4xx that
was not ACS's own answer), `failed_trials` (how often the one
request sent first failed that way), and "ACS is asked again after", when `issue_held_acs_vouchers` next
asks ACS a read (`ACS_Get_Pickup_Lists` in the call history), every five minutes until one is answered.

- If ACS is known to answer, press **ACS answers again: send one request**. A second press while one request
  is already allowed sends nothing and says so.
- Only the voucher of the request that has the turn ends a hold. A refusal sends the next held order next; a
  request that never reached ACS gives its turn back at once.
- The sweep sends the held order it tried longest ago, so one order that cannot be sent does not keep the
  rest waiting.
- "No request waits: the next one goes alone" means the hold waits for an order, not for staff. It is not on
  the dashboard.

LogsQL: `"ACS voucher hold"` or `"ACS voucher requests are held"`.

## A voucher ACS names that matches no order

A refused `ACS_Issue_Pickup_List` names every unprinted voucher of the account (p. 14). One that is no
shipment's voucher or child is kept as an `AcsUnrecognisedVoucher` (admin: **ACS vouchers matching no
order**). `ops.acs_unrecognised_vouchers` is sent the first time, and the dashboard counts it until staff
resolve it:

- adopt it from the order's shipment;
- **Delete at ACS** (`ACS_Delete_Voucher`, only while on no pickup list, p. 11-12);
- **Mark as checked**, for one made in the ACS portal, for example.

It may be a lost answer, a duplicate or a portal voucher, and nothing ties it to an order, so nothing is
deleted or adopted automatically. Only a day with candidates calls ACS, so a lone orphan surfaces on the
next such day.

- While a mint of the store is in flight, ACS may be naming the voucher it just made, so the run records
  nothing.
- A shipment that saves a number (mint or adopt) resolves the open row for it, children included. A mint
  that deletes its own duplicate resolves the row as deleted.
- When ACS does not delete one of our own unused answers (refused, lost or failed), it is recorded at once as
  "Found by" our own unused voucher with its shipment (`source = refused_delete`, `duplicate_of`), with no
  email.

**Delete at ACS** (with a note) first turns every expired mint claim into the unknown state, then re-checks
under the row lock. It refuses:

- when a shipment's live voucher or child is this number;
- while a mint is in flight;
- while an order that still needs its voucher is unknown: resolve it first (adopt or request again), because
  a deleted voucher cannot be adopted.

A recorded duplicate (`orphan_vouchers`) or an earlier voucher can be deleted, and so can a voucher while
only orders that need none wait. ACS gives every create a new number, so every request that could return this
voucher is visible to these checks, which is why no store-wide lock surrounds the ACS call.

## Related

[ACS shipping](order/shipping-acs.md) has the pickup list and the shipment rules.
