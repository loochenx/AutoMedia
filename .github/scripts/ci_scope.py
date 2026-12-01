"""Select checks for a PR merge or main push. Unknown paths require full CI."""

import json
import os
import re
import subprocess
from pathlib import Path

ALL = {"backend": "full", "frontend": "run", "e2e": "run", "docker": "run"}


def scope(paths: list[str]) -> dict[str, str]:
    jobs = dict.fromkeys(ALL, "skip")
    specs = []
    for path in paths:
        if path == "AGENTS.md":
            continue
        # Docker includes the release archive, even documentation and test files.
        jobs["docker"] = "run"
        if path in {"README.md", "CLAUDE.md", "WebFrontend/AGENTS.md"} or (
            path.startswith("docs/") and path.endswith(".md")
        ):
            continue
        # The browser suite runs the standalone Vite app with mocked API routes.
        # The schema exporter is shared with the generated TypeScript contract.
        python_tool = path.startswith("tools/") and path.endswith(".py") and path != "tools/export_api_contracts.py"
        if python_tool or path.startswith(("app/", "tests/", "deploy/")) or path in {
            "compose.yaml", ".python-version", "requirements.in", "requirements.txt",
            "requirements-dev.in", "requirements-dev.txt",
        }:
            jobs["backend"] = "full"
            continue
        web_source = path.startswith("WebFrontend/src/") or path == "WebFrontend/index.html"
        if not web_source and not path.startswith(("WebFrontend/public/", "WebFrontend/e2e/")):
            return ALL.copy()

        jobs["frontend"] = "run"
        if jobs["backend"] == "skip" and web_source:
            jobs["backend"] = "web"
        if path.startswith("WebFrontend/src/test/"):
            continue
        # Playwright accepts regex filters. Only narrow to existing, ordinary spec
        # filenames. Shared fixtures, deleted specs and UI changes run every spec.
        if re.fullmatch(r"WebFrontend/e2e/[\w-]+\.spec\.ts", path, re.ASCII) and Path(path).is_file():
            specs.append(re.escape(path.removeprefix("WebFrontend/")) + "$")
        else:
            jobs["e2e"] = "run"

    if specs and jobs["e2e"] != "run":
        jobs["e2e"] = "specs"
        jobs["specs"] = "|".join(specs)
    return jobs


def derived_images(paths: list[str]) -> str:
    roles = set()
    for path in paths:
        if path == "deploy/update-controller.Dockerfile" or (path.startswith("tools/") and path.endswith(".py")):
            roles.add("updater")
        elif path in {"deploy/drivemby-size-relay.Dockerfile", "deploy/relay-network-init.sh"}:
            roles.add("relay")
        elif path.startswith(("app/", ".github/")) or path in {
            "Dockerfile", ".dockerignore", "requirements.in", "requirements.txt", "compose.yaml",
        }:
            # Both roles inherit the normal image and import application modules.
            return "relay updater"
    return " ".join(sorted(roles))


def github_api(path: str):
    repo = os.environ["GITHUB_REPOSITORY"]
    data = subprocess.check_output(["gh", "api", f"repos/{repo}/{path}"], timeout=10)
    return json.loads(data)


def passed_merge(before: str, paths: list[str]) -> int | None:
    """Find a successful PR CI on precisely the tree and baseline being pushed."""
    if os.environ["GITHUB_EVENT_NAME"] != "push" or os.environ["GITHUB_RUN_ATTEMPT"] != "1":
        return None
    if any(path.startswith(".github/") for path in paths):
        return None
    sha = os.environ["GITHUB_SHA"]
    repo = os.environ["GITHUB_REPOSITORY"]
    try:
        pulls = github_api(f"commits/{sha}/pulls")
        head_sha = next((
            pr["head"]["sha"] for pr in pulls
            if pr["merged_at"] and pr["merge_commit_sha"] == sha and pr["base"]["ref"] == "main"
            and (pr["head"]["repo"] or {}).get("full_name") == repo
        ), None)
        if head_sha is None:
            return None
        runs = github_api(
            f"actions/workflows/ci.yml/runs?event=pull_request&status=success&head_sha={head_sha}&per_page=5"
        )
        tree = subprocess.check_output(["git", "rev-parse", "HEAD^{tree}"], text=True).strip()
        for run in runs["workflow_runs"]:
            # Draft and pre-optimisation runs never have this title.
            title = re.fullmatch(r"CI ([0-9a-f]{40})", run["display_title"])
            if not title or (run.get("head_repository") or {}).get("full_name") != repo:
                continue
            merge = github_api(f"git/commits/{title[1]}")
            if [p["sha"] for p in merge["parents"]] == [before, head_sha] and merge["tree"]["sha"] == tree:
                return int(run["id"])
    except (subprocess.SubprocessError, OSError, KeyError, TypeError, ValueError) as error:
        print(f"Could not verify a matching PR run, running checks for this push: {error}")
    return None


def main() -> None:
    # HEAD^1 is the actual base used by GitHub to create the PR test merge.
    # A push can contain several commits, so compare the entire pushed range.
    base = "HEAD^1" if os.environ["GITHUB_EVENT_NAME"] == "pull_request" else os.environ["BEFORE"]
    try:
        if re.fullmatch(r"[0-9a-f]{40}", base) and base != "0" * 40:
            if subprocess.run(["git", "cat-file", "-e", base], stderr=subprocess.DEVNULL).returncode:
                subprocess.run(["git", "fetch", "--no-tags", "--depth=1", "origin", base], check=True, timeout=20)
        changed = subprocess.check_output(
            ["git", "diff", "--name-only", "--no-renames", "-z", base, "HEAD", "--"]
        )
    except subprocess.SubprocessError:
        # A missing or unreachable base must never suppress a check.
        jobs = ALL.copy()
        roles = "relay updater"
    else:
        paths = [os.fsdecode(p) for p in changed.split(b"\0") if p]
        jobs = scope(paths)
        roles = derived_images(paths)
        run_id = passed_merge(base, paths)
        if run_id is not None:
            jobs = dict.fromkeys(ALL, "skip")
            roles = ""
            url = f"{os.environ['GITHUB_SERVER_URL']}/{os.environ['GITHUB_REPOSITORY']}/actions/runs/{run_id}"
            with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a") as summary:
                print(f"Identical merge tree and base passed [PR CI]({url}).", file=summary)
    jobs["roles"] = roles
    print(jobs)
    with Path(os.environ["GITHUB_OUTPUT"]).open("a") as output:
        for job, value in jobs.items():
            print(f"{job}={value}", file=output)


if __name__ == "__main__":
    main()
