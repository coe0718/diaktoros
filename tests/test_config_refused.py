#!/usr/bin/env python3
"""#3085: a refused loop config is recorded by the gates, sent as an observer notice by the
watchdog (once per cause, again after ``REPEAT_S``, an all-clear when it loads), and said by
``explain`` and ``status``.

The gates run as real scripts through the harness fixture (stub GitHub, disposable HOME); the
watchdog's pass runs in-process with a fake clock, posting to the harness's live webhook sink.
"""
from __future__ import annotations
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)

import io
import json
import os
import pathlib
import subprocess
import sys
import time
import unittest
from contextlib import redirect_stdout
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import run_tests as t  # noqa: E402
from diaktoros import config, config_refused, observer  # noqa: E402
from diaktoros.cli import operations  # noqa: E402

T0 = 1_800_000_000.0
ROUTE = "widgets-observe"


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        t.HOST = t.start_sink()
        t.DATA["host"] = t.HOST
        cls._env = dict(os.environ)
        os.environ.update(t.env())

    @classmethod
    def tearDownClass(cls):
        os.environ.clear()
        os.environ.update(cls._env)

    def setUp(self):
        t.reset(prs={"7": t.pr(7), "9": t.pr(9)})
        t.STATE_DIR.mkdir(parents=True, exist_ok=True)
        self.swept()

    def swept(self, at=None) -> None:
        """A watchdog that swept just now (``at``): the gates leave the notice to it (#3132)."""
        file = config_refused.path()
        file.parent.mkdir(parents=True, exist_ok=True)
        data = json.loads(file.read_text()) if file.exists() else {"repos": {}, "last_good": {}}
        data["watchdog_at"] = time.time() if at is None else at
        file.write_text(json.dumps(data))

    # -- fixtures ---------------------------------------------------------------------------

    def widgets(self) -> dict:
        return json.loads((t.LOOPS_DIR / "widgets.json").read_text())

    def stray(self, name: str = "ruleset", repo: str = t.REPO, junk: str = "rules") -> pathlib.Path:
        """A backup saved into the config directory: a loop file the loader refuses (an unknown
        key) that names ``repo``, as on 2026-12-14."""
        cfg = {**self.widgets(), "id": name, "repo": repo, junk: [{"name": "main"}],
               "state_dir": str(t.TMP / f"{name}-state")}
        path = t.LOOPS_DIR / f"{name}.json"
        path.write_text(json.dumps(cfg))
        return path

    def duplicate(self) -> None:
        cfg = {**self.widgets(), "id": "widgets2", "state_dir": str(t.TMP / "widgets2-state")}
        (t.LOOPS_DIR / "widgets2.json").write_text(json.dumps(cfg))

    def record(self) -> dict:
        return json.loads(config_refused.path().read_text())

    def gate(self, script: str, payload: dict) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, str(t.ROOT / "scripts" / script)],
                              input=json.dumps(payload), capture_output=True, text=True,
                              env=t.env(), timeout=120)

    def posts(self) -> list[dict]:
        return [t.notice(r) for r in t.observer_posts(ROUTE)]

    def event(self, number: int, action: str = "opened") -> None:
        """A gate's refusal, in-process (what ``payload_loop`` records)."""
        config_refused.record_gate(t.REPO, t.pr_payload(number, action=action), "refused",
                                   "gate_reviewer")


