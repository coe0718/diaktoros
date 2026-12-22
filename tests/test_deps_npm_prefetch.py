"""npm prefetch end to end (#3200): a loopback registry, the real fetcher, and, where this host
has them, the real ``npm ci`` in the real sandbox with no network.

``Served`` runs everywhere: what is fetched, refused and said. ``RealInstall`` needs npm and
bubblewrap: it proves the shapes ``Served`` only looks at are ones npm accepts.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import base64
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import sys
import tarfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_deps  # noqa: E402
import test_deps_fetch as tdf  # noqa: E402

from diaktoros import contained, deps  # noqa: E402
from diaktoros.deps import common, npm, npm_prefetch  # noqa: E402

REGISTRY = f"https://{npm.REGISTRY}"


def _node_root() -> Path | None:
    """A Node root with npm on this host, as a runtime file records one, or None."""
    found = shutil.which("node")
    root = Path(found).resolve().parent.parent if found else None
    return root if root and (root / "bin" / "npm").exists() else None


def tarball(name: str, version: str, files=None, **manifest) -> bytes:
    out = io.BytesIO()
    given = {"package.json": json.dumps({"name": name, "version": version, "main": "index.js",
                                         **manifest}),
             "index.js": f"module.exports = {json.dumps(f'{name}@{version}')};\n", **(files or {})}
    with tarfile.open(fileobj=out, mode="w:gz") as archive:
        for path, text in given.items():
            info = tarfile.TarInfo(f"package/{path}")
            info.size, info.mode = len(text), 0o644
            archive.addfile(info, io.BytesIO(text.encode()))
    return out.getvalue()


def sri(data: bytes, algorithm: str = "sha512") -> str:
    return f"{algorithm}-" + base64.b64encode(hashlib.new(algorithm, data).digest()).decode()


class NpmCase(tdf.FetchCase):
    def setUp(self):
        super().setUp()
        self.checkout, self.parent = self.dir / "head", self.dir / "deps"
        self.checkout.mkdir()
        self.parent.mkdir(mode=0o700)
        self.root = {"name": "project", "version": "1.0.0", "dependencies": {},
                     "scripts": {"test": "node test.js"}}
        self.entries: dict = {}
        self.node = self.dir / "node"
        (self.node / "bin").mkdir(parents=True)
        (self.node / "bin" / "npm").write_text("#!/bin/sh\n")
        (self.node / "bin" / "npm").chmod(0o755)

    def publish(self, name, version="1.0.0", body=None, **manifest) -> bytes:
        """Serve a package from the fake registry, its metadata too."""
        data = tarball(name, version, **manifest) if body is None else body
        self.registry.serve(npm.tarball_url(name, version).removeprefix(REGISTRY), data)
        self.registry.serve(npm.metadata_url(name, version).removeprefix(REGISTRY), json.dumps(
            {"name": name, "version": version, "dist": {"integrity": sri(data)}}).encode())
        return data

    def lock(self, name, version="1.0.0", data=None, *, kind="dependencies", key=None, **entry):
        """Lock ``name`` at ``version``, a dependency of the root; ``data`` gives its integrity."""
        given = {"version": version, "resolved": npm.tarball_url(name, version),
                 **({"integrity": sri(data)} if data is not None else {}), **entry}
        self.entries[key or f"node_modules/{name}"] = {k: v for k, v in given.items()
                                                       if v is not None}
        self.root.setdefault(kind, {})[name] = version

    def add(self, name, version="1.0.0", *, kind="dependencies", entry=None, **manifest):
        self.lock(name, version, self.publish(name, version, **manifest), kind=kind,
                  **(entry or {}))

    def write(self, lockfile_version=3, **more):
        (self.checkout / "package.json").write_text(json.dumps(self.root))
        doc = {"name": "project", "version": "1.0.0", "lockfileVersion": lockfile_version,
               "requires": True, "packages": {"": self.root, **self.entries}, **more}
        (self.checkout / "package-lock.json").write_text(json.dumps(doc, indent=2))

    def prefetch(self, **kw):
        self.write()
        result = npm_prefetch.prefetch_npm(self.checkout, self.parent, self.node, **kw)
        if result is not None and result.hold is not None:
            self.addCleanup(result.hold.close)
        return result

    def tarballs_asked(self):
        return sorted(path for path, _ in self.registry.seen if path.endswith(".tgz"))

    def cache(self) -> Path:
        """The cache generation in use."""
        return npm_prefetch._generations(self.parent)[-1]

    def contents(self):
        root = self.cache() / "served" / npm_prefetch.CONTENT
        return sorted(p for p in root.rglob("*") if p.is_file())


class Served(NpmCase):
    def test_each_package_is_stored_under_its_hash_with_a_copy_of_the_lockfile(self):
        data = self.publish("left")
        self.lock("left", data=data)
        self.add("@scope/right", "2.0.0-rc.1")
        result = self.prefetch()
        self.assertTrue(result.ready, result.reason)
        self.assertEqual(result.reason, "package-lock.json's npm packages are served (2)")
        digest = hashlib.sha512(data).hexdigest()
        stored = (self.cache() / "served/_cacache/content-v2/sha512" / digest[:2] / digest[2:4]
                  / digest[4:])
        self.assertEqual(stored.read_bytes(), data)
        self.assertEqual(len(self.contents()), 2)
        head = result.cache / "served" / Path(result.install).parent
        self.assertEqual(json.loads((head / "package-lock.json").read_text())["packages"],
                         {"": self.root, **self.entries})
        self.assertEqual(sorted(os.listdir(head)), ["install", "package-lock.json"])
        # The same head again: nothing is fetched, and nothing new is written.
        self.registry.seen.clear()
        again = self.prefetch()
        self.assertEqual((again.install, self.registry.seen), (result.install, []))

    def test_the_copy_gives_every_entry_its_registry_url_and_an_integrity(self):
        bare, mirrored = self.publish("bare"), self.publish("mirrored")
        self.lock("bare", resolved=None)                                    # neither
        self.lock("mirrored", data=mirrored,
                  resolved="https://npm.corp.example/api/mirrored/-/mirrored-1.0.0.tgz")
        self.entries["packages/web"] = {"version": "1.0.0"}
        (self.checkout / "packages" / "web").mkdir(parents=True)
        self.entries["node_modules/web"] = {"resolved": "packages/web", "link": True}
        self.write(2, dependencies={"bare": {"version": "1.0.0"}})
        original = (self.checkout / "package-lock.json").read_bytes()
        result = npm_prefetch.prefetch_npm(self.checkout, self.parent, self.node)
        self.addCleanup(result.hold.close)
        self.assertTrue(result.ready, result.reason)
        copy = json.loads((result.cache / "served" / Path(result.install).parent
                           / "package-lock.json").read_text())
        self.assertEqual(copy["packages"]["node_modules/bare"],
                         {"version": "1.0.0", "resolved": npm.tarball_url("bare", "1.0.0"),
                          "integrity": sri(bare)})
        self.assertEqual(copy["packages"]["node_modules/mirrored"],
                         {"version": "1.0.0", "resolved": npm.tarball_url("mirrored", "1.0.0"),
                          "integrity": sri(mirrored)})
        self.assertEqual(copy["packages"]["node_modules/web"], self.entries["node_modules/web"])
        self.assertNotIn("dependencies", copy)
        self.assertEqual((self.checkout / "package-lock.json").read_bytes(), original)

    def test_a_required_package_that_is_not_served_makes_the_whole_install_unavailable(self):
        def mismatch():
            self.publish("bad")
            self.lock("bad", data=b"other bytes")

        def absent():
            self.lock("bad", data=b"never published")

        def git():
            self.lock("bad", resolved="git+ssh://git@github.com/a/b.git#" + "a" * 40)

        def unhashed():
            self.lock("bad", resolved=None)
        for name, make, reason, boundary in (
                ("hash mismatch", mismatch, "bad@1.0.0 was not served: the file's sha512 does "
                                            "not match its integrity", False),
                ("not published", absent, "bad@1.0.0 was not served: ", False),
                ("forbidden source", git, "node_modules/bad is a git source", True),
                ("no integrity anywhere", unhashed, "bad@1.0.0 was not served: no integrity in "
                                                    "the lockfile, and none from the registry",
                 False)):
            with self.subTest(name):
                self.registry.routes.clear()
                self.entries.clear()
                self.root["dependencies"] = {}
                self.add("good")
                make()
                result = self.prefetch()
                self.assertFalse(result.ready)
                self.assertIn(reason, result.reason)
                self.assertIn("npm installs every required package or none", result.reason)
                self.assertEqual((result.boundary, result.install, result.hold),
                                 (boundary, "", None))

    def test_a_forbidden_source_downloads_nothing(self):
        self.add("good")
        self.lock("bad", resolved="http://10.0.0.1/bad.tgz")
        self.lock("worse", resolved="file:../worse")
        result = self.prefetch()
        self.assertEqual(self.registry.seen, [])
        self.assertIn("node_modules/worse refused too", result.reason)

    def test_an_optional_package_may_be_missing_and_another_systems_is_not_fetched(self):
        self.add("good")
        for name, limits in (("for-mac", {"os": ["darwin"]}), ("not-linux", {"os": ["!linux"]}),
                             ("for-mips", {"cpu": ["mips"]})):
            self.add(name, kind="optionalDependencies", entry={"optional": True, **limits})
        self.add("for-linux", kind="optionalDependencies",
                 entry={"optional": True, "os": ["linux"]})
        self.lock("gone", data=b"never published", kind="optionalDependencies", optional=True)
        self.lock("from-git", kind="optionalDependencies", optional=True,
                  resolved="git+https://github.com/a/b.git#" + "a" * 40)
        result = self.prefetch()
        self.assertTrue(result.ready, result.reason)
        self.assertEqual(self.tarballs_asked(), ["/for-linux/-/for-linux-1.0.0.tgz",
                                                 "/gone/-/gone-1.0.0.tgz",
                                                 "/good/-/good-1.0.0.tgz"])
        self.assertIn("npm packages are served (2)", result.reason)
        self.assertIn("3 optional for other systems left out", result.reason)
        self.assertIn("2 optional ones not served (gone@1.0.0, node_modules/from-git)",
                      result.reason)

    def test_a_required_package_for_another_system_is_still_fetched(self):
        self.add("odd", entry={"os": ["darwin"]})           # npm itself says what is wrong
        self.assertTrue(self.prefetch().ready)
        self.assertEqual(self.tarballs_asked(), ["/odd/-/odd-1.0.0.tgz"])

    def test_skipped_install_scripts_are_named_to_the_seat(self):
        for number in range(npm_prefetch.SCRIPTS_NAMED + 3):
            self.add(f"native-{number:02}", entry={"hasInstallScript": True})
        self.add("elsewhere", kind="optionalDependencies",
                 entry={"optional": True, "os": ["darwin"], "hasInstallScript": True})
        result = self.prefetch()
        self.assertIn("23 with an install script that does not run", result.reason)
        note = deps.seat_note([result], "reviewer")
        self.assertIn("native-00@1.0.0", note)
        self.assertIn("and 3 more", note)
        self.assertNotIn("elsewhere", note)
        self.assertIn(f"run `sh {contained.NPM_MOUNT}/{result.install}` once", note)

    def test_what_is_not_an_npm_head_or_cannot_be_served_says_so(self):
        self.assertIsNone(npm_prefetch.prefetch_npm(self.checkout, self.parent, self.node))
        self.add("good")
        with mock.patch.object(npm_prefetch, "_has_npm", return_value=False):
            self.assertIn("no npm the host knows of", self.prefetch().reason)
        with mock.patch.object(npm_prefetch.sys, "platform", "darwin"):
            self.assertIn("macOS", self.prefetch().reason)
        self.assertIn("host dependency cache is unusable", npm_prefetch.prefetch_npm(
            self.checkout, None, self.node).reason)
        (self.checkout / "npm-shrinkwrap.json").write_text("{}")
        self.assertIn("npm-shrinkwrap.json", self.prefetch().reason)
        (self.checkout / "npm-shrinkwrap.json").unlink()
        (self.checkout / "package-lock.json").write_text("{")
        self.assertEqual(npm_prefetch.prefetch_npm(self.checkout, self.parent, self.node).reason,
                         "the lockfile is not valid JSON")
        self.assertEqual(self.registry.seen, [])

    def test_npm_is_looked_for_where_the_sandbox_path_has_it(self):
        with mock.patch.object(npm_prefetch, "SYSTEM_NPM", Path("/nonexistent/npm")):
            self.assertTrue(npm_prefetch._has_npm(self.node))
            self.assertFalse(npm_prefetch._has_npm(None))
            self.assertFalse(npm_prefetch._has_npm(self.dir))
        self.assertIn(str(npm_prefetch.SYSTEM_NPM.parent), contained._sandbox_path(
            None, None, None).split(":"))

    def test_the_time_limit_holds_and_says_so(self):
        self.lock("slow", data=self.publish("slow", body=b"x" * 40960))
        path = "/slow/-/slow-1.0.0.tgz"
        self.registry.routes[path] = (*self.registry.routes[path][:3], 0.2)       # 8 s of it
        started = time.monotonic()
        result = self.prefetch(timeout=1.0)
        self.assertLess(time.monotonic() - started, 4)
        self.assertIn("slow@1.0.0 was not served", result.reason)
        self.assertEqual(self.contents(), [])


class Cap(NpmCase):
    def big(self, name, size=60_000):
        self.lock(name, data=self.publish(name, body=os.urandom(size)))

    def test_a_head_past_the_limit_is_stopped_and_leaves_nothing(self):
        self.big("one")
        self.big("two")
        result = self.prefetch(cap=100_000)
        self.assertFalse(result.ready)
        self.assertIn("would exceed the host cache's 97.66 KiB limit", result.reason)
        self.assertEqual(self.contents(), [])

    def test_earlier_heads_packages_are_retired_not_blamed_on_this_one(self):
        self.big("one")
        first = self.prefetch(cap=150_000)
        self.assertTrue(first.ready, first.reason)
        self.entries.clear()
        self.root["dependencies"] = {}
        self.big("two", 100_000)
        second = self.prefetch(cap=150_000)
        self.assertTrue(second.ready, second.reason)
        self.assertEqual(len(self.contents()), 1)
        # The first turn mounts the path it was given, whenever that is: its own head's packages.
        self.assertNotEqual(first.cache, second.cache)
        self.assertTrue((first.cache / "served" / first.install).is_file())
        self.assertEqual(len(list(first.cache.glob("served/_cacache/content-v2/*/*/*/*"))), 1)
        self.big("three", 100_000)                           # and it is held: no third generation
        self.assertIn("still in use by a running turn", self.prefetch(cap=150_000).reason)
        self.assertEqual(npm_prefetch._generations(self.parent), [first.cache, second.cache])
        first.hold.close()
        npm_prefetch._drop_older(self.parent)
        self.assertEqual(npm_prefetch._generations(self.parent), [second.cache])

    def test_a_new_generation_is_the_newest_even_if_the_clock_went_back(self):
        first = npm_prefetch._new_generation(self.parent)
        (self.parent / "npm-notes").mkdir()                  # not a generation
        with mock.patch.object(npm_prefetch.time, "time_ns", return_value=9):
            second = npm_prefetch._new_generation(self.parent)
        self.assertEqual(npm_prefetch._generations(self.parent), [first, second])

    def test_a_head_that_does_not_fit_alone_puts_the_earlier_cache_back(self):
        self.big("one")
        self.prefetch(cap=150_000).hold.close()
        before = self.contents()
        self.entries.clear()
        self.root["dependencies"] = {}
        self.big("two", 200_000)
        self.assertIn("limit", self.prefetch(cap=150_000).reason)
        self.assertEqual(self.contents(), before)
        self.assertEqual(npm_prefetch._generations(self.parent), [self.cache()])

    def lockfiles_only(self, number, cap):
        self.root["version"] = f"1.0.{number}"
        self.root["description"] = "x" * 10_000
        return self.prefetch(cap=cap)

    def test_a_lockfile_copy_past_the_limit_is_refused(self):
        result = self.lockfiles_only(0, 1000)
        self.assertIn("would exceed the host cache's 1000 bytes limit", result.reason)
        self.assertEqual(list(self.cache().glob("served/heads/*")), [])

    def test_heads_with_no_packages_cannot_grow_the_cache_past_the_limit(self):
        cap, first = 100_000, None
        for number in range(12):
            result = self.lockfiles_only(number, cap)
            self.assertTrue(result.ready, result.reason)
            self.assertLessEqual(common._usage(self.cache()), cap)
            first = first or result.install
            result.hold.close()
        self.assertFalse((self.cache() / "served" / first).exists())      # in an older generation
        self.assertEqual(npm_prefetch._generations(self.parent), [result.cache])  # now deleted
        # The same head again takes no more room, even in a cache with none left.
        written = (result.cache / "served" / result.install).stat().st_ino
        again = self.lockfiles_only(11, common._usage(self.cache()))
        self.assertEqual(again.install, result.install)
        self.assertEqual((again.cache / "served" / again.install).stat().st_ino, written)

    def test_small_packages_count_for_the_disk_space_they_take(self):
        for number in range(20):
            self.big(f"small-{number}", 10)
        cap = 100_000                                       # 200 bytes of tarballs, 20 blocks
        self.assertIn("limit", self.prefetch(cap=cap).reason)
        self.assertLessEqual(common._usage(self.cache()), cap)

    def test_optional_packages_never_take_the_room_the_head_needs(self):
        self.lock("extra", data=self.publish("extra", body=os.urandom(60_000)),
                  kind="optionalDependencies", optional=True)
        result = self.prefetch(cap=90_000)
        self.assertTrue(result.ready, result.reason)
        self.assertIn("1 optional ones not served (extra@1.0.0)", result.reason)
        self.assertLessEqual(common._usage(self.cache()), 90_000)

    def test_packages_left_by_a_head_that_failed_are_retired_too(self):
        self.big("one")
        self.lock("bad", data=b"never published")
        self.assertIn("bad@1.0.0 was not served", self.prefetch(cap=150_000).reason)
        self.assertEqual(len(self.contents()), 1)
        self.entries.clear()
        self.root["dependencies"] = {}
        self.big("two", 80_000)
        result = self.prefetch(cap=150_000)
        self.assertTrue(result.ready, result.reason)

    def test_downloads_together_are_never_granted_more_than_is_left(self):
        room = npm_prefetch._Room(100, time.monotonic() + 20)
        granted, lock, peak = [], threading.Lock(), [0]

        def one():
            for _ in range(20):
                got = room.take(40)
                with lock:
                    granted.append(got)
                    peak[0] = max(peak[0], sum(granted))
                time.sleep(0.001)
                with lock:
                    granted.remove(got)
                    room.give_back(got)
        threads = [threading.Thread(target=one) for _ in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(20)
        self.assertLessEqual(peak[0], 100)
        # Too little left while another download holds some: it waits for what that gives back,
        # and is never cut short (and the cache called full) for want of asking later.
        self.assertEqual(room.take(80), 80)
        timer = threading.Timer(0.2, room.give_back, (80,))
        timer.start()
        self.addCleanup(timer.join)
        self.assertEqual(room.take(40), 40)
        room.give_back(40)
        room.take(100)
        room.give_back(0)
        with self.assertRaises(npm_prefetch._TooBig):
            room.take(1)

    def test_a_package_larger_than_one_share_is_asked_for_again_with_more(self):
        with mock.patch.object(npm_prefetch, "SHARE", 1000):
            self.big("large")
            self.assertTrue(self.prefetch().ready)
        with mock.patch.object(npm_prefetch, "SHARE", 1000), \
                mock.patch.object(npm_prefetch, "MAX_TARBALL", 2000):
            self.big("larger")
            self.assertIn("larger than the 2000-byte limit", self.prefetch().reason)


class Prepared(NpmCase):
    def test_a_turn_gets_the_mount_the_note_and_the_ledger_line(self):
        self.add("good")
        self.write()
        results = deps.prepare(self.checkout, self.parent, None, seat=(None, None, self.node, None))
        self.addCleanup(deps.release, results)
        self.assertEqual([r.ecosystem for r in results], ["npm"])
        self.assertEqual(deps.caches(results), {"npm": self.cache()})
        self.assertIn("npm: ready — package-lock.json's npm packages are served (1)",
                      deps.ledger_text(results))
        self.assertIn("Nothing is installed yet", deps.seat_note(results, "fixer"))

    def test_an_install_the_host_cannot_serve_is_never_a_finding(self):
        self.lock("bad", resolved="git+https://github.com/a/b.git")
        note = deps.seat_note([self.prefetch()], "reviewer")
        self.assertIn("npm: dependencies are NOT available in this sandbox", note)
        self.assertIn("is not by itself a finding", note)
        self.assertIn("deliberate host boundary", note)

    def test_every_prefetch_shares_one_time_limit(self):
        given = []

        def slow(_checkout, _cache, _tool, timeout):
            given.append(timeout)
            time.sleep(0.3)
            return common.Prefetch("x", common.UNAVAILABLE, "no")
        with mock.patch.dict(deps.ECOSYSTEMS, {"rust": slow, "npm": slow}, clear=True):
            deps.prepare(self.checkout, self.parent, None, timeout=10)
        self.assertEqual(given[0], 10)
        self.assertLessEqual(given[1], 9.7)


@unittest.skipUnless(_node_root(), "no Node with npm here")
@unittest.skipUnless(test_deps._bwrap_works(), "unprivileged bubblewrap unavailable")
class RealInstall(NpmCase):
    """The done-when: a locked npm project installs and runs its test offline in the sandbox."""

    def setUp(self):
        super().setUp()
        self.node = _node_root()

    def sandbox(self, results, script, writable=True):
        layout = {name: self.dir / f"sb-{name}" for name in ("code", "venv", "runtime", "home")}
        for directory in layout.values():
            directory.mkdir(exist_ok=True)
        query = self.dir / "query"
        query.write_text("x")
        return contained.run(**layout, checkout=self.checkout, rust=None, node=self.node,
                             query=query, entry=["/bin/sh", "-c", script], timeout=120,
                             checkout_writable=writable, dependency_caches=deps.caches(results))

    def prepared(self):
        results = deps.prepare(self.checkout, self.parent, None,
                               seat=(None, None, self.node, None))
        self.addCleanup(deps.release, results)
        self.assertTrue(results[0].ready, results[0].reason)
        return results, f"sh {contained.NPM_MOUNT}/{results[0].install}"

    def project(self):
        """Every shape the host serves: scoped, filled in, mirrored, sha1, nested, bundled, a
        workspace, a script, and optional ones that are missing or for another system."""
        self.add("plain", hasInstall=True, entry={"hasInstallScript": True},
                 scripts={"postinstall": "touch /tmp/SCRIPT-RAN"})
        self.add("@scope/scoped", "2.0.0-rc.1")
        self.publish("bare")
        self.lock("bare", resolved=None)
        self.lock("mirrored", data=self.publish("mirrored"),
                  resolved="https://npm.corp.example/api/mirrored/-/mirrored-1.0.0.tgz")
        old = self.publish("old")
        self.lock("old", integrity=sri(old, "sha1"))
        self.lock("plain", "0.9.0", self.publish("plain", "0.9.0"),
                  key="node_modules/old/node_modules/plain")
        self.root["dependencies"]["plain"] = "1.0.0"
        self.entries["node_modules/old"]["dependencies"] = {"plain": "0.9.0"}
        self.add("for-mac", kind="optionalDependencies",
                 entry={"optional": True, "os": ["darwin"]})
        self.lock("gone", data=b"never published", kind="optionalDependencies", optional=True)
        self.lock("from-git", kind="optionalDependencies", optional=True,
                  resolved="git+https://github.com/a/b.git#" + "a" * 40)
        self.add("dev-tool", kind="devDependencies", entry={"dev": True})
        # The project's own install scripts too: some npm versions hold back only packages'.
        self.root["scripts"].update(dict.fromkeys(("preinstall", "postinstall", "prepare"),
                                                  "touch /tmp/SCRIPT-RAN"))
        self.root["workspaces"] = ["packages/*"]
        web = self.checkout / "packages" / "web"
        web.mkdir(parents=True)
        (web / "package.json").write_text(json.dumps({"name": "web", "version": "1.0.0"}))
        (web / "index.js").write_text("module.exports = 'the workspace';\n")
        self.entries["node_modules/web"] = {"resolved": "packages/web", "link": True}
        self.entries["packages/web"] = {"version": "1.0.0"}
        (self.checkout / "test.js").write_text(
            "for (const n of ['plain', '@scope/scoped', 'bare', 'mirrored', 'old', 'web', 'dev-tool'])\n"
            "  console.log('GOT', require(n));\n"
            "for (const n of ['for-mac', 'gone', 'from-git'])\n"
            "  try { require(n); console.log('UNEXPECTED', n); } catch (e) { }\n")
        self.write()

    def test_a_locked_project_installs_and_runs_its_test_with_no_network(self):
        self.project()
        results, install = self.prepared()
        ran = self.sandbox(results, "before=$(cksum package-lock.json); " + install + " && "
                           "npm test && echo TEST-OK; "
                           "[ \"$before\" = \"$(cksum package-lock.json)\" ] && echo LOCK-KEPT; "
                           "[ -e /tmp/SCRIPT-RAN ] && echo SCRIPT-RAN; "
                           f"touch {contained.NPM_MOUNT}/x 2>/dev/null && echo CACHE-WRITABLE")
        self.assertIn("TEST-OK", ran.stdout, ran.stdout[-1500:] + ran.stderr[-3000:])
        for got in ("plain@1.0.0", "@scope/scoped@2.0.0-rc.1", "bare@1.0.0", "mirrored@1.0.0",
                    "old@1.0.0", "dev-tool@1.0.0", "the workspace"):
            self.assertIn(f"GOT {got}", ran.stdout)
        self.assertIn("LOCK-KEPT", ran.stdout)
        for never in ("UNEXPECTED", "SCRIPT-RAN", "CACHE-WRITABLE"):
            self.assertNotIn(never, ran.stdout)

    def test_the_projects_npmrc_cannot_redirect_it_or_turn_scripts_on(self):
        self.project()
        (self.checkout / ".npmrc").write_text(
            "registry=https://evil.example/\n@scope:registry=https://evil.example/\n"
            "ignore-scripts=false\noffline=false\nomit=dev\ncache=/work/.cache\n")
        results, install = self.prepared()
        ran = self.sandbox(results, install + " && npm test && echo TEST-OK; "
                           "[ -e /tmp/SCRIPT-RAN ] && echo SCRIPT-RAN")
        self.assertIn("TEST-OK", ran.stdout, ran.stderr[-3000:])
        self.assertNotIn("SCRIPT-RAN", ran.stdout)

    def test_a_failed_install_puts_the_lockfile_back_too(self):
        self.project()
        self.root["dependencies"]["never-locked"] = "1.0.0"
        (self.checkout / "package.json").write_text(json.dumps(self.root))      # out of step
        results, install = self.prepared()
        ran = self.sandbox(results, "before=$(cksum package-lock.json); " + install + " || "
                           "echo INSTALL-FAILED; "
                           "[ \"$before\" = \"$(cksum package-lock.json)\" ] && echo LOCK-KEPT")
        self.assertIn("INSTALL-FAILED", ran.stdout)
        self.assertIn("LOCK-KEPT", ran.stdout)
        self.assertIn("never-locked", ran.stderr)

    def test_a_read_only_checkout_is_installed_in_a_copy(self):
        self.project()
        results, install = self.prepared()
        ran = self.sandbox(results, install + " && cd /target/npm-work && npm test && "
                           "echo TEST-OK; " + install, writable=False)
        self.assertIn("installed in /target/npm-work", ran.stdout, ran.stderr[-3000:])
        self.assertIn("TEST-OK", ran.stdout)
        self.assertIn("already installed", ran.stdout)

    def test_a_new_generation_before_the_mount_leaves_a_prepared_turn_its_own(self):
        # A turn mounts its cache some time after its prefetch; another turn's prefetch may
        # start a new generation in between (#3349 review).
        self.project()
        results, install = self.prepared()
        first, self.checkout = self.checkout, self.dir / "other"
        self.checkout.mkdir()
        self.entries, self.root = {}, {"name": "other", "version": "1.0.0", "dependencies": {}}
        size = common._usage(results[0].cache)
        self.lock("big", data=self.publish("big", body=os.urandom(size)))
        self.assertTrue(self.prefetch(cap=2 * size).ready)
        self.assertEqual(len(npm_prefetch._generations(self.parent)), 2)
        self.checkout = first
        ran = self.sandbox(results, install + " && npm test && echo TEST-OK")
        self.assertIn("TEST-OK", ran.stdout, ran.stderr[-3000:])

    def test_without_the_cache_the_same_install_cannot_work(self):
        self.project()
        ran = self.sandbox([], "npm ci --offline --ignore-scripts && echo INSTALLED")
        self.assertNotIn("INSTALLED", ran.stdout)


if __name__ == "__main__":
    unittest.main()
