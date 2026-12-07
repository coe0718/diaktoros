"""``try_target``: what ``try``'s one token can see, read before a turn is spent (#2857).

The status behind a refusal is read from the real ``trusted_fetch._request`` against a loopback
server, so the words a person gets rest on what that transport raises, not on a stand-in.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import http.server
import json
import pathlib
import sys
import tempfile
import threading
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from diaktoros import trusted_fetch, try_target  # noqa: E402
from diaktoros.trusted_fetch import FetchDenied  # noqa: E402

TOKEN = "SECRET-TOKEN-VALUE"
PULL = {"number": 7, "state": "open", "title": "Fix it", "user": {"login": "mona"},
        "head": {"sha": "a" * 40, "ref": "work", "repo": {"full_name": "acme/widgets"}},
        "base": {"ref": "main", "repo": {"full_name": "acme/widgets"}}}


class Target(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.token = pathlib.Path(temp.name) / "token"
        self.token.write_text(TOKEN)
        self.status, self.body, self.requests, self.raw = 200, [], [], None
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                outer.requests.append((self.path, self.headers.get("Authorization")))
                body = outer.raw if outer.raw is not None else json.dumps(outer.body).encode()
                self.send_response(outer.status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        token = lambda loop, login=None: pathlib.Path(loop["tokens"][login]).read_text()  # noqa: E731
        for patch in (mock.patch.object(trusted_fetch.gh, "API", f"http://127.0.0.1:{server.server_port}"),
                      mock.patch.object(trusted_fetch.gh, "token", side_effect=token)):
            patch.start()
            self.addCleanup(patch.stop)

    def test_the_open_pull_requests_are_read_with_the_token_and_only_read(self):
        self.body = [PULL, {"number": 9, "title": 5, "user": {"login": "not a login"},
                            "draft": True}]
        pulls, more = try_target.open_pulls(self.token, "acme/widgets")
        self.assertEqual((pulls, more), ([try_target.Pull(7, "Fix it", "mona", False),
                                          try_target.Pull(9, "", "", True)], False))
        self.assertEqual(self.requests, [(
            "/repos/acme/widgets/pulls?state=open&sort=updated&direction=desc&per_page=11",
            f"Bearer {TOKEN}")])
        self.body = [{**PULL, "number": n} for n in range(1, 12)]
        pulls, more = try_target.open_pulls(self.token, "acme/widgets")
        self.assertEqual(([p.number for p in pulls], more), (list(range(1, 11)), True))

    def test_the_list_is_read_up_to_its_bound_and_refused_one_byte_over(self):
        # Through the real transport: the bound is the 4 MiB this module asks for, not the
        # metadata default (too small for a page of GitHub's entries) and not unbounded.
        bound = 4 * 1024 * 1024        # written out: the test must not grow with the constant
        pad = bound - len(json.dumps([{"number": 7, "title": ""}]))
        self.raw = json.dumps([{"number": 7, "title": "t" * pad}]).encode()
        self.assertEqual(len(self.raw), bound)
        pulls, _more = try_target.open_pulls(self.token, "acme/widgets")
        self.assertEqual((pulls[0].number, len(pulls[0].title)), (7, pad))
        self.raw = json.dumps([{"number": 7, "title": "t" * (pad + 1)}]).encode()
        with self.assertRaisesRegex(FetchDenied, "GitHub response exceeds bounds"):
            try_target.open_pulls(self.token, "acme/widgets")
        self.assertGreater(len(self.raw), trusted_fetch._MAX_METADATA_RESPONSE)

    def test_an_answer_that_is_not_a_list_of_pull_requests_is_refused(self):
        for self.body in ({"message": "x"}, [PULL, "x"], [{"number": "7"}], [{"number": 0}],
                          [{"number": True}]):
            with self.assertRaisesRegex(FetchDenied, "invalid GitHub response"):
                try_target.open_pulls(self.token, "acme/widgets")

    def test_what_github_refused_is_said_in_words_and_never_with_the_token(self):
        for self.status, said in ((401, "did not accept this token"),
                                  (403, "refused this token"),
                                  (404, "shows nothing there to this token"),
                                  (500, "GitHub response unavailable")):
            for read in (lambda: try_target.open_pulls(self.token, "acme/widgets"),
                         lambda: try_target.readable(self.token, "acme/widgets", 7)):
                with self.assertRaises(FetchDenied) as caught:
                    read()
                self.assertIn(said, try_target.why(caught.exception))
                self.assertNotIn(TOKEN, try_target.why(caught.exception) + str(caught.exception))

    def test_the_chosen_pull_request_must_be_one_try_can_name(self):
        self.body = PULL
        try_target.readable(self.token, "acme/widgets", 7)
        for change, said in (({"state": "closed"}, "unavailable or closed"),
                             ({"number": 8}, "unavailable or closed"),
                             ({"base": {"ref": "main", "repo": {"full_name": "acme/other"}}},
                              "not in this repository")):
            self.body = {**PULL, **change}
            with self.assertRaisesRegex(FetchDenied, said):
                try_target.readable(self.token, "acme/widgets", 7)
            self.assertEqual(try_target.why(FetchDenied(said)), said)

    def test_nothing_is_asked_of_github_for_a_name_or_number_that_is_not_one(self):
        for read in (lambda: try_target.open_pulls(self.token, "acme/widgets/../x"),
                     lambda: try_target.open_pulls(self.token, "acme/w?per_page=100"),
                     lambda: try_target.readable(self.token, "acme widgets", 7),
                     lambda: try_target.readable(self.token, "acme/widgets", 0),
                     lambda: try_target.readable(self.token, "acme/widgets", "7")):
            with self.assertRaises(FetchDenied):
                read()
        self.assertEqual(self.requests, [])


if __name__ == "__main__":
    unittest.main()