class GateRecords(Base):
    def test_a_refused_config_is_recorded_without_changing_the_gates_answer(self):
        baseline = self.gate("gate_reviewer.py", t.pr_payload(7))
        self.assertEqual(self.record()["repos"], {})
        self.stray()
        proc = self.gate("gate_reviewer.py", t.pr_payload(7))
        self.assertEqual(proc.returncode, baseline.returncode, proc)
        self.assertEqual(proc.returncode, 0, proc)
        self.assertTrue(proc.stdout.startswith("[SILENT]"), proc)
        self.assertNotIn("Traceback", proc.stderr)
        self.assertIn(f"loop config refused for {t.REPO}", proc.stderr)
        entry = self.record()["repos"][t.REPO]
        self.assertEqual(entry["files"], ["ruleset.json"])
        self.assertIn("rules", entry["reason"])
        self.assertEqual(entry["dropped"], 1)
        self.assertEqual([(e["number"], e["pr"], e["action"], e["gate"]) for e in entry["events"]],
                         [(7, True, "review_requested", "gate_reviewer")])
        self.assertIsNone(entry["notified_at"])          # the gate never sends a notice
        self.assertEqual(self.posts(), [])

    def test_duplicate_loops_are_recorded_naming_both_files(self):
        self.duplicate()
        proc = self.gate("gate_reviewer.py", t.pr_payload(9))
        self.assertEqual(proc.returncode, 0, proc)
        self.assertTrue(proc.stdout.startswith("[SILENT]"), proc)
        entry = self.record()["repos"][t.REPO]
        self.assertEqual(entry["files"], ["widgets.json", "widgets2.json"])
        self.assertIn("duplicate loop configs", entry["reason"])
        self.assertEqual(entry["events"][0]["number"], 9)

    def test_the_app_dispatcher_records_its_refusal(self):
        self.stray()
        proc = self.gate("gate_app.py", t.pr_payload(7, action="opened"))
        self.assertEqual(proc.returncode, 0, proc)
        self.assertTrue(proc.stdout.startswith("[SILENT]"), proc)
        self.assertIn("app events: loop config refused", proc.stderr)
        entry = self.record()["repos"][t.REPO]
        self.assertEqual([(e["number"], e["action"], e["gate"]) for e in entry["events"]],
                         [(7, "opened", "gate_reviewer")])

    def test_an_unreadable_record_is_never_replaced_and_the_gate_still_answers(self):
        self.stray()
        config_refused.path().parent.mkdir(parents=True, exist_ok=True)
        config_refused.path().write_text("{not json")
        proc = self.gate("gate_reviewer.py", t.pr_payload(7))
        self.assertEqual(proc.returncode, 0, proc)
        self.assertTrue(proc.stdout.startswith("[SILENT]"), proc)
        self.assertIn("config refusal not recorded", proc.stderr)
        self.assertIn("unreadable", proc.stderr)
        self.assertEqual(config_refused.path().read_text(), "{not json")

    def test_a_burst_keeps_every_pr_and_the_count(self):
        self.stray()
        self.event(7)
        for _ in range(config_refused.EVENTS_KEPT + 10):
            self.event(9, "synchronize")
        entry = self.record()["repos"][t.REPO]
        self.assertEqual(entry["dropped"], config_refused.EVENTS_KEPT + 11)
        self.assertEqual(len(entry["events"]), config_refused.EVENTS_KEPT)
        self.assertIn(7, [e["number"] for e in entry["events"]])


