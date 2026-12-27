#!/usr/bin/env python3
"""Read required GitHub checks, or manage one owner-approved ship candidate."""
import sys

sys.dont_write_bytecode = True

import argparse
import json
import re
from contextlib import nullcontext
from datetime import datetime
from pathlib import Path
from time import time
from urllib.parse import quote

if __package__:
    from . import _common, archive_milestone, check_handoffs, integration, members, pipeline_state
else:
    import _common, archive_milestone, check_handoffs, integration, members, pipeline_state


class Unavailable(RuntimeError):
    """Safe to display. Never echo command output, credentials or remote URLs."""


def api(endpoint, *args):
    result = integration.run_command("gh", "api", "--hostname", "github.com", endpoint, *args)
    if result.returncode:
        if ("/rules/branches/" in endpoint and
                re.match(r"gh: Upgrade to GitHub .+ \(HTTP 403\)$", result.stderr.strip())):
            return [[]]
        if (endpoint.endswith("/check-runs") and "HTTP 422" in result.stderr
                and "No commit found for SHA" in result.stderr):
            return [{"check_runs": [], "total_count": 0}]
        raise Unavailable(f"Cannot read or update {endpoint}. Check gh sign-in, access and network.")
    return json.loads(result.stdout)


def pages(endpoint, key=None, head=None):
    data = api(endpoint, "--paginate", "--slurp")
    if not isinstance(data, list) or not data:
        raise Unavailable(f"Unreadable pages for {endpoint}")
    rows = []
    for page in data:
        if head and page["sha"] != head:
            raise Unavailable("Status response is for another commit")
        items = page[key] if key else page
        if not isinstance(items, list):
            raise Unavailable(f"Invalid list for {endpoint}")
        rows.extend(items)
    if key and len(rows) != data[0]["total_count"]:
        raise Unavailable(f"Incomplete {key} response")
    return rows


def requirements(branch, rules):
    classic = branch["protection"]["required_status_checks"]
    contexts, checks = classic["contexts"], classic["checks"]
    if not isinstance(contexts, list) or not isinstance(checks, list):
        raise Unavailable("Unreadable branch protection")
    required = {(row["context"], row["app_id"]) for row in checks}
    pinned = {name for name, _ in required}
    required.update((name, None) for name in contexts if name not in pinned)
    for rule in rules:
        if rule["type"] == "workflows":
            raise Unavailable("Required workflows cannot be verified by check name")
        if rule["type"] == "required_status_checks":
            rows = rule["parameters"]["required_status_checks"]
            if not isinstance(rows, list) or not rows:
                raise Unavailable("Unreadable required status check rule")
            for row in rows:
                required.add((row["context"], row.get("integration_id")))
    for name, app in required:
        if not isinstance(name, str) or not name.strip() or (app is not None and type(app) is not int):
            raise Unavailable("Invalid required check name or app")
    return {(name, None if app == -1 else app) for name, app in required}


def required_status_ids(ids, pull):
    """REST omits status app IDs. Ask GitHub about the exact status nodes on this PR."""
    if not ids or not pull:
        return set()
    try:
        query = ("query($ids:[ID!]!,$pr:Int!){nodes(ids:$ids){"
                 "... on StatusContext{id isRequired(pullRequestNumber:$pr)}}}")
        data = api("graphql", "-f", f"query={query}", "-F", f"pr={pull['number']}",
                   *(arg for node in ids for arg in ("-f", f"ids[]={node}")))
        return {n["id"] for n in data["data"]["nodes"] if n and n["isRequired"] is True}
    except (Unavailable, OSError, KeyError, TypeError, ValueError):
        pass
    return set()


