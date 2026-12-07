"""Throwaway check for the wizard's profile hand-off. Not for merging.

Run it so the keyboard stays yours (not `curl | python3`):

    python3 <(curl -s https://raw.githubusercontent.com/coe0718/diaktoros/profilecheck/scratch/profilecheck.py) NAME

NAME is a profile name that does NOT exist yet (default: dk-handoff-check). It clones the
dk-start-profile branch to a temp dir and calls its hand-off: you are shown the two Hermes
commands, asked whether to run them, and Hermes's own `profile create` and model picker get the
terminal. Then it asks Hermes for that profile's model, as the wizard does next.

It creates a real Hermes profile. Afterwards remove it with:  hermes profile delete NAME
It prints no key and keeps nothing you type.
"""
import io, pathlib, shutil, subprocess, sys, tempfile

BRANCH = "dk-start-profile"


def main():
    name = sys.argv[1] if len(sys.argv) > 1 else "dk-handoff-check"
    if not sys.stdin.isatty():
        sys.exit("stdin is not a terminal: run it as  python3 <(curl -s URL) NAME")
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="dk-profilecheck-"))
    try:
        code = tmp / "code"
        subprocess.run(["git", "clone", "-q", "--depth", "1", "-b", BRANCH,
                        "https://github.com/coe0718/diaktoros", str(code)], check=True)
        rev = subprocess.run(["git", "-C", str(code), "rev-parse", "HEAD"],
                             capture_output=True, text=True).stdout.strip()
        sys.path.insert(0, str(code))
        from diaktoros import config, seat_model, selftest
        from diaktoros.cli import start_profile
        assert pathlib.Path(start_profile.__file__).is_relative_to(code)
        print("code: coe0718/diaktoros", BRANCH, rev)
        quiet = io.StringIO()
        settings = selftest.check_runtime(selftest.Report(quiet, selftest.Redactor()),
                                          selftest.runtime_path())
        if settings is None:
            sys.exit("the runtime file is not usable:\n" + quiet.getvalue())
        print("profile %r exists before: %s" % (name, config.profile_exists(name)))
        print("commands it will offer:", start_profile.commands(name))
        print("---- the hand-off starts here ----")
        ok = start_profile.set_up(name)
        print("---- the hand-off ended: set_up returned %s ----" % ok)
        print("profile %r exists after: %s" % (name, config.profile_exists(name)))
        try:
            print("Hermes resolves it to:", seat_model.resolve_profile(name, "reviewer", settings).describe())
            resolved = True
        except seat_model.SeatModelError as exc:
            print("Hermes does not resolve it:", exc)
            resolved = False
        print("\nOVERALL:", "OK" if ok and resolved else "NOT OK")
        print("remove the profile with:  hermes profile delete %s" % name)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


main()