class Sweep(Base):
    def setUp(self):
        super().setUp()
        t.observer_route()

    def test_nothing_at_all_without_a_cause(self):
        for step in range(3):
            self.assertEqual(config_refused.sweep(T0 + step * 600), [])
        self.assertEqual(self.posts(), [])
        self.assertEqual(self.record()["repos"], {})

    def test_one_urgent_notice_per_cause_across_many_sweeps(self):
        self.stray()
        lines = config_refused.sweep(T0)
        self.assertEqual(len(lines), 1, lines)
        self.assertIn("[ruleset] config refused — ", lines[0])
        self.assertIn("notice sent via [widgets]", lines[0])
        self.event(7)
        self.event(9)
        for step in range(1, 30):                       # every ten minutes for ~5 hours
            self.assertEqual(config_refused.sweep(T0 + step * 600), [], step)
        posts = self.posts()
        self.assertEqual(len(posts), 1, posts)
        notice = posts[0]
        self.assertEqual(notice["event"], "config_refused")
        for part in ("ruleset.json", "rules", "~/.hermes/backups",
                     "`hermes dk doctor --loop ruleset`", t.REPO):
            self.assertIn(part, notice["message"])
        self.assertTrue(observer.is_urgent("config_refused"))

    def test_it_repeats_after_six_hours_with_the_events_dropped(self):
        self.stray()
        config_refused.sweep(T0)
        self.event(7)
        self.event(9)
        self.assertEqual(config_refused.sweep(T0 + config_refused.REPEAT_S - 1), [])
        lines = config_refused.sweep(T0 + config_refused.REPEAT_S)
        self.assertEqual(len(lines), 1, lines)
        self.assertIn("last notice at ", lines[0])
        posts = self.posts()
        self.assertEqual(len(posts), 2, posts)
        self.assertIn("2 event(s) dropped", posts[1]["message"])
        self.assertEqual(config_refused.sweep(T0 + config_refused.REPEAT_S + 60), [])

    def test_a_changed_cause_sends_anew(self):
        self.stray()
        config_refused.sweep(T0)
        self.stray(junk="branches")                     # the same file, another defect
        lines = config_refused.sweep(T0 + 60)
        self.assertEqual(len(lines), 1, lines)
        posts = self.posts()
        self.assertEqual(len(posts), 2, posts)
        self.assertIn("branches", posts[1]["message"])

    def test_an_all_clear_lists_each_pr_with_its_review_command(self):
        stray = self.stray()
        config_refused.sweep(T0)
        self.event(7)
        self.event(9, "review_requested")
        self.event(7, "synchronize")
        config_refused.record_gate(t.REPO, {"repository": {"full_name": t.REPO},
                                            "action": "opened",
                                            "issue": {"number": 40}}, "refused", "gate_triage")
        backups = t.TMP / "backups"
        backups.mkdir(exist_ok=True)
        stray.rename(backups / stray.name)
        lines = config_refused.sweep(T0 + 60)
        self.assertEqual(len(lines), 1, lines)
        self.assertIn("config loads again", lines[0])
        posts = self.posts()
        self.assertEqual([p["event"] for p in posts], ["config_refused", "config_loaded"])
        message = posts[1]["message"]
        self.assertIn("`hermes dk review --loop widgets --pr 7`", message)
        self.assertIn("`hermes dk review --loop widgets --pr 9`", message)
        self.assertNotIn("--pr 40", message)             # an issue has no review to re-ask
        self.assertIn("4 event(s) dropped", message)
        self.assertIsNotNone(self.record()["repos"][t.REPO]["cleared_at"])
        self.assertEqual(config_refused.sweep(T0 + 120), [])
        self.assertEqual(len(self.posts()), 2)

    def test_a_refusal_repaired_before_any_sweep_is_still_named_in_the_all_clear(self):
        stray = self.stray()
        self.event(7)                                   # recorded by the gate; no sweep yet
        backups = t.TMP / "backups"
        backups.mkdir(exist_ok=True)
        stray.rename(backups / stray.name)
        config_refused.sweep(T0 + 60)
        posts = self.posts()
        self.assertEqual([p["event"] for p in posts], ["config_loaded"])
        message = posts[0]["message"]
        reason = self.record()["repos"][t.REPO]["reason"]
        self.assertTrue(reason)
        self.assertIn(f"never announced while it lasted: {stray.name} — {reason}", message)
        self.assertIn("`hermes dk review --loop widgets --pr 7`", message)
        self.assertIn(posts[0]["event"], observer.URGENT_EVENTS)

    def test_an_all_clear_after_a_notice_does_not_repeat_the_cause(self):
        stray = self.stray()
        config_refused.sweep(T0)
        stray.rename(t.TMP / stray.name)
        config_refused.sweep(T0 + 60)
        self.assertNotIn("never announced", self.posts()[1]["message"])

    def test_a_duplicate_is_noticed_without_any_event(self):
        self.duplicate()
        lines = config_refused.sweep(T0)
        self.assertEqual(len(lines), 1, lines)
        posts = self.posts()
        self.assertEqual(len(posts), 1, posts)
        self.assertIn("widgets.json, widgets2.json", posts[0]["message"])
        self.assertIn("duplicate loop configs", posts[0]["message"])
        self.assertIn("move one of them", posts[0]["message"])

    def test_another_repositorys_loop_carries_the_notice(self):
        self.stray("legacy", repo="acme/legacy")
        lines = config_refused.sweep(T0)
        self.assertEqual(len(lines), 1, lines)
        self.assertIn("via [widgets]", lines[0])
        posts = self.posts()
        self.assertEqual(len(posts), 1, posts)
        self.assertIn("acme/legacy: legacy.json", posts[0]["message"])
        self.assertNotIn(t.REPO + ":", posts[0]["message"])

    def test_the_delivery_order_is_same_repo_then_other_loops_then_snapshots(self):
        feed = {"route": ROUTE, "profile": "arbiter-profile", "deliver": "telegram"}

        def loop(loop_id, repo, **extra):
            return {"id": loop_id, "repo": repo, "state_dir": str(t.TMP / loop_id),
                    "host": t.HOST, "observer": feed, **extra}
        loops = [loop("aaa", "acme/other"), loop("zzz", t.REPO), loop("mute", t.REPO,
                 observer={**feed, "mute": True}), loop("picky", "acme/other",
                 observer={**feed, "events": ["opened"]})]
        snaps = {"acme/third": {"s1": loop("s1", "acme/third")}, t.REPO: {"s2": loop("s2", t.REPO)},
                 "acme/other": {"aaa": loop("aaa", "acme/other")}}
        order = [lp["id"] for lp in config_refused._candidates(t.REPO, loops, snaps,
                                                                "config_refused")]
        self.assertEqual(order, ["zzz", "aaa", "s2", "s1"])

    def test_the_last_good_snapshot_carries_it_when_no_loop_loads(self):
        self.assertEqual(config_refused.sweep(T0), [])            # healthy: the snapshot is kept
        snap = self.record()["last_good"][t.REPO]["widgets"]
        self.assertEqual(snap["observer"]["route"], ROUTE)
        self.assertNotIn("tokens", snap)
        cfg = self.widgets()
        cfg.pop("read_token")                                      # now nothing loads
        (t.LOOPS_DIR / "widgets.json").write_text(json.dumps(cfg))
        self.assertEqual(config.readable_loops()[0], [])
        lines = config_refused.sweep(T0 + 60)
        self.assertEqual(len(lines), 1, lines)
        self.assertIn("via [widgets]", lines[0])
        posts = self.posts()
        self.assertEqual(len(posts), 1, posts)
        self.assertIn("widgets.json", posts[0]["message"])
        self.assertIn("'read_token' is not set", posts[0]["message"])

    def test_with_no_way_to_send_the_line_is_the_notice_once(self):
        cfg = self.widgets()
        cfg.pop("observer")
        (t.LOOPS_DIR / "widgets.json").write_text(json.dumps(cfg))
        self.stray()
        lines = config_refused.sweep(T0)
        self.assertEqual(len(lines), 1, lines)
        self.assertIn("this line is the notice", lines[0])
        self.assertIn("ruleset.json", lines[0])
        self.assertEqual(config_refused.sweep(T0 + 60), [])
        self.assertEqual(self.posts(), [])

    def test_an_unreadable_record_fails_closed_and_loud(self):
        self.stray()
        config_refused.path().parent.mkdir(parents=True, exist_ok=True)
        config_refused.path().write_text("[]")
        for step in range(2):
            lines = config_refused.sweep(T0 + step)
            self.assertIn("record unreadable", lines[0])
            self.assertTrue(any("ruleset.json" in line for line in lines[1:]), lines)
        self.assertEqual(config_refused.path().read_text(), "[]")
        self.assertEqual(self.posts(), [])

    def test_the_cron_watchdog_says_it_once_not_watchdog_failed(self):
        self.stray("legacy", repo="acme/legacy")
        first, _, err = t.run("watchdog.py", None)
        self.assertNotIn("Traceback", err)
        self.assertNotIn("watchdog failed", first)
        self.assertIn("[legacy] config refused — acme/legacy: legacy.json", first)
        again, _, _ = t.run("watchdog.py", None)
        self.assertNotIn("legacy", again)
        refusals = [p for p in self.posts() if p["event"].startswith("config_")]
        self.assertEqual(len(refusals), 1, self.posts())


