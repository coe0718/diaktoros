"""The run ledger's schema (#1349): its tables, the host's migrations of ``runs``, and the
worker's check that a ledger is one the host prepared.

Split from ``run_supervisor/__init__.py``; the Supervisor reads these as ``ledger_schema.<name>``.
The host runs ``SCHEMA`` and ``migrate`` (``Supervisor`` with ``create``); a worker never
does, and refuses a ledger ``ledger_problem`` finds fault with.
"""
from __future__ import annotations

from contextlib import closing
import sqlite3

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
 id TEXT PRIMARY KEY, delivery TEXT NOT NULL UNIQUE, repo TEXT NOT NULL,
 pr INTEGER NOT NULL, head TEXT NOT NULL, seat TEXT NOT NULL,
 state TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
 owner TEXT, lease REAL, launch_intent REAL, pid INTEGER,
 outcome INTEGER, error TEXT, created REAL NOT NULL, updated REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS runs_seat ON runs(seat,state);
CREATE INDEX IF NOT EXISTS runs_pr ON runs(repo,pr,state);

-- stalled: when the one later notice of a run still uncertain went out (#1927, stall_notices);
-- negative while it is being sent, NULL when none has.
CREATE TABLE IF NOT EXISTS operator_notices (
 run_id TEXT PRIMARY KEY REFERENCES runs(id), state TEXT NOT NULL,
 created REAL NOT NULL, delivered REAL, stalled REAL
);
-- One adjudicator ruling per run, recorded BEFORE any notice or GitHub write.
-- notice: operator outbox (cron stdout) delivery; comment: optional PR comment.
-- shadow_run: the shadow review (shadow_reviews.run_id) the adjudicator was shown (#1112); ''
-- when it was shown none, NULL on a ruling from before this column (time rule). Kept out of
-- the statement: a comment inside it is stored in sqlite_master and breaks DROP COLUMN.
-- comment_login: the login the comment's POST went out as, written with 'posting' (#2925);
-- NULL before it. comment_checked: when ruling_reconcile last read the PR for an unknown
-- comment outcome, so a sweep takes the least recently checked first (#2909). comment_since:
-- when `comment` last changed, the start of its settle window; `updated` also moves with
-- every notice and observer write (#2925 review F6).
-- kind: a REJECT's 'unfinished' or 'disagreement', NULL for ACCEPT/RESPEC and before it; must:
-- an unfinished REJECT's next-round list as a JSON array, else NULL (#2793, ruling_terms).
CREATE TABLE IF NOT EXISTS rulings (
 run_id TEXT PRIMARY KEY REFERENCES runs(id), repo TEXT NOT NULL,
 pr INTEGER NOT NULL, head TEXT NOT NULL, turn_key TEXT NOT NULL,
 verdict TEXT NOT NULL, body TEXT NOT NULL, created REAL NOT NULL,
 observer TEXT NOT NULL DEFAULT 'pending', notice TEXT NOT NULL DEFAULT 'pending',
 notice_delivered REAL, comment TEXT NOT NULL DEFAULT 'pending',
 comment_id INTEGER, comment_error TEXT, updated REAL NOT NULL,
 shadow_run TEXT, comment_login TEXT, comment_checked REAL, comment_since REAL,
 kind TEXT, must TEXT
);
-- The fixer's one answers comment per run (#52): 'posting' is committed before the POST, so a
-- lost response is 'uncertain' and never replayed. head is the pushed head it was posted at.
-- statuses (#2795): the fixer's status of each finding its answers give (``--findings``), as a
-- JSON object, '{}' for answers that give none; NULL for a CI-fix turn's, which answer no finding.
CREATE TABLE IF NOT EXISTS fixer_answers (
 run_id TEXT PRIMARY KEY REFERENCES runs(id), repo TEXT NOT NULL, pr INTEGER NOT NULL,
 base TEXT NOT NULL, head TEXT NOT NULL, body TEXT NOT NULL, state TEXT NOT NULL,
 comment_id INTEGER, error TEXT, created REAL NOT NULL, updated REAL NOT NULL, statuses TEXT
);
-- A fixer's note (#2789): the draft answers or plan of a fix turn that could not push, kept on the
-- host only. Never posted, never an answer and never a write record; the next fix turn at the
-- same PR and head is shown the newest one as unverified. One per run; a later note replaces it.
CREATE TABLE IF NOT EXISTS fixer_notes (
 run_id TEXT PRIMARY KEY REFERENCES runs(id), repo TEXT NOT NULL, pr INTEGER NOT NULL,
 head TEXT NOT NULL, body TEXT NOT NULL, created REAL NOT NULL
);
-- A fixer's dispute (#401): every finding answered as not a defect, nothing pushed. One per
-- run; notice is the operator outbox state (pending -> sending -> delivered), claim-before-send.
CREATE TABLE IF NOT EXISTS disputes (
 run_id TEXT PRIMARY KEY REFERENCES runs(id), repo TEXT NOT NULL, pr INTEGER NOT NULL,
 head TEXT NOT NULL, body TEXT NOT NULL, created REAL NOT NULL,
 notice TEXT NOT NULL DEFAULT 'pending', notice_delivered REAL,
 comment TEXT NOT NULL DEFAULT 'posting', comment_id INTEGER, comment_error TEXT
);
-- A CI-fix turn's decline (#1526): no push fixes this failure (only a file over a size limit, or
-- a function over one it can't split keeping what it does, fails: #1737; or a failure outside
-- the PR). Recorded before its answers comment; one per run (``ci_decline``).
CREATE TABLE IF NOT EXISTS declines (
 run_id TEXT PRIMARY KEY REFERENCES runs(id), repo TEXT NOT NULL, pr INTEGER NOT NULL,
 head TEXT NOT NULL, kind TEXT NOT NULL, body TEXT NOT NULL, created REAL NOT NULL
);
-- One issue triage per run (#213), recorded BEFORE the labels or comment are written. state:
-- recorded → posting → posted | uncertain (sent, outcome unknown: never replayed), or skipped
-- (a person labelled it first) / denied (authorization failed) / nothing (no label applied).
CREATE TABLE IF NOT EXISTS triage_results (
 run_id TEXT PRIMARY KEY REFERENCES runs(id), repo TEXT NOT NULL, number INTEGER NOT NULL,
 labels TEXT NOT NULL, body TEXT NOT NULL, state TEXT NOT NULL, error TEXT,
 comment_id INTEGER, created REAL NOT NULL, updated REAL NOT NULL
);
-- One issue-fix write per run (#214), recorded BEFORE the branch push or the comment. kind:
-- 'pr' (push a new branch, open a PR, request review) or 'comment' (could not fix). state:
-- recorded → pushed → opened → requested, or posted (comment); denied before any write;
-- uncertain when a write's outcome is unknown (never replayed).
CREATE TABLE IF NOT EXISTS issue_fixes (
 run_id TEXT PRIMARY KEY REFERENCES runs(id), repo TEXT NOT NULL, number INTEGER NOT NULL,
 base TEXT NOT NULL, kind TEXT NOT NULL, branch TEXT NOT NULL, state TEXT NOT NULL,
 new_head TEXT, pr_number INTEGER, comment_id INTEGER, error TEXT,
 created REAL NOT NULL, updated REAL NOT NULL
);
-- The host's proof of an issue fix's reproduction tests (#484): run on the original head and on
-- the fix, recorded with the fix's run before the write. proof is JSON (repro_proof).
CREATE TABLE IF NOT EXISTS repro_proofs (
 run_id TEXT PRIMARY KEY REFERENCES runs(id), repo TEXT NOT NULL, number INTEGER NOT NULL,
 base TEXT NOT NULL, proof TEXT NOT NULL, created REAL NOT NULL
);
-- The host's proof of a PR head's changed tests (#1782): run on the merge base (with the PR's
-- test files) and at the head before a reviewer turn, once per head. proof is JSON (change_proof).
CREATE TABLE IF NOT EXISTS change_proofs (
 repo TEXT NOT NULL, number INTEGER NOT NULL, head TEXT NOT NULL, proof TEXT NOT NULL,
 created REAL NOT NULL, PRIMARY KEY (repo, number, head)
);
-- attempt: the mark the review POST's body carried, sent: the state it was sent in, so the
-- watchdog can find an unconfirmed POST later; absent_since: when its reads began to answer, one
-- after another, without it (#1927, review_posts).
CREATE TABLE IF NOT EXISTS review_receipts (
 run_id TEXT PRIMARY KEY REFERENCES runs(id), state TEXT NOT NULL,
 generation TEXT NOT NULL, principal_id INTEGER NOT NULL,
 review_id INTEGER, verdict TEXT, created REAL NOT NULL, confirmed REAL,
 attempt TEXT, sent TEXT, absent_since REAL
);
-- Issues a reviewer filed from its issue-tier findings (#247), recorded BEFORE the POST. One
-- title per PR (title_key, normalized), so a retry or a later round never files the same finding
-- twice; depth is the lineage: 1 for a finding on a person's PR, parent + 1 for a finding on a
-- PR that fixed a filed issue. state: recorded → posted (issue_number), denied, or uncertain.
-- place: its body's first path:line (filing_match.place, #2809); NULL: none, or filed before.
-- numbered: the order its issue_number was written in, under the write lock; seen: the highest
-- numbered when its body was built. A row numbered past it is one the body could not name (#2814).
CREATE TABLE IF NOT EXISTS filed_issues (
 run_id TEXT NOT NULL REFERENCES runs(id), seq INTEGER NOT NULL, repo TEXT NOT NULL,
 pr INTEGER NOT NULL, head TEXT NOT NULL, title TEXT NOT NULL, title_key TEXT NOT NULL,
 depth INTEGER NOT NULL, state TEXT NOT NULL, issue_number INTEGER, error TEXT,
 created REAL NOT NULL, updated REAL NOT NULL, place TEXT, numbered INTEGER, seen INTEGER,
 PRIMARY KEY (run_id, seq), UNIQUE (repo, pr, title_key)
);
-- An issue a shadow review asked to file (#914): its broker is no-write, so the request is recorded
-- here, never posted by the seat. The host files it once the real review exists at that head and
-- the reviewer did not file the same finding (shadow_issues.file_pending), as the reader, labelled
-- shadow-found. state: recorded → posting → posted (issue_number), duplicate, uncertain or denied;
-- a POST refused with nothing written (broker.BrokerNotSent) sends posting back to recorded, with
-- the reason in error, and a later sweep tries it again.
-- unlabelled: filed (issue_number), but its labels are not confirmed: GitHub did not apply some,
-- or the label write got no answer; error says which, and why (#1589). It is never filed again,
-- and counts toward the daily cap.
-- attempts: POSTs refused with nothing written (#1732); at shadow_issues.MAX_ATTEMPTS the row is
-- denied, so a reader that can never file does not keep every row in the sweep for ever.
CREATE TABLE IF NOT EXISTS shadow_issues (
 run_id TEXT NOT NULL REFERENCES runs(id), seq INTEGER NOT NULL, repo TEXT NOT NULL,
 pr INTEGER NOT NULL, head TEXT NOT NULL, title TEXT NOT NULL, title_key TEXT NOT NULL,
 body TEXT NOT NULL, labels TEXT NOT NULL, state TEXT NOT NULL, issue_number INTEGER,
 error TEXT, created REAL NOT NULL, updated REAL NOT NULL,
 attempts INTEGER NOT NULL DEFAULT 0,
 PRIMARY KEY (run_id, seq), UNIQUE (repo, pr, title_key)
);
-- An operator's explicit step on a PR (#678), recorded after it took effect, for the report:
-- retry (a run re-armed), escalate, review (a fresh review asked for), hold (a maintainer's
-- hold began). Only counted; nothing decides from it.
CREATE TABLE IF NOT EXISTS operator_actions (
 id INTEGER PRIMARY KEY, repo TEXT NOT NULL, pr INTEGER NOT NULL, action TEXT NOT NULL,
 created REAL NOT NULL
);
-- A later bug linked to the approved PR that introduced it (#661), by the operator and verified
-- against GitHub when recorded: the PR merged, the issue was opened after the merge, and the
-- loop's reviewer approved the merged head (review_id). model is the resolved model of that
-- review's run, when the ledger has it. state: linked | retracted (kept, never deleted).
CREATE TABLE IF NOT EXISTS regressions (
 repo TEXT NOT NULL, issue INTEGER NOT NULL, pr INTEGER NOT NULL, head TEXT NOT NULL,
 review_id INTEGER NOT NULL, model TEXT, state TEXT NOT NULL, created REAL NOT NULL,
 updated REAL NOT NULL, PRIMARY KEY (repo, issue, pr)
);
-- A human overrode the loop (#220). kind merged_over_changes: the PR merged at a head where the
-- reviewer's latest live verdict was changes-requested. seat/model: the reviewer run that posted
-- that verdict (model NULL when the ledger has none); findings: the findings still open then (a
-- JSON list of {"id": "F1", "category": ...} objects, category "other" when none was recorded).
-- One row per (PR, head, kind). Only recorded and reported; nothing decides from it.
CREATE TABLE IF NOT EXISTS overrides (
 repo TEXT NOT NULL, pr INTEGER NOT NULL, head TEXT NOT NULL, kind TEXT NOT NULL,
 seat TEXT NOT NULL, model TEXT, review_id INTEGER NOT NULL, findings TEXT NOT NULL,
 merged_at REAL NOT NULL, created REAL NOT NULL, PRIMARY KEY (repo, pr, head, kind)
);
-- Facts about the ledger itself for the operator outbox, e.g. that it vanished and was
-- recreated empty. Delivered once by notify(), claim-before-send like every other notice.
CREATE TABLE IF NOT EXISTS ledger_events (
 id INTEGER PRIMARY KEY, message TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'pending',
 created REAL NOT NULL, delivered REAL
);
-- A shadow review (#218): what a second reviewer model WOULD have submitted at a head the real
-- reviewer was queued for, recorded by the no-write broker and never posted. Compared with the
-- real review for the report; nothing in the loop decides from it. held: the human_paths reason
-- when the would-be APPROVE was left to a person (#859).
CREATE TABLE IF NOT EXISTS shadow_reviews (
 run_id TEXT PRIMARY KEY REFERENCES runs(id), repo TEXT NOT NULL, pr INTEGER NOT NULL,
 head TEXT NOT NULL, model TEXT, verdict TEXT NOT NULL, body TEXT NOT NULL,
 authorized INTEGER NOT NULL, denial TEXT, held TEXT, created REAL NOT NULL
);
-- A host merge push of the base into a PR's branch (#2468): taken in the same transaction that
-- finds no turn of the PR in flight, ``released`` once the push lands or fails. While it is
-- unreleased and younger than ``merge_hold.HOLD_S``, no turn of the PR is claimed, so none starts
-- at the head it moves. ``gen`` counts the takes: a claim whose reads a take came during waits too.
CREATE TABLE IF NOT EXISTS merge_holds (
 repo TEXT NOT NULL, pr INTEGER NOT NULL, head TEXT NOT NULL, token TEXT NOT NULL,
 created REAL NOT NULL, released REAL, gen INTEGER NOT NULL, PRIMARY KEY (repo, pr)
);
-- The adjudicator acting on one ACCEPT ruling (its run ID) at a PR head (#905), a record per
-- ruling, so a later ACCEPT at the same head acts afresh: overruled is the one review the ruling
-- overruled, recorded with the approval; approve is the approval (its review_id),
-- dismiss the dismissal of that review. Each step: pending -> posting -> posted or uncertain,
-- then uncertain -> posted or denied only from what GitHub shows (never a second write); or
-- pending -> denied (error says why) or none (approve: approved by hand; dismiss: nothing left
-- to dismiss). posting is committed before the write, so a lost response is never replayed.
CREATE TABLE IF NOT EXISTS ruled_approvals (
 repo TEXT NOT NULL, pr INTEGER NOT NULL, head TEXT NOT NULL, ruling TEXT NOT NULL,
 overruled INTEGER, approve TEXT NOT NULL DEFAULT 'pending', review_id INTEGER,
 dismiss TEXT NOT NULL DEFAULT 'pending',
 error TEXT, created REAL NOT NULL, updated REAL NOT NULL,
 PRIMARY KEY (repo, pr, head, ruling)
);
"""
# The host's migrations of ``runs``, in order: (column, ALTER, follow-up statements). The one
# source for both the host (which applies what a ledger lacks) and the worker's schema check.
MIGRATIONS = (
    ("generation", "ALTER TABLE runs ADD COLUMN generation TEXT", ()),
    ("turn_key", "ALTER TABLE runs ADD COLUMN turn_key TEXT NOT NULL DEFAULT ''",
     ("DROP INDEX IF EXISTS runs_turn",
      "CREATE UNIQUE INDEX runs_turn ON runs(repo,pr,head,seat,turn_key)")),
    # Legacy rows cannot acquire permission from a later policy toggle.
    ("push_admitted", "ALTER TABLE runs ADD COLUMN push_admitted INTEGER NOT NULL DEFAULT 0", ()),
    ("push_intent", "ALTER TABLE runs ADD COLUMN push_intent REAL", ()),
    ("push_confirmed", "ALTER TABLE runs ADD COLUMN push_confirmed REAL", ()),
    # Issue #53: pre-write failure count, next retry time, bounded output tail.
    ("retries", "ALTER TABLE runs ADD COLUMN retries INTEGER NOT NULL DEFAULT 0", ()),
    ("retry_at", "ALTER TABLE runs ADD COLUMN retry_at REAL", ()),
    ("detail", "ALTER TABLE runs ADD COLUMN detail TEXT", ()),
    # The host dependency prefetch (#51): "fetching …" while it runs, then each ecosystem's
    # outcome. Host-written, one bounded line, never tool output.
    ("deps", "ALTER TABLE runs ADD COLUMN deps TEXT", ()),
    # Whether the seat was shown the whole change (#93, #110): '' when it was, the host's
    # reason when it was not, NULL before the change record was built. Written only by the
    # owning worker; the broker refuses an approval while it is set.
    ("partial_view", "ALTER TABLE runs ADD COLUMN partial_view TEXT", ()),
    # The turn's wall clock, fixed at enqueue (#49). NULL on legacy rows: the worker's own
    # child_timeout applies to them.
    ("budget", "ALTER TABLE runs ADD COLUMN budget REAL", ()),
    # When the latest attempt ended (``stats``): ``updated`` moves again on a re-arm or a
    # reconcile, so it is not a turn's end. NULL on rows that ended before this column.
    ("finished", "ALTER TABLE runs ADD COLUMN finished REAL", ()),
    # What a turn ran under (#472), written at launch: a hash of the prompt template, and the
    # model the seat's profile resolved to. NULL on rows from before: unknown.
    ("prompt_rev", "ALTER TABLE runs ADD COLUMN prompt_rev TEXT", ()),
    ("model", "ALTER TABLE runs ADD COLUMN model TEXT", ()),
    # The thinking level the turn ran at (#513), as the proxy saw its first model request
    # after the clamp: budget:<tokens>, effort:<level>, adaptive (#1929) or off. NULL: unknown.
    ("thinking", "ALTER TABLE runs ADD COLUMN thinking TEXT", ()),
    # What the turn's model calls used (#480), counted by the inference proxy: tokens in and out,
    # and the cost when the provider reported one. NULL: not recorded (rows from before, or a
    # turn that never reached the proxy); cost NULL: the provider reported none.
    ("tokens_in", "ALTER TABLE runs ADD COLUMN tokens_in INTEGER", ()),
    ("tokens_out", "ALTER TABLE runs ADD COLUMN tokens_out INTEGER", ()),
    ("cost", "ALTER TABLE runs ADD COLUMN cost REAL", ()),
    # Of tokens_in, those the provider's prompt cache served (#1649), where the provider reported
    # it. NULL: not reported (unknown, not 0), so the cache hit rate is only over rows that have it.
    ("cache_read", "ALTER TABLE runs ADD COLUMN cache_read INTEGER", ()),
    # An operator's `hermes dk cancel` of a launching or running turn (#1148): when it was asked.
    # The owning worker's heartbeat reads it and stops the sandbox; NULL: never asked.
    ("cancel_requested", "ALTER TABLE runs ADD COLUMN cancel_requested REAL", ()),
    # Each model request of the turn (#1790), as JSON: what it kept of the previous request's
    # conversation and what the provider's cache served (``request_trace``). NULL: not traced.
    ("requests", "ALTER TABLE runs ADD COLUMN requests TEXT", ()),
    # The ids of the reviewer's reviews a ruling's prompt carried (#2402), as a JSON list, written
    # at the adjudicator turn's launch: an ACCEPT dismisses an earlier head's change request only
    # when its ruling saw it. NULL: not recorded (other seats, or a ruling from before).
    ("saw_reviews", "ALTER TABLE runs ADD COLUMN saw_reviews TEXT", ()),
    # The head an issue-fix run was queued at (#1379), kept when its worker moves ``head`` to the
    # base's tip before staging: the run's enqueue identity, which ``submit`` compares a
    # redelivery with. NULL: ``head`` was never moved, and is that identity.
    ("queued_head", "ALTER TABLE runs ADD COLUMN queued_head TEXT", ()),
    # How many of the turn's model requests carried the step-cap nudge (#554), as the proxy
    # counted them: a fix turn that reached it and wrote nothing is owed one retry (#2789,
    # ``fix_retry``). NULL: not recorded (rows from before, or a turn that never reached the proxy).
    ("nudged", "ALTER TABLE runs ADD COLUMN nudged INTEGER", ()),
    # The GitHub review id of the change request a fix turn answered (#2789), written at its
    # launch from the same read its prompt is built from: only that verdict's turn is retried,
    # and a retry pinned to it launches only while it is still the latest. NULL: not a verdict's
    # fix turn, or one from before.
    ("verdict_id", "ALTER TABLE runs ADD COLUMN verdict_id INTEGER", ()),
    # 1 once a run was granted #144's re-run (``complete_uncertain`` set it waiting after an
    # exit that never called the broker), kept whatever a later attempt's error says: that
    # re-run is a fix turn's one re-run, so the sweep owes it no retry after (#2789). NULL: none
    # granted since the run's last operator retry (``_rearm(reset=True)``), or a row from before.
    ("reran", "ALTER TABLE runs ADD COLUMN reran INTEGER", ()),
)


def migrate(con: sqlite3.Connection) -> None:
    """Add what an older ledger lacks, inside the host's open ``BEGIN IMMEDIATE``: the disputes,
    operator_notices and rulings columns, then every ``MIGRATIONS`` entry in order. A worker never calls it."""
    if 'comment' not in {r[1] for r in con.execute('PRAGMA table_info(disputes)')}:
        # A dispute from before this column has no recorded outcome: unknown.
        con.execute("ALTER TABLE disputes ADD COLUMN comment TEXT NOT NULL "
                    "DEFAULT 'uncertain'")
        con.execute('ALTER TABLE disputes ADD COLUMN comment_id INTEGER')
        con.execute('ALTER TABLE disputes ADD COLUMN comment_error TEXT')
    if 'stalled' not in {r[1] for r in con.execute('PRAGMA table_info(operator_notices)')}:
        con.execute('ALTER TABLE operator_notices ADD COLUMN stalled REAL')   # #1927
    if 'shadow_run' not in {r[1] for r in con.execute('PRAGMA table_info(rulings)')}:
        con.execute('ALTER TABLE rulings ADD COLUMN shadow_run TEXT')   # #1112
    have = {r[1] for r in con.execute('PRAGMA table_info(rulings)')}
    for column in ('comment_login TEXT', 'comment_checked REAL',       # #2909
                   'comment_since REAL', 'kind TEXT', 'must TEXT'):  # #2793
        if column.split()[0] not in have:
            con.execute(f'ALTER TABLE rulings ADD COLUMN {column}')
    if 'attempts' not in {r[1] for r in con.execute('PRAGMA table_info(shadow_issues)')}:
        con.execute('ALTER TABLE shadow_issues ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0')  # #1732
    have = {r[1] for r in con.execute('PRAGMA table_info(review_receipts)')}
    for column in ('attempt TEXT', 'sent TEXT', 'absent_since REAL'):     # #1927 (review_posts)
        if column.split()[0] not in have:
            con.execute(f'ALTER TABLE review_receipts ADD COLUMN {column}')
    if 'statuses' not in {r[1] for r in con.execute('PRAGMA table_info(fixer_answers)')}:
        con.execute('ALTER TABLE fixer_answers ADD COLUMN statuses TEXT')   # #2795
    have = {r[1] for r in con.execute('PRAGMA table_info(filed_issues)')}
    for column, kind in (('place', 'TEXT'), ('numbered', 'INTEGER'), ('seen', 'INTEGER')):
        if column not in have:                                          # #2809, #2814
            con.execute(f'ALTER TABLE filed_issues ADD COLUMN {column} {kind}')
    # One inspection of runs for every entry (#3239), kept current as this call adds columns.
    have = {r[1] for r in con.execute('PRAGMA table_info(runs)')}
    for column, alter, follow in MIGRATIONS:
        if column not in have:
            con.execute(alter)
            have.add(column)
            for statement in follow:
                con.execute(statement)


_EXPECTED: dict[str, set[str]] = {}


def _expected_schema() -> dict[str, set[str]]:
    """Every table of a current ledger and its columns, from SCHEMA plus the migrations."""
    if not _EXPECTED:
        with closing(sqlite3.connect(":memory:")) as con:
            con.executescript(SCHEMA)
            for (name,) in con.execute("SELECT name FROM sqlite_master WHERE type='table'"):
                _EXPECTED[name] = {row[1] for row in con.execute(f"PRAGMA table_info({name})")}
        _EXPECTED["runs"] |= {column for column, _, _ in MIGRATIONS}
    return _EXPECTED


def ledger_problem(con: sqlite3.Connection) -> str | None:
    """Why ``con`` is not a review-loop ledger the host prepared, or None. Reads only."""
    for table, columns in _expected_schema().items():
        have = {row[1] for row in con.execute(f"PRAGMA table_info({table})")}
        if not have:
            return f"no {table} table"
        if columns - have:
            return f"{table} lacks {', '.join(sorted(columns - have))}"
    return None
