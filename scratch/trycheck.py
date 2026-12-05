"""Throwaway check for the `try` turn (#2857): one real reviewer turn that writes nothing.

Clones the dk-try-turn branch into a temp dir and calls its diaktoros.try_turn.review() on a
small public fork pull request, in a real sandbox, with:
  - the runtime file your loops already use (read, not changed),
  - the reviewer model of one of your loops (first loop, or the loop id given as argument 1),
  - a GitHub token from $GH_TOKEN / $GITHUB_TOKEN / `gh auth token`, used only to read.
This spends one reviewer turn of model tokens. It prints the review, then checks that nothing was
posted to the pull request by your account and that no dk-try-* directory is left. Removes
everything it made. The token is never printed.
"""
import glob, io, json, os, pathlib, shutil, subprocess, sys, tempfile, time, urllib.request

REPO, NUMBER, BRANCH = "pytest-dev/pluggy", 856, "dk-try-turn"


def api(path, token):
    req = urllib.request.Request("https://api.github.com" + path, headers={
        "Authorization": "Bearer " + token, "User-Agent": "diaktoros-trycheck"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read())


def scratch_dirs():
    return set(glob.glob(os.path.join(tempfile.gettempdir(), "dk-try-*")) + glob.glob("/tmp/dk-try-*"))


def main():
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="dk-trycheck-"))
    try:
        value = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
        if not value:
            value = subprocess.run(["gh", "auth", "token"], capture_output=True, text=True).stdout.strip()
        if not value:
            sys.exit("no token: set GH_TOKEN or log in with gh")
        token_file = tmp / "token"
        token_file.touch(mode=0o600)
        token_file.write_text(value)
        code = tmp / "code"
        subprocess.run(["git", "clone", "-q", "--depth", "1", "-b", BRANCH,
                        "https://github.com/coe0718/diaktoros", str(code)], check=True)
        rev = subprocess.run(["git", "-C", str(code), "rev-parse", "HEAD"],
                             capture_output=True, text=True).stdout.strip()
        sys.path.insert(0, str(code))
        from diaktoros import config, seat_model, selftest, try_turn
        assert pathlib.Path(try_turn.__file__).is_relative_to(code)
        print("code: coe0718/diaktoros", BRANCH, rev)
        loops = config.all_loops()
        want = sys.argv[1] if len(sys.argv) > 1 else None
        loop = next((entry for entry in loops if want in (None, entry.get("id"))), None)
        if loop is None:
            sys.exit("no loop found%s; pass a loop id" % (" named " + want if want else ""))
        quiet = io.StringIO()
        settings = selftest.check_runtime(selftest.Report(quiet, selftest.Redactor()),
                                          selftest.runtime_path())
        if settings is None:
            sys.exit("the runtime file is not usable:\n" + quiet.getvalue())
        reviewer = seat_model.resolve_seat(loop, "reviewer", settings)
        print("reviewer model borrowed from loop %r: %s" % (loop.get("id"), reviewer.describe()))
        print("pull request:", REPO, "#%d" % NUMBER)
        me = api("/user", value).get("login")
        before = scratch_dirs()
        started = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        clock = time.time()
        try:
            got = try_turn.review(token_file, repo=REPO, number=NUMBER, settings=settings,
                                  reviewer=reviewer, timeout=900)
        except try_turn.TryFailed as exc:
            print("TryFailed:", exc)
            print("-- end of the sandbox's output --")
            print(exc.output.replace(value, "<token>"))
            got = None
        except Exception as exc:
            print("%s: %s" % (type(exc).__name__, str(exc).replace(value, "<token>")))
            got = None
        print("turn took %ds" % (time.time() - clock))
        if got is not None:
            print("head %s ref %s base %s  fork: %s  draft: %s  not_exported: %d"
                  % (got.head, got.ref, got.base, got.fork, got.draft, len(got.not_exported)))
            print("tokens in/out: %d / %d" % (got.tokens_in, got.tokens_out))
            print("== the review it would post: %s ==" % got.verdict)
            print(got.body.replace(value, "<token>"))
            print("== end ==")
        reviews = api("/repos/%s/pulls/%d/reviews?per_page=100" % (REPO, NUMBER), value)
        comments = api("/repos/%s/issues/%d/comments?per_page=100" % (REPO, NUMBER), value)
        mine = [r for r in reviews if (r.get("user") or {}).get("login") == me
                and (r.get("submitted_at") or "") >= started]
        mine += [c for c in comments if (c.get("user") or {}).get("login") == me
                 and (c.get("created_at") or "") >= started]
        left = scratch_dirs() - before
        print("posted to the pull request by %s since the start: %d" % (me, len(mine)))
        print("dk-try-* directories left behind:", len(left))
        ok = (got is not None and not mine and not left
              and got.verdict in ("APPROVE", "REQUEST_CHANGES"))
        print("OVERALL:", "OK" if ok else "NOT OK")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        print("cleaned up:", not tmp.exists())


main()