def verdict(head, required, runs, statuses, published, verified=frozenset(), pull=None, busy=frozenset()):
    checks = []
    for name, app in sorted(required, key=str):
        latest = {}
        for run in runs:
            if run["name"] != name or run["head_sha"] != head:
                continue
            source = (run.get("app") or {}).get("id")
            if app is not None and app != source:
                continue
            if source not in latest or int(run["id"]) > int(latest[source]["id"]):
                latest[source] = run
        legacy = [s for s in statuses if s["context"] == name]
        # When a status and a check share a name, both must pass.
        for source, run in latest.items():
            result = run["status"]
            if result == "completed":
                result = run["conclusion"]
            checks.append(dict(name=name, app=source, result=result, url=run.get("html_url")))
        if legacy:
            status = max(legacy, key=lambda s: int(s["id"]))
            known = app is None or (status.get("node_id") in verified
                                    and sum(n == name for n, _ in required) == 1)
            checks.append(dict(name=name, app=app, result=status["state"] if known else "unverified app",
                               url=status.get("target_url")))
        if not latest and not legacy:
            checks.append(dict(name=name, app=app, result="missing"))
    results = {c["result"] for c in checks}
    skip_unknown = "skipped" in results and (not pull or pull.get("draft") is not False)
    if results & {"failure", "error", "cancelled", "timed_out", "startup_failure", "stale"}:
        state = "red"
    elif "unverified app" in results:
        return dict(status="unknown", checks=checks, reason="GitHub could not confirm the required status app")
    elif skip_unknown:
        state = "unknown"
    elif "skipped" in results and (
            any(c["result"] == "skipped" and c["app"] in busy for c in checks)
            or time() - datetime.fromisoformat(pull["updated_at"].replace("Z", "+00:00")).timestamp() < 60):
        return dict(status="pending", checks=checks, reason="A real run may still replace the skip, read again.")
    elif results and results <= {"success", "neutral", "skipped"}:
        state = "green"
    elif results & {"queued", "in_progress", "pending", "waiting", "requested", "action_required"}:
        state = "pending"
    elif "missing" in results and not published:
        state = "needs-candidate"
    else:
        state = "unknown"
    result = dict(status=state, checks=checks)
    if skip_unknown:
        result["reason"] = ("Check skipped, perhaps because this is a draft. Select Ready for review "
                            "on GitHub and read again." if pull and pull["state"] == "open"
                            else "Check skipped. Cannot confirm that the pull request was ready for review.")
    elif state == "unknown":
        result["reason"] = "Required checks have no successful run. See missing or inconclusive results."
    return result


def origin(repo):
    try:
        name = integration.github_repository(repo)
    except archive_milestone.ArchiveError:
        return None
    if not re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+", name):
        raise Unavailable("Invalid GitHub repository")
    return name


def require_push_address(repo):
    # A separate push URL could publish the owner's work somewhere else.
    configured = _common.run_git(repo, "config", "--get", "remote.origin.url").stdout.strip()
    for flags in ((), ("--push",)):
        urls = _common.run_git(repo, "remote", "get-url", *flags, "--all", "origin")
        if urls.returncode or urls.stdout.splitlines() != [configured]:
            raise Unavailable("Use one matching origin fetch and push URL. Remove the insteadOf or "
                              "pushInsteadOf rewrite for this origin before publishing.")


def candidate_branch(state):
    return state.branch.replace("gsd-path/", "gsd-path-candidate/", 1)


