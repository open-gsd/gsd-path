import json
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from scripts import check_handoffs, forge_checks as forge, integration
from tests import test_archive_milestone as archive


class VerdictTests(unittest.TestCase):
    def test_latest_run_and_exact_source(self):
        head = "a" * 40
        run = dict(name="ci", head_sha=head, app={"id": 4}, status="completed",
                   conclusion="success", id=1, html_url="https://example.org/run")
        for result, expected in [("success", "green"), ("failure", "red"),
                                 ("neutral", "green"), ("skipped", "unknown"),
                                 ("action_required", "pending"), ("waiting", "pending")]:
            with self.subTest(result=result):
                latest = dict(run, id=2, conclusion=result)
                if result == "waiting":
                    latest.update(status=result, conclusion=None)
                rows = forge.verdict(head, {("ci", 4)}, [latest, run], [], True)
                self.assertEqual(rows["status"], expected)
                self.assertEqual(rows["checks"][0]["result"], result)
                self.assertEqual(rows["checks"][0]["url"], run["html_url"])
        for wrong in [dict(run, head_sha="b" * 40), dict(run, app={"id": 8})]:
            self.assertNotEqual(forge.verdict(head, {("ci", 4)}, [wrong], [], True)["status"], "green")
        status = dict(context="ci", id=4, state="success")
        self.assertEqual(forge.verdict(head, {("ci", None)}, [], [status], True)["status"], "green")
        self.assertNotEqual(forge.verdict(head, {("ci", 4)}, [], [status], True)["status"], "green")
        failed = dict(status, id=5, state="error")
        self.assertEqual(forge.verdict(head, {("ci", None)}, [run], [failed, status], True)["status"], "red")


