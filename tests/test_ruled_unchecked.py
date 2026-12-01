"""#2750, #2751: the broker's adjudicator check that could not be made, on an ACCEPT.

#2750: an App identity's installation token is minted over the network, so a failed mint is a
read the check could not make (``BrokerUnchecked``): the sweep waits and approves once GitHub
mints again, where a missing token file is still a refusal. #2751: that wait is bounded
(``ruled_unchecked``): the merge check names its reason while it lasts, and once the same step has
failed for ``WAIT_MAX_S`` the step is ``denied`` with it. The real ``broker.authorize_adjudicator``
runs, as in ``test_ruled_approval_sweep.ReadFailureWaits``.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_ruled_approval_sweep as sweep_tests  # noqa: E402
from diaktoros import broker, github_app, ruled_unchecked  # noqa: E402

MINT = github_app.AppError("App reader could not mint a token for acme/widgets (HTTP 502)")


class Unchecked(sweep_tests.Base):
    def setUp(self):
        super().setUp()
        self.failing = 0
        self.loop = {**self.loop, "read_token": "reader", "seats": {
            **self.loop["seats"], "reviewer": {**self.loop["seats"]["reviewer"], "login": "reviewer"},
            "fixer": {**self.loop["seats"]["fixer"], "login": "fixer"}}}
        self.ruled("ACCEPT")
        for target, name, kw in (
                (broker, "authorize_adjudicator", {"new": sweep_tests.AUTHORIZE}),
                (broker.gh, "credential_path",
                 {"side_effect": lambda _loop, login=None: Path(f"/creds/{login}")}),
                (broker.gh, "token", {"return_value": "t"}),
                (broker.gh, "principal",
                 {"side_effect": lambda _l, login, *_a: {"id": hash(login), "login": login}}),
                (broker.gh, "api", {"side_effect": lambda *_a, **_k: dict(sweep_tests.LIVE)})):
            patch = mock.patch.object(target, name, **kw)
            patch.start()
            self.addCleanup(patch.stop)

    def mint_fails(self, times=None):
        """``gh.token`` for the reader: the App's mint fails ``times`` times (None: always)."""
        def token(_loop, login=None):
            if login == "reader" and (times is None or self.failing < times):
                self.failing += 1
                raise MINT
            return "t"
        self.failing = 0
        return mock.patch.object(broker.gh, "token", side_effect=token)

    def entry(self, **changes):
        st, path = ruled_unchecked._store(self.loop)
        data = st.kv_get(path, {})
        if changes:
            data["7"].update(changes)
            st.kv_set(path, data)
        return data.get("7")

    def merge_check_lines(self):
        return [text for _, text in sweep_tests.ready.acting(self.loop, 7, sweep_tests.fg.HEAD,
                                                             list(self.reviews), None)]


class AFailedMintWaits(Unchecked):
    """#2750: an HTTP 502 on the App's token mint once, then GitHub mints again."""

    def test_a_failed_app_mint_waits_then_approves(self):
        with self.mint_fails(times=1):
            self.assertEqual(self.sweep(), [])
            self.assertIsNone(self.row())                  # no terminal "denied" written
            self.approve.assert_not_called()
            self.assertEqual(self.sweep(), [7])            # minted again: approved
        self.approve.assert_called_once()
        self.assertEqual(self.row()["approve"], "posted")
        self.assertIsNone(self.entry())                    # the passed check ends the wait

    def test_a_missing_token_file_is_still_denied(self):
        missing = broker.gh.GitHubError("no token file for 'reader'")
        with mock.patch.object(broker.gh, "token", side_effect=missing):
            self.sweep()
        self.approve.assert_not_called()
        self.assertEqual(self.row()["approve"], "denied")
        self.assertIn("missing token for reader", self.row()["error"])

    def test_the_broker_tells_a_failed_mint_from_a_missing_file(self):
        ids = ("reader", "reviewer", "fixer", "adj")
        with self.mint_fails(), self.assertRaises(broker.BrokerUnchecked) as caught:
            broker._verify_identities(self.loop, ids, "them")
        self.assertEqual(str(caught.exception), "could not mint a token for reader (HTTP 502)")

        class Refused(Exception):
            pass
        with self.mint_fails(), self.assertRaises(Refused):  # trusted_fetch's own denial stays
            broker._verify_identities(self.loop, ids, "them", denied=Refused)


