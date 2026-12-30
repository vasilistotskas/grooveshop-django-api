# API error contract

What an API error looks like on the wire, and how to raise one. Source:
`src/core/api/exception_handler.py` (the handler),
`REST_FRAMEWORK["EXCEPTION_HANDLER"]` in `src/settings/api.py`, and the guards in
`tests/unit/core/api/test_error_code_guards.py`. The code wins over this
page.

## The body

Every error keeps the body DRF gave it and gains two keys (camelCase on the
wire, like every other body):

| Error | Body |
|---|---|
| Plain (`NotFound`, `PermissionDenied`, `Throttled`, any `APIException`) | `{"detail": "...", "code": "not_found"}` |
| Validation (every `ValidationError` given a dict, including `{"detail": ...}`) | the keys as before, plus `"code"` and `"fields"` |

`fields` repeats the field keys, each a list of `{message, code}`, nested
where the serializer nests:

```json
{
  "firstName": ["This field may not be blank."],
  "code": "blank",
  "fields": {
    "firstName": [{"message": "This field may not be blank.", "code": "blank"}]
  }
}
```

- `code` of a validation error is the one code all its errors share, else
  `invalid`. When the body has a field named `code` (a coupon code), the
  top-level key is left to that field and `fields` is the only carrier.
- A nested serializer's field holds the nested object. A `many=True` child
  is keyed by the row's position (`"items": {"1": {"quantity": [...]}}`).
- A `5xx` `APIException` gains `code` only. Anything that is not an
  `APIException` is left to Django (a logged 500), so no exception text
  reaches a client through the handler.
- A bare list body (`ValidationError("...")` raised outside a serializer)
  cannot grow keys without changing type, so it is left as it was. Raise a
  dict instead (`ValidationError({"detail": ...}, code=...)`).
- The schema publishes the shapes as `ApiError`, `ApiValidationError` and
  `ApiFieldError`; plain-error response serializers carry an optional
  `code`.
- A 400 is documented as `ApiValidationError` or `ApiError` (`anyOf`), plus
  the view's own body when it names one, never as one body alone: any view
  can raise a validation error (a body with no `detail`) or a `ParseError`.
  A 404 a view documents with its own body (`B2BErrorResponse`) gets
  `ApiError` beside it, the body of a `NotFound` from `get_object` or a
  feature gate. `core.api.schema.publish_error_schemas` writes both, so a
  view keeps declaring `ErrorResponseSerializer` (a 400 of it becomes
  `ApiValidationError` or `ApiError`) or its own body.