class ReviewOfPR3115(Base):
    """The all-clear's recovery information survives a digest, later refusals, a second episode
    in the same second, and a burst; an issue event never asks for a PR review."""

    def setUp(self):
        super().setUp()
        t.observer_route()

    def issue_event(self, number: int) -> None:
        config_refused.record_gate(t.REPO, {"repository": {"full_name": t.REPO},
                                            "action": "opened", "issue": {"number": number}},
                                   "refused", "gate_triage")

    def episode(self, at: float, *prs: int) -> None:
        """One refusal, its PR events, and its all-clear."""
        stray = self.stray()
        config_refused.sweep(at)
        for number in prs:
            self.event(number)
        stray.unlink()
        config_refused.sweep(at + 0.1)

    def test_a_digest_never_holds_back_the_all_clears_commands(self):
        cfg = self.widgets()
        cfg["observer"] = {**cfg["observer"], "digest_min": 30}
        (t.LOOPS_DIR / "widgets.json").write_text(json.dumps(cfg))
        self.assertTrue(observer.is_urgent("config_loaded"))
        self.episode(T0, 7)
        loaded = [p for p in self.posts() if p["event"] == "config_loaded"]
        self.assertEqual(len(loaded), 1, self.posts())
        self.assertIn("`hermes dk review --loop widgets --pr 7`", loaded[0]["message"])

    def test_a_later_refusal_keeps_the_earlier_episodes_prs(self):
        self.episode(T0, 7)
        self.episode(T0 + 3600, 9)
        widgets = config.load_id("widgets")
        self.assertIn("--pr 7`", " ".join(config_refused.explain_lines(widgets, 7)))
        self.assertIn("--pr 9`", " ".join(config_refused.explain_lines(widgets, 9)))
        second = [p for p in self.posts() if p["event"] == "config_loaded"][-1]["message"]
        self.assertIn("--pr 9`", second)
        self.assertIn("also dropped #7", second)
        # Past the retention, the earlier episode goes.
        self.episode(T0 + 3600 + config_refused.CLEARED_KEPT_S + 600, 11)
        self.assertEqual(config_refused.explain_lines(widgets, 7), [])

    def test_two_episodes_in_one_second_each_send_their_all_clear(self):
        self.episode(T0, 7)
        self.episode(T0 + 0.2, 9)
        loaded = [p["message"] for p in self.posts() if p["event"] == "config_loaded"]
        self.assertEqual(len(loaded), 2, self.posts())
        self.assertIn("--pr 9`", loaded[1])

    def test_an_event_recorded_while_the_all_clear_is_sent_gets_its_own_all_clear(self):
        """A gate that saw the old cause records its event after the sweep planned the all-clear
        and before it marked it: the next sweep's all-clear names that PR, and is really sent."""
        stray = self.stray()
        config_refused.sweep(T0)
        self.event(7)
        stray.unlink()
        send = config_refused._send
        calls = []

        def late_gate(*args, **kwargs):
            if not calls:          # between the plan and the mark, a gate that read the old
                held = self.stray()  # cause records its event under that same cause key
                self.event(9)
                held.unlink()
            calls.append(args)
            return send(*args, **kwargs)
        with mock.patch.object(config_refused, "_send", late_gate):
            config_refused.sweep(T0 + 60)
        self.assertIsNone(self.record()["repos"][t.REPO]["cleared_at"])
        lines = config_refused.sweep(T0 + 120)
        self.assertEqual(len(lines), 1, lines)
        self.assertIn("notice sent via [widgets]", lines[0])
        loaded = [p["message"] for p in self.posts() if p["event"] == "config_loaded"]
        self.assertEqual(len(loaded), 2, self.posts())
        self.assertIn("--pr 9`", loaded[1])
        self.assertIsNotNone(self.record()["repos"][t.REPO]["cleared_at"])
        self.assertEqual(config_refused.sweep(T0 + 180), [])

    def test_a_late_event_stamped_before_the_plan_still_keeps_the_episode_open(self):
        """The gate samples its clock before it waits for the lock: its event can carry a time
        no later than the plan's and still arrive after it. The episode must stay open."""
        stray = self.stray()
        config_refused.sweep(T0)
        with mock.patch.object(config_refused.time, "time", return_value=T0 + 30):
            self.event(7)
        stray.unlink()
        send = config_refused._send
        calls = []

        def late_gate(*args, **kwargs):
            if not calls:
                held = self.stray()
                with mock.patch.object(config_refused.time, "time", return_value=T0 + 20):
                    self.event(9)        # stamped before PR 7's event, recorded after the plan
                held.unlink()
            calls.append(args)
            return send(*args, **kwargs)
        with mock.patch.object(config_refused, "_send", late_gate):
            config_refused.sweep(T0 + 60)
        self.assertIsNone(self.record()["repos"][t.REPO]["cleared_at"])
        lines = config_refused.sweep(T0 + 120)
        self.assertEqual(len(lines), 1, lines)
        loaded = [p["message"] for p in self.posts() if p["event"] == "config_loaded"]
        self.assertEqual(len(loaded), 2, self.posts())
        self.assertIn("--pr 9`", loaded[1])
        self.assertIsNotNone(self.record()["repos"][t.REPO]["cleared_at"])

    def test_a_burst_of_prs_names_every_one_in_the_all_clear(self):
        many = config_refused.EVENTS_KEPT + 1
        stray = self.stray()
        config_refused.sweep(T0)
        for number in range(1, many + 1):
            self.event(number)
        entry = self.record()["repos"][t.REPO]
        self.assertEqual(len(entry["events"]), config_refused.EVENTS_KEPT)
        self.assertEqual(entry["prs"], list(range(1, many + 1)))
        stray.unlink()
        config_refused.sweep(T0 + 60)
        message = [p for p in self.posts() if p["event"] == "config_loaded"][0]["message"]
        self.assertIn("`hermes dk review --loop widgets --pr N`", message)
        for number in (1, config_refused.NOTICE_PRS + 1, many):
            self.assertRegex(message, rf"#{number}(?!\d)")
        widgets = config.load_id("widgets")
        self.assertTrue(config_refused.explain_lines(widgets, 1))

    def test_at_the_notice_limit_each_pr_gets_its_own_command(self):
        stray = self.stray()
        config_refused.sweep(T0)
        for number in range(1, config_refused.NOTICE_PRS + 1):
            self.event(number)
        stray.unlink()
        config_refused.sweep(T0 + 60)
        message = [p for p in self.posts() if p["event"] == "config_loaded"][0]["message"]
        self.assertIn(f"`hermes dk review --loop widgets --pr {config_refused.NOTICE_PRS}`",
                      message)

    def test_an_issue_event_never_asks_for_a_pr_review(self):
        stray = self.stray()
        self.issue_event(7)
        widgets = config.load_id("widgets")
        self.assertNotIn("this PR's events", " ".join(config_refused.explain_lines(widgets, 7)))
        config_refused.sweep(T0)
        stray.unlink()
        config_refused.sweep(T0 + 60)
        self.assertEqual(config_refused.explain_lines(widgets, 7), [])


