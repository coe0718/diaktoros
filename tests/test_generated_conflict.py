"""#551: a conflict confined to registered generated files is settled by the host, no fixer turn.

Driven through the enforcing entry point, the production worker (``_run_production`` ->
``_prepare_conflict_launch``): the loop's generator runs in a (faked) sandbox on the merged tree,
and its result is pushed through ``safe_push.push`` as the merge. Anything else falls back to the
normal resolving turn.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import hashlib
import io
import subprocess
import sys
import tarfile
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_conflict_turn as tct  # noqa: E402
import test_seat_models as sm  # noqa: E402
from diaktoros import config, contained, generated, safe_push, trusted_turn  # noqa: E402
from diaktoros.config import lists  # noqa: E402
from diaktoros.config import settings_form  # noqa: E402

GEN = [{"paths": ["docs/commands.md"], "command": "regen --write"}]
CONFLICT = b"# Commands\n<<<<<<< ours\nflag a\n=======\nflag b\n>>>>>>> theirs\n"
PROSE = (b"<<<<<<< ours\nhand written a\n=======\nhand written b\n>>>>>>> theirs\n"
         b"<!-- flags:x -->\n<!-- /flags -->\n")
REGENERATED = b"# Commands\nflag a\nflag b\n"


def merged_of(files: dict[str, bytes], conflicted: list[str]) -> dict:
    buf = io.BytesIO()
    entries = []
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for path, data in files.items():
            info = tarfile.TarInfo(f"merge/{path}")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
            oid = hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()
            entries.append((path, oid, len(data), False))
    return {**tct.MERGED, "conflicted": conflicted, "entries": entries, "skipped": [],
            "archive": buf.getvalue()}


class Settled(tct.Worker):
    def setUp(self):
        super().setUp()
        self.loop["generated"] = GEN
        self.pushes: list[dict] = []
        self.sandbox_runs = 0

    def fake_sandbox(self, generator):
        """contained.run that really runs the wrapper with ``generator(checkout)`` as the command."""
        def run(**kw):
            self.sandbox_runs += 1
            checkout = Path(kw["checkout"])
            entry = kw["entry"]
            generator(checkout)
            return subprocess.run(["/bin/sh", "-c", generated.WRAPPER, "sh", "true", *entry[5:]],
                                  cwd=checkout, capture_output=True, text=True)
        return run

    def settle(self, merged, generator=lambda d: (d / "docs/commands.md").write_bytes(REGENERATED),
               sandbox=None, push_error=None, real_push=False):
        def push(loop, **kw):
            self.pushes.append(kw)
            if push_error:
                raise push_error
            return {"new_head": "d" * 40}
        source_skips = list(getattr(self, "source_skips", []))   # the Hermes tree's gitlinks
        with mock.patch.object(trusted_turn, "_safe_code_snapshot",
                               side_effect=lambda src, dst: dst.mkdir() or source_skips), \
             mock.patch.object(contained, "run", side_effect=sandbox or self.fake_sandbox(generator)), \
             (mock.patch.object(safe_push, "push", wraps=safe_push.push) if real_push
              else mock.patch.object(safe_push, "push", side_effect=push)):
            return self.conflict_run(merged=merged)

    def test_a_conflict_confined_to_the_generated_file_is_pushed_regenerated_with_no_turn(self):
        seen, row, reviews, _ = self.settle(merged_of({"docs/commands.md": CONFLICT},
                                                      ["docs/commands.md"]))
        self.assertEqual(seen, {}, "no fixer turn launched")
        self.assertEqual(row[0], "succeeded")
        (push,) = self.pushes
        self.assertEqual(push["merge"], {"base_ref": "main", "base_sha": tct.BASE_SHA,
                                         "tree": tct.TREE})
        (entry,) = push["manifest"]["files"]
        self.assertEqual(entry["path"], "docs/commands.md")
        import base64
        self.assertEqual(base64.b64decode(entry["content_b64"]), REGENERATED)
        self.assertEqual(push["manifest"]["base_head"], sm.HEAD)

    @mock.patch("diaktoros.seat_model.rust_required", new=lambda: False)   # Linux's rule
    def regenerate_without_rust(self, **recorded):
        """#2836 review, F3: ``regenerate`` indexed ``settings["rust"]``, so with none recorded it
        raised and the conflict silently went to a fixer turn. With none, the generated-only
        conflict is settled by the host, in a sandbox that mounts no toolchain."""
        self.settings = {**{k: v for k, v in self.settings.items() if k != "rust"}, **recorded}
        mounted = []

        def sandbox(**kw):
            mounted.append(kw["rust"])
            return self.fake_sandbox(
                lambda d: (d / "docs/commands.md").write_bytes(REGENERATED))(**kw)
        seen, row, _, _ = self.settle(merged_of({"docs/commands.md": CONFLICT},
                                                ["docs/commands.md"]), sandbox=sandbox)
        self.assertEqual(seen, {}, "no fixer turn launched")
        self.assertEqual(row[0], "succeeded")
        self.assertEqual(len(self.pushes), 1)
        self.assertEqual(mounted, [None], "regenerated once, with no toolchain mounted")

    def test_regeneration_runs_on_a_host_whose_runtime_file_has_no_rust(self):
        self.regenerate_without_rust()

    def test_regeneration_runs_on_a_host_whose_rust_is_recorded_as_none(self):
        self.regenerate_without_rust(rust="")

    def test_a_submodule_the_source_snapshot_left_out_is_logged(self):
        """#800: regeneration's snapshot records the Hermes checkout's skipped gitlinks."""
        self.source_skips = ["vendor/sub"]
        with mock.patch.object(generated.util, "log") as log:
            self.settle(merged_of({"docs/commands.md": CONFLICT}, ["docs/commands.md"]))
        self.assertTrue([c for c in log.call_args_list
                         if "submodule" in c.args[0] and "vendor/sub" in c.args[0]],
                        log.call_args_list)

    def test_removing_the_regeneration_turns_it_red(self):
        with mock.patch.object(generated, "regenerate", return_value=None):
            seen, row, *_ = self.settle(merged_of({"docs/commands.md": CONFLICT},
                                                  ["docs/commands.md"]))
        self.assertIn("prompt", seen, "without regeneration the fixer turn runs")
        self.assertEqual(self.pushes, [])

    def test_a_mixed_conflict_still_gets_a_turn_and_runs_no_generator(self):
        seen, row, *_ = self.settle(merged_of({"docs/commands.md": CONFLICT, "a.py": CONFLICT},
                                              ["a.py", "docs/commands.md"]))
        self.assertIn("prompt", seen)
        self.assertEqual((self.sandbox_runs, self.pushes), (0, []))

    def test_the_feature_is_off_by_default(self):
        self.loop["generated"] = []
        seen, *_ = self.settle(merged_of({"docs/commands.md": CONFLICT}, ["docs/commands.md"]))
        self.assertIn("prompt", seen)
        self.assertEqual(self.sandbox_runs, 0)

    def test_a_conflict_in_hand_written_prose_still_gets_a_turn(self):
        # The generator rewrites only its blocks, so the prose conflict's markers survive.
        seen, *_ = self.settle(merged_of({"docs/commands.md": PROSE}, ["docs/commands.md"]),
                               generator=lambda d: None)
        self.assertIn("prompt", seen)
        self.assertEqual(self.pushes, [])

    def test_a_file_written_outside_the_registered_paths_is_not_pushed(self):
        def generator(d):
            (d / "docs/commands.md").write_bytes(REGENERATED)
            (d / "evil.py").write_text("print('x')\n")
        self.settle(merged_of({"docs/commands.md": CONFLICT}, ["docs/commands.md"]),
                    generator=generator)
        (push,) = self.pushes
        self.assertEqual([f["path"] for f in push["manifest"]["files"]], ["docs/commands.md"])

    def test_a_generator_that_fails_or_times_out_falls_back_to_the_turn(self):
        def failing(d):
            raise AssertionError("unused")
        for label, sandbox in (
                ("exit 1", lambda **kw: subprocess.CompletedProcess([], 1, "", "boom")),
                ("timeout", mock.Mock(side_effect=subprocess.TimeoutExpired("sh", 1))),
                ("no output", lambda **kw: subprocess.CompletedProcess([], 0, "", "")),
                ("oversize", lambda **kw: subprocess.CompletedProcess(
                    [], 0, "docs/commands.md "
                    + __import__("base64").b64encode(b"x" * (generated.FILE_MAX + 1)).decode()
                    + "\n", ""))):
            with self.subTest(label):
                self.pushes.clear()
                seen, *_ = self.settle(merged_of({"docs/commands.md": CONFLICT},
                                                 ["docs/commands.md"]), sandbox=sandbox)
                self.assertIn("prompt", seen)
                self.assertEqual(self.pushes, [])

    def test_a_duplicate_output_record_falls_back_to_the_turn(self):
        b64 = __import__("base64").b64encode
        for label, second in (("different", REGENERATED + b"extra\n"), ("identical", REGENERATED)):
            with self.subTest(label):
                self.pushes.clear()
                out = ("docs/commands.md " + b64(REGENERATED).decode() + "\n"
                       "docs/commands.md " + b64(second).decode() + "\n")
                seen, *_ = self.settle(
                    merged_of({"docs/commands.md": CONFLICT}, ["docs/commands.md"]),
                    sandbox=lambda *, out=out, **kw: subprocess.CompletedProcess([], 0, out, ""))
                self.assertIn("prompt", seen)
                self.assertEqual(self.pushes, [])

    def test_parse_rejects_a_duplicate_record(self):
        with self.assertRaisesRegex(ValueError, "duplicate output for a"):
            generated._parse("a eA==\na eA==\n", ["a"])

    def test_a_push_refused_before_it_wrote_falls_back_to_the_turn(self):
        from diaktoros import broker
        seen, *_ = self.settle(merged_of({"docs/commands.md": CONFLICT}, ["docs/commands.md"]),
                               push_error=broker.BrokerDenied("PR branch moved"))
        self.assertIn("prompt", seen)

    def test_a_read_that_fails_inside_the_real_push_before_its_attempt_falls_back_to_the_turn(self):
        # #1763 (review of #1792, F2): the real safe_push, its first read refused by a rate
        # limit. Nothing was written, so the host withdraws its intent and the normal conflict
        # turn runs, instead of the run being held as one that may have written.
        from diaktoros import broker, gh
        with mock.patch.object(broker, "authorize",
                               side_effect=gh.GitHubError("HTTP 403 API rate limit exceeded")):
            seen, row, *_ = self.settle(merged_of({"docs/commands.md": CONFLICT},
                                                  ["docs/commands.md"]), real_push=True)
        self.assertIn("prompt", seen)
        self.assertNotEqual(row[0], "uncertain", row)

    def test_a_push_that_may_have_written_is_quarantined_not_retried(self):
        seen, row, *_ = self.settle(merged_of({"docs/commands.md": CONFLICT}, ["docs/commands.md"]),
                                    push_error=safe_push.PushFailure("unknown"))
        self.assertEqual(seen, {})
        self.assertEqual(row[0], "uncertain")

    def test_a_published_push_is_held_as_published_not_unknown(self):
        # #824 via #989: the host read the branch back at the commit, so the hold records
        # published. The shadow review of #989 found this call site untested.
        for outcome, held in (("published", "published"), ("unknown", "unknown"),
                              ("unchanged", "unknown")):
            with self.subTest(outcome=outcome):
                self.setUp()
                seen, row, *_ = self.settle(merged_of({"docs/commands.md": CONFLICT},
                                                      ["docs/commands.md"]),
                                            push_error=safe_push.PushFailure(outcome))
                self.assertEqual(seen, {})
                self.assertEqual(tuple(row[:2]), ("uncertain",
                                                  f"post-write push quarantine: {held}"))


