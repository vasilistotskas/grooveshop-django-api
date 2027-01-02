# API error contract

What an API error looks like on the wire, and how to raise one. Read it before you raise an error, build an
error response in a view, or rename a code.

Source: `src/core/api/exception_handler.py`, `REST_FRAMEWORK["EXCEPTION_HANDLER"]` in `src/settings/api.py`,
and the guards in `tests/unit/core/api/test_error_code_guards.py`. The code wins over this page.

## The body

Every error keeps the body DRF gave it and gains two keys, camelCase on the wire.

| Error | Body |
|---|---|
| Plain (`NotFound`, `PermissionDenied`, `Throttled`, any `APIException`) | `{"detail": "...", "code": "not_found"}` |
| Validation (every `ValidationError` given a dict, `{"detail": ...}` included) | The field keys as before, plus `"code"` and `"fields"` |

`fields` repeats the field keys, each a list of `{message, code}`, nested where the serializer nests:

```json
{
  "firstName": ["This field may not be blank."],
  "code": "blank",
  "fields": {
    "firstName": [{"message": "This field may not be blank.", "code": "blank"}]
  }
}
```

- The top-level `code` is the one code all errors share, else `invalid`. A body with a field named `code` (a
  coupon code) keeps that field, and only `fields` carries the codes.
- A nested serializer's field holds the nested object. A `many=True` child is keyed by the row's position
  (`"items": {"1": {"quantity": [...]}}`).
- A `5xx` `APIException` gains `code` only. Anything that is not an `APIException` is a logged `500` with no text
  of ours, so no exception text reaches a client.
- A bare list body (`ValidationError("...")` outside a serializer) is left as it is. Raise a dict instead:
  `ValidationError({"detail": ...}, code=...)`.

### In the OpenAPI schema

The shapes are `ApiError`, `ApiValidationError` and `ApiFieldError`. `core.api.schema.publish_error_schemas`
writes them, so a view keeps declaring `ErrorResponseSerializer` or its own body.

- A declared `400` becomes `anyOf` `ApiValidationError`, `ApiError` and the view's own body if it names one: any
  view can raise a validation error or a `ParseError`.
- A `404` a view documents with its own body (`B2BErrorResponse`) gets `ApiError` beside it, for `get_object` and
  feature gates.
