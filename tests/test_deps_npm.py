"""Reading ``package-lock.json`` into the packages to fetch (#3199), against fixture lockfiles.

The registry lookups run through the real ``fetch.fetch_document`` against the loopback TLS
registry of ``test_deps_fetch``.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import base64
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from diaktoros.deps import fetch, npm  # noqa: E402
from test_deps_fetch import FetchCase  # noqa: E402

SHA = "sha512-" + base64.b64encode(hashlib.sha512(b"one").digest()).decode()
OTHER = "sha512-" + base64.b64encode(hashlib.sha512(b"two").digest()).decode()
REG = "https://registry.npmjs.org"


def lock(packages: dict, version: int = 3, **more) -> bytes:
    root = {"": {"name": "app", "version": "1.0.0"}}
    return json.dumps({"name": "app", "lockfileVersion": version,
                       "packages": {**root, **packages}, **more}).encode()


def entry(name: str, version: str = "1.0.0", **more) -> dict:
    base = name.rsplit("/", 1)[-1]
    return {"version": version, "resolved": f"{REG}/{name}/-/{base}-{version}.tgz",
            "integrity": SHA, **more}


class Reads(unittest.TestCase):
    def test_v3_and_v2_lock_the_same_packages_with_urls_built_from_name_and_version(self):
        packages = {"node_modules/left-pad": entry("left-pad", "1.3.0"),
                    "node_modules/@types/node": entry("@types/node", "20.0.0"),
                    "node_modules/a/node_modules/b": entry("b", "2.0.0-rc.1+build.5")}
        for version, more in ((3, {}), (2, {"dependencies": {"left-pad": {"version": "1.3.0"}}})):
            with self.subTest(lockfileVersion=version):
                read = npm.read_lockfile(lock(packages, version, **more))
                self.assertEqual(read.refused, ())
                self.assertEqual(
                    [(p.name, p.version, p.url) for p in read.packages],
                    [("left-pad", "1.3.0", f"{REG}/left-pad/-/left-pad-1.3.0.tgz"),
                     ("@types/node", "20.0.0", f"{REG}/@types/node/-/node-20.0.0.tgz"),
                     ("b", "2.0.0-rc.1+build.5", f"{REG}/b/-/b-2.0.0-rc.1+build.5.tgz")])
                self.assertTrue(all(p.integrity == SHA for p in read.packages))

    def test_an_entry_with_no_resolved_is_fetched_by_name_and_version_and_awaits_integrity(self):
        read = npm.read_lockfile(lock({"node_modules/x": {"version": "1.0.0"}}))
        (package,) = read.packages
        self.assertEqual((package.name, package.integrity, package.url),
                         ("x", None, f"{REG}/x/-/x-1.0.0.tgz"))

    def test_an_alias_is_fetched_as_the_package_it_names(self):
        read = npm.read_lockfile(lock({"node_modules/old": {**entry("real"), "name": "real"}}))
        self.assertEqual([p.name for p in read.packages], ["real"])

    def test_a_scoped_url_escaped_as_older_lockfiles_write_it_is_the_registry(self):
        escaped = entry("@s/n", resolved=f"{REG}/@s%2fn/-/n-1.0.0.tgz")
        read = npm.read_lockfile(lock({"node_modules/@s/n": escaped}))
        self.assertEqual((read.refused, [p.name for p in read.packages]), ((), ["@s/n"]))

    def test_a_mirrors_copy_with_its_own_integrity_is_fetched_from_the_public_registry(self):
        # Maintainer decision on #3199: the lockfile's integrity must still match the public
        # registry's bytes, so the mirror's URL is never used.
        read = npm.read_lockfile(lock({
            "node_modules/x": entry("x", resolved="https://registry.yarnpkg.com/x/-/x-1.0.0.tgz"),
            "node_modules/@s/n": entry("@s/n", resolved="https://pkgs.example.internal/api/npm/"
                                                         "remote/@s/n/-/n-1.0.0.tgz")}))
        self.assertEqual(read.refused, ())
        self.assertEqual([(p.name, p.url, p.integrity) for p in read.packages],
                         [("x", f"{REG}/x/-/x-1.0.0.tgz", SHA),
                          ("@s/n", f"{REG}/@s/n/-/n-1.0.0.tgz", SHA)])

    def test_the_projects_own_entries_and_bundled_ones_are_not_fetched_or_refused(self):
        checkout = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(checkout))
        (checkout / "packages" / "web").mkdir(parents=True)
        read = npm.read_lockfile(lock({
            "packages/web": {"name": "web", "version": "1.0.0"},          # a workspace folder
            "node_modules/web": {"resolved": "packages/web", "link": True},  # its link
            "node_modules/a": entry("a"),
            "node_modules/a/node_modules/inner": {"version": "1.0.0", "inBundle": True},
            "node_modules/a/node_modules/inner/node_modules/deeper": {
                "version": "1.0.0", "inBundle": True},
            "node_modules/a/node_modules/listed": {**entry("listed"), "inBundle": True}}),
            checkout=checkout)
        self.assertEqual(([p.name for p in read.packages], read.refused), (["a"], ()))

    def test_a_bundled_package_with_an_install_script_is_listed_but_not_fetched(self):
        read = npm.read_lockfile(lock({
            "node_modules/a": entry("a"),
            "node_modules/a/node_modules/x": {"version": "1.0.0", "inBundle": True,
                                              "hasInstallScript": True},
            "node_modules/b/node_modules/x": {"version": "1.0.0", "inBundle": True,
                                              "hasInstallScript": True},   # same one, twice
            "node_modules/b": entry("b"),
            "node_modules/a/node_modules/quiet": {"version": "1.0.0", "inBundle": True}}))
        self.assertEqual(([p.name for p in read.packages], read.refused), (["a", "b"], ()))
        self.assertEqual([(p.name, p.version) for p in read.bundled], [("x", "1.0.0")])
        self.assertEqual([p.name for p in read.scripts], ["x"])
        filled = npm.fill_integrity(read, lambda name, version: SHA)
        self.assertEqual([p.name for p in filled.scripts], ["x"], "kept through the fill")
        odd = npm.read_lockfile(lock({"node_modules/a": entry("a"),
                                      "node_modules/a/node_modules/x": {
                                          "version": "^1", "inBundle": True,
                                          "hasInstallScript": True}}))
        self.assertEqual(odd.refused, (npm.Refused("node_modules/a/node_modules/x",
                                                   "not a registry version"),))

    def test_a_package_both_fetched_and_bundled_is_listed_once(self):
        for fetched_script in (True, False):
            read = npm.read_lockfile(lock({
                "node_modules/x": entry("x", hasInstallScript=fetched_script),
                "node_modules/a": entry("a"),
                "node_modules/a/node_modules/x": {"version": "1.0.0", "inBundle": True,
                                                  "hasInstallScript": True}}))
            self.assertEqual([(p.name, p.version) for p in read.scripts], [("x", "1.0.0")],
                             f"marked on the fetched one too: {fetched_script} (#3298)")

    def test_one_name_and_version_at_several_keys_is_one_package(self):
        read = npm.read_lockfile(lock({
            "node_modules/a": entry("a", integrity=None, optional=True),
            "node_modules/b/node_modules/a": entry("a", hasInstallScript=True)}))
        (package,) = read.packages
        self.assertEqual((package.integrity, package.install_script, package.optional),
                         (SHA, True, False), "the known integrity; required if either needs it")

    def test_packages_with_install_scripts_are_kept_and_listed(self):
        read = npm.read_lockfile(lock({
            "node_modules/esbuild": entry("esbuild", hasInstallScript=True),
            "node_modules/@esbuild/linux-x64": entry("@esbuild/linux-x64", optional=True,
                                                     os=["linux"], cpu=["x64"]),
            "node_modules/plain": entry("plain")}))
        self.assertEqual([p.name for p in read.packages],
                         ["esbuild", "@esbuild/linux-x64", "plain"])
        self.assertEqual([p.name for p in read.scripts], ["esbuild"])
        linux = read.packages[1]
        self.assertEqual((linux.optional, linux.os, linux.cpu), (True, ("linux",), ("x64",)))


class RefusesEntries(unittest.TestCase):
    CASES = {
        "a git source": [{"resolved": "git+ssh://git@github.com/o/r.git#abc"},
                         {"resolved": "github:o/r#abc"}, {"resolved": "git://example/r.git"}],
        "a local file or directory source": [{"resolved": "file:../vendor/x-1.0.0.tgz"},
                                             {"resolved": "file:vendor/x"}],
        "a source that is not HTTPS": [{"resolved": "http://registry.npmjs.org/x/-/x-1.0.0.tgz"}],
        "a tarball from another registry that is not this package's": [
            {"resolved": "https://registry.yarnpkg.com/evil/-/evil-1.0.0.tgz"},
            {"resolved": "https://npm.example.internal/x/-/x-9.0.0.tgz"},
            {"resolved": "https://npm.example.internal/download/x.tgz"}],
        "a tarball from another registry without its own integrity": [
            {"resolved": "https://registry.yarnpkg.com/x/-/x-1.0.0.tgz", "integrity": None}],
        "a registry URL with another port or user info": [
            {"resolved": "https://registry.npmjs.org:8443/x/-/x-1.0.0.tgz"},
            {"resolved": "https://user:pw@registry.npmjs.org/x/-/x-1.0.0.tgz"}],
        "a registry URL that names another package or version": [
            {"resolved": f"{REG}/evil/-/evil-1.0.0.tgz"},
            {"resolved": f"{REG}/x/-/x-9.9.9.tgz"},
            {"resolved": f"{REG}/x/-/x-1.0.0.tgz?token=1"},
            {"resolved": f"{REG}/x/-/x-1.0.0.tgz/../../evil"}],
        "a source that is not the public registry": [
            {"resolved": "ftp://example/x.tgz"}, {"resolved": "https:///x/-/x-1.0.0.tgz"},
            {"resolved": "https://:443/x/-/x-1.0.0.tgz"},
            {"resolved": "https://bad_host/x/-/x-1.0.0.tgz"}],
        "a source that is not a URL": [{"resolved": ["x"]}],
        "not a registry version": [{"version": "git+https://x"}, {"version": "^1.0.0"},
                                   {"version": None}, {"version": "1.0"}],
        "not a plain package name": [{"name": "../x"}, {"name": "a b"}, {"name": ".hidden"},
                                     {"name": "x" * 215}],
        "an integrity that is not usable": [{"integrity": "md5-AAAA"}, {"integrity": 5},
                                            {"integrity": "sha512-short"}],
        "a link that leaves the repository": [{"link": True, "resolved": "../outside"},
                                              {"link": True, "resolved": "/etc"},
                                              {"link": True, "resolved": "a/../../out"},
                                              {"link": True, "resolved": "C:/x"}],
        "a link with no target": [{"link": True, "resolved": None}],
        "a link whose target is not a folder inside the repository": [  # no checkout given
            {"link": True, "resolved": "packages/web"}],
        "a bundled entry with no package to come inside": [
            {"inBundle": True, "resolved": "git+https://example.com/repo.git"},
            {"inBundle": True}],
    }

    def test_each_refused_kind_is_named_with_its_reason(self):
        for reason, changes in self.CASES.items():
            for change in changes:
                with self.subTest(reason=reason, change=change):
                    read = npm.read_lockfile(lock({"node_modules/x": {**entry("x"), **change},
                                                   "node_modules/ok": entry("ok")}))
                    self.assertEqual(read.refused, (npm.Refused("node_modules/x", reason),))
                    self.assertEqual([p.name for p in read.packages], ["ok"])

    def test_an_entry_that_is_not_an_object(self):
        read = npm.read_lockfile(lock({"node_modules/x": "1.0.0"}))
        self.assertEqual(read.refused, (npm.Refused("node_modules/x", "the entry is not an object"),))

    def test_one_name_and_version_locked_with_two_integrities_is_refused_everywhere(self):
        read = npm.read_lockfile(lock({"node_modules/a": entry("a"),
                                       "node_modules/b/node_modules/a": entry("a", integrity=OTHER),
                                       "node_modules/c/node_modules/a": entry("a")}))
        self.assertEqual(read.packages, ())
        self.assertEqual([r.entry for r in read.refused],
                         ["node_modules/a", "node_modules/b/node_modules/a",
                          "node_modules/c/node_modules/a"])
        self.assertTrue(all("two different integrities" in r.reason for r in read.refused))

    def test_an_unusual_key_is_not_echoed(self):
        key = "node_modules/x\n\u202eevil"
        read = npm.read_lockfile(lock({key: {**entry("x"), "name": "x", "resolved": "file:x"}}))
        self.assertEqual(read.refused, (npm.Refused("an entry with an unusual key",
                                                    "a local file or directory source"),))


class RefusesLockfiles(unittest.TestCase):
    def test_a_malformed_or_oversized_lockfile_is_refused_with_a_reason(self):
        # Deep nesting is refused, never a crash: as invalid where the parser's recursion
        # limit stops it, as no lockfile where it parses (3.14's C parser on CI does).
        deep = b'{"lockfileVersion": 3, "packages": ' + b"[" * 100_000 + b"]" * 100_000 + b"}"
        for data, why in ((b"{not json", "not valid JSON"), (b"\xff\xfe\x00", "not valid JSON"),
                          (deep, "not valid JSON|no packages map"), (b"[]", "not a JSON object"),
                          (lock({}, 1), "not lockfileVersion 2 or 3"),
                          (lock({}, "3"), "not lockfileVersion 2 or 3"),
                          (json.dumps({"lockfileVersion": 3, "packages": []}).encode(),
                           "no packages map")):
            with self.subTest(why=why, data=data[:20]):
                with self.assertRaises(npm.LockfileRefused) as caught:
                    npm.read_lockfile(data)
                self.assertRegex(str(caught.exception), why)

    def test_the_byte_and_entry_bounds(self):
        data = lock({f"node_modules/p{i}": entry(f"p{i}") for i in range(5)})
        with self.assertRaisesRegex(npm.LockfileRefused, "larger than"):
            npm.read_lockfile(data, max_bytes=len(data) - 1)
        with self.assertRaisesRegex(npm.LockfileRefused, "more than 5 entries"):
            npm.read_lockfile(data, max_entries=5)          # five packages and the root
        self.assertEqual(len(npm.read_lockfile(data, max_bytes=len(data), max_entries=6).packages), 5)


class RefusesBundled(unittest.TestCase):
    def test_the_flag_hides_no_source_and_needs_a_fetched_package_above(self):
        bundled = {"version": "1.0.0", "inBundle": True}
        cases = {
            "a git source": {"node_modules/a": entry("a"), "node_modules/a/node_modules/x": {
                **bundled, "resolved": "git+https://example.com/repo.git"}},
            "a bundled entry with no package to come inside": {
                "node_modules/a/node_modules/x": bundled},                 # no parent entry
        }
        for parent in ({"packages/a": {"name": "a", "version": "1.0.0"}},   # a workspace folder
                       {"packages/a": {"name": "a", "version": "1.0.0", "inBundle": True}},
                       {"node_modules/a": {**entry("a"), "resolved": "file:a"}}):  # refused
            key = next(iter(parent)) + "/node_modules/x"
            with self.subTest(parent=parent):
                read = npm.read_lockfile(lock({**parent, key: bundled}))
                self.assertIn(npm.Refused(key, "a bundled entry with no package to come inside"),
                              read.refused)
        for reason, packages in cases.items():
            with self.subTest(reason=reason):
                read = npm.read_lockfile(lock(packages))
                self.assertEqual(read.refused, (npm.Refused("node_modules/a/node_modules/x",
                                                            reason),))
        for linked in ({"link": True}, {"link": True, "resolved": "../out"}):
            with self.subTest(linked=linked):                   # the link is checked first
                read = npm.read_lockfile(lock({"node_modules/a": entry("a"),
                                               "node_modules/a/node_modules/x": {
                                                   "version": "1.0.0", "inBundle": True,
                                                   **linked}}))
                self.assertEqual(len(read.refused), 1)
                self.assertIn("link", read.refused[0].reason)
        read = npm.read_lockfile(lock({"node_modules/w": {"link": True, "resolved": "w"},
                                       "node_modules/w/node_modules/x": bundled}))
        self.assertIn(npm.Refused("node_modules/w/node_modules/x",
                                  "a bundled entry with no package to come inside"), read.refused)


class Links(unittest.TestCase):
    OUT = "a link whose target is not a folder inside the repository"

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(self.dir))
        (self.dir / "packages" / "web").mkdir(parents=True)
        (self.dir / "file").write_text("")

    def read(self, target):
        return npm.read_lockfile(lock({"node_modules/x": {"link": True, "resolved": target}}),
                                 checkout=self.dir).refused

    def test_a_folder_inside_is_allowed(self):
        for target in ("packages/web", "./packages//web/", "packages/web/../web", "."):
            with self.subTest(target=target):
                self.assertEqual(self.read(target), ())

    def test_a_symlink_anywhere_on_the_way_or_no_folder_is_refused(self):
        outside = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(outside))
        (outside / "web").mkdir()
        (self.dir / "escape").symlink_to(outside)
        (self.dir / "packages" / "away").symlink_to(outside / "web")
        (self.dir / "web").mkdir()                                   # also outside/web
        for target in ("escape", "escape/web", "packages/away", "missing", "file", "pack\x00ages",
                       "packages/web\x00x",
                       "escape/../web", "packages/away/../web", "missing/../packages/web",
                       "file/../packages/web"):
            with self.subTest(target=target):
                self.assertEqual(self.read(target), (npm.Refused("node_modules/x", self.OUT),))

    def test_the_checkout_is_used_when_read_from_it(self):
        (self.dir / "escape").symlink_to("/etc")
        (self.dir / "package-lock.json").write_bytes(lock({
            "node_modules/x": {"link": True, "resolved": "escape"},
            "node_modules/web": {"link": True, "resolved": "packages/web"}}))
        self.assertEqual(npm.read_lockfile_at(self.dir).refused,
                         (npm.Refused("node_modules/x", self.OUT),))


class ReadsFromTheCheckout(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(self.dir))

    def test_a_lockfile_in_the_checkout(self):
        (self.dir / "package-lock.json").write_bytes(lock({"node_modules/a": entry("a")}))
        self.assertEqual([p.name for p in npm.read_lockfile_at(self.dir).packages], ["a"])

    def test_no_lockfile(self):
        self.assertIsNone(npm.read_lockfile_at(self.dir))

    def test_a_link_or_a_fifo_is_never_read(self):
        secret = self.dir / "secret.json"
        secret.write_bytes(lock({"node_modules/a": entry("a")}))
        (self.dir / "package-lock.json").symlink_to(secret)
        with self.assertRaisesRegex(npm.LockfileRefused, "a link"):
            npm.read_lockfile_at(self.dir)
        (self.dir / "package-lock.json").unlink()
        os.mkfifo(self.dir / "package-lock.json")           # would block a plain open forever
        with self.assertRaisesRegex(npm.LockfileRefused, "not a regular file"):
            npm.read_lockfile_at(self.dir)

    def test_only_the_bound_is_read(self):
        data = lock({"node_modules/a": entry("a")})
        (self.dir / "package-lock.json").write_bytes(data + b" " * 1000)
        with self.assertRaisesRegex(npm.LockfileRefused, "larger than"):
            npm.read_lockfile_at(self.dir, max_bytes=len(data))


class FillsIntegrity(unittest.TestCase):
    def test_a_missing_integrity_comes_from_the_lookup_and_a_failed_one_is_refused(self):
        read = npm.read_lockfile(lock({"node_modules/a": {"version": "1.0.0"},
                                       "node_modules/b": {"version": "2.0.0"},
                                       "node_modules/c": {"version": "3.0.0"},
                                       "node_modules/d": entry("d")}))
        asked = []

        def lookup(name, version):
            asked.append((name, version))
            if name == "b":
                raise fetch.FetchRefused("registry.npmjs.org answered HTTP 404")
            return "md5-AAAA" if name == "c" else SHA

        filled = npm.fill_integrity(read, lookup)
        self.assertEqual(asked, [("a", "1.0.0"), ("b", "2.0.0"), ("c", "3.0.0")])
        self.assertEqual([(p.name, p.integrity) for p in filled.packages],
                         [("a", SHA), ("d", SHA)])
        self.assertEqual([r.entry for r in filled.refused], ["b@2.0.0", "c@3.0.0"])
        self.assertIn("HTTP 404", filled.refused[0].reason)
        self.assertIn("no usable integrity", filled.refused[1].reason)


class RegistryIntegrity(FetchCase):
    """``registry_integrity`` through the real ``fetch_document``, against the loopback registry."""

    def meta(self, path, doc, **serve):
        self.registry.serve(path, json.dumps(doc).encode() if not isinstance(doc, bytes) else doc,
                            **serve)

    def lookup(self, name="left-pad", version="1.3.0", **kwargs):
        return npm.registry_integrity(name, version, deadline=time.monotonic() + 10, **kwargs)

    def test_the_published_integrity_or_shasum(self):
        self.meta("/left-pad/1.3.0", {"name": "left-pad", "version": "1.3.0",
                                      "dist": {"integrity": SHA, "shasum": "ab" * 20}})
        self.assertEqual(self.lookup(), SHA)
        self.meta("/@s%2fn/1.0.0", {"name": "@s/n", "version": "1.0.0",
                                    "dist": {"shasum": "ab" * 20}})
        self.assertEqual(self.lookup("@s/n", "1.0.0"),
                         "sha1-" + base64.b64encode(bytes.fromhex("ab" * 20)).decode())
        self.assertEqual([path for path, _ in self.registry.seen], ["/left-pad/1.3.0",
                                                                     "/@s%2fn/1.0.0"])

    def test_metadata_that_cannot_be_trusted_for_this_version_is_refused(self):
        for doc, why in (({"name": "other", "version": "1.3.0", "dist": {"integrity": SHA}},
                          "another package"),
                         ({"name": "left-pad", "version": "1.3.1", "dist": {"integrity": SHA}},
                          "another package or version"),
                         ({"name": "left-pad", "version": "1.3.0", "dist": {}}, "no integrity"),
                         ({"name": "left-pad", "version": "1.3.0",
                           "dist": {"integrity": "md5-AAAA"}}, "no usable integrity"),
                         (b"<html>", "not valid JSON")):
            with self.subTest(why=why):
                self.meta("/left-pad/1.3.0", doc)
                with self.assertRaisesRegex(fetch.FetchRefused, why):
                    self.lookup()

    def test_metadata_over_its_bound_is_refused(self):
        self.meta("/left-pad/1.3.0", {"name": "left-pad", "version": "1.3.0",
                                      "dist": {"integrity": SHA}, "pad": "x" * 5000})
        with self.assertRaisesRegex(fetch.FetchRefused, "larger than the 1000-byte limit"):
            self.lookup(max_bytes=1000)


if __name__ == "__main__":
    unittest.main()