- `ErrorResponse` is `{detail, code}` only. `PaymentProviderError` also
  carries `error` (the provider call's result) on the four order actions
  that call the payment provider, and `CartLineLimitError` `limit` on the
  three that add products to a cart ([below](#cart-capacity)).
- `tests/unit/core/api/test_error_schema.py` checks real 400, 401, 403, 404,
  409 and 429 bodies against what their operation documents (the `documented`
  fixture in `tests/conftest.py`), and `tests/response_contract.py` judges
  every JSON error body a test receives: against the operation's own schema
  where it documents that status, otherwise against `ApiError` or
  `ApiValidationError` (any view can raise one). No operation documents a 405
  or 415; the handler sends the same `{detail, code}` for them. Under
  `STRICT_PREFIXES` (`/api/v1/builder/`) an undeclared status other than
  401/403 fails before its body is judged.

## Raising one

```python
raise ValidationError(
    {"product": _("You must have purchased this product to review it.")},
    code="must_have_purchased",
)
```

- **A code is an identifier, never a message.** Pass it as `code=`, never
  through `_()`. The sentence goes through `_()`, with the English sentence
  as the msgid and the Greek in `src/locale/el`. `must_have_purchased` used to
  be a msgid: the wire carried the Greek translation, and the storefront,
  comparing text, failed in Greek. `test_no_error_code_goes_through_gettext`
  fails on any `_("snake_case")` inside an API exception.
- Snake_case, named for what is wrong, stable once shipped (clients branch
  on it). Reuse a code across call sites when the meaning is the same
  (`insufficient_stock`, `quantity_not_positive`).
- A `dict` given with one `code=` gives that code to every value in it. A
  rule that yields several kinds of error builds each message as an
  `ErrorDetail(message, code)` (see `src/country/address.py`).
- `NotFound`, `PermissionDenied` and `NotAuthenticated` already carry
  `not_found`, `permission_denied`, `not_authenticated`; give a specific
  code when a client tells the cases apart.

## What is coded

Every DRF `ValidationError` carries a `code=` (`test_every_drf_validation_error_has_a_code`
scans the whole project; Django's own `ValidationError` of models and admin
forms is staff-facing and not judged). A raise of a bare name, an error dict
a helper built, is trusted to code its own messages (see
`src/country/address.py`).

A body the parsers refuse is a `ParseError` with its own code, so a client
can tell it from a malformed body (`parse_error`):

- `list_index_too_long` (`core.api.parsers`, set in `DEFAULT_PARSER_CLASSES`): a
  urlencoded form key names a list item with more than
  `MAX_LIST_INDEX_DIGITS` digits (`legalDocuments[1…1]slug`). DRF's
  `parse_html_list` calls `int()` on the index, which Python refuses past
  4,300 digits, so the body used to answer 500. A multipart body cannot reach
  that: Django refuses a part whose headers pass 1,024 bytes first
  (`parse_error`).
- `json_too_deep` (the same module): a JSON body with more than
  `MAX_JSON_DEPTH` objects and lists inside one another, the body itself
  included, the fields a parser keeps as written (a builder `draft`) too. A
  view that names a JSON parser of its own takes it from there.

Not coded, on purpose: `NotFound`, `PermissionDenied`, `NotAuthenticated`
keep their DRF code unless a client tells the cases apart, and the feature
gate stays a bare `not_found` so a switched-off route is indistinguishable
from a missing one.

## Cart capacity

`POST /cart/item` and `PUT /cart/item` (both including an agent's cart token)
and `POST /order/{id}/reorder` return HTTP 400 with `code: cart_line_limit`,
a translated `detail` and the integer `limit` from `CART_MAX_LINES` if the
cart would hold more products than the platform limit. The reorder rolls back
as a whole, and a whole list is refused by its length, before a line is read.
Adding units of a product already there still follows the stock rules.
Reading a cart and placing an order never check its size.

Sign-in and `POST /cart/claim` keep the destination cart's lines and
[merge what fits](order/creation-repeats.md). `mergeWarning` of the cart is
the translated message that some were left out. It is said once, by the first
answer that shows the shopper the cart, whichever request joined the two:
after a sign-in that is often the checkout's quote or the delivery's price,
which answer with no cart. Until then `Cart.products_left_out` keeps it
(`CartService.take_merge_warning`), also through another merge. Every other
answer has null, and so has one to an `X-Cart-Token`, whose reader is the
assistant. The claim's `merged` still says whether units were added
to a cart that already held products.

## A cart's whole list

`PUT /cart/item` takes `{"items": [{"product": 12, "quantity": 2}, ...]}` and
makes it the cart's lines, or changes no line and answers 400. One answer names
every refused line, under its place in the list, counted from `0`:

```json
{
  "items": {"1": {"quantity": ["Not enough stock for ..."]}},
  "code": "insufficient_stock",
  "fields": {
    "items": {
      "1": {"quantity": [{"message": "Not enough stock for ...", "code": "insufficient_stock"}]}
    }
  }
}
```

| Under | Code | The line |
|---|---|---|
| `product` | `does_not_exist` | names no product |
| `product` | `product_unavailable` | asks for units of a product the store does not sell now |
| `product` | `duplicate_product` | names a product an earlier line named |
| `quantity` | `quantity_not_positive` | asks for none: a list removes a product by leaving it out |
| `quantity` | `quantity_too_large` | asks for more than `CART_MAX_LINE_QUANTITY` |
| `quantity` | `insufficient_stock` | asks for units the shopper cannot have |

They are the codes a single add or change is refused with, from the same rules
(`CartLines`, `src/cart/lines.py`). A line that keeps or lowers what the cart
already holds is never refused for its product, its stock or its size: two adds
can make a line longer than one write may ask for. A line of the wrong shape is
refused before these are asked, in the same place and with DRF's own code: no
`product` (`required`), a quantity that is no number (`invalid`), an id no
product can have (`min_value`, `max_value`).

A refusal undoes what the list did, and not what every request of a shopper
does first: the cart's last activity is noted, and a signed-in shopper's
request that names a guest cart has joined it to theirs.

A guest request whose `X-Cart-Id` names a cart it cannot reach (gone, or a
customer's) is refused with `404` `cart_not_found` and creates no cart; a
request that names none still starts a new guest cart, and a signed-in
customer whose header names an old guest cart still writes to their own.

The answer is the cart, read after the list is committed, so that nothing that
takes the cart's row waits for it to be drawn. A merge or a paid order that
takes the cart in between makes the answer `404` `cart_not_found`, although the
list was written.

## Responses a view builds itself

`return Response({...}, status=4xx)` never reaches the handler (DRF only
calls it for raised exceptions), so those keep their own shape. Where a
stable discriminator already existed, `code` now repeats it:

- `{"detail", "reason"}` (cart coupons, quotes, gift
  cards, business profile): `code` equals `reason`. `POST /cart/quote`
  answers a delivery it cannot price this way, with
  `shipping_unavailable`, `shipping_region_unavailable` (the delivery
  reaches the country but not the region's shipping zone),
  `shipping_parcel_too_large` or `shipping_weight_exceeded`
  (`shipping.enum.ShippingRefusal`), so a
  client can drop the selection and go on, and a pickup point that cannot
  be confirmed to take the cart with `pickup_point_too_small` or
  `pickup_point_size_unknown` (`shipping.exceptions.PickupPointUnfit`;
  order creation answers those two as field errors on the carrier's
  location field). A loyalty refusal there carries the loyalty program's
  code when it has one (`loyalty_redemption_too_small`), else
  `loyalty_redemption_invalid`. Order creation keeps `invalid_order_data`
  with the message under
  `fieldErrors.shippingProviderCode` for the same three.
- `{"detail", "error": {"type"}}` (order create and cancel): `code` equals
  `error.type`. Four exceptions, for now, each a 409 with `error.type`
  `invalid_order_data` until the clients in production list the code: an
  order refused because its total changed (`code: total_changed`) or its
  cart changed (`code: cart_changed`), both in `docs/order/creation.md`
  §3.0, one whose cart has an earlier order that was paid or may still be
  (`code: payment_in_progress`, `docs/order/creation-repeats.md`), and one whose buyer was
  shown another version of a legal text
  (`code: legal_document_changed`, `error.documents`;
  `docs/order/creation-records.md` §3.6). The other legal refusal, a
  checkout legal text the store has no text of in the order's language, is
  no exception: a 409 whose `error.type` and `code` are both
  `legal_document_unavailable`, with `error.document` (same section).
- Plain `{"detail"}` responses of the cart, order, account and alert views
  carry a `code` too.

Every other literal-dict error `Response` carries a `code` too
(`test_every_error_response_a_view_builds_has_a_code`); a body that had only
`{"error": "..."}` (notification views, product category images, the settings
API, the editor upload) gained `detail` and `code` beside it. Exempt, because a
provider or another protocol defines their body: the Viva and BoxNow webhook
receivers and the allauth rate-limit response (allauth's own `errors[].code`).
Bodies built from a variable (a serializer's errors, `error_data`) are not
judged; the blog reorder and comment actions now raise instead, so the handler
adds `code` and `fields`.

## A security store that is down

A view that cannot reach a strict cache key (a rate limit that cannot count,
a TOTP replay check, a single-use ticket) refuses the request,
on every route, with **503** and the code `temporarily_unavailable`
(`src/core/middleware/strict_cache.py`; the rule beside
`STRICT_KEY_PREFIXES` in `src/core/cache_backend.py`). The body is the route's own
shape: `{detail, code}` on a DRF view, allauth's
`{status, errors: [{code, message}]}` on `/_allauth/`, OAuth's
`{error, error_description}` on the IdP's `identity/o/api/` endpoints, and an
HTML page anywhere else. Never a 429 and never a 500: a view's own
catch-all re-raises `REDIS_UNAVAILABLE` so the middleware answers it
(`OrderViewSet.create`).

An authenticator whose secret no key in `FIELD_ENCRYPTION_KEYS` opens is
refused with the same answer, by the same middleware
(`core.authenticator_secrets.AuthenticatorUnreadable`): no code can be checked
against it ([`secret-encryption.md`](secret-encryption.md), "When no key opens
one"). The staff sign-in answers for itself, before that middleware: a right
code for the account's other authenticator signs in, any other gets **503**
`staff_login_unavailable` at the token endpoint and an error in the form, on a
page answered 200, at the admin login.

## Temporary 503s with Retry-After

A 503 whose cause is ours and passes on its own says when to try again in
`Retry-After` (DRF sends it from the exception's `wait`), names no field,
and keeps the body `{detail, code}`. A client retries the same request
after that delay (the idempotency middleware stores no 5xx, so the same
`Idempotency-Key` runs again) and never asks the shopper to change a
choice for it:

- `pickup_point_check_unavailable` (`shipping.api_errors.
  PickupPointCheckUnavailable`, `POST /order`): the order names a pickup
  point its carrier's catalogue does not hold, and Redis failed after the
  order throttles counted the request but before the resync guard was
  taken, so the point could not be looked for again
  (`pickup_points.pickup_point_address`). `Retry-After` is
  `PICKUP_POINT_CHECK_RETRY_AFTER_SECONDS` (30 s). No order is created and
  no resync runs. A Redis outage that lasts the whole request never gets
  this far: the fail-closed order-create throttles refuse it first with
  `temporarily_unavailable` ([a security store that is down](#a-security-store-that-is-down)), so
  a client retrying `POST /order` treats both codes as "try again".

`carrier_unavailable` (`shipping.api_errors.CarrierUnavailable`) is the
courier's outage, a 503 without `Retry-After`.

## Which codes are returned (monitoring)

Every request writes one access line (`src/core/middleware/access_log.py`), and
an error response's line names its `code`. It is read from the response,
not in the handler, because the handler sees only raised errors and the
order, cart and payment views build most of theirs themselves; the access
line sees both, once each. In production it is one JSON object (the
`JsonFormatter` in `src/core/logging.py`), which VictoriaLogs stores under
`log.*`:

```json
{"level": "INFO", "logger": "core.middleware.access_log",
 "schema": "webside", "correlation_id": "…",
 "message": "POST api/v1/order/<int:pk>/create_checkout_session 400 812.4ms checkout_session_failed",
 "method": "POST", "route": "api/v1/order/<int:pk>/create_checkout_session",
 "status": 400, "duration_ms": 812.4, "db_queries": 14, "db_ms": 233.1,
 "code": "checkout_session_failed"}
```

- `route` is the URL pattern, never the path; `schema` is the store. No
  message text, body or query string is logged, and the one header that
  is, `correlation_id`, is the only client-controlled value in the line.
  It is the client's `X-Correlation-ID` when one is sent (a UUID the
  storefront mints otherwise), bounded by `CorrelationIdMiddleware`: C0
  control characters and DEL are removed, the result is cut to 64
  characters and then stripped of spaces at its ends, and an id that is
  empty or `-` (how "no id" is written) is replaced by a new UUID. No
  other character is checked, so it can hold personal data; the JSON
  formatter escapes it, so it
  cannot add a field or a line, and it must be treated as untrusted when
  read back (never as a key, a path or a template).
- `db_queries` and `db_ms` are what the request cost the database: the number of
  queries it ran on any configured alias and the time spent in them, measured
  by `src/core/db_cost.py` (a `connection.execute_wrapper` per alias, about 1
  microsecond per query). `duration_ms` minus `db_ms` is Python, Redis and
  outbound calls. A `MonitoredTask` completion or failure line carries the same
  two fields and its own `duration_ms`. Queries a view hands to a thread other
  than the request thread are not counted.
- `level` is `WARNING` for a 5xx and `INFO` otherwise. `django.request`
  still logs every 5xx at `ERROR` (with the traceback when an exception
  caused it); the access line never repeats the traceback.
- `code` is present only on a 4xx/5xx DRF response whose body has a string
  `code`. A Django error page (an unhandled exception's 500, an unknown
  host's 404) and a body whose `code` key is a field (a coupon code) have
  none.
- The log alerts in grooveshop-infrastructure
  (`manifests/app-constructs/victoria-metrics/logs-alerting/vmrule-grooveshop-logs.yaml`)
  count `log.code` per route, so **renaming a code silently drops it from
  its alert**: change the rule in the same change set. Query by hand with
  `_time:1h kubernetes.pod_namespace:="grooveshop" log.code:*
  | stats by (log.code, log.route, log.status) count()`.