class CandidateTests(unittest.TestCase):
    suites = ()
    truncated = False
    pinned = ()
    statuses = ()
    history = ()
    associated = ()
    error = "private details"
    branch = "gsd-path-candidate/M001"
    ref = "refs/heads/" + branch
    auth = "refs/gsd-path/authorizations/demo/push/" + ref

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name) / "primary"
        self.remote = self.repo.parent / "bare"
        self.repo.mkdir()
        self.fixture = archive.ArchiveMilestoneTests()
        self.fixture.make_repo(self.repo)
        self.fixture.enable_pull_request_integration(self.repo)
        self.git("init", "--bare", "-b", "main", str(self.remote))
        self.git("remote", "add", "origin", str(self.remote))
        self.git("push", "origin", "HEAD^:refs/heads/main")
        self.git("remote", "set-head", "origin", "--auto")
        self.head = self.git("rev-parse", "HEAD")
        self.review = self.repo / ".project/review"
        intent = self.repo / ".project/intent/INTENT.md"
        intent.write_bytes(intent.read_bytes().replace(b"# Intent", b"# Intent\n\nSurfaces: none"))
        hook = self.repo / ".git/hooks/pre-push"
        command = shlex.join([Path(sys.executable).as_posix(), archive.GIT_GUARD_SCRIPT.as_posix(), "pre-push"])
        hook.write_bytes(f'#!/bin/sh\nexec {command} "$@"\n'.encode())
        hook.chmod(0o755)
        self.pull = None
        self.runs = []
        self.required = ["ci"]
        self.refused = None
        self.calls = []
        for patch in (mock.patch.object(integration, "github_repository", return_value="open-gsd/demo"),
                      mock.patch.object(integration, "run_command", side_effect=self.gh)):
            patch.start()
            self.addCleanup(patch.stop)

    def git(self, *args):
        result = self.fixture.git(self.repo, *args)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def gh(self, *args):
        self.calls.append(args)
        self.assertEqual(args[:4], ("gh", "api", "--hostname", "github.com"))
        path = args[4].removeprefix("repos/open-gsd/demo/")
        if self.refused in args:
            return subprocess.CompletedProcess(args, 1, "", self.error)
        if path == "branches/main":
            checks = dict(contexts=self.required, checks=self.pinned)
            data = dict(commit={"sha": "b" * 40}, protection={"required_status_checks": checks})
        elif path == "rules/branches/main":
            data = [[]]
        elif path == f"commits/{self.head}/check-runs":
            data = [dict(check_runs=self.runs, total_count=len(self.runs))]
        elif path == f"commits/{self.head}/check-suites":
            data = [dict(check_suites=self.suites, total_count=len(self.suites) + int(self.truncated))]
        elif path == f"commits/{self.head}/status":
            data = [dict(sha=self.head, statuses=self.statuses, total_count=len(self.statuses))]
        elif path == f"commits/{self.head}/pulls":
            data = [self.associated]
        elif path == "graphql":
            self.assertIn("ids[]=SC_exact", args)
            self.assertIn("pr=7", args)
            self.assertIn("isRequired", " ".join(args))
            data = dict(data=dict(nodes=[dict(id="SC_exact", isRequired=True)]))
        elif path.startswith("pulls?"):
            self.assertIn("head=open-gsd:" + self.branch, path)
            all_states = "state=all" in path
            data = [list(self.history) if all_states else []]
            if self.pull and (all_states or self.pull["state"] == "open"):
                data.append([self.pull])
        elif path == "pulls" and "POST" in args:
            self.assertIn("draft=true", args)
            self.assertIn("head=" + self.branch, args)
            self.assertIn("base=main", args)
            self.pull = self.fixture.awaiting_merge_pull(self.head)
            self.pull["head"]["ref"] = self.branch
            self.pull.update(draft=True, updated_at="2025-01-01T00:00:00Z",
                             body=next(a[5:] for a in args if a.startswith("body=")))
            data = self.pull
        elif path.startswith("pulls/") and "PATCH" in args:
            self.assertIn("state=closed", args)
            self.pull["state"] = "closed"
            data = self.pull
        else:
            self.fail(args)
        return subprocess.CompletedProcess(args, 0, json.dumps(data), "")

    def check(self, command, status, head=None):
        result = forge.run(self.repo, command, head)
        self.assertEqual(result["status"], status, result)
        return result

    def clean(self):
        self.assertFalse(self.git("ls-remote", "origin", self.ref, "refs/heads/gsd-path/M001"))
        self.assertFalse(self.git("for-each-ref", self.auth))
        self.assertFalse(self.pull and self.pull["state"] == "open")

    def finish(self, conclusion):
        self.runs = [dict(name="ci", app={"id": 1}, id=1, head_sha=self.head,
                          status="completed", conclusion=conclusion)]

    def test_upgrade_only_exempts_rulesets(self):
        self.required = []
        self.refused = "repos/open-gsd/demo/rules/branches/main"
        self.error = "gh: Upgrade to GitHub Pro or make this repository public to enable this feature. (HTTP 403)"
        self.check("status", "none-required")
        self.required = ["ci"]
        self.check("status", "needs-candidate")
        self.error = "gh: Resource not accessible (HTTP 403)"
        self.check("status", "unknown")
        self.clean()

    def test_pinned_status_uses_github_requirement(self):
        self.associated = [self.fixture.awaiting_merge_pull(self.head)]
        self.pinned = [dict(context="ci", app_id=4)]
        self.statuses = [dict(context="ci", state="success", id=2, node_id="SC_exact")]
        self.check("status", "green")
        self.refused = "graphql"
        result = self.check("status", "unknown")
        self.assertIn("app", result["reason"])
        self.assertNotIn("missing", str(result))

    def test_url_rewrites_do_not_block_read_or_empty_cleanup(self):
        self.required = []
        for key in ("insteadOf", "pushInsteadOf"):
            setting = f"url.{self.repo.as_posix()}.{key}"
            self.git("config", setting, self.git("config", "remote.origin.url"))
            self.check("status", "none-required")
            self.check("retire", "retired")
            self.required = ["ci"]
            self.assertIn("insteadOf", self.check("status", "unknown")["reason"])
            self.assertIn("push URL", self.check("publish", "unknown", self.head)["reason"])
            self.required = []
            self.git("config", "--unset", setting)

    def test_ready_or_edited_candidate_keeps_its_identity(self):
        self.check("publish", "pending", self.head)
        self.finish("success")
        self.pull.update(draft=False, title="Ready", body="Edited by automation")
        self.check("status", "green")
        for key, value in (("sha", "a" * 40), ("ref", "other")):
            with mock.patch.dict(self.pull["head"], {key: value}):
                self.check("retire", "unknown")
                self.assertEqual(self.pull["state"], "open")
        self.check("retire", "retired")
        self.clean()

    def test_unpinned_needs_latest_success_from_each_app(self):
        self.finish("failure")
        self.runs[0]["app"] = {"id": 1}
        self.runs.append(dict(self.runs[0], app={"id": 2}, id=2, conclusion="success"))
        result = self.check("status", "red")
        self.assertEqual({c["app"] for c in result["checks"]}, {1, 2})
        self.runs.append(dict(self.runs[0], id=3, conclusion="success"))
        self.check("status", "green")

    def resume_green(self):
        # A fresh interpreter knows only the Git refs, reviews and GitHub responses.
        resume = """
import json, sys
from tests.test_forge_checks import CandidateTests, Path, forge, integration
case = CandidateTests()
case.calls, case.refused = [], None
case.__dict__.update(json.load(sys.stdin))
forge.origin = lambda repo: 'open-gsd/demo'
integration.run_command = case.gh
print(json.dumps(forge.run(Path(sys.argv[1]), 'status')))
"""
        keys = "pull runs head required statuses pinned history".split()
        resumed = subprocess.run([sys.executable, "-B", "-c", resume, str(self.repo)],
                                 input=json.dumps({k: getattr(self, k) for k in keys}), encoding="utf-8",
                                 cwd=archive.PROJECT_ROOT, capture_output=True, check=True)
        self.assertEqual(json.loads(resumed.stdout)["status"], "green", resumed.stdout)

    def pinned_candidate(self):
        self.check("publish", "pending", self.head)
        self.pinned = [dict(context="cla", app_id=4)]
        self.statuses = [dict(context="cla", state="success", id=2, node_id="SC_exact")]
        self.finish("success")

    def test_retired_candidate_in_fresh_session(self):
        self.pinned_candidate()
        self.check("status", "green")
        self.check("retire", "retired")
        self.history = [dict(self.pull, number=5), dict(self.pull, number=9,
                        head=dict(self.pull["head"], sha="a" * 40))]
        self.resume_green()

    def test_stop_then_read_after_checks_finish(self):
        self.pinned_candidate()
        self.runs[0].update(status="in_progress", conclusion=None)
        self.check("status", "pending")
        self.check("retire", "retired")
        self.finish("success")
        self.check("status", "green")

    def test_fork_candidate_never_supplies_pr_number(self):
        self.pinned_candidate()
        self.check("retire", "retired")
        self.pull["head"]["repo"]["full_name"] = "other/demo"
        self.history = self.associated = [self.pull]
        self.pull = None
        self.assertTrue(self.check("status", "unknown")["can_publish"])
        self.assertFalse(any("graphql" in call for call in self.calls))
        self.check("publish", "pending", self.head)
        self.check("retire", "retired")

    def test_ready_skip_waits_for_same_app_then_fails(self):
        self.check("publish", "pending", self.head)
        self.finish("skipped")
        self.check("status", "unknown")
        self.pull["draft"] = False
        self.suites = [dict(app={"id": 1}, status="in_progress")]
        self.assertIn("read again", self.check("status", "pending")["reason"])
        self.runs.append(dict(self.runs[0], id=2, conclusion="failure"))
        self.check("status", "red")
        self.check("retire", "retired")

    def test_ready_skip_waits_one_minute(self):
        self.check("publish", "pending", self.head)
        self.pull["draft"] = False
        self.finish("skipped")
        with mock.patch.object(forge, "time", return_value=1735689600 + 5) as now:
            self.check("status", "pending")
            now.return_value = 1735689600 + 61
            self.assertEqual(self.check("status", "green")["checks"][0]["result"], "skipped")
        self.check("retire", "retired")

    def test_ready_skip_ignores_another_apps_queued_suite(self):
        self.check("publish", "pending", self.head)
        self.pull["draft"] = False
        self.finish("skipped")
        self.suites = [dict(app={"id": 1}, status="completed"), dict(app={"id": 2}, status="queued")]
        self.check("status", "green")
        self.check("retire", "retired")

    def test_success_ignores_open_suite(self):
        self.suites = [dict(app={"id": 1}, status="in_progress")]
        self.finish("success")
        self.check("status", "green")

    def test_missing_last_job_never_passes(self):
        self.check("publish", "pending", self.head)
        self.suites = [dict(app={"id": 1}, status="in_progress")]
        self.finish("success")
        self.runs.append(dict(self.runs[0], name="build", status="in_progress", conclusion=None))
        last = self.runs.pop(0)
        self.check("status", "unknown")
        self.runs.append(last)
        self.check("status", "green")
        self.check("retire", "retired")

    def test_ready_skip_needs_readable_complete_suites(self):
        self.check("publish", "pending", self.head)
        self.pull["draft"] = False
        self.finish("skipped")
        self.refused = f"repos/open-gsd/demo/commits/{self.head}/check-suites"
        self.check("status", "unknown")
        self.refused = None
        self.truncated = True
        self.check("status", "unknown")
        self.check("retire", "retired")

    def test_ready_skip_and_neutral_remain_visible_after_close(self):
        self.check("publish", "pending", self.head)
        self.pull["draft"] = False
        self.finish("skipped")
        self.required.append("lint")
        self.runs.append(dict(self.runs[0], name="lint", conclusion="neutral"))
        checks = self.check("status", "green")["checks"]
        self.assertEqual([c["result"] for c in checks], ["skipped", "neutral"])
        self.check("retire", "retired")
        self.resume_green()

    def test_draft_skip_never_counts_after_close(self):
        self.check("publish", "pending", self.head)
        self.finish("skipped")
        self.assertIn("Ready for review", self.check("status", "unknown")["reason"])
        self.check("retire", "retired")
        self.check("status", "unknown")

    def test_failure_beside_draft_skip_is_red_with_hint(self):
        self.check("publish", "pending", self.head)
        self.finish("skipped")
        self.required.append("lint")
        self.runs.append(dict(self.runs[0], name="lint", conclusion="failure"))
        self.assertIn("Ready for review", self.check("status", "red").get("reason", ""))
        self.check("retire", "retired")

    def test_guard_resume_and_integration(self):
        self.assertEqual(check_handoffs.validate_final(self.repo)["verdict"], "pass")
        refused = self.fixture.git(self.repo, "push", "origin", f"{self.head}:{self.ref}")
        self.assertIn("unshipped", refused.stderr)
        self.check("status", "needs-candidate")
        self.clean()
        self.check("publish", "pending", self.head)
        self.assertEqual(self.git("ls-remote", "origin", self.ref).split()[0], self.head)
        self.check("status", "unknown")
        self.finish("success")
        self.resume_green()
        self.assertEqual(self.pull["state"], "open")
        self.check("retire", "retired")
        self.clean()
        _, ship = self.fixture.ship_canonical_bound(self.repo)
        self.assertEqual(self.git("rev-parse", "HEAD^"), self.head)

        def integrate_api(*args):
            if "POST" in args:
                self.assertIn("head=gsd-path/M001", args)
                return subprocess.CompletedProcess(args, 0, json.dumps(self.fixture.awaiting_merge_pull(ship)), "")
            return self.fixture.github_api([])(*args)

        with mock.patch.object(integration, "github_repository", return_value="open-gsd/demo"), \
                mock.patch.object(integration, "run_command", side_effect=integrate_api):
            self.assertEqual(integration.integrate(self.repo, "demo")["status"], "awaiting-merge")
        self.assertEqual(self.git("ls-remote", "origin", "refs/heads/gsd-path/M001").split()[0], ship)

    def test_owner_ruling_requires_current_red_and_unclaimed_findings(self):
        self.check("publish", "pending", self.head)
        self.finish("failure")
        self.check("status", "red")
        self.finish("success")
        self.check("block", "unknown", self.head)
        self.finish("failure")
        self.required = ["ci <platform>"]
        self.runs[0]["name"] = self.required[0]
        patch = self.review / "PATCH-FINDINGS.md"
        patch.write_bytes(b"another review")
        self.check("block", "unknown", self.head)
        self.assertEqual(patch.read_bytes(), b"another review")
        self.assertEqual(self.pull["state"], "open")
        patch.unlink()
        self.check("block", "blocked", self.head)
        self.clean()
        finding = 'Required GitHub checks at ' + self.head + r': {"ci \u003cplatform>": "failure"}'
        gap = self.review / "final-gap-2.md"
        self.assertEqual(gap.read_bytes(), integration.abandon_gap_review_text(self.head, finding, 2).encode())
        self.assertEqual(patch.read_bytes(), integration.abandon_patch_findings_text(
            self.head, finding, ".project/review/final-gap-2.md").encode())
        check_handoffs.validate_patch_findings(self.repo)

    def test_no_consent_unreadable_and_refused(self):
        self.check("publish", "unknown")
        self.check("publish", "unknown", "b" * 40)
        self.assertFalse(self.calls)
        self.required = []
        self.check("publish", "none-required", self.head)
        self.assertTrue(all("POST" not in args and "PATCH" not in args for args in self.calls))
        self.required = ["ci"]
        for endpoint in ("branches/main", "rules/branches/main", f"commits/{self.head}/check-runs",
                         f"commits/{self.head}/status"):
            self.refused = "repos/open-gsd/demo/" + endpoint
            self.assertNotIn("private details", str(self.check("publish", "unknown", self.head)))
        self.refused = "POST"
        self.check("publish", "unknown", self.head)
        self.clean()
        self.refused = None
        hook = self.remote / "hooks/pre-receive"
        hook.write_bytes(b"#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)
        self.check("publish", "unknown", self.head)
        self.clean()
        final = self.review / "FINAL.md"
        final.write_bytes(final.read_bytes().replace(self.head.encode(), b"0" * 40))
        self.check("publish", "unknown", self.head)
        self.clean()

    def test_moved_branch_and_interrupted_retirement(self):
        self.check("publish", "pending", self.head)
        other = self.git("rev-parse", "HEAD^")
        self.fixture.git(self.remote, "update-ref", self.ref, other)
        self.assertIn("retry retire", self.check("retire", "unknown")["reason"])
        self.assertEqual(self.git("ls-remote", "origin", self.ref).split()[0], other)
        self.assertEqual(self.pull["state"], "open")
        self.fixture.git(self.remote, "update-ref", self.ref, self.head)
        self.git("commit", "-q", "--allow-empty", "-m", "new reviewed head")
        self.fixture.restamp_final_review(self.repo)
        self.assertIn("older", self.check("status", "unknown")["reason"])
        self.refused = "PATCH"
        self.check("retire", "unknown")
        self.assertEqual(self.git("rev-parse", self.auth), self.head)
        self.refused = None
        self.check("retire", "retired")
        self.clean()


class PolicyTests(unittest.TestCase):
    def test_rules_and_protection_both_count(self):
        classic = dict(contexts=["build", "test"], checks=[dict(context="test", app_id=7)])
        rules = [dict(type="required_status_checks", parameters={
            "required_status_checks": [dict(context="lint", integration_id=8)]})]
        branch = dict(protection={"required_status_checks": classic})
        self.assertEqual(forge.requirements(branch, rules), {("test", 7), ("build", None), ("lint", 8)})

    def test_missing_commit_and_truncated_results(self):
        path = "repos/open-gsd/demo/commits/" + "a" * 40 + "/check-runs"
        with mock.patch.object(integration, "run_command") as gh:
            gh.return_value = subprocess.CompletedProcess([], 1, "", "gh: No commit found for SHA (HTTP 422)")
            self.assertEqual(forge.pages(path, "check_runs"), [])
            gh.return_value = subprocess.CompletedProcess([], 0, '[{"check_runs":[],"total_count":1}]', "")
            with self.assertRaises(forge.Unavailable):
                forge.pages(path, "check_runs")
            gh.return_value = subprocess.CompletedProcess([], 0, '[{"sha":"wrong"}]', "")
            with self.assertRaises(forge.Unavailable):
                forge.pages("status", "statuses", "a" * 40)

    def test_no_github_contact(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(integration, "run_command") as gh:
            repo = Path(tmp).resolve()
            fixture = archive.ArchiveMilestoneTests()
            fixture.make_repo(repo)
            fixture.git(repo, "remote", "add", "origin", "https://github.com/open-gsd/demo.git")
            state = repo / ".project/STATE.md"
            initial = state.read_bytes()

            def skip():
                self.assertEqual(forge.run(repo, "status")["status"], "not-applicable")
                gh.assert_not_called()

            skip()
            fixture.enable_external_landing_integration(repo)
            skip()
            state.write_bytes(initial)
            fixture.enable_pull_request_integration(repo)
            self.assertEqual(forge.origin(repo), "open-gsd/demo")
            fixture.git(repo, "remote", "set-url", "--push", "origin", "https://github.com/other/demo.git")
            self.assertEqual(forge.run(repo, "publish", "a" * 40)["status"], "unknown")
            gh.assert_not_called()
            fixture.git(repo, "remote", "set-url", "origin", "https://example.org/demo.git")
            skip()
            fixture.git(repo, "remote", "remove", "origin")
            skip()
