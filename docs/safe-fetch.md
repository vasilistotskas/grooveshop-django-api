# Fetching a URL a stranger chose

`core.net.safe_fetch.safe_fetch(url, max_bytes=...)` is the one way to download a URL that a user, a file
or a provider named. Read this before you download such a URL or change `src/core/net/safe_fetch.py`.

A bare `requests.get` could point a worker at the cloud metadata service (`169.254.169.254`), at a
service on the cluster network or at `localhost` (SSRF).

## How to use it

```python
from core.net.safe_fetch import FetchError, safe_fetch
from core.uploads import image_limits

fetched = safe_fetch(url, max_bytes=image_limits().largest_file_bytes)
fetched.content, fetched.content_type, fetched.url
```

- `max_bytes` bounds what is downloaded. For an image, pass the cap from `image_limits()` and then call
  `prepare_servable_image`, which decides what is kept ([image uploads](image-uploads.md)).
- `check_url(url)` checks what needs no network: scheme, port, credentials and a host. A product import's
  preview uses it, so the uploader sees an address that can never be opened before anything is applied.

| Caller | What it fetches |
|---|---|
| `src/user/tasks.py` | A social provider's avatar (URL from `src/user/signals.py`). A file that is not a servable raster is dropped, and GPS data is stripped. |
| `src/shipping_boxnow/catalogue.py` | The BOX NOW locker catalogue |
| `src/product/catalogue/fetching.py` | The pictures of a product import ([catalogue files](catalogue-files.md)) |

## What it refuses

| Rule | Detail |
|---|---|
| `http` or `https` (`ALLOWED_SCHEMES`), port 80 or 443 (`ALLOWED_PORTS`), no `user:password@` | Checked on the first URL and on every redirect target |
| Every address of the host is public | One refused address refuses the host (see below) |
| At most `MAX_REDIRECTS` (3) redirects | Each target is checked like the first URL, before any connection |
| `CONNECT_TIMEOUT` 5 s, `READ_TIMEOUT` 15 s, `TOTAL_TIMEOUT` 30 s | The total covers DNS lookups and redirects |
| A body of at most `max_bytes` | Counted as it streams, after content decoding. A `Content-Length` over the cap is refused first. |

A host name with a control character, or one that cannot be converted to IDNA, is an `UnsafeUrlError`.

## Which addresses are public

`is_public_address` accepts an address that `ipaddress` calls global and that is not multicast.
`is_global` alone would let `224.0.0.0/4` through.

- An IPv4-mapped address (`::ffff:10.0.0.1`) and the NAT64 prefix `64:ff9b::/96` are judged by the IPv4
  address inside them.
- Any other IPv6 address must be in `2000::/3`, the global unicast space. `ipaddress` also calls some
  addresses outside it global, and they can lead inside: `::/96`, `::ffff:0:0:0/96`, `fec0::/10`,
  `5f00::/16`.
- 6to4 and Teredo lie inside `2000::/3` but are not `is_global`.

## How the connection works

Each choice below closes a hole. Keep them when you change the module.

- **The host is resolved once per hop**, and the connection goes to that checked address, never to the
  name again. DNS cannot answer differently between the check and the connect (rebinding). When a host
  has several public addresses, a refused connection moves to the next.
- **The hostname is kept for TLS and `Host`.** The connection is built on the IP with
  `server_hostname` (SNI) and `cert_reqs="CERT_REQUIRED"`, and sends `Host: &lt;hostname&gt;`.
- **`assert_hostname` is not set.** It would turn `check_hostname` off and make urllib3 match the name
  itself, raising a `ValueError` subclass. With `server_hostname` alone, `ssl` checks the certificate
  and raises `SSLCertVerificationError`.
- **The name is converted once to ASCII (IDNA).** That one name is resolved, sent as SNI, checked against
  the certificate and written in `Host`.
- **A watchdog enforces the total deadline.** A socket timeout limits one `recv`, so a host sending a byte
  every few seconds would never trip it. The watchdog shuts the socket down, and a body that ends that way
  is a `FetchTimeoutError`, never a short success.
- **The DNS lookup runs on a thread** that is waited for only until the deadline, because `getaddrinfo`
  has no timeout.
- A fragment is never sent. The request target is percent-encoded, keeping reserved characters and
  existing escapes, so a Greek file name is fetched.

## Errors and retries

`safe_fetch` raises only subclasses of `FetchError`, typed for `src/core/retry.py`.

| Error | When | Retried |
|---|---|---|
| `UnsafeUrlError` | A URL, redirect target or address is refused | No |
| `TooManyRedirectsError` | More than `MAX_REDIRECTS` | No |
| `ResponseTooLargeError` | The body is over the cap | No |
| `FetchStatusError` | A 4xx other than 408 and 429 (`is_permanent_http_status`), or a redirect with no `Location` | No |
| `FetchError` | A failed certificate check, or a host that does not resolve | No |
| `FetchTemporaryError` (a `ConnectionError`) | A refused or reset connection, a broken TLS handshake, a 5xx, 408, a temporary DNS failure | Yes |
| `FetchBusyError` (a `FetchTemporaryError`) | 429 or 503: the host asks for a pause | Yes |
| `FetchTimeoutError` (a `TimeoutError`) | A connect, a read or the whole fetch ran out of time | Yes |

A task with `autoretry_for=TRANSIENT_ERRORS` retries exactly the ones marked "Yes". `FetchError.received`
is how many bytes of the body arrived before the failure, for a caller that counts downloads.

## Testing it

`tests/unit/core/net/test_safe_fetch.py` runs a local HTTP server. pytest-socket blocks other connects
([testing](testing.md)), so the tests replace `urllib3.util.connection.create_connection` with a function
that records the address asked for and dials the local server.

TLS is real. A module-scoped CA, trusted through `SSL_CERT_FILE`, signs a server certificate for
`good.example` and for IDN host names.

An egress NetworkPolicy for the worker would be defence in depth. It is not part of this module.
