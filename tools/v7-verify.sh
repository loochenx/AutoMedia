#!/usr/bin/env bash
# The same read-only probe is used for the isolated CI container and an existing NAS.
set -euo pipefail
main=${AUTOMEDIA_URL:-http://127.0.0.1:1158}
redirect=${AUTOMEDIA_REDIRECT_URL:-http://127.0.0.1:11580}
expected=${EXPECTED_VERSION:?set EXPECTED_VERSION to the target release}
get() { curl -q --fail --silent --show-error --max-time 5 --proto '=http,https' -- "$1"; }
ready=$(get "${main%/}/readyz")
jq -e --arg ver "${expected#v}" '.ready == true and .codeBackend == "go-v7" and ((.suiteVersion // .codeProcess) | ltrimstr("v")) == $ver' <<<"$ready" >/dev/null ||
  { echo "Unexpected runtime version or database not ready" >&2; exit 1; }
test "$(get "${main%/}/healthz")" = ok || { echo 'Main service not ready' >&2; exit 1; }
test "$(get "${redirect%/}/healthz")" = ok || { echo 'Redirect service not ready' >&2; exit 1; }
html=$(get "${main%/}/")
grep -q 'id="root"' <<<"$html" || { echo 'Missing web app' >&2; exit 1; }
echo "AutoMedia $expected ready: API, database, web app, redirect"
