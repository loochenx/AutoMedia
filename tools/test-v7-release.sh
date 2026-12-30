#!/usr/bin/env bash
# All refs are local to the disposable fixture, even when invoked by a Git hook.
set -euo pipefail
unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE GIT_COMMON_DIR GIT_OBJECT_DIRECTORY GIT_ALTERNATE_OBJECT_DIRECTORIES
root=$(cd "$(dirname "$0")/.." && pwd)
mkdir -p "$root/.tmp"
fixture=$(mktemp -d "$root/.tmp/tags.XXXXXXXX")
trap 'rm -rf -- "$fixture"' EXIT
cd "$fixture"
git init -q
git config user.name Test
git config user.email test@example.invalid
commit() { git -c commit.gpgsign=false -c core.hooksPath=/dev/null commit -qm fixture --allow-empty; }
check() { bash "$root/tools/v7-release.sh" "$1"; }
reject() {
  if check "$1" >/dev/null 2>&1; then
    echo "Accepted invalid release $1" >&2
    exit 1
  fi
}
commit
git update-ref refs/remotes/origin/main HEAD
git tag v7.0.9
git tag -a v7.0.10 -m annotated
git tag v7.1.0-rc.1
test "$(check v7.0.10)" = $'tag=v7.0.10\nversion=7.0.10\nprerelease=false'
check v7.1.0-rc.1 | grep -qx 'prerelease=true'
reject v7.0.9
reject v7.0.11
for invalid in v7.latest v7.0.010 v7.1.0-rc v7.2.0-rc.01 v8.0.0; do
  git tag "$invalid"
  reject "$invalid"
done
reject $'v7.0.10\nprerelease=true'
commit
reject v7.0.10
git tag v7.0.11
reject v7.0.11
git update-ref refs/remotes/origin/main HEAD
check v7.0.11 | grep -qx 'version=7.0.11'
echo 'Release tag checks passed'