- `ErrorResponse` is `{detail, code}`. `PaymentProviderError` also carries `error`, the provider call's result, and
  `CartLineLimitError` carries `limit` ([Cart capacity](#cart-capacity)).
- `tests/response_contract.py` judges every JSON error body a test receives (see
  [testing](testing.md#every-response-is-judged-against-the-schema)). No operation documents a `405` or `415`; the
  handler sends the same `{detail, code}` for them.
- `tests/unit/core/api/test_error_schema.py` checks real `400`, `401`, `403`, `404`, `409` and `429` bodies against
  what their operation documents.

## Raising an error

```python
raise ValidationError(
    {"product": _("You must have purchased this product to review it.")},
    code="must_have_purchased",
)
```

- **A code is an identifier, never a message.** Pass it as `code=`, never through `_()`. The sentence goes
  through `_()`: English msgid, Greek in `src/locale/el`. A translated code reaches the client in Greek and
  breaks a client that compares it (`test_no_error_code_goes_through_gettext`).
- snake_case, named for what is wrong, and stable once shipped, since clients branch on it. Reuse a code
  where the meaning is the same (`insufficient_stock`, `quantity_not_positive`).
- Every DRF `ValidationError` has a `code=` (`test_every_drf_validation_error_has_a_code`). Django's own
  `ValidationError` of models and admin forms is not checked.
- A `dict` with one `code=` gives that code to every value. For several kinds of error, build each message as
  `ErrorDetail(message, code)` (`src/country/address.py`).
- `NotFound`, `PermissionDenied` and `NotAuthenticated` already carry `not_found`, `permission_denied` and
  `not_authenticated`. Give a specific code only when a client tells the cases apart. A feature gate stays a
  bare `not_found`, so a switched-off route looks like a missing one.

### Parser codes

A body the parsers refuse is a `ParseError` with its own code, not `parse_error`:

| Code | Refused |
|---|---|
| `list_index_too_long` | A urlencoded key whose list index has more than `MAX_LIST_INDEX_DIGITS` digits. A multipart part with a header over 1,024 bytes is Django's `parse_error` |
| `json_too_deep` | A JSON body with more than `MAX_JSON_DEPTH` objects and lists nested, the body included, as are fields kept as written (a builder `draft`) |

Both are in `core.api.parsers`, set in `DEFAULT_PARSER_CLASSES`. A view that names a JSON parser of its own takes
it from there.

## Cart capacity

`POST /cart/item`, `PUT /cart/item` (an agent's cart token included) and `POST /order/{id}/reorder` answer
`400 cart_line_limit` with a translated `detail` and an integer `limit` (`CART_MAX_LINES`) when the cart would
hold more products than the limit. A reorder rolls back as a whole. A whole list is refused by its length,
before a line is read.

Adding units of a product already there follows the stock rules. Reading a cart and placing an order never
check its size.

Sign-in and `POST /cart/claim` keep the destination cart's lines and
[merge what fits](order/creation-repeats.md).

- The cart's `mergeWarning` says that lines were left out, once, on the first answer that shows the shopper the
  cart. Until then `Cart.products_left_out` keeps it (`CartService.take_merge_warning`), across another merge
  too. After a sign-in that first answer is often the checkout's quote, which carries no cart.
- Every other answer has `null`, and so does an `X-Cart-Token` answer, whose reader is the assistant.
- The claim's `merged` still says whether units were added to a cart that already held products.

## Replacing a cart's whole list

`PUT /cart/item` takes `{"items": [{"product": 12, "quantity": 2}, ...]}`. It makes that the cart's lines, or
changes no line and answers `400`. One answer names every refused line by its place, from `0`:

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
| `product` | `does_not_exist` | Names no product |
| `product` | `product_unavailable` | Asks for units of a product the store does not sell now |
| `product` | `duplicate_product` | Names a product an earlier line named |
| `quantity` | `quantity_not_positive` | Asks for none: leave a product out to remove it |
| `quantity` | `quantity_too_large` | Asks for more than `CART_MAX_LINE_QUANTITY` |
| `quantity` | `insufficient_stock` | Asks for units the shopper cannot have |

These are the codes of a single add or change, from the same rules (`CartLines`, `src/cart/lines.py`).

- A line that keeps or lowers what the cart holds is never refused for its product, stock or size: two adds
  can make a line longer than one write may ask for.
- A line of the wrong shape is refused first, in the same place, with DRF's own code: no `product`
  (`required`), a quantity that is no number (`invalid`), an id no product can have (`min_value`,
  `max_value`).
- A refusal undoes what the list did, but not what every request of a shopper does first: the cart's last
  activity is noted, and a signed-in shopper's request that names a guest cart has merged it into theirs.
- A guest whose `X-Cart-Id` names a cart it cannot reach (gone, or a customer's) gets `404 cart_not_found`, and
  no cart is made. With no `X-Cart-Id`, a new guest cart starts. A signed-in customer naming an old guest cart
  writes to their own.
- The answer is the cart read after the commit. A merge or a paid order that takes the cart in between makes
  it `404 cart_not_found`, although the list was written.

## Responses a view builds itself

`return Response({...}, status=4xx)` never reaches the handler, so it keeps its own shape. It still carries a
`code` (`test_every_error_response_a_view_builds_has_a_code`).

Where a stable discriminator already existed, `code` repeats it:

- `{"detail", "reason"}` (cart coupons, quotes, gift cards, business profile): `code` equals `reason`.
- `{"detail", "error": {"type"}}` (order create and cancel): `code` equals `error.type`, with the exceptions
  below.

**Order create exceptions.** These `409`s send `error.type` `invalid_order_data` and their own `code`, until the
clients in production list the code:

| Code | Why |
|---|---|
| `total_changed` | The total changed ([creation, §3.0](order/creation.md)) |
| `cart_changed` | The cart changed (same section) |
| `payment_in_progress` | An earlier order of the cart was paid or may still be ([repeats](order/creation-repeats.md)) |
| `legal_document_changed` | The buyer was shown another version of a legal text; `error.documents` ([records, §3.6](order/creation-records.md)) |

A legal text the store lacks in the order's language is not one of them: a `409` whose `error.type` and `code`
are both `legal_document_unavailable`, with `error.document`.

**`POST /cart/quote`** answers a delivery it cannot price with `shipping_unavailable`,
`shipping_region_unavailable` (the country is reached, the region's zone is not),
`shipping_parcel_too_large` or `shipping_weight_exceeded` (`shipping.enum.ShippingRefusal`). A pickup point that
cannot be confirmed to take the cart answers `pickup_point_too_small` or `pickup_point_size_unknown`
(`shipping.exceptions.PickupPointUnfit`). So a client can drop the selection and go on.

Order creation answers those last two as field errors on the carrier's location field, and the first three as
`invalid_order_data` with the message under `fieldErrors.shippingProviderCode`. A loyalty refusal carries the
loyalty program's code when it has one (`loyalty_redemption_too_small`), else `loyalty_redemption_invalid`.

**Not judged:** the Viva and BOX NOW webhook receivers and the allauth rate-limit response, whose bodies a
provider or protocol defines, and bodies built from a variable (a serializer's errors, `error_data`).

## When a security store is down

A view that cannot reach a strict cache key (a rate limit, a TOTP replay check, a single-use ticket) refuses on
every route with `503 temporarily_unavailable` (`src/core/middleware/strict_cache.py`,
`STRICT_KEY_PREFIXES` in `src/core/cache_backend.py`). It is never a `429` or a `500`: a view's own catch-all
re-raises `REDIS_UNAVAILABLE` so the middleware answers (`OrderViewSet.create`).

| Route | Body |
|---|---|
| A DRF view | `{detail, code}` |
| `/_allauth/` | `{status, errors: [{code, message}]}` |
| The IdP's `identity/o/api/` | `{error, error_description}` |
| Anything else | An HTML page |

An authenticator whose secret no key opens answers the same way
(`core.authenticator_secrets.AuthenticatorUnreadable`). The staff sign-in answers for itself first: a right code
for the account's other authenticator signs in. Any other gets `503 staff_login_unavailable` at the token
endpoint, and an error in the form, on a `200` page, at the admin login
([secret encryption](secret-encryption.md#when-no-key-opens-one)).

## 503 with Retry-After

A `503` whose cause is ours and passes on its own says when to retry in `Retry-After` (DRF sends the
exception's `wait`), names no field and keeps `{detail, code}`. The client retries the same request and does not
ask the shopper to change anything. The idempotency middleware stores no `5xx`, so the same `Idempotency-Key`
runs again.

- `pickup_point_check_unavailable` (`shipping.api_errors.PickupPointCheckUnavailable`, `POST /order`): the
  pickup point is not in the carrier's catalogue, and Redis failed before the catalogue could be resynced.
  No order is created. `Retry-After` is `PICKUP_POINT_CHECK_RETRY_AFTER_SECONDS` (30).
- A Redis outage lasting the whole request is refused earlier, by the order throttles, as
  `temporarily_unavailable`. So a client treats both codes on `POST /order` as "try again".

`carrier_unavailable` (`shipping.api_errors.CarrierUnavailable`) is the courier's outage: a `503` without
`Retry-After`.

## Monitoring codes

Each request writes one access line (`src/core/middleware/access_log.py`), and an error response's line names its
`code`. It is read from the response, because the handler sees only raised errors and many views build their
own. In production it is one JSON object (`JsonFormatter`, `src/core/logging.py`), under `log.*` in VictoriaLogs:

```json
{"level": "INFO", "logger": "core.middleware.access_log",
 "schema": "webside", "correlation_id": "…",
 "message": "POST api/v1/order/<int:pk>/create_checkout_session 400 812.4ms checkout_session_failed",
 "method": "POST", "route": "api/v1/order/<int:pk>/create_checkout_session",
 "status": 400, "duration_ms": 812.4, "db_queries": 14, "db_ms": 233.1,
 "code": "checkout_session_failed"}
```

- **Renaming a code silently drops it from its alert.** The log alerts in `grooveshop-infrastructure`
  (`manifests/app-constructs/victoria-metrics/logs-alerting/vmrule-grooveshop-logs.yaml`) count `log.code` per
  route, so change the rule in the same change set.
- `route` is the URL pattern, never the path. `schema` is the store. No message text, body or query string is
  logged.
- `correlation_id` is the only client-controlled value: the `X-Correlation-ID` header, or a new UUID.
  `CorrelationIdMiddleware` removes control characters, cuts it to 64 characters and strips spaces; an empty or
  `-` id is replaced. Other characters are not checked, so it can hold personal data. Treat it as untrusted:
  never a key, a path or a template.
- `db_queries` and `db_ms` are the request's queries on every alias (`src/core/db_cost.py`). `duration_ms` minus
  `db_ms` is Python, Redis and outbound calls. A `MonitoredTask` line carries the same fields. Queries a view
  hands to another thread are not counted.
- `level` is `WARNING` for a `5xx`, else `INFO`. `django.request` also logs each `5xx` at `ERROR` with the
  traceback.
- `code` appears only on a `4xx` or `5xx` DRF response whose body has a string `code`. Django's error pages and a
  body whose `code` is a field have none.

Query it with:

```text
_time:1h kubernetes.pod_namespace:="grooveshop" log.code:* | stats by (log.code, log.route, log.status) count()
```
