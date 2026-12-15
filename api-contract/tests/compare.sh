#!/usr/bin/env bash
# Pairs the fixture documents in tests/fixtures/ through the `compare` entry
# point of api-contract.sh, in the pinned oasdiff image, as every caller runs
# it. Needs docker (to pull the image once) and nothing else: no document is
# fetched.
#
#   api-contract/tests/compare.sh
#
# consumer.yml is what a consumer generated its parsers from; each other
# fixture is it with one change. The nullability cases are #710: oasdiff
# before 1.39 dropped a `nullable: true` beside an `allOf` when it flattened
# (oasdiff/oasdiff#1348), and the first two loosenings below passed as "No
# changes detected".
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
image=$(cat "$here/oasdiff-image.txt")
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

# The rules the entry point runs: this directory, with nothing accepted.
mkdir -p "$work/rules"
cp "$here"/{api-contract.sh,services.txt,storefront-levels.txt,allauth-required.txt} "$work/rules/"
cp -r "$here/tests/fixtures" "$work/fixtures"

host_path() { if command -v cygpath >/dev/null; then cygpath -m "$1"; else echo "$1"; fi; }

# run CONSUMER DJANGO [LEVELS] -> sets code and output (paths under fixtures/)
run() {
  set +e
  output=$(MSYS_NO_PATHCONV=1 docker run --rm \
    -v "$(host_path "$work/rules"):/contract:ro" \
    -v "$(host_path "$work/fixtures"):/fixtures:ro" \
    -w /fixtures --entrypoint /bin/sh "$image" /contract/api-contract.sh compare "$@" 2>&1)
  code=$?
  set -e
}

expect() { # NAME EXPECTED_CODE [TEXT...]
  name=$1 want=$2
  shift 2
  if [[ $code -ne $want ]]; then
    echo "FAIL $name: exit $code, wanted $want"; echo "$output" | cut -c1-200 | head -30; failed=1; return
  fi
  for text in "$@"; do
    grep -qF -- "$text" <<<"$output" || { echo "FAIL $name: output lacks '$text'"; failed=1; return; }
  done
  echo "ok   $name"
}

failed=0

: > "$work/rules/ignore.txt"

run consumer.yml consumer.yml
expect "a document is compatible with itself" 0 "ok"

run consumer.yml response-nullable.yml
expect "a response object made nullable beside allOf is refused" 1 \
  "the response property \`author\` became nullable for the status \`200\`" \
  "the response property \`parent/user\` became nullable for the status \`200\`" \
  "[response-property-became-nullable]" "BREAKS"

run response-nullable.yml consumer.yml
expect "a response object no longer null is compatible" 0 "ok"

run consumer.yml request-not-nullable.yml
expect "a request object that no longer accepts null is refused" 1 \
  "the request property \`replyTo\` became not nullable" \
  "[request-property-became-not-nullable]"

run consumer.yml required-removed.yml
expect "a required property removed inside allOf is still refused flattened" 1 \
  "removed the required property \`author/name\`" "[response-required-property-removed]"

run consumer.yml inner-nullable.yml
expect "a property made nullable inside an allOf is refused" 1 \
  "the response property \`author/name\` became nullable for the status \`200\` (shared schema: \`Comment\`, also at \`parent/user/name\`)" \
  "the response property \`author/name\` became nullable for the status \`201\` (shared schema: \`Comment\`, also at \`parent/user/name\`)"

# The two sides shaped differently: a plain $ref in one document, the same
# component wrapped in an allOf in the other.
run consumer-ref.yml inner-nullable.yml
expect "a property made nullable where the consumer has \$ref and Django allOf is refused" 1 \
  "the response property \`author/name\` became nullable for the status \`200\`" \
  "the response property \`author/name\` became nullable for the status \`201\`"

run gateway-consumer.json gateway-django.yml gateway-levels.txt
expect "the gateway's allOf-free contract against Django's allOf wrapper is compatible" 0 "ok"

run gateway-consumer.json gateway-django-nullable.yml gateway-levels.txt
expect "a feature flag made nullable is refused against the gateway's contract" 1 \
  "the response property \`features/customerAccounts\` became nullable for the status \`200\`"

# The consumer's own levels decide.
printf 'response-property-became-nullable INFO\n' > "$work/fixtures/lenient-levels.txt"
run consumer.yml response-nullable.yml lenient-levels.txt
expect "a consumer that tolerates null in responses is not refused" 0 "ok"

# A levels file that cannot be read is no answer, not the defaults.
run consumer.yml consumer.yml no-such-levels.txt
expect "a missing levels file cannot be checked" 2 "cannot read the severity levels"

# An accepted break: the line copied as printed accepts it ...
cat > "$work/rules/ignore.txt" <<'EOF'
2026-11-15 until storefront v9.9.9 | fixture | GET /comment the response property `author` became nullable for the status `200`
2026-11-15 until storefront v9.9.9 | fixture | GET /comment the response property `parent/user` became nullable for the status `200`
2026-11-15 until storefront v9.9.9 | fixture | POST /comment the response property `author` became nullable for the status `201`
2026-11-15 until storefront v9.9.9 | fixture | POST /comment the response property `parent/user` became nullable for the status `201`
EOF
run consumer.yml response-nullable.yml
expect "ignore.txt accepts a line copied as printed" 0 "ok"

# ... its note on the component's other uses included, and not a line without it.
cat > "$work/rules/ignore.txt" <<'EOF'
2026-11-15 until storefront v9.9.9 | fixture | GET /comment the response property `author/name` became nullable for the status `200` (shared schema: `Comment`, also at `parent/user/name`)
2026-11-15 until storefront v9.9.9 | fixture | POST /comment the response property `author/name` became nullable for the status `201`
EOF
run consumer.yml inner-nullable.yml
expect "ignore.txt accepts only the line copied whole" 1 "1 changes: 1 error" "POST /comment"

: > "$work/rules/ignore.txt"
run nested-consumer.yml nested-nullable.yml
expect "a nested object made nullable beside allOf is refused" 1 \
  "the response property \`parent/user\` became nullable for the status \`200\`"

exit "$failed"