class Surfaces(Base):
    def cli(self, *argv: str) -> tuple[int, str]:
        parsed = t.parser_for().parse_args(list(argv))
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = parsed.func(parsed)
        return rc, buf.getvalue()

    def test_explain_names_the_refused_config(self):
        self.stray()
        self.event(7)
        rc, out = self.cli("explain", "--loop", "widgets", "--pr", "7")
        self.assertEqual(rc, 0, out)
        line = next(x for x in out.splitlines() if x.strip().startswith("refused:"))
        self.assertIn("CONFIG REFUSED — ruleset.json", line)
        self.assertIn("this PR's events were among them", line)
        self.assertIn("hermes dk doctor --loop ruleset", line)

    def test_explain_after_the_all_clear_names_the_re_ask(self):
        stray = self.stray()
        self.event(7)
        config_refused.sweep(T0)
        stray.unlink()
        config_refused.sweep(T0 + 60)
        lines = config_refused.explain_lines(config.load_id("widgets"), 7)
        self.assertEqual(len(lines), 1, lines)
        self.assertIn("`hermes dk review --loop widgets --pr 7`", lines[0])
        self.assertEqual(config_refused.explain_lines(config.load_id("widgets"), 9), [])

    def test_explain_without_a_refusal_says_nothing_new(self):
        rc, out = self.cli("explain", "--loop", "widgets", "--pr", "7")
        self.assertEqual(rc, 0, out)
        self.assertNotIn("refused:", out)

    def test_status_flags_the_refusal_and_duplicates(self):
        self.stray()
        self.event(7)
        rc, out = self.cli("status", "--loop", "widgets")
        self.assertIn("REFUSED: ruleset.json", out)
        self.assertIn("1 event(s) dropped", out)
        (t.LOOPS_DIR / "ruleset.json").unlink()
        self.duplicate()
        rc, out = self.cli("status")
        self.assertEqual(out.count("REFUSED: widgets.json, widgets2.json"), 2, out)
        self.assertIn("duplicate loop configs", out)

    def test_status_names_a_refusal_whose_repository_has_no_loop_left(self):
        cfg = self.widgets()
        cfg.pop("read_token")
        (t.LOOPS_DIR / "widgets.json").write_text(json.dumps(cfg))
        self.event(7)
        rc, out = self.cli("status")
        self.assertEqual(rc, 2, out)
        self.assertIn(f"refused: {t.REPO} — widgets.json", out)

    def test_status_is_quiet_without_a_refusal(self):
        rc, out = self.cli("status", "--loop", "widgets")
        self.assertNotIn("REFUSED", out)
        self.assertNotIn("refused:", out)
        self.assertEqual(operations._readable_loops()[1], [])


if __name__ == "__main__":
    unittest.main()
