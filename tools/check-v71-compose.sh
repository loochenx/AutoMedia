#!/usr/bin/env bash
# Render only isolated synthetic inputs. Never print the resolved environment.
set -euo pipefail
project=$(mktemp -d)
trap 'rm -f "$project/docker-compose.v7.yml" "$project/docker-compose.v7.legacy-env.yml" "$project/fixture.env"; rmdir "$project"' EXIT
cp docker-compose.v7.yml docker-compose.v7.legacy-env.yml "$project/"
cat >"$project/fixture.env" <<'DOTENV'
AUTOMEDIA_ADMIN_PASSWORD=synthetic-test-password
AUTOMEDIA_CLOUD_TEMP_ROOT=/only-if-explicit
AUTOMEDIA_LEGACY_ENV_FILE=fixture.env
DOTENV
for mode in fresh legacy; do
    overlay=()
    if [[ "$mode" = legacy ]]; then overlay=(-f docker-compose.v7.legacy-env.yml); fi
    (
        cd "$project"
        # Ignore shell/env substitutions inherited from the CI runner.
        env -i PATH="$PATH" HOME="$project" docker compose --env-file fixture.env -f docker-compose.v7.yml ${overlay[@]+"${overlay[@]}"} config --format json
    ) | python3 -c '
import json, sys
env = json.load(sys.stdin)["services"]["automedia"]["environment"]
assert env["AUTOMEDIA_ADMIN_PASSWORD"] == "synthetic-test-password"
if sys.argv[1] == "fresh":
    assert not any(k in env for k in ("AUTOMEDIA_CLOUD_MEDIA_ROOT", "AUTOMEDIA_CLOUD_TEMP_ROOT", "AUTOMEDIA_CLOUD_RECYCLE_ROOT", "AUTOMEDIA_LOCAL_STRM_ROOT", "AUTOMEDIA_PAN115_COOKIE", "AUTOMEDIA_PAN115_UA"))
else:
    assert env.get("AUTOMEDIA_CLOUD_TEMP_ROOT") == "/only-if-explicit"
' "$mode"
done