class Setting(tct.unittest.TestCase):
    RAW = {"id": "w", "repo": "a/b", "tokens": {}, "read_token": "r", "fixers": ["f"],
           "reviewers": ["r"]}

    def test_validation(self):
        self.assertEqual(lists.check_generated(None, "x"), [])
        for bad in ("docs", [{"paths": [], "command": "c"}], [{"paths": ["../a"], "command": "c"}],
                    [{"paths": ["/a"], "command": "c"}], [{"paths": ["a/./b"], "command": "c"}],
                    [{"paths": ["a"], "command": "c\nd"}], [{"paths": ["a"], "command": ""}],
                    [{"paths": ["a"], "command": "c"}, {"paths": ["a"], "command": "d"}],
                    [{"paths": ["a"], "command": "c", "x": 1}], [{"paths": ["a"]}]):
            with self.subTest(bad=bad), self.assertRaises(config.ConfigError):
                lists.check_generated(bad, "x")
        self.assertEqual(lists.check_generated(GEN, "x"), GEN)
        self.assertEqual(config.DEFAULTS["generated"], [])

    def test_form_cli_and_show(self):
        text = "docs/commands.md=regen --write"
        self.assertEqual(lists.parse_generated(lists.split_generated(text), "f"), GEN)
        self.assertIn("generated", settings_form.SETTINGS_SCHEMA)
        self.assertNotIn("generated", settings_form.apply_settings(dict(self.RAW), {}))
        self.assertEqual(settings_form.apply_settings(dict(self.RAW), {"generated": text})["generated"],
                         GEN)
        with self.assertRaises(config.ConfigError):
            settings_form.apply_settings(dict(self.RAW), {"generated": "no-equals"})
        self.assertEqual(lists.generated_text(GEN), text)
        self.assertEqual(lists.generated({"generated": GEN}), GEN)


if __name__ == "__main__":
    tct.unittest.main()
