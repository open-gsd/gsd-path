import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "daemon"))

from gsd_daemon.config import Config
from gsd_daemon.flavors import probe_foreign
from gsd_daemon.watcher import Watcher

STATE = """# GSD State

**Active Milestone:** M002: Notes
**Active Slice:** S02: Search
**Phase:** {phase}

## Milestone Registry
- ✅ **M001:** Todo App
- 🔄 **M002:** Notes

## Blockers
- {blocker}

## Next Action
Execute T01 in S02.
"""

SCHEMA = """
CREATE TABLE milestones (id TEXT PRIMARY KEY, title TEXT, status TEXT, vision TEXT);
CREATE TABLE slices (milestone_id TEXT, id TEXT, title TEXT, status TEXT);
CREATE TABLE tasks (milestone_id TEXT, slice_id TEXT, id TEXT, title TEXT, status TEXT, files TEXT);
CREATE TABLE assessments (path TEXT PRIMARY KEY, milestone_id TEXT, status TEXT, scope TEXT, created_at TEXT);
CREATE TABLE verification_evidence (id INTEGER PRIMARY KEY, milestone_id TEXT, command TEXT, verdict TEXT, created_at TEXT);
"""

ADAPTER_PROMPT = (
    "Respond only to the final user message below. Do not emit <user_message>, "
    "<assistant_message>, or <prior_system_context> tags in your response.\n\n"
    "<tool_context>\nYou are running inside Claude Code. Use these exact tool names"
)


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


class GsdPiReaderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "app"
        self.base = self.root / ".gsd"
        write(self.base / "STATE.md", STATE.format(phase="executing", blocker="Needs an API key"))
        write(self.base / "PROJECT.md", "# Notes App\n\n## What This Is\n\nA notes app.\n")
        write(self.base / "state.json", json.dumps({"contract": "1.0.0", "next": {"command": "/gsd auto", "label": "Run S02"}}))

    def make_db(self, schema: str = SCHEMA, rows: bool = True) -> None:
        connection = sqlite3.connect(self.base / "gsd.db")
        connection.executescript(schema)
        if rows:
            connection.executescript("""
            INSERT INTO milestones VALUES ('M001', 'Todo App', 'complete', 'Track todos.'), ('M002', 'Notes', 'active', 'Keep notes.');
            INSERT INTO slices VALUES ('M001', 'S01', 'Store', 'complete'), ('M002', 'S01', 'Editor', 'complete'),
                                      ('M002', 'S02', 'Search', 'active');
            INSERT INTO tasks VALUES ('M001', 'S01', 'T01', 'Old task', 'complete', '[]'),
                ('M002', 'S01', 'T01', 'Edit a note', 'complete', '["app.js"]'),
                ('M002', 'S02', 'T01', 'Search titles', 'in_progress', '["search.js", "test.js"]'),
                ('M002', 'S02', 'T02', 'Search tags', 'blocked', '[]');
            INSERT INTO assessments VALUES ('.gsd/phases/01/01-01-ASSESSMENT.md', 'M002', 'pass', 'run-uat', '1'),
                ('.gsd/phases/02/02-01-ASSESSMENT.md', 'M002', 'fail', 'run-uat', '2'),
                ('.gsd/old.md', 'M001', 'pass', 'run-uat', '0');
            INSERT INTO verification_evidence VALUES (1, 'M002', 'npm test', '12/12 pass', '2026-10-01T00:00:00Z'),
                (2, 'M002', 'npm run e2e', 'fail', '2026-10-02T00:00:00Z'), (3, 'M001', 'old', 'pass', '2026-01-01T00:00:00Z');
            """)
        connection.commit()
        connection.close()

    def probe(self) -> dict:
        return probe_foreign(self.root, "gsd-pi").to_dict()

    def test_pre_planning_tracks_live_unit_then_next_action(self) -> None:
        state = STATE.format(phase="pre-planning", blocker="None")
        write(self.base / "STATE.md", state.replace("Execute T01 in S02.", "Plan milestone M002."))
        write(self.base / "state.json", json.dumps({"next": {"unitType": "research-milestone"}}))
        lock = self.base / "auto.lock"
        (self.root / ".gsd.lock").mkdir()
        write(lock, json.dumps({"pid": os.getpid(), "unitType": "research-milestone", "unitId": "M002"}))
        with patch.dict(os.environ, {"GSD_DAEMON_CONFIG": str(Path(self.tmp.name) / "config.json")}):
            watcher = Watcher(Config(parents=[self.tmp.name], session_dirs=[]))
        watcher.poll_once(scan_sessions=False)
        self.assertEqual(next(iter(watcher.projects.values())).workflow["label"], "In research")

        # A process can exit without removing its lock or changing any watched file.
        with patch("gsd_daemon.gsd_pi._pid_alive", return_value=False):
            watcher.poll_once(scan_sessions=False)
        self.assertEqual(next(iter(watcher.projects.values())).workflow["label"], "In plan")

        state = state.replace("Execute T01 in S02.", "Research milestone M002.")
        write(self.base / "STATE.md", state)
        write(lock, json.dumps({"pid": os.getpid(), "unitType": "plan-milestone", "unitId": "M002"}))
        self.assertEqual(self.probe()["workflow"]["label"], "In plan")
        lock.unlink()
        self.assertEqual(self.probe()["workflow"]["label"], "In research")

    def external_gsd_fixture(self) -> Path:
        external = Path(self.tmp.name) / "projects" / "project-id"
        external.parent.mkdir()
        self.base.rename(external)
        state = STATE.format(phase="pre-planning", blocker="None")
        write(external / "STATE.md", state.replace("Execute T01 in S02.", "Plan milestone M002."))
        write(external / "auto.lock", json.dumps({"pid": os.getpid(), "unitType": "research-milestone"}))
        external.with_name(external.name + ".lock").mkdir()
        return external

    def test_symlinked_gsd_reads_heartbeat_beside_target(self) -> None:
        external = self.external_gsd_fixture()
        try:
            self.base.symlink_to(external, target_is_directory=True)
        except (NotImplementedError, OSError) as exc:
            self.skipTest(f"cannot create a directory symlink: {exc}")
        self.addCleanup(self.base.unlink)
        self.assertEqual(self.probe()["workflow"]["label"], "In research")

    @unittest.skipUnless(os.name == "nt", "Windows junctions require Windows")
    def test_junction_gsd_reads_heartbeat_beside_target(self) -> None:
        import _winapi

        external = self.external_gsd_fixture()
        try:
            _winapi.CreateJunction(str(external), str(self.base))
        except (AttributeError, OSError) as exc:
            self.skipTest(f"cannot create a directory junction: {exc}")
        self.addCleanup(self.base.rmdir)
        self.assertEqual(self.probe()["workflow"]["label"], "In research")

    def test_metrics_are_counted_once_and_folder_usage_stays_unassigned(self) -> None:
        host_dir = Path(self.tmp.name) / "sessions"
        for name, timestamp, prompt in (
            ("old", "2025-01-01T00:00:00Z", "$gsd-path-define M002"),
            ("unrelated", "2026-12-20T00:00:01Z", "Check the docs"),
            ("adapter", "2026-12-20T00:00:01Z", ADAPTER_PROMPT),
        ):
            write(host_dir / f"{name}.jsonl", "\n".join(map(json.dumps, [
                {"cwd": str(self.root), "type": "user", "message": {"content": prompt}},
                {"type": "assistant", "timestamp": timestamp, "uuid": name,
                 "message": {"model": "claude-sonnet-4-6", "usage": {"input_tokens": 100}}},
            ])))
        unit = {"type": "execute-task", "id": "M001/S01/T01", "model": "claude-sonnet-4-6",
                "startedAt": 1797724800000, "finishedAt": 1797724802000, "cost": 1.23,
                "tokens": {"input": 10, "output": 20, "cacheRead": 30, "cacheWrite": 40}}
        write(self.base / "metrics.json", json.dumps({
            "projectStartedAt": unit["startedAt"] - 1000,
            "units": [unit, unit, dict(unit, id="M002", type="plan-milestone", cost=2.5)],
        }))
        with patch.dict(os.environ, {"GSD_DAEMON_CONFIG": str(Path(self.tmp.name) / "config.json")}):
            watcher = Watcher(Config(parents=[self.tmp.name], session_dirs=[str(host_dir)]))
        watcher.sessions.prices = {"claude-sonnet-4-6": {"input": 1}}
        watcher.poll_once()
        card = next(iter(watcher.projects.values()))
        spend = card.spend
        self.assertEqual({m["host"]: m["tokens"] for m in spend["models"]}, {"claude": 300, "gsd-pi": 200})
        self.assertEqual((spend["turns"], spend["tokens_cached"], spend["duration_s"]), (5, 60, 4.0))
        self.assertEqual(spend["milestones"], {
            "M001": {"turns": 1, "tokens": 100, "cost": 1.23},
            "M002": {"turns": 1, "tokens": 100, "cost": 2.5},
        })
        # The same index still gives an ordinary GSD Path card its legacy totals.
        legacy = watcher.sessions.spend_for(str(self.root), [], "M002")
        self.assertEqual(legacy["milestones"]["M002"]["tokens"], 300)

    def write_claude(self, name, tokens, prompt=ADAPTER_PROMPT, *, cwd=True, message_id=None, prior_usage=()):
        messages = []
        for index, count in enumerate((*prior_usage, tokens)):
            message = {"model": "claude-sonnet-4-6", "usage": {"input_tokens": count},
                       "content": [{"type": "text", "text": f"Block {index}"}]}
            if message_id is not None:
                message["id"] = message_id
            messages.append({"type": "assistant", "timestamp": "2026-12-20T00:00:01Z",
                             "uuid": f"{name}-{index}", "message": message})
        if prompt is not None:
            messages.insert(0, {"type": "user", "message": {"content": prompt}})
        if cwd:
            messages[0]["cwd"] = str(self.root)
        write(Path(self.tmp.name) / "sessions" / f"{name}.jsonl", "\n".join(map(json.dumps, messages)))

    def unit(self, tokens, *, unit_id="M002", cost=0.2):
        return {"type": "plan-milestone", "id": unit_id, "model": "claude-sonnet-4-6",
                "startedAt": 1797724800000, "finishedAt": 1797724802000,
                "tokens": {"input": tokens}, "cost": cost}

    def spend(self, *units, legacy=False):
        write(self.base / "metrics.json", json.dumps({"units": units}))
        with patch.dict(os.environ, {"GSD_DAEMON_CONFIG": str(Path(self.tmp.name) / "config.json")}):
            watcher = Watcher(Config(parents=[self.tmp.name], session_dirs=[str(Path(self.tmp.name) / "sessions")],
                                     prices={"claude-sonnet-4-6": {"input": 2000}}))
        watcher.poll_once()
        if legacy:
            return watcher.sessions.spend_for(str(self.root), [], "M002")
        return next(iter(watcher.projects.values())).spend

    def test_zero_usage_unit_does_not_hide_transcript(self):
        self.write_claude("stopped", 200)
        self.assertEqual(self.spend(self.unit(0, cost=0))["tokens_in"], 200)

    def test_concurrent_unrecorded_session_stays_visible(self):
        self.write_claude("recorded", 100)
        self.write_claude("crashed", 200)
        self.assertEqual(self.spend(self.unit(100))["tokens_in"], 300)

    def test_equal_overlapping_unit_candidates_stay_visible(self):
        self.write_claude("ambiguous", 100)
        self.assertEqual(self.spend(self.unit(100), self.unit(100, unit_id="M001"))["tokens_in"], 300)

    def test_subagent_is_matched_with_parent_transcript(self):
        self.write_claude("parent", 50)
        self.write_claude("parent/subagents/agent-child", 50, None)
        self.write_claude("parent/subagents/agent-no-cwd", 20, None, cwd=False)
        self.assertEqual(self.spend(self.unit(120))["cost"], 0.2)
        self.assertEqual(self.spend(self.unit(0, cost=0))["tokens_in"], 120)

    def test_adapter_prompt_with_image_can_be_matched(self):
        self.write_claude("image", 100, [{"type": "image"}, {"type": "text", "text": ADAPTER_PROMPT}])
        self.assertEqual(self.spend(self.unit(100))["tokens_in"], 100)

    def test_two_content_blocks_count_as_one_message_for_covering_unit(self):
        self.write_claude("two", 400, message_id="msg_two", prior_usage=(400,))
        self.assertEqual(self.spend(self.unit(400), legacy=True)["tokens_in"], 800)
        self.assertEqual(self.spend(self.unit(400))["tokens_in"], 400)

    def test_last_of_three_message_lines_supplies_usage_for_matching(self):
        self.write_claude("three", 100, message_id="msg_three", prior_usage=(75, 125))
        self.assertEqual(self.spend(self.unit(100), legacy=True)["tokens_in"], 300)
        self.assertEqual(self.spend(self.unit(100))["tokens_in"], 100)

    def test_repeated_subagent_message_is_matched_with_parent(self):
        self.write_claude("parent", 50)
        self.write_claude("parent/subagents/agent-child", 50, None, cwd=False,
                          message_id="msg_child", prior_usage=(50,))
        self.assertEqual(self.spend(self.unit(100))["tokens_in"], 100)

    def test_reused_pid_with_old_heartbeat_leaves_card_phase_and_blocked_status(self):
        heartbeat = self.root / ".gsd.lock"
        heartbeat.mkdir()
        stale = time.time() - 3 * 24 * 60 * 60
        os.utime(heartbeat, (stale, stale))
        lock = self.base / "auto.lock"
        write(lock, json.dumps({"pid": os.getpid(), "unitType": "plan-milestone"}))
        os.utime(lock, (stale, stale))
        self.assertEqual(self.probe()["phase"], "execute")
        write(self.base / "STATE.md", STATE.format(phase="blocked", blocker="Needs help"))
        self.assertEqual(self.probe()["workflow"]["label"], "Blocked")
        heartbeat.rmdir()
        self.assertEqual(self.probe()["workflow"]["label"], "Blocked")

    def test_deeply_nested_lock_and_state_do_not_stop_the_watcher(self):
        nested = "[" * 200000 + "]" * 200000
        for name in ("auto.lock", "state.json"):
            with self.subTest(file=name):
                path = self.base / name
                write(path, nested)
                with patch.dict(os.environ, {"GSD_DAEMON_CONFIG": str(Path(self.tmp.name) / "config.json")}):
                    watcher = Watcher(Config(parents=[self.tmp.name], session_dirs=[]))
                watcher.poll_once(scan_sessions=False)
                self.assertEqual(next(iter(watcher.projects.values())).phase, "execute")
                path.unlink()

    def test_overflowing_costs_are_json_null(self):
        spend = self.spend(self.unit(100, cost=1.7e308),
                           dict(self.unit(100, cost=1.7e308), type="research-milestone"))
        self.assertIsNone(spend["cost"])
        self.assertIsNone(spend["models"][0]["cost"])
        self.assertIsNone(spend["milestones"]["M002"]["cost"])
        json.dumps(spend, allow_nan=False)

    def test_reads_the_database_and_state(self) -> None:
        self.make_db()
        card = self.probe()
        self.assertEqual(card["phases"], ["discuss", "research", "plan", "execute", "verify"])
        self.assertEqual(card["record_files"][0], {"path": ".gsd/STATE.md", "label": "State"})
        self.assertEqual((card["project"], card["vision"], card["milestone"]), ("Notes App", "A notes app.", "Notes"))
        self.assertEqual((card["status"], card["phase"], card["current_wave"]), ("executing", "execute", 2))
        self.assertEqual(card["waves"], {"1": "S01 Editor", "2": "S02 Search"})
        self.assertEqual([(t["id"], t["wave"], t["status"], t["files"]) for t in card["tasks"]], [
            ("S01-T01", 1, "done", ["app.js"]), ("S02-T01", 2, "active", ["search.js", "test.js"]),
            ("S02-T02", 2, "blocked", [])])
        self.assertEqual((card["tasks_done"], card["tasks_total"]), (1, 3))
        self.assertEqual([(m["number"], m["slug"], m["status"], m["goal"]) for m in card["roadmap_milestones"]], [
            ("M001", "Todo App", "shipped", "Track todos."), ("M002", "Notes", "active", "Keep notes.")])
        self.assertEqual([(r["file"], r["verdict"]) for r in card["reviews"]], [
            (".gsd/phases/01/01-01-ASSESSMENT.md", "pass"), (".gsd/phases/02/02-01-ASSESSMENT.md", "fail")])
        self.assertEqual([(e["command"], e["result"]) for e in card["ledger"]], [("npm run e2e", "fail"), ("npm test", "12/12 pass")])
        self.assertEqual((card["intent"], card["next_skill"]), ("Execute T01 in S02.", "/gsd auto"))
        self.assertEqual(card["workflow"], {"state": "active", "label": "In execute"})
        kinds = {(item["kind"], item["label"]) for item in card["attention"]}
        self.assertIn(("blocked", "Needs an API key"), kinds)
        self.assertIn(("blocked", "S02-T02 — Search tags"), kinds)
        self.assertIn(("failed", ".gsd/phases/02/02-01-ASSESSMENT.md — fail"), kinds)
        self.assertEqual(card["health"], "red")

    def test_reading_a_wal_database_leaves_the_project_untouched(self) -> None:
        self.make_db(schema="PRAGMA journal_mode=WAL;" + SCHEMA)
        before = sorted(p.name for p in self.base.iterdir())
        self.assertEqual(self.probe()["milestone"], "Notes")
        self.assertEqual(sorted(p.name for p in self.base.iterdir()), before)

    def test_reads_commits_of_an_open_wal_writer(self) -> None:
        self.make_db(schema="PRAGMA journal_mode=WAL;" + SCHEMA)
        writer = sqlite3.connect(self.base / "gsd.db")
        self.addCleanup(writer.close)
        writer.execute("INSERT INTO tasks VALUES ('M002', 'S02', 'T03', 'Search body', 'pending', '[]')")
        writer.commit()
        self.assertIn("S02-T03", [t["id"] for t in self.probe()["tasks"]])

    def test_reading_a_leftover_wal_is_not_project_activity(self) -> None:
        # A writer that stopped without a checkpoint leaves gsd.db-wal and gsd.db-shm behind.
        # The first reader then rebuilds the shared index; the watch must not take that as activity.
        import shutil
        from gsd_daemon import flavors, probe
        self.make_db(schema="PRAGMA journal_mode=WAL;" + SCHEMA)
        writer = sqlite3.connect(self.base / "gsd.db")
        writer.execute("INSERT INTO tasks VALUES ('M002', 'S02', 'T03', 'Search body', 'pending', '[]')")
        writer.commit()
        left = self.root.parent / "left" / ".gsd"
        shutil.copytree(self.base, left)  # copied while the writer is open: -wal and -shm included
        writer.close()
        self.base = left
        self.root = left.parent
        old = probe.tree_mtime(left, flavors.SKIP["gsd-pi"]) - 100
        for path in [left, *left.iterdir()]:
            os.utime(path, (old, old))
        self.assertIn("S02-T03", [t["id"] for t in self.probe()["tasks"]])
        self.assertGreater((left / "gsd.db-shm").stat().st_mtime, old)  # the read rebuilt the index
        self.assertEqual(probe.tree_mtime(left, flavors.SKIP["gsd-pi"]), old)

    def test_older_schema_without_optional_columns_or_tables(self) -> None:
        self.make_db("""
        CREATE TABLE milestones (id TEXT PRIMARY KEY, title TEXT, status TEXT);
        CREATE TABLE slices (milestone_id TEXT, id TEXT, title TEXT, status TEXT);
        CREATE TABLE tasks (milestone_id TEXT, slice_id TEXT, id TEXT, title TEXT, status TEXT);
        INSERT INTO milestones VALUES ('M002', 'Notes', 'active');
        INSERT INTO slices VALUES ('M002', 'S02', 'Search', 'active');
        INSERT INTO tasks VALUES ('M002', 'S02', 'T01', 'Search titles', 'pending');
        """, rows=False)
        card = self.probe()
        self.assertEqual((card["milestone"], card["tasks_total"], card["reviews"], card["ledger"]), ("Notes", 1, [], []))
        self.assertEqual(card["tasks"][0]["files"], [])

    def test_empty_database_falls_back_to_legacy_markdown(self) -> None:
        self.make_db(rows=False)
        (self.base / "STATE.md").unlink()
        m1 = self.base / "milestones" / "M001"
        write(m1 / "M001-ROADMAP.md", "# M001: Todo App\n\n- [x] **S01: Store** `risk:low`\n")
        write(m1 / "M001-SUMMARY.md", "done\n")
        m2 = self.base / "milestones" / "M002"
        write(m2 / "M002-ROADMAP.md", "# M002: Notes\n\n**Vision:** Keep notes.\n\n## Slices\n\n"
                                      "- [x] **S01: Editor** `risk:low`\n- [ ] **S02: Search** `risk:high`\n")
        write(m2 / "slices" / "S01" / "S01-PLAN.md", "- [x] **T01: Edit a note** `est:1h`\n")
        write(m2 / "slices" / "S02" / "S02-PLAN.md", "- [ ] **T01: Search titles** `est:1h`\n- [ ] **T02: Search tags**\n")
        write(m2 / "slices" / "S02" / "tasks" / "T01-SUMMARY.md", "done\n")
        card = self.probe()
        self.assertEqual([(m["number"], m["status"], m["goal"]) for m in card["roadmap_milestones"]], [
            ("M001", "shipped", None), ("M002", "active", "Keep notes.")])
        self.assertEqual([(t["id"], t["status"]) for t in card["tasks"]], [
            ("S01-T01", "done"), ("S02-T01", "done"), ("S02-T02", "pending")])
        # No STATE.md phase: the open slice still has work.
        self.assertEqual((card["current_wave"], card["phase"], card["workflow"]["label"]), (2, "execute", "In execute"))

    def test_legacy_markdown_with_every_slice_closed_is_in_verify(self) -> None:
        (self.base / "STATE.md").unlink()
        m2 = self.base / "milestones" / "M002"
        write(m2 / "M002-ROADMAP.md", "# M002: Notes\n\n- [x] **S01: Editor**\n- [x] **S02: Search**\n")
        write(m2 / "slices" / "S02" / "S02-PLAN.md", "- [x] **T01: Search titles**\n")
        card = self.probe()
        self.assertEqual((card["current_wave"], card["phase"], card["workflow"]["label"]), (None, "verify", "In verify"))

    def test_state_registry_is_the_last_source(self) -> None:
        card = self.probe()
        self.assertEqual([(m["number"], m["status"]) for m in card["roadmap_milestones"]], [("M001", "shipped"), ("M002", "active")])
        self.assertEqual((card["milestone"], card["tasks_total"]), ("Notes", 0))

    def test_phase_words_decide_the_state(self) -> None:
        cases = {"complete": "shipped", "blocked": "blocked", "paused": "idle",
                 "researching": "active", "completing-milestone": "active"}
        for phase, state in cases.items():
            with self.subTest(phase=phase):
                write(self.base / "STATE.md", STATE.format(phase=phase, blocker="None"))
                self.assertEqual(self.probe()["workflow"]["state"], state)
        # The STATE.md phase wins over what the files suggest (no tasks here would read as plan).
        for phase, step in {"researching": "research", "executing": "execute", "summarizing": "verify",
                            "needs-discussion": "discuss", "replanning-slice": "plan"}.items():
            with self.subTest(phase=phase):
                write(self.base / "STATE.md", STATE.format(phase=phase, blocker="None"))
                card = self.probe()
                self.assertEqual((card["phase"], card["health"]), (step, "green"))

    def test_shipped_project_shows_its_last_milestone_and_skips_old_worktrees(self) -> None:
        self.make_db()
        connection = sqlite3.connect(self.base / "gsd.db")
        connection.execute("UPDATE milestones SET status = 'complete'")
        connection.commit()
        connection.close()
        write(self.base / "STATE.md", "# GSD State\n\n**Active Milestone:** None\n**Phase:** complete\n")
        write(self.base / "PROJECT.md", "# Project\n")  # gsd-pi's generic title
        card = self.probe()
        self.assertEqual((card["workflow"]["state"], card["milestone"], card["project"]), ("shipped", "Notes", None))
        # gsd-pi's old layout kept whole checkouts in .gsd/worktrees: a change there is not project activity.
        from gsd_daemon import flavors, probe
        (self.base / "worktrees" / "M002").mkdir(parents=True)
        before = probe.tree_mtime(self.base, flavors.SKIP["gsd-pi"])
        write(self.base / "worktrees" / "M002" / "app.js", "x\n")
        import os
        os.utime(self.base / "worktrees" / "M002" / "app.js", (before + 100, before + 100))
        self.assertEqual(probe.tree_mtime(self.base, flavors.SKIP["gsd-pi"]), before)

    def test_project_without_milestones_is_not_started(self) -> None:
        write(self.base / "STATE.md", "# GSD State\n\n**Active Milestone:** None\n**Phase:** pre-planning\n")
        card = self.probe()
        self.assertEqual((card["workflow"]["state"], card["milestone"], card["roadmap_milestones"]), ("idle", None, []))


if __name__ == "__main__":
    unittest.main()
