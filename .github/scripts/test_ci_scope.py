import os
import subprocess
import unittest
from unittest.mock import patch

import ci_scope


class ScopeTests(unittest.TestCase):
    def test_documentation_and_backend_still_build_the_release_archive(self):
        docs = ci_scope.scope(["docs/architecture.md"])
        self.assertEqual(docs, {"backend": "skip", "frontend": "skip", "e2e": "skip", "docker": "run"})
        self.assertEqual(ci_scope.scope(["app/main.py", "tests/test_api_contracts.py"]), dict(docs, backend="full"))

    def test_derived_images_follow_runtime_inputs(self):
        for path in ("tools/suite_update.py", "deploy/update-controller.Dockerfile"):
            self.assertEqual(ci_scope.derived_images([path]), "updater")
        self.assertEqual(ci_scope.derived_images(["deploy/relay-network-init.sh"]), "relay")
        self.assertEqual(ci_scope.derived_images(["tools/suite_update.py", "deploy/drivemby-size-relay.Dockerfile"]), "relay updater")
        for path in ("Dockerfile", ".dockerignore", "requirements.txt", "app/version.py", ".github/workflows/ci.yml"):
            self.assertEqual(ci_scope.derived_images([path]), "relay updater")
        self.assertEqual(ci_scope.derived_images(["docs/architecture.md", "WebFrontend/src/App.tsx"]), "")

    def test_cross_stack_and_unknown_inputs(self):
        web = ci_scope.scope(["WebFrontend/src/App.tsx"])
        self.assertEqual(web, dict(ci_scope.ALL, backend="web"))
        for extra in ("app/main.py", "contracts/api.openapi.json", "Makefile", ".github/workflows/ci.yml", "new/path"):
            with self.subTest(path=extra):
                self.assertEqual(ci_scope.scope(["WebFrontend/src/App.tsx", extra]), ci_scope.ALL)
        self.assertEqual(ci_scope.scope(["WebFrontend/src/test/api-errors.test.ts"])["e2e"], "skip")

    def test_operations_changes_and_shared_build_inputs(self):
        backend = {"backend": "full", "frontend": "skip", "e2e": "skip", "docker": "run"}
        for path in ("tools/nas_release.py", "deploy/update-controller.Dockerfile", "compose.yaml",
                     "requirements-dev.txt", ".python-version"):
            with self.subTest(path=path):
                self.assertEqual(ci_scope.scope([path, "tests/test_nas_release.py"]), backend)
                self.assertEqual(ci_scope.scope([path, "WebFrontend/src/App.tsx"]), ci_scope.ALL)
        for path in ("tools/check.sh", "tools/export_api_contracts.py", "Dockerfile", "Makefile"):
            with self.subTest(path=path):
                self.assertEqual(ci_scope.scope([path]), ci_scope.ALL)

    @patch.object(ci_scope.Path, "is_file", autospec=True, side_effect=lambda path: path.name == "login.spec.ts")
    def test_spec_filters_and_full_suite_fallback(self, _is_file):
        spec = "WebFrontend/e2e/login.spec.ts"
        result = ci_scope.scope([spec])
        self.assertEqual(result["e2e"], "specs")
        self.assertEqual(result["specs"], r"e2e/login\.spec\.ts$")
        for path in ("WebFrontend/e2e/deleted.spec.ts", "WebFrontend/e2e/mobileFixtures.ts", "WebFrontend/src/App.tsx"):
            with self.subTest(path=path):
                result = ci_scope.scope([spec, path])
                self.assertEqual(result["e2e"], "run")
                self.assertNotIn("specs", result)


class MergeReuseTests(unittest.TestCase):
    def setUp(self):
        env = {"GITHUB_EVENT_NAME": "push", "GITHUB_RUN_ATTEMPT": "1", "GITHUB_REPOSITORY": "user/project",
               "GITHUB_SHA": "merged"}
        self.enterContext(patch.dict(os.environ, env))
        self.api = self.enterContext(patch.object(ci_scope, "github_api"))
        self.enterContext(patch.object(subprocess, "check_output", return_value="same-tree\n"))
        self.pull = {"merged_at": "today", "merge_commit_sha": "merged", "base": {"ref": "main"},
                     "head": {"sha": "topic", "repo": {"full_name": "user/project"}}}
        self.run = {"id": 7, "display_title": "CI " + "a" * 40, "head_repository": {"full_name": "user/project"}}
        self.commit = {"parents": [{"sha": "base"}, {"sha": "topic"}], "tree": {"sha": "same-tree"}}

    def check_run(self):
        self.api.side_effect = [[self.pull], {"workflow_runs": [self.run]}, self.commit]
        return ci_scope.passed_merge("base", ["app/main.py"])

    def test_exact_successful_pr_is_reused(self):
        self.assertEqual(self.check_run(), 7)
        self.assertIn("event=pull_request&status=success&head_sha=topic", self.api.call_args_list[1].args[0])

    def test_tree_or_parent_mismatch_runs_checks(self):
        for target, key in ((self.commit["tree"], "sha"), (self.commit["parents"][0], "sha"),
                            (self.commit["parents"][1], "sha")):
            with patch.dict(target, {key: "different"}):
                self.assertIsNone(self.check_run())

    def test_draft_fork_and_unmerged_commit_run_checks(self):
        for target, key, value in ((self.run, "display_title", "Draft CI " + "a" * 40),
                                   (self.run, "head_repository", None),
                                   (self.pull["head"]["repo"], "full_name", "fork/project"),
                                   (self.pull, "merge_commit_sha", "elsewhere")):
            with patch.dict(target, {key: value}):
                self.assertIsNone(self.check_run())

    def test_workflow_changes_reruns_and_api_failure_run_checks(self):
        self.assertIsNone(ci_scope.passed_merge("base", [".github/workflows/ci.yml"]))
        with patch.dict(os.environ, {"GITHUB_RUN_ATTEMPT": "2"}):
            self.assertIsNone(ci_scope.passed_merge("base", ["app/main.py"]))
        self.api.assert_not_called()
        self.api.side_effect = subprocess.CalledProcessError(1, "gh")
        self.assertIsNone(ci_scope.passed_merge("base", ["app/main.py"]))
