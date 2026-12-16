"""CI's apt installs retry a bad mirror answer before failing the job (#2678). On 2026-11-24 two
jobs went red at "Install bubblewrap" with apt exit 100 before any test ran (#2674's verticals,
#2655's unit 3.14 2/3). The runner's own extra sources then failed it three more ways (#2856): an
update that read only packages.microsoft.com, one that hung, and that source refusing with 403.
So apt reads only the runner's Ubuntu sources, an attempt is judged by whether the packages have a
candidate and install, and each attempt is bounded by ``timeout``.

Every install goes through ``tools/apt_install.sh``, and that script is run here for real with a
stubbed ``sudo`` (failing the first N updates or installs with apt's exit 100, or answering
``apt-cache policy`` with no candidate), a stubbed ``timeout`` (reporting a hung update as 124) and
a stubbed ``sleep`` (recording its delay), against a fixture ``APT_ETC``, so sources, retries,
delays, warnings and exhaustion are all observed, with no network and no wait. The workflows are read as text, like test_ci_timeouts, and each step
that runs the script has its ``run:`` block executed as GitHub runs it, so a step that masks the
script's failure (``|| true``, ``set +e``, ``continue-on-error``) fails here (review of #2679, F3).
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import importlib.util
import os
import pathlib
import re
import subprocess
import tempfile
import textwrap
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
SCRIPT = ROOT / "tools" / "apt_install.sh"
_spec = importlib.util.spec_from_file_location("apt_sources", ROOT / "tools" / "apt_sources.py")
apt_sources = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(apt_sources)

# apt-get update / install and apt-cache policy, by their verb (the -o options come before it).
# The SourceParts directory apt was given is listed into ``parts`` while it still exists, and
# everything apt was given to read (its SourceList, then each part) is appended to ``read``.
SUDO = r"""#!/usr/bin/env bash
echo "$*" >> "$STUB_DIR/calls"
verb="" rest=()
for arg in "$@"; do
  if [ -n "$verb" ]; then rest+=("$arg"); continue; fi
  case "$arg" in
    update|install|policy) verb=$arg ;;
    Dir::Etc::SourceList=*) { echo "== $verb sources.list"; cat "${arg#*=}"; } >> "$STUB_DIR/read" ;;
    Dir::Etc::SourceParts=*)
      echo "$(ls "${arg#*=}" | tr '\n' ' ')" >> "$STUB_DIR/parts"
      for part in "${arg#*=}"/*; do
        [ -f "$part" ] && { echo "== part ${part##*/}"; cat "$part"; } >> "$STUB_DIR/read"
      done ;;
  esac
done
count="$STUB_DIR/$verb.count"
n=$(( $(cat "$count" 2>/dev/null || echo 0) + 1 ))
echo "$n" > "$count"
case "$verb" in
  policy)
    [ "${#rest[@]}" -eq 0 ] && { echo "Package files:"; echo " 100 /var/lib/dpkg/status"; exit 0; }
    candidate=2.0
    [ "$n" -le "${NO_CANDIDATE:-0}" ] && candidate="(none)"
    for pkg in "${rest[@]}"; do
      printf '%s:\n  Installed: (none)\n  Candidate: %s\n' "$pkg" "$candidate"
    done ;;
  update) [ "$n" -le "${FAIL_UPDATE:-0}" ] && exit 100 ;;
  install) [ "$n" -le "${FAIL_INSTALL:-0}" ] && exit 100 ;;
