#!/usr/bin/env bash
# How api-contract.sh reads the files of a release: each once a run, again
# after a failure that may pass, and never a verdict without them. A small
# server on this machine stands in for GitHub's Contents API and refuses what
# a case tells it to. Needs docker and python3, and no network.
#
#   api-contract/tests/fetching.sh
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
image=$(cat "$here/oasdiff-image.txt")
work=$(mktemp -d)
server=
trap '[ -z "$server" ] || kill "$server"; rm -rf "$work"' EXIT

mkdir -p "$work/rules"
cp "$here"/{api-contract.sh,services.txt,storefront-levels.txt,allauth-required.txt} "$work/rules/"
: > "$work/rules/ignore.txt"

# Every address answers a document every pairing agrees with, unless
# "refusals" (a line each: STATUS TIMES END-OF-THE-ADDRESS) says otherwise.
: > "$work/refusals"
python3 -I - "$work" "$here/tests/fixtures/consumer.yml" "$here/storefront-levels.txt" <<'PYTHON' &
import http.server
import pathlib
import sys

work, document, levels = map(pathlib.Path, sys.argv[1:])


class Files(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        with (work / "asked").open("a") as asked:
            asked.write(self.path + "\n")
        before = (work / "asked").read_text().splitlines().count(self.path) - 1
        status = 200
        for line in (work / "refusals").read_text().splitlines():
            refused, times, end = line.split()
            if self.path.endswith(end) and before < int(times):
                status = int(refused)
        auth = "Bearer test" if (work / "signed").exists() else None
        if (
            self.headers.get("Accept") != "application/vnd.github.raw+json"
            or self.headers.get("Authorization") != auth
            or not self.path.startswith("/repos/vasilistotskas/grooveshop-")
        ):
            status = 400
        self.send_response(status)
        self.end_headers()
        if status == 200:
            file = levels if self.path.partition("?")[0].endswith("levels.txt") else document
            self.wfile.write(file.read_bytes())

    def log_message(self, *args):
        pass


server = http.server.HTTPServer(("127.0.0.1", 0), Files)
(work / "port.new").write_text(str(server.server_port))
(work / "port.new").rename(work / "port")
server.serve_forever()
PYTHON
server=$!
for _ in $(seq 50); do [ -f "$work/port" ] && break; sleep 0.1; done
[ -f "$work/port" ] || { echo "the test's server did not start"; exit 1; }

# deploy REFUSALS -> sets code and output: Django v2.0.0 beside a storefront
# that moves too, so its document is read by three pairings.
deploy() {
  printf '%s' "$1" > "$work/refusals"
  : > "$work/asked"
  if [[ -n ${2:-} ]]; then touch "$work/signed"; else rm -f "$work/signed"; fi
  set +e
  output=$(docker run --rm --network host -e GITHUB_API_URL="http://127.0.0.1:$(cat "$work/port")" \
    -e GITHUB_TOKEN="${2:-}" -e FETCH_PAUSES="0 0 0" -v "$work/rules:/contract:ro" \
    --entrypoint /bin/sh "$image" /contract/api-contract.sh deploy \
    v1.0.0 v2.0.0 v1.0.0 v2.0.0 v1.0.0 v1.0.0 2>&1)
  code=$?
  set -e
}

failed=0
expect() { # NAME EXPECTED_CODE TIMES END-OF-THE-ADDRESS [TEXT...]
  name=$1 want=$2 times=$3 end=$4
  shift 4
  asked=$(grep -c -- "$end\$" "$work/asked" || true)
  if [[ $code -ne $want || $asked -ne $times ]]; then
    echo "FAIL $name: exit $code, wanted $want; $end asked for $asked times, wanted $times"
    echo "$output" | cut -c1-200 | head -30; failed=1; return
  fi
  for text in "$@"; do
    grep -qF -- "$text" <<<"$output" || { echo "FAIL $name: output lacks '$text'"; failed=1; return; }
  done
  echo "ok   $name"
}

SCHEMA="django-api/contents/schema.yml?ref=v2.0.0"
LEVELS="agent-gateway/contents/contract/oasdiff-levels.txt?ref=v1.0.0"
CONTRACT="agent-gateway/contents/contract/django-consumer.openapi.json?ref=v1.0.0"
deploy ""
expect "a document three pairings read is fetched once" 0 1 "$SCHEMA" "ok"

deploy "" test
expect "the run's token signs each request" 0 1 "$CONTRACT" "ok"

deploy "503 2 $SCHEMA"
expect "a server that is down for a moment is asked again" 0 3 "$SCHEMA" "503" "again in 0s" "ok"

deploy "503 99 $SCHEMA"
expect "one that stays down is no verdict, and the wait is not begun again for each pairing" 2 6 "$SCHEMA" \
  "could not fetch Django's document" "could not check (exit 2)"

deploy "503 99 $LEVELS"
expect "the levels file is asked for again too" 2 4 "$LEVELS" "could not fetch gateway v1.0.0's levels file"

deploy "404 99 $SCHEMA"
expect "a document the release does not have is no matter of time" 2 3 "$SCHEMA" \
  "Django's document does not exist, and it is required"

deploy "404 99 $LEVELS"
expect "a published contract needs its levels" 2 1 "$LEVELS" "could not check (exit 2)"

deploy "503 99 $CONTRACT"
expect "an unavailable gateway contract is no verdict" 2 4 "$CONTRACT" "could not check (exit 2)"

deploy "404 99 $CONTRACT
503 99 $LEVELS"
expect "a gateway from before its contract is not checked" 0 0 "$LEVELS" \
  "gateway v1.0.0 publishes no consumer contract: not checked"

exit "$failed"