class Candidate:
    def __init__(self, repo, state, repository):
        self.repo = repo
        self.repository = repository
        self.root = f"repos/{repository}"
        self.base = state.default_branch
        self.branch = candidate_branch(state)
        if self.branch == self.base:
            raise Unavailable("Candidate name is the default branch")
        self.ref = f"refs/heads/{self.branch}"
        self.auth = members._authorization_ref(state.project, "push", self.ref)
        self.sha = integration.optional_ref(repo, self.auth)

    def validate(self, pull):
        integration.require_pull_request_shape(pull)
        integration.require_pull_request_identity(self.repository, pull, self.branch, self.sha, self.base)
        if pull["state"] != "open" or pull["merged_at"] is not None:
            raise Unavailable("The candidate pull request changed. Inspect it before retrying.")
        return pull

    def draft(self):
        pulls = pages(f"{self.root}/pulls?state=open&head={self.repository.split('/')[0]}:{self.branch}")
        if len(pulls) > 1:
            raise Unavailable("Ambiguous candidate pull request")
        return self.validate(pulls[0]) if pulls else None

    def reviewed_pull(self, head, commit):
        # GitHub omits closed, unmerged PRs from the commit's associated PRs.
        history = pages(f"{self.root}/pulls?state=all&head={self.repository.split('/')[0]}:{self.branch}")
        matches = [p for p in history if p["head"]["ref"] == self.branch and p["head"]["sha"] == head
                   and p["base"]["ref"] == self.base
                   and integration.pull_request_head_matches_repository(p, self.repository)]
        if matches:
            return max(matches, key=lambda p: p["number"])
        # Checks can already exist on a regular PR before any candidate is published.
        return next((p for p in pages(f"{commit}/pulls") if p["head"]["sha"] == head
                     and p["base"]["ref"] == self.base and p["head"]["ref"] != self.branch), None)

    def read(self, head):
        base = quote(self.base, safe="")
        branch = api(f"{self.root}/branches/{base}")
        required = requirements(branch, pages(f"{self.root}/rules/branches/{base}"))
        info = dict(head=head, base=self.base, base_sha=branch["commit"]["sha"], candidate=self.sha,
                    repository=self.repository, branch=self.branch)
        if not re.fullmatch("[0-9a-f]{40}", info["base_sha"]):
            raise Unavailable("Unreadable base commit")
        if self.sha and self.sha != head:
            return dict(info, status="unknown", reason="Retire the older candidate first")
        if not required:
            return dict(info, status="none-required")
        pull = None
        if self.sha:
            pull = self.draft()
            if not pull:
                return dict(info, status="unknown", reason="No open draft. Retire before retrying.")
            info["draft"] = pull["html_url"]
        commit = f"{self.root}/commits/{head}"
        runs = pages(f"{commit}/check-runs", "check_runs")
        statuses = pages(f"{commit}/status", "statuses", head)
        pins = {name for name, app in required if app is not None}
        ids = [s["node_id"] for s in statuses if s["context"] in pins and s.get("node_id")]
        skipped = {r["name"] for r in runs if r.get("conclusion") == "skipped"}
        has_skip = any(name in skipped for name, _ in required)
        if not pull and (ids or has_skip):
            pull = self.reviewed_pull(head, commit)
        verified = required_status_ids(ids, pull)
        busy = set()
        if has_skip and pull and pull.get("draft") is False:
            suites = pages(f"{commit}/check-suites", "check_suites")
            busy = {s["app"]["id"] for s in suites if s["status"] != "completed"}
        info.update(verdict(head, required, runs, statuses, bool(self.sha), verified, pull, busy))
        if info["status"] == "needs-candidate" or (
                info["status"] == "unknown" and not self.sha and (not pull or pull["state"] == "closed")
                and any(c["result"] in {"skipped", "unverified app"} for c in info["checks"])):
            try:
                require_push_address(self.repo)
            except Unavailable as error:
                return dict(info, status="unknown", reason=str(error))
            info["can_publish"] = True
        return info

    def push(self, source, expected):
        result = _common.run_git(self.repo, "push", "--no-follow-tags", "--recurse-submodules=no",
                                 f"--force-with-lease={self.ref}:{expected}", "origin", f"{source}:{self.ref}")
        if result.returncode:
            raise Unavailable(f"Origin refused the leased update of {self.ref}")

    def publish(self, head, state):
        require_push_address(self.repo)
        if integration.live_remote_ref(self.repo, self.ref) or self.draft():
            raise Unavailable("Candidate name already in use. Ask its owner to free the branch or archive without checks.")
        reviewed(self.repo, state, head)
        # Create, never replace, the guard's exact-SHA authorization.
        if _common.run_git(self.repo, "update-ref", self.auth, head, "").returncode:
            raise Unavailable("Another candidate owns the authorization")
        self.sha = head
        try:
            self.push(head, "")
            reviewed(self.repo, state, head)
            if integration.live_remote_ref(self.repo, self.ref) != head:
                raise Unavailable("Candidate moved before draft creation")
            pull = api(f"{self.root}/pulls", "--method", "POST", "-F", "draft=true",
                       "-f", f"head={self.branch}", "-f", f"base={self.base}",
                       "-f", f"title=Check {self.branch} before archive",
                       "-f", f"body=Temporary GSD Path checks for {self.sha}. Do not merge.")
            self.validate(pull)
        except Exception:
            self.retire()
            raise
        return dict(status="pending", head=head, candidate=head, draft=pull["html_url"])

    def retire(self):
        if not self.sha:
            return
        live = integration.live_remote_ref(self.repo, self.ref)
        if live and live != self.sha:
            raise Unavailable("Candidate moved. Ask the branch owner to preserve their work and "
                              f"restore {self.branch} to {self.sha}, then retry retire.")
        pull = self.draft()
        if pull:
            integration.close_pull_request(self.repository, pull)
        if live:
            self.push("", self.sha)
        if _common.run_git(self.repo, "update-ref", "-d", self.auth, self.sha).returncode:
            raise Unavailable("Cannot clear the candidate authorization")
        self.sha = None