esac
exit 0
"""
# timeout -k K DURATION CMD...: records DURATION; the first HANG_UPDATE updates and the first
# HANG_POLICY policy calls "hang" (124).
TIMEOUT = r"""#!/usr/bin/env bash
while [ "${1#-}" != "$1" ]; do [ "$1" = -k ] && shift; shift; done
echo "$1" >> "$STUB_DIR/timeouts"
shift
case " $* " in
  *" update "*)
    n=$(( $(cat "$STUB_DIR/hang.count" 2>/dev/null || echo 0) + 1 ))
    echo "$n" > "$STUB_DIR/hang.count"
    [ "$n" -le "${HANG_UPDATE:-0}" ] && exit 124 ;;
  *" policy"*)
    n=$(( $(cat "$STUB_DIR/hangp.count" 2>/dev/null || echo 0) + 1 ))
    echo "$n" > "$STUB_DIR/hangp.count"
    [ "$n" -le "${HANG_POLICY:-0}" ] && exit 124 ;;
esac
exec "$@"
"""
SLEEP = """#!/usr/bin/env bash
echo "$1" >> "$STUB_DIR/sleeps"
"""
# For a workflow step: apt always fails (or always succeeds with APT_OK=1); any other sudo command
# (the step's sysctl lines) is recorded, which shows the step went on after the install.
STEP_SUDO = r"""#!/usr/bin/env bash
case "$1" in
  apt-get) [ "${APT_OK:-0}" = 1 ] && exit 0; exit 100 ;;
  apt-cache)
    [ "${APT_OK:-0}" = 1 ] && printf 'bubblewrap:\n  Candidate: 2.0\n'
    exit 0 ;;
esac
echo "$*" >> "$STUB_DIR/after"
"""
UBUNTU_SOURCES = """Types: deb
URIs: http://archive.ubuntu.com/ubuntu/
Suites: noble noble-updates
Components: main universe
Signed-By: /usr/share/keyrings/ubuntu-archive-keyring.gpg
"""
MICROSOFT = "deb [arch=amd64] https://packages.microsoft.com/ubuntu/24.04/prod noble main\n"
MIRRORED = "deb mirror+file:/etc/apt/apt-mirrors.txt noble main restricted universe\n"
UBUNTU_LINE = "deb http://archive.ubuntu.com/ubuntu noble main universe\n"
MICROSOFT_SOURCES = """Types: deb
URIs: https://packages.microsoft.com/ubuntu/24.04/prod
Suites: noble
Components: main
Signed-By: /usr/share/keyrings/microsoft-prod.gpg
"""
# Review of #3079 round 2, F1: one stanza naming the archive and Microsoft in a folded URIs list,
# with an inline key; and a decoy whose path, not its host, says ubuntu.com.
MULTI_SOURCES = """Types: deb
uris: http://archive.ubuntu.com/ubuntu
 https://packages.microsoft.com/ubuntu/24.04/prod
Suites: noble noble-updates
Components: main
Signed-By:
 -----BEGIN PGP PUBLIC KEY BLOCK-----
 .
 mQINBFzq
 -----END PGP PUBLIC KEY BLOCK-----
