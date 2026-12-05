"""Throwaway check for the `hermes dk try` command (#2857): the real command, once.

Clones the dk-try-cmd branch into a temp dir, registers its `try` parser and runs
    try --repo pytest-dev/pluggy --pr 856 --reviewer-profile <your first loop's reviewer profile>
in a real sandbox with a GitHub token from $GH_TOKEN / $GITHUB_TOKEN / `gh auth token`.
It spends one reviewer turn of model tokens. Afterwards it lists every path that appeared under
your Hermes home during the run (other loops working at the same time can add some; none should
be try's) and checks no dk-try* directory is left in the temp directories. Removes what it made.
The token is never printed. Argument 1, optional: a profile name to use in place of the loop's.
Argument 2, optional: a pull request number. One that does not exist (999999) stops the command
after its checks and before any model call: a free way to see what the checks alone leave behind.
"""
import argparse, glob, os, pathlib, shutil, subprocess, sys, tempfile, time

REPO, NUMBER, BRANCH = "pytest-dev/pluggy", "856", "dk-try-cmd"


def scratch_dirs():
    return set(glob.glob(os.path.join(tempfile.gettempdir(), "dk-try*")) + glob.glob("/tmp/dk-try*"))


def paths(root):
    found = set()
    for base, dirs, files in os.walk(root):
        found.update(os.path.join(base, name) for name in dirs + files)
    return found


def main():
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="dk-trycmd-check-"))
    try:
        if not (os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")):
            value = subprocess.run(["gh", "auth", "token"], capture_output=True, text=True).stdout.strip()
            if not value:
                sys.exit("no token: set GH_TOKEN or log in with gh")
            os.environ["GH_TOKEN"] = value
        code = tmp / "code"
        subprocess.run(["git", "clone", "-q", "--depth", "1", "-b", BRANCH,
                        "https://github.com/coe0718/diaktoros", str(code)], check=True)
        rev = subprocess.run(["git", "-C", str(code), "rev-parse", "HEAD"],
                             capture_output=True, text=True).stdout.strip()
        sys.path.insert(0, str(code))
        from diaktoros import config
        from diaktoros.cli import try_command
        assert pathlib.Path(try_command.__file__).is_relative_to(code)
        print("code: coe0718/diaktoros", BRANCH, rev)
        profile = sys.argv[1] if len(sys.argv) > 1 else None
        if profile is None:
            loops = config.all_loops()
            if not loops:
                sys.exit("no loop found; pass a profile name")
            profile = config.seat_profile(loops[0], "reviewer")
        number = sys.argv[2] if len(sys.argv) > 2 else NUMBER
        argv = ["try", "--repo", REPO, "--pr", number, "--reviewer-profile", profile]
        print("running: hermes dk", " ".join(argv))
        home = str(config.home())
        before, before_tmp = paths(home), scratch_dirs()
        clock = time.time()
        root = argparse.ArgumentParser(prog="hermes dk")
        try_command.add_try(root.add_subparsers())
        args = root.parse_args(argv)
        print("-" * 72)
        status = args.func(args)
        print("-" * 72)
        print("exit status: %s   took %ds" % (status, time.time() - clock))
        new = sorted(paths(home) - before)
        # try's own names all start dk-try; a plain "try" also matches retry, entry, registry.
        mine = [p for p in new if "dk-try" in p]
        print("paths that appeared under %s during the run: %d" % (home, len(new)))
        groups = {}
        for p in new:
            parts = os.path.relpath(p, home).split(os.sep)
            key = os.sep.join(parts[:3])
            groups[key] = groups.get(key, 0) + 1
        for key, count in sorted(groups.items(), key=lambda kv: -kv[1])[:20]:
            print("   %6d  %s" % (count, key))
        left = scratch_dirs() - before_tmp
        left = {p for p in left if not p.startswith(str(tmp))}
        print("of those, with dk-try in the path: %d" % len(mine))
        print("dk-try* directories left in temp: %d" % len(left))
        expected = 0 if number == NUMBER else 1
        print("OVERALL:", "OK" if status == expected and not mine and not left else "NOT OK",
              "(the list above is for a person to read: other Hermes processes write here too)")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        print("cleaned up:", not tmp.exists())


main()