def reviewed(repo, state, expected):
    result = check_handoffs.validate_final(repo)
    head = result["reviewed_head"]
    branch = _common.run_git(repo, "symbolic-ref", "--short", "HEAD").stdout.strip()
    if (result["verdict"] != "pass" or state.archive or branch != state.branch
            or archive_milestone.strict_state(repo)[0] != state
            or (expected is not None and head != expected)):
        raise Unavailable("Expected the passing final review at the approved bound HEAD")
    return head


def execute(repo, command, expected):
    repo = repo.resolve()
    active = archive_milestone.require_project_layout(repo)
    state = archive_milestone.strict_state(repo)[0]
    if state.integration != "pull-request" or not integration.is_bound_branch(state.branch or ""):
        return dict(status="not-applicable")
    repository = origin(repo)
    if not repository:
        if command == "retire":
            ref = "refs/heads/" + candidate_branch(state)
            if integration.optional_ref(repo, members._authorization_ref(state.project, "push", ref)):
                raise Unavailable("Restore the candidate origin before retirement")
        return dict(status="not-applicable")
    # Serialize publication and cleanup across linked worktrees, without a journal.
    lock = nullcontext() if command == "status" else pipeline_state._state_lock(members._common_dir(repo))
    with lock:
        return dispatch(repo, active, state, Candidate(repo, state, repository), command, expected)


def dispatch(repo, active, state, candidate, command, expected):
    if command == "retire":
        candidate.retire()
        return dict(status="retired")
    if command != "status" and not expected:
        raise Unavailable("An explicit owner decision for this HEAD is required")
    head = reviewed(repo, state, expected)
    info = candidate.read(head)
    info["members"] = {m["name"]: "not consulted" for m in members.read_members(repo)}
    if command == "status" or info["status"] == "none-required":
        return info
    if command == "publish":
        if info.get("can_publish"):
            return candidate.publish(head, state)
        if info["status"] == "unknown":
            return info
    if command != "block" or info["status"] != "red":
        raise Unavailable(f"Refusing {command}. Current check status is {info['status']}")
    finding = "Required GitHub checks at " + head + ": " + json.dumps(
        {row["name"]: row["result"] for row in info["checks"]
         if row["result"] not in {"success", "neutral", "skipped"}},
        sort_keys=True).replace("<", r"\u003c")
    if integration.abandon_findings_conflict(active / "review", finding):
        raise Unavailable("Existing PATCH-FINDINGS.md belongs to another review")
    candidate.retire()
    reviewed(repo, state, head)
    integration.write_abandon_integration_findings(active, finding)
    pipeline_state.transition_state(
        repo, expected={"phase": "ship", "status": "active", "branch": state.branch, "archive": None},
        changes={"status": "blocked"}, event="required GitHub checks failed. Owner chose patch planning")
    return dict(info, status="blocked")


def run(repo, command, expected=None):
    try:
        return execute(repo, command, expected)
    except (Unavailable, check_handoffs.HandoffError) as error:
        return dict(status="unknown", reason=str(error))
    except FileNotFoundError:
        return dict(status="unknown", reason="Missing gh, Git or review files")
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError):
        return dict(status="unknown", reason="Cannot verify GitHub or local state. Check gh, origin and review data.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("status", "publish", "retire", "block"))
    parser.add_argument("--repo", type=Path, required=True)
    parser.add_argument("--owner-approved-head")
    args = parser.parse_args()
    result = run(args.repo, args.command, args.owner_approved_head)
    print(json.dumps(result))
    return int(args.command != "status" and result["status"] == "unknown")


if __name__ == "__main__":
    sys.exit(main())