"""
DECOY = "deb https://example.org/ubuntu.com/noble noble main\n"


def apt_etc(root, main="", **parts):
    """A fixture /etc/apt: ``sources.list`` holding ``main``, and each ``parts`` file under
    sources.list.d (``ubuntu_sources`` names ``ubuntu.sources``)."""
    etc = pathlib.Path(root) / "etc-apt"
    (etc / "sources.list.d").mkdir(parents=True, exist_ok=True)
    (etc / "sources.list").write_text(main)
    for name, body in parts.items():
        name = name.replace("_list", ".list").replace("_sources", ".sources").replace("_", "-")
        (etc / "sources.list.d" / name).write_text(body)
    return etc
STEP_ITEM = re.compile(r"^(\s*)- ")


def steps_running_the_script():
    """Each workflow step whose ``run:`` calls the script: (where, its step lines, its run body)."""
    found = []
    for path in sorted(WORKFLOWS.glob("*.y*ml")):
        lines = path.read_text(encoding="utf-8").splitlines()
        starts = [n for n, line in enumerate(lines) if STEP_ITEM.match(line)
                  and lines[n].lstrip()[2:].split(":", 1)[0] in ("name", "uses", "run", "if", "id")]
        for _i, start in enumerate(starts):
            indent = len(STEP_ITEM.match(lines[start]).group(1))
            end = start + 1
            while end < len(lines) and (not lines[end].strip() or lines[end].lstrip().startswith("#")
                                        or len(lines[end]) - len(lines[end].lstrip()) > indent):
                end += 1
            step = lines[start:end]
            if not any("tools/apt_install.sh" in line.split("#", 1)[0] for line in step):
                continue
            at = next(n for n, line in enumerate(step) if re.match(r"^\s*(- )?run:\s*\|", line))
            key = len(step[at]) - len(step[at].lstrip())
            body = []
            for line in step[at + 1:]:
                if line.strip() and len(line) - len(line.lstrip()) <= key:
                    break
                body.append(line)
            found.append((f"{path.name}:{start + 1}", step, textwrap.dedent("\n".join(body))))
    return found


class Workflows(unittest.TestCase):
    def test_every_apt_install_goes_through_the_retrying_script(self):
        through, bare = 0, []
        for path in sorted(WORKFLOWS.glob("*.y*ml")):
            for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                code = line.split("#", 1)[0]
                if "apt-get" in code:
                    bare.append(f"{path.name}:{n}: {line.strip()}")
                if "tools/apt_install.sh" in code:
                    through += 1
        self.assertEqual(bare, [], "an apt call outside tools/apt_install.sh fails on one bad answer")
        self.assertGreaterEqual(through, 4, "every bubblewrap install step runs the script")

    def test_no_step_running_the_script_can_mask_its_failure(self):
        found = steps_running_the_script()
        self.assertGreaterEqual(len(found), 4)
        for where, step, _ in found:
            keys = {line.lstrip().lstrip("- ").split(":", 1)[0] for line in step}
            self.assertFalse(keys & {"continue-on-error", "shell"},
                             f"{where}: the step overrides how its failure ends the job")

    def test_each_step_fails_and_stops_when_the_install_is_exhausted(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as temp:
            stubs = pathlib.Path(temp)
            for name, body in (("sudo", STEP_SUDO), ("sleep", SLEEP)):
                (stubs / name).write_text(body)
                (stubs / name).chmod(0o755)
            env = {**os.environ, "STUB_DIR": str(stubs),
                   "PATH": f"{stubs}:{os.environ.get('PATH', '/usr/bin:/bin')}"}
            found = steps_running_the_script()
            self.assertGreaterEqual(len(found), 4, "no step runs the script: nothing was executed")
            for where, _, body in found:
                block = stubs / "step.sh"
                block.write_text(body + "\n")
                for apt_ok in ("0", "1"):
                    (stubs / "after").unlink(missing_ok=True)
                    with self.subTest(step=where, apt_ok=apt_ok):
                        # GitHub's default for a run step: bash --noprofile --norc -eo pipefail {0}
                        done = subprocess.run(["bash", "--noprofile", "--norc", "-eo", "pipefail",
                                               str(block)], cwd=ROOT, capture_output=True,
                                              text=True, timeout=30, env={**env, "APT_OK": apt_ok})
                        ran_on = (stubs / "after").exists()
                        if apt_ok == "1":       # control: the rest of the step does run
                            self.assertEqual((done.returncode, ran_on), (0, True), done.stderr)
                        else:
                            self.assertNotEqual(done.returncode, 0, f"{where}: green after exhaustion")
                            self.assertFalse(ran_on, f"{where}: went on past a failed install")


def verbs(calls):
    return [next(w for w in call.split() if w in ("update", "install", "policy")) for call in calls]


class Script(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR"))
        self.addCleanup(temp.cleanup)
        self.stubs = pathlib.Path(temp.name)
        for name, body in (("sudo", SUDO), ("sleep", SLEEP), ("timeout", TIMEOUT)):
            (self.stubs / name).write_text(body)
            (self.stubs / name).chmod(0o755)
        self.etc = apt_etc(self.stubs, ubuntu_sources=UBUNTU_SOURCES, microsoft_prod_list=MICROSOFT)

    def lines(self, name):
        path = self.stubs / name
        return path.read_text().splitlines() if path.exists() else []

    def run_script(self, *packages, fail_update=0, fail_install=0, no_candidate=0, hang_update=0,
                   hang_policy=0, etc=None):
        for name in ("calls", "sleeps", "parts", "read", "timeouts", "update.count",
                     "install.count", "policy.count", "hang.count", "hangp.count"):
            (self.stubs / name).unlink(missing_ok=True)
        env = {**os.environ, "PATH": f"{self.stubs}:{os.environ.get('PATH', '/usr/bin:/bin')}",
               "STUB_DIR": str(self.stubs), "FAIL_UPDATE": str(fail_update),
               "FAIL_INSTALL": str(fail_install), "NO_CANDIDATE": str(no_candidate),
               "HANG_UPDATE": str(hang_update), "HANG_POLICY": str(hang_policy),
               "APT_ETC": str(etc or self.etc)}
        done = subprocess.run(["bash", str(SCRIPT), *packages], env=env, capture_output=True,
                              text=True, timeout=30)
        return done.returncode, done.stdout + done.stderr, self.lines("calls"), self.lines("sleeps")

    def test_a_first_success_installs_once_with_no_wait(self):
        rc, out, calls, sleeps = self.run_script("bubblewrap", "jq")
        self.assertEqual((rc, sleeps), (0, []))
        self.assertEqual(verbs(calls), ["update", "policy", "install"])
        self.assertTrue(calls[2].endswith("install -yq bubblewrap jq"), calls)
        self.assertTrue(calls[1].endswith("policy bubblewrap jq"), calls)
        self.assertNotIn("::warning::", out)

    def test_each_apt_call_is_bounded(self):
        # #2856: a hung update ran into the job's 30-minute limit; now apt gives up on a mirror
        # itself, and ``timeout`` ends a command that still hangs.
        _, _, calls, _ = self.run_script("bubblewrap")
        for call in calls:
            for option in ("Acquire::http::Timeout=30", "Acquire::https::Timeout=30",
                           "Acquire::Retries=2"):
                self.assertIn(option, call)
        # Every apt and apt-cache call, the candidate check included (review of #3079, F3).
        self.assertEqual(self.lines("timeouts"), ["300"] * 3)       # update, policy, install
        self.assertEqual(len(self.lines("timeouts")), len(calls))
        _, _, calls, _ = self.run_script("bubblewrap", no_candidate=3)
        self.assertEqual(len(self.lines("timeouts")), len(calls))   # the evidence's policy too

    def test_a_source_that_fails_the_update_fails_nothing_when_the_packages_resolve(self):
        # #2856: packages.microsoft.com answered 403, ``apt-get update`` exited 100 three times, and
        # the job failed though the Ubuntu archive had updated every time.
        rc, out, calls, sleeps = self.run_script("bubblewrap", fail_update=3)
        self.assertEqual((rc, sleeps), (0, []))
        self.assertEqual(verbs(calls), ["update", "policy", "install"])
        self.assertIn("::warning::apt-get update exited 100", out)
        self.assertNotIn("::error::", out)

    def test_an_index_without_the_archive_is_said_and_retried_with_a_growing_wait(self):
        # #2856: ``apt-get update`` exited 0 having read only packages.microsoft.com, and the
        # install said "Unable to locate package bubblewrap".
        rc, out, calls, sleeps = self.run_script("bubblewrap", no_candidate=2)
        self.assertEqual((rc, sleeps), (0, ["15", "45"]))
        self.assertEqual(out.count("the package index does not hold the Ubuntu archive: no "
                                   "candidate for bubblewrap"), 2, out)
        self.assertEqual(verbs(calls), ["update", "policy"] * 2 + ["update", "policy", "install"])

    def test_a_hung_update_is_a_failed_attempt_that_is_retried(self):
        rc, out, calls, sleeps = self.run_script("bubblewrap", hang_update=1)
        self.assertEqual((rc, sleeps), (0, ["15"]))
        self.assertIn("::warning::apt-get update did not finish within 300s", out)
        self.assertEqual(verbs(calls), ["update", "policy", "install"])   # the hung one never ran

    def test_two_failed_installs_are_retried_with_a_fresh_update_each_time(self):
        rc, out, calls, sleeps = self.run_script("bubblewrap", fail_install=2)
        self.assertEqual((rc, sleeps), (0, ["15", "45"]))
        self.assertEqual(out.count("::warning::apt attempt"), 2, out)
        self.assertEqual(verbs(calls), ["update", "policy", "install"] * 3)

    def test_the_third_failure_fails_the_step_with_the_evidence_and_no_last_wait(self):
        for kind in ("no_candidate", "fail_install", "hang_update"):
            with self.subTest(kind=kind):
                rc, out, calls, sleeps = self.run_script("bubblewrap", **{kind: 3})
                self.assertEqual((rc, sleeps), (1, ["15", "45"]))
                self.assertEqual(out.count("::warning::apt attempt"), 2, out)
                self.assertIn("::error::apt failed 3 times", out)
                # What apt saw is in the log: the sources it read, with their entries, what was
                # left out, and its source-wide and per-package policy (review of #3079, F2).
                evidence = out[out.index("apt evidence"):out.index("::error::")]
                self.assertIn("apt evidence: sources used: ubuntu.sources; left out: "
                              "microsoft-prod.list (1 of 1). apt read:", evidence)
                self.assertIn("URIs: http://archive.ubuntu.com/ubuntu/", evidence)
                self.assertNotIn("packages.microsoft.com", evidence)
                self.assertIn("Package files:", evidence)
                self.assertIn("Candidate:", evidence)
                self.assertEqual(verbs(calls)[-2:], ["policy", "policy"])

    def test_apt_reads_only_the_ubuntu_sources(self):
        rc, out, _, _ = self.run_script("bubblewrap")
        self.assertEqual(rc, 0)
        self.assertEqual(self.lines("parts"), ["ubuntu.sources "] * 3)   # update, policy, install
        self.assertIn("left out: microsoft-prod.list (1 of 1)", out)
        # The runner's archive through its mirror list in the main sources.list: no part needed.
        etc = apt_etc(self.stubs / "mirrored", main=MIRRORED, microsoft_prod_list=MICROSOFT,
                      commented_list="# deb http://archive.ubuntu.com/ubuntu noble main\n")
        rc, out, _, _ = self.run_script("bubblewrap", etc=etc)
        self.assertEqual(rc, 0)
        self.assertEqual(self.lines("parts"), [""] * 3)
        self.assertIn("used sources.list; left out: microsoft-prod.list (1 of 1)", out)
        self.assertNotIn("::warning::", out)

    def test_with_no_ubuntu_source_found_apt_reads_all_of_its_own(self):
        etc = apt_etc(self.stubs / "bare", main="# nothing here\n", microsoft_prod_list=MICROSOFT)
        rc, out, calls, _ = self.run_script("bubblewrap", etc=etc)
        self.assertEqual(rc, 0)
        self.assertIn("::warning::no Ubuntu apt source found", out)
        self.assertFalse(any("SourceParts" in call or "SourceList" in call for call in calls), calls)
        # Exhausted in the fallback, the evidence says apt read everything and shows it
        # (review of #3079, F2: it used to call the sources it read "left out").
        rc, out, _, _ = self.run_script("bubblewrap", no_candidate=3, etc=etc)
        self.assertEqual(rc, 1)
        evidence = out[out.index("apt evidence"):out.index("::error::")]
        self.assertIn("apt evidence: no Ubuntu source found; apt used all of its sources:", evidence)
        self.assertIn("packages.microsoft.com", evidence)
        self.assertNotIn("left out", evidence)
        self.assertIn("Package files:", evidence)

    def test_a_file_mixing_sources_gives_apt_only_its_ubuntu_entries(self):
        # Review of #3079, F1: a file was kept or dropped whole, so a .list holding an Ubuntu line
        # and a Microsoft line, or a Microsoft line in sources.list itself, still reached apt.
        etc = apt_etc(self.stubs / "mixed", main=MICROSOFT + "# " + UBUNTU_LINE + MIRRORED,
                      combined_list=UBUNTU_LINE + MICROSOFT + "# " + MICROSOFT,
                      both_sources=MICROSOFT_SOURCES + "\n" + UBUNTU_SOURCES,
                      microsoft_sources=MICROSOFT_SOURCES)
        rc, out, _, _ = self.run_script("bubblewrap", etc=etc)
        self.assertEqual(rc, 0, out)
        read = (self.stubs / "read").read_text()
        self.assertNotIn("packages.microsoft.com", read)
        self.assertNotIn("# ", read)                                    # no comment is an entry
        self.assertEqual(read.count(MIRRORED.strip()), 3)              # sources.list, each call
        self.assertEqual(read.count(UBUNTU_LINE.strip()), 3)           # combined.list's own line
        self.assertEqual(read.count("URIs: http://archive.ubuntu.com/ubuntu/"), 3)
        self.assertEqual(read.count("Signed-By: /usr/share/keyrings/ubuntu-archive-keyring.gpg"), 3)
        self.assertEqual(self.lines("parts"), ["both.sources combined.list "] * 3)
        self.assertIn("apt sources: used sources.list combined.list both.sources; left out: "
                      "sources.list (1 of 2) combined.list (1 of 2) both.sources (1 of 2) "
                      "microsoft.sources (1 of 1)", out)

    def test_a_stanza_gives_apt_only_its_ubuntu_uris_and_a_host_is_read_not_a_path(self):
        # Review of #3079 round 2, F1: a stanza was kept whole when one of its URIs matched, so
        # apt still read packages.microsoft.com; and "ubuntu.com" anywhere in a URI matched.
        etc = apt_etc(self.stubs / "multi", main=DECOY, multi_sources=MULTI_SOURCES,
                      fake_list=DECOY)
        rc, out, _, _ = self.run_script("bubblewrap", etc=etc)
        self.assertEqual(rc, 0, out)
        read = (self.stubs / "read").read_text()
        self.assertNotIn("microsoft", read)
        self.assertNotIn("example.org", read)
        self.assertEqual(read.count("uris: http://archive.ubuntu.com/ubuntu\n"), 3)
        for kept in ("Suites: noble noble-updates", " mQINBFzq", " -----END PGP PUBLIC KEY"):
            self.assertEqual(read.count(kept), 3, kept)
        self.assertEqual(self.lines("parts"), ["multi.sources "] * 3)
        self.assertIn("apt sources: used multi.sources; left out: sources.list (1 of 1) "
                      "fake.list (1 of 1) multi.sources (1 of 2)", out)

    def test_a_hung_policy_fails_the_attempt_and_never_hangs_the_step(self):
        # Review of #3079, F3: apt-cache policy ran without a bound, in the candidate check and in
        # the evidence. A hung check is a failed attempt; a hung evidence call is said, and the
        # step still fails.
        rc, out, calls, sleeps = self.run_script("bubblewrap", hang_policy=1)
        self.assertEqual((rc, sleeps), (0, ["15"]))
        self.assertIn("::warning::apt-cache policy did not finish within 300s", out)
        rc, out, calls, sleeps = self.run_script("bubblewrap", hang_policy=5)
        self.assertEqual((rc, sleeps), (1, ["15", "45"]))
        self.assertEqual(out.count("::warning::apt-cache policy did not finish"), 3, out)
        self.assertIn("apt-cache policy (source-wide) did not finish within 300s", out)
        self.assertIn("apt-cache policy bubblewrap did not finish within 300s", out)
        self.assertIn("::error::apt failed 3 times", out)

    def test_no_package_is_a_usage_error_before_any_apt_call(self):
        rc, out, calls, _ = self.run_script()
        self.assertEqual((rc, calls), (2, []))
        self.assertIn("usage", out)


class Sources(unittest.TestCase):
    """tools/apt_sources.py, which the script runs to copy the Ubuntu entries (round 2, F1)."""

    def test_a_uri_is_ubuntu_by_its_host_or_the_runners_mirror_list(self):
        for uri in ("http://archive.ubuntu.com/ubuntu", "http://azure.archive.ubuntu.com/ubuntu/",
                    "https://security.ubuntu.com/ubuntu", "http://ubuntu.com/x",
                    "http://user@ARCHIVE.Ubuntu.com:80/ubuntu", "mirror+file:/etc/apt/apt-mirrors.txt",
                    "mirror+http://archive.ubuntu.com/mirrors.txt", "mirror://mirrors.ubuntu.com/m.txt"):
            with self.subTest(uri=uri):
                self.assertTrue(apt_sources.is_ubuntu(uri))
        for uri in ("https://example.org/ubuntu.com/noble", "https://packages.microsoft.com/ubuntu",
                    "http://notubuntu.com/ubuntu", "http://ubuntu.com.evil.example/ubuntu",
                    "http://evil.example/?ubuntu.com", "mirror+file:/etc/apt/other-mirrors.txt",
                    "mirror+http://example.org/apt-mirrors.txt", "file:/ubuntu.com",
                    "cdrom:[Ubuntu]/", "http://[::1/ubuntu.com"):
            with self.subTest(uri=uri):
                self.assertFalse(apt_sources.is_ubuntu(uri))

    def test_a_one_line_entry_is_read_past_its_options(self):
        text = ("deb [arch=amd64 signed-by=/usr/share/keyrings/a.gpg] "
                "http://archive.ubuntu.com/ubuntu noble main\n"
                "deb [ arch=amd64 signed-by=/k.gpg ] http://archive.ubuntu.com/ubuntu noble main\n"
                "deb [signed-by=/k.gpg] https://packages.microsoft.com/ubuntu/24.04/prod noble main\n"
                "deb-src http://archive.ubuntu.com/ubuntu noble main  # inline comment\n"
                "# deb http://archive.ubuntu.com/ubuntu noble main\n\n"
                "deb-foo http://archive.ubuntu.com/ubuntu noble main\n")
        body, have, took = apt_sources.one_line(text)
        self.assertEqual((have, took), (5, 3))
        self.assertEqual(body.splitlines(), text.splitlines()[:2] + [text.splitlines()[3]])

    def test_a_stanza_keeps_its_ubuntu_uris_and_every_other_field(self):
        text = MULTI_SOURCES + "\n# a comment\n" + MICROSOFT_SOURCES + "\n" + (
            "Types: deb\nURIs: http://archive.ubuntu.com/ubuntu\nSuites: noble\nEnabled: no\n")
        body, have, took = apt_sources.deb822(text)
        self.assertEqual((have, took), (3, 1))          # the disabled stanza is no entry
        self.assertEqual(body, MULTI_SOURCES.replace(
            "uris: http://archive.ubuntu.com/ubuntu\n https://packages.microsoft.com/ubuntu/24.04/prod",
            "uris: http://archive.ubuntu.com/ubuntu"))
        self.assertEqual(apt_sources.deb822(MICROSOFT_SOURCES), ("", 1, 0))


if __name__ == "__main__":
    unittest.main()