class AWaitThatLasts(Unchecked):
    """#2751: a mint that never succeeds names its reason, then is refused past the bound."""

    def test_the_merge_check_names_the_reason_while_it_waits(self):
        with self.mint_fails():
            self.sweep()
        self.assertIsNone(self.row())
        lines = self.merge_check_lines()
        self.assertTrue(any("approval on the adjudicator's ACCEPT has waited" in line
                            and "could not mint a token for reader" in line for line in lines), lines)

    def test_past_the_bound_the_step_is_denied_with_its_reason(self):
        with self.mint_fails():
            self.sweep()
            self.entry(since=time.time() - ruled_unchecked.WAIT_MAX_S - 1, last=time.time() - 60)
            self.assertEqual(self.sweep(), [7])
        self.approve.assert_not_called()
        row = self.row()
        self.assertEqual(row["approve"], "denied")
        self.assertIn("could not be made for 60 minutes or more", row["error"])
        self.assertIn("could not mint a token for reader", row["error"])
        self.assertIsNone(self.entry())
        self.assertTrue(any("was not made: the broker's check could not be made" in line
                            for line in self.merge_check_lines()))

    def test_a_gap_longer_than_the_bound_starts_the_wait_again(self):
        stale = time.time() - 3 * ruled_unchecked.WAIT_MAX_S
        with self.mint_fails():
            self.sweep()
            self.entry(since=stale, last=stale)
            self.sweep()
        self.assertIsNone(self.row())                      # one failure after a quiet spell
        self.assertGreater(self.entry()["since"], stale)

    def test_a_wait_for_another_head_step_or_ruling_starts_afresh(self):
        # #2769 F4: each of the three keys on its own; none inherits the old entry's deadline.
        for key, other in (("head", "c" * 40), ("step", "dismiss"), ("ruling", "an-earlier-ruling")):
            with self.subTest(key=key):
                self.setUp()
                old = time.time() - 2 * ruled_unchecked.WAIT_MAX_S
                with self.mint_fails():
                    self.sweep()
                    self.entry(since=old, last=time.time() - 60, **{key: other})
                    self.sweep()
                self.assertIsNone(self.row())              # not denied on the old deadline
                self.assertGreater(self.entry()["since"], old)
                self.assertNotEqual(self.entry()[key], other)   # the entry is this wait's own

    def test_another_prs_failure_keeps_this_prs_stale_wait(self):
        # #2769 F5: only a PR's own gap starts its wait afresh; another PR's failure erases nothing.
        stale = time.time() - 3 * ruled_unchecked.WAIT_MAX_S
        with self.mint_fails():
            self.sweep()
        self.entry(since=stale, last=stale)
        with mock.patch.object(broker, "authorize_adjudicator", side_effect=broker.BrokerUnchecked("x")):
            self.assertIsNone(ruled_unchecked.adjudicator_or_wait(self.loop, **{**self.args(), "number": 8}))
        self.assertEqual((self.entry()["since"], self.entry()["last"]), (stale, stale))
        [line] = [line for line in self.merge_check_lines() if "has waited" in line]
        self.assertIn("last tried 180 minutes ago", line)
        self.assertIn("could not mint a token for reader", line)

    def test_many_waiting_prs_keep_every_live_wait_and_its_bound(self):
        # #2769 F6: 250 PRs failing in turn, sweep after sweep: none is evicted, each keeps its
        # start, and each is refused once the bound passes; only an entry a week stale is dropped.
        prs, t0 = range(1, 251), time.time()
        unchecked = mock.patch.object(broker, "authorize_adjudicator",
                                      side_effect=broker.BrokerUnchecked("x"))
        st, path = ruled_unchecked._store(self.loop)
        st.kv_set(path, {"999": {"head": "h", "ruling": "r", "step": "approve", "why": "old",
                                 "since": t0 - ruled_unchecked.KEEP_S - 9,
                                 "last": t0 - ruled_unchecked.KEEP_S - 9}})
        with unchecked:
            for at in (t0, t0 + 1800):
                with mock.patch.object(ruled_unchecked.time, "time", return_value=at):
                    for number in prs:
                        self.assertIsNone(ruled_unchecked.adjudicator_or_wait(
                            self.loop, **{**self.args(), "number": number}))
            data = st.kv_get(path, {})
            self.assertEqual(sorted(data, key=int), [str(n) for n in prs])
            self.assertEqual({entry["since"] for entry in data.values()}, {t0})
            with mock.patch.object(ruled_unchecked.time, "time",
                                   return_value=t0 + ruled_unchecked.WAIT_MAX_S + 1):
                for number in prs:
                    with self.assertRaises(broker.BrokerDenied):
                        ruled_unchecked.adjudicator_or_wait(self.loop, **{**self.args(), "number": number})

    def args(self):
        return {"number": 7, "head": sweep_tests.fg.HEAD, "branch": "b", "run": "r", "step": "approve",
                "log": lambda _m: None}

    def test_a_passed_check_ends_the_wait(self):
        def unchecked(*_a, **_k):
            raise broker.BrokerUnchecked("cannot verify live PR")
        args = self.args()
        with mock.patch.object(broker, "authorize_adjudicator", side_effect=unchecked):
            self.assertIsNone(ruled_unchecked.adjudicator_or_wait(self.loop, **args))
        self.entry(since=time.time() - 2 * ruled_unchecked.WAIT_MAX_S)
        with mock.patch.object(broker, "authorize_adjudicator", return_value="adj"):
            self.assertEqual(ruled_unchecked.adjudicator_or_wait(self.loop, **args), "adj")
        with mock.patch.object(broker, "authorize_adjudicator", side_effect=unchecked):
            self.assertIsNone(ruled_unchecked.adjudicator_or_wait(self.loop, **args))   # waits, not denied


class TriageLogin(unittest.TestCase):
    """#2749: a loop with no triage login is told so, not that it lacks distinctness."""

    def test_no_triage_login_names_what_is_missing(self):
        with self.assertRaises(broker.BrokerDenied) as caught:
            broker.authorize_triage({"repo": "acme/widgets", "read_token": "reader"},
                                    repo="acme/widgets", number=3)
        self.assertEqual(str(caught.exception), "no triage identity configured")


if __name__ == "__main__":
    unittest.main()
