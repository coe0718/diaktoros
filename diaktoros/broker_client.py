"""Credentialless CLI for the one-run broker socket (copy into staged code).

Standard library only: staged with its wire and environment-name helpers.

A fixer publishes with ``push --files <path>... --message-file <file>`` (or ``--message``): the
client reads those files from ``/work``, builds the broker's manifest
``{base_head, message, files: [{path, content_b64, sha256}]}`` itself, and refuses anything the
broker would refuse *before* the one write is spent. When whole files do not fit (a large file, a
deleted one, many of them) it sends a unified diff of ``/work`` against the read-only export of
the same head instead, ``{base_head, message, patch_b64, sha256}`` (#64); the host applies it to
that exact tree and checks every path it changed. ``base_head`` comes from the turn file the
host writes, read-only, next to this client; the broker still compares it with the run's own
scoped head, so a wrong value is refused, never trusted. ``push --manifest-file`` still sends a
manifest built by hand.

After the push, ``request_review --answers-file <file>`` asks for the next review and, with it,
publishes the fixer's answers to the findings: the host posts them as one PR comment by the fixer
identity, which the next reviewer and the adjudicator read. The client checks the answers' size
before the request is spent. --findings "F1=fixed,F2=not-fixed" adds the fixer's status of
each finding it answers (#2795; the rule is wire.finding_status_error).
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import stat
from . import envnames

DEFAULT_SOCKET = '/run/review-loop/broker/broker.sock'
SOCKET = envnames.get('BROKER_SOCKET', DEFAULT_SOCKET)
TRIAGE_COMMENT_MAX = 1000          # run_supervisor.issue_inputs.TRIAGE_COMMENT_MAX; runs standalone
DECLINE_KINDS = ('size-limit', 'not-this-pr', 'needs-a-person')   # ci_decline.KINDS; standalone
MAX_FRAME = 768 * 1024           # broker_ipc.MAX_PUSH_REQUEST
# A push or review is several GitHub calls plus git fetch/push (each up to 90s), all
# host-side. Wait for the answer instead of timing out mid-write; the turn deadline is
# the real bound.
WRITE_TIMEOUT = 900

# The exported PR tree, and the host's read-only facts about this turn (``{"head": sha}``).
DEFAULT_WORK = '/work'
WORK = envnames.get('WORK', DEFAULT_WORK)
# The read-only export the seat's /work was copied from (contained.EXPORT_DIR): the base a diff is
# taken against.
DEFAULT_EXPORT = '/opt/export'
EXPORT = envnames.get('EXPORT', DEFAULT_EXPORT)
DEFAULT_TURN_FILE = '/opt/client/review-loop-turn.json'
TURN_FILE = envnames.get('TURN_FILE', DEFAULT_TURN_FILE)

# The broker's own limits (diaktoros.safe_push), repeated here only so an agent learns about a
# refusal before spending its write. The broker re-checks every one of them.
MAX_FILES = 24
MAX_FILE = 64 * 1024
MAX_CONTENT = 128 * 1024
MAX_MESSAGE = 240
MAX_PATCH = 512 * 1024             # safe_push.MAX_PATCH
MAX_PATCH_PATHS = 64               # safe_push.MAX_PATCH_PATHS
MAX_DIFF_SOURCE = 16 * 1024 * 1024  # the largest file the client will read to diff
# diaktoros.fixer_answers.ANSWERS_MAX, and the broker's request line limit the answers travel in.
MAX_ANSWERS = 8 * 1024
MAX_NOTE = 8 * 1024                # diaktoros.fixer_notes.NOTE_MAX
RULING_KINDS = ('unfinished', 'disagreement')   # diaktoros.ruling_terms.KINDS
MUST_MAX = 10                      # diaktoros.ruling_terms.MUST_MAX
MUST_ITEM_MAX = 400                # diaktoros.ruling_terms.ITEM_MAX
FILED_ISSUE_BODY_MAX = 6 * 1024    # broker_filing.FILED_ISSUE_BODY_MAX
ISSUE_TITLE_MAX = 120              # broker.issue_prs.ISSUE_PR_TITLE_MAX
MAX_REQUEST = 16 * 1024
from diaktoros.wire import ANSWERS_MARKER, ANSWERS_MARKERS, finding_statuses  # noqa: E402,F401 - copied into the sandbox with this client
_SHA = re.compile(r'[0-9a-f]{40}\Z')
_SEGMENT = re.compile(r'[A-Za-z0-9_.-]{1,128}\Z')
_CONTROL_FILES = {'.gitmodules', '.gitattributes'}
_CONTROL_PATHS = {'codeowners', 'docs/codeowners'}


class ManifestError(ValueError):
    """A push the broker would refuse; nothing was sent."""


def _repo_path(argument: str, work: str) -> str:
    """The repository-relative path for a file named on the command line."""
    raw = os.path.normpath(argument if os.path.isabs(argument) else os.path.join(work, argument))
    relative = os.path.relpath(raw, work)
    if relative == '.' or relative.startswith('..'):
        raise ManifestError(f'{argument}: not a file under {work}')
    path = relative.replace(os.sep, '/')
    if (len(path) > 512 or any(not _SEGMENT.fullmatch(part) or part in ('.', '..')
                               or part.lower() == '.git' for part in path.split('/'))):
        raise ManifestError(f'{path}: unsafe path (each segment must be 1-128 of A-Z a-z 0-9 _ . -)')
    parts = path.lower().split('/')
    if parts[0] == '.github' or _CONTROL_FILES.intersection(parts) or path.lower() in _CONTROL_PATHS:
        raise ManifestError(f'{path}: repository control file (.github/, .gitmodules, '
                            '.gitattributes, CODEOWNERS) — the broker refuses it')
    return path


def _content(root: str, path: str, limit: int) -> tuple[bytes, str] | None:
    """A regular file's bytes and Git mode under ``root``, or None when it does not exist.

    Never through a symlink anywhere along its path; a file over ``limit`` is refused."""
    current = root
    for part in path.split('/'):
        current = os.path.join(current, part)
        try:
            info = os.lstat(current)
        except FileNotFoundError:
            return None
        if stat.S_ISLNK(info.st_mode):
            raise ManifestError(f'{path}: a symlink is on the path — a push writes regular files only')
    if not stat.S_ISREG(info.st_mode):
        raise ManifestError(f'{path}: not a regular file')
    if info.st_size > limit:
        raise ManifestError(f'{path}: {info.st_size} bytes — too large to publish (at most {limit})')
    with open(current, 'rb') as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ManifestError(f'{path}: larger than {limit} bytes')
    return data, ('100755' if info.st_mode & stat.S_IXUSR else '100644')


def _lines(path: str, data: bytes) -> list[str]:
    if b'\0' in data:
        raise ManifestError(f'{path}: a binary file can only be published whole, at most '
                            f'{MAX_FILE} bytes')
    try:
        return data.decode('utf-8').splitlines(keepends=True)
    except UnicodeDecodeError:
        raise ManifestError(f'{path}: not UTF-8 text — it can only be published whole, at most '
                            f'{MAX_FILE} bytes') from None


def build_patch(paths: list[str], work: str, export: str) -> bytes:
    """A unified diff (Git's format) of each path in ``work`` against ``export``: an edit, a new
    file, or — a path gone from ``work`` — a deletion. Text files only."""
    import difflib
    out = []
    for path in paths:
        old = _content(export, path, MAX_DIFF_SOURCE)
        new = _content(work, path, MAX_DIFF_SOURCE)
        if old is None and new is None:
            raise ManifestError(f'{path}: no such file in {work} or in the head it came from')
        if old is not None and new is not None and old[0] == new[0]:
            continue                       # unchanged: nothing to say about it
        before = _lines(path, old[0]) if old is not None else []
        after = _lines(path, new[0]) if new is not None else []
        header = f'diff --git a/{path} b/{path}\n'
        if old is None:
            header += f'new file mode {new[1]}\n'
        elif new is None:
            header += f'deleted file mode {old[1]}\n'
        out.append(header)
        for line in difflib.unified_diff(before, after,
                                         '/dev/null' if old is None else f'a/{path}',
                                         '/dev/null' if new is None else f'b/{path}'):
            out.append(line if line.endswith('\n') else line + '\n\\ No newline at end of file\n')
    if not out:
        raise ManifestError('nothing changed: every named file matches the head')
    return ''.join(out).encode('utf-8')


def turn_head(turn_file: str | None = None) -> str:
    turn_file = turn_file or TURN_FILE
    try:
        head = json.loads(Path(turn_file).read_text()).get('head')
    except (OSError, ValueError, AttributeError):
        head = None
    if not isinstance(head, str) or not _SHA.fullmatch(head):
        raise ManifestError(f'this turn\'s head is unavailable ({turn_file}); '
                            'use --manifest-file with base_head set to the head you were given')
    return head


def build_manifest(files: list[str], message: str, *, work: str | None = None,
                   turn_file: str | None = None, export: str | None = None) -> dict:
    """The push manifest for ``files`` under ``work``, or ``ManifestError`` naming the limit.

    Whole files when every one exists and fits the whole-file limits (the original shape);
    otherwise a unified diff against the export of the same head (#64), which carries large
    files, deletions and up to MAX_PATCH_PATHS paths."""
    work, export = work or WORK, export or EXPORT
    if not isinstance(message, str) or not message.strip() or '\x00' in message:
        raise ManifestError('the commit message must be non-empty text')
    if len(message.encode('utf-8')) > MAX_MESSAGE:
        raise ManifestError(f'the commit message is {len(message.encode("utf-8"))} bytes — '
                            f'at most {MAX_MESSAGE}')
    if not 1 <= len(files) <= MAX_PATCH_PATHS:
        raise ManifestError(f'{len(files)} files — a push carries 1 to {MAX_PATCH_PATHS}')
    paths, seen = [], set()
    for argument in files:
        path = _repo_path(argument, work)
        if path in seen:
            raise ManifestError(f'{path}: named twice')
        seen.add(path)
        paths.append(path)
    for path in seen:
        parts = path.split('/')
        if any('/'.join(parts[:n]) in seen for n in range(1, len(parts))):
            raise ManifestError(f'{path}: both a file and a directory in this push')
    whole, total = [], 0
    for path in paths:
        found = _content(work, path, MAX_DIFF_SOURCE)
        if found is None or len(found[0]) > MAX_FILE:
            whole = None
            break
        total += len(found[0])
        whole.append((path, found[0]))
    if whole is not None and len(whole) <= MAX_FILES and total <= MAX_CONTENT:
        return {'base_head': turn_head(turn_file), 'message': message,
                'files': [{'path': path, 'content_b64': base64.b64encode(data).decode('ascii'),
                           'sha256': hashlib.sha256(data).hexdigest()} for path, data in whole]}
    patch = build_patch(paths, work, export)
    if len(patch) > MAX_PATCH:
        raise ManifestError(f'the change is a {len(patch)}-byte diff — at most {MAX_PATCH}; '
                            'publish a smaller change')
    return {'base_head': turn_head(turn_file), 'message': message,
            'patch_b64': base64.b64encode(patch).decode('ascii'),
            'sha256': hashlib.sha256(patch).hexdigest()}


def manifest_paths(manifest: dict) -> list[str]:
    """The paths a built manifest publishes, for a dry run's summary."""
    if 'files' in manifest:
        return [entry['path'] for entry in manifest['files']]
    import re as _re
    text = base64.b64decode(manifest['patch_b64']).decode('utf-8')
    return _re.findall(r'^diff --git a/(\S+) b/', text, _re.M)


def read_answers(path: str) -> str:
    """The answers text from ``path``, or ``ManifestError`` naming the limit (nothing sent)."""
    with open(path, 'rb') as stream:
        raw = stream.read(MAX_ANSWERS + 1)
    if len(raw) > MAX_ANSWERS:
        raise ManifestError(f'the answers are over {MAX_ANSWERS} bytes — shorten them '
                            '(one line per finding: fixed at file:line, or why not)')
    text = raw.decode('utf-8')
    if not text.strip() or '\x00' in text:
        raise ManifestError('the answers must be non-empty text')
    if any(marker in text for marker in ANSWERS_MARKERS):
        raise ManifestError('the answers may not contain the host\'s answers marker')
    frame = json.dumps({'operation': 'request_review', 'verdict': '', 'body': text},
                       separators=(',', ':')).encode()
    if len(frame) > MAX_REQUEST:
        raise ManifestError(f'the answers encode to {len(frame)} bytes on the wire (non-ASCII '
                            f'text is escaped) — at most {MAX_REQUEST}; shorten them')
    return text


def call(operation: str, *, verdict: str = '', body: str = '', manifest=None,
         labels: list | None = None, socket_path: str | None = None,
         repro: list | None = None, ask: str = '', findings: dict | None = None,
         kind: str = '', must: list | None = None) -> dict:
    if operation == 'push':
        payload = {'operation': 'push', 'manifest': manifest}
    elif operation == 'triage':
        payload = {'operation': 'triage', 'labels': list(labels or []), 'body': body}
    elif operation == 'open_pr':
        payload = {'operation': 'open_pr', 'manifest': manifest, 'title': verdict, 'body': body}
        if repro:
            payload['repro'] = list(repro)
    elif operation == 'issue_comment':
        payload = {'operation': 'issue_comment', 'body': body}
        if ask:
            payload['kind'] = ask
    elif operation == 'note':
        payload = {'operation': 'note', 'body': body}     # #2789: kept on the host, never posted
    elif operation == 'file_issue':
        payload = {'operation': 'file_issue', 'title': verdict, 'body': body,
                   'labels': list(labels or [])}
    elif operation in ('review', 'request_review', 'ruling'):
        payload = {'operation': operation, 'verdict': verdict, 'body': body}
        if findings is not None and operation == 'request_review':
            payload['findings'] = findings     # #2795: the fixer's status of each finding
        if operation == 'ruling' and kind:
            payload['kind'] = kind             # #2793: a REJECT's kind and next-round list
        if operation == 'ruling' and must:
            payload['must'] = list(must)
    else:
        raise ValueError('unsupported operation')
    frame = json.dumps(payload, separators=(',', ':')).encode() + b'\n'
    if len(frame) > MAX_FRAME:
        raise ValueError('request too large')
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.settimeout(WRITE_TIMEOUT)
        conn.connect(socket_path or SOCKET)
        conn.sendall(frame)
        response = bytearray()
        while b'\n' not in response and len(response) < 16384:
            chunk = conn.recv(4096)
            if not chunk:
                raise ValueError('broker disconnected')
            response.extend(chunk)
    line, _, extra = response.partition(b'\n')
    if extra:
        raise ValueError('invalid broker response')
    result = json.loads(line)
    if not isinstance(result, dict) or type(result.get('ok')) is not bool:
        raise ValueError('invalid broker response')
    return result


def _push(parser: argparse.ArgumentParser, args: argparse.Namespace):
    if args.body_file or args.verdict:
        parser.error('push takes --files with --message/--message-file, or --manifest-file')
    if args.manifest_file:
        if args.files or args.message is not None or args.message_file or args.dry_run:
            parser.error('--manifest-file cannot be combined with --files, --message or --dry-run')
        path = Path(args.manifest_file)
        if path.stat().st_size > MAX_FRAME:
            parser.error('manifest too large')
        manifest = json.loads(path.read_text())
        return lambda: call('push', manifest=manifest)
    if not args.files or (args.message is None) == (not args.message_file):
        parser.error('push requires --files <path>... and exactly one of --message or '
                     '--message-file (or a hand-built --manifest-file)')
    try:
        if args.message_file:
            raw = Path(args.message_file).read_bytes()
            if len(raw) > 4 * MAX_MESSAGE:
                raise ManifestError(f'the commit message is over {MAX_MESSAGE} bytes')
            message = raw.decode('utf-8').rstrip('\n')
        else:
            message = args.message
        manifest = build_manifest(args.files, message)
    except (ManifestError, OSError, UnicodeError) as exc:
        parser.error(f'push refused before sending (your one write is unspent): {exc}')
    if args.dry_run:
        summary = {'ok': True, 'dry_run': True, 'base_head': manifest['base_head'],
                   'message': manifest['message'],
                   'as': 'diff' if 'patch_b64' in manifest else 'whole files',
                   'files': manifest_paths(manifest)}
        return lambda: summary
    return lambda: call('push', manifest=manifest)


def _parser() -> argparse.ArgumentParser:
    """The sandbox command line: one operation and its options; ``main`` checks which combine."""
    parser = argparse.ArgumentParser()
    parser.add_argument('operation', choices=('review', 'request_review', 'push', 'ruling',
                                              'triage', 'open_pr', 'issue_comment',
                                              'file_issue', 'note'))
    parser.add_argument('--verdict', default='')
    parser.add_argument('--body-file')
    parser.add_argument('--manifest-file')
    parser.add_argument('--files', nargs='+', default=[],
                        help='push/open_pr: every file you changed, added or deleted under /work '
                             '(sent whole when small, else as a diff against the head)')
    parser.add_argument('--message', help='push: the commit message (at most 240 bytes)')
    parser.add_argument('--message-file', help='push: a file holding the commit message')
    parser.add_argument('--dry-run', action='store_true',
                        help='push: build and check the manifest, send nothing')
    parser.add_argument('--answers-file',
                        help=f'request_review: your answers to the findings (at most {MAX_ANSWERS} '
                             'bytes), posted once on the PR by the host as the fixer')
    parser.add_argument('--dispute', action='store_true',
                        help='request_review, with --answers-file and no push: every finding is '
                             'not a defect (cite commands run and output); no re-review is asked')
    parser.add_argument('--decline', choices=DECLINE_KINDS,
                        help='request_review, on a CI-fix turn, with --answers-file and no push: '
                             'no push of this PR fixes the failure (size-limit: only a file over '
                             'its size limit, or a function over one you cannot split without '
                             'changing what it does, fails; not-this-pr: a flaky job, an outage, a '
                             'workflow problem); on a conflict turn, needs-a-person: a file '
                             'you cannot resolve honestly. Posted once; the turn ends, never '
                             'retried')
    parser.add_argument('--findings',
                        help='request_review, with --answers-file: your status of each finding '
                             'you answer, e.g. "F1=fixed,F2=not-fixed,F3=disputed" (each id a '
                             'finding open at this head), listed by the host on your answers '
                             'comment')
    parser.add_argument('--title', help='open_pr: the PR title; file_issue: the issue title '
                                        '(one line)')
    parser.add_argument('--repro', nargs='+', default=[],
                        help='open_pr: the unittest ids of your reproduction test(s), e.g. '
                             'tests.test_x.Case.test_y; the host runs them on the original head '
                             '(they must fail) and on your fix (they must pass)')
    parser.add_argument('--label', action='append', default=[],
                        help='triage/file_issue: one label from the list in your instructions '
                             '(repeatable); file_issue needs a type label (not P0, P1, …) '
                             'among them when the list holds one')
    parser.add_argument('--ask', choices=('question', 'plan'),
                        help='issue_comment: post the body as your one question or your plan and '
                             'hand the issue back; a maintainer\'s reply (or /loop approve for a '
                             'plan) starts a fresh turn')
    parser.add_argument('--kind', choices=RULING_KINDS,
                        help='ruling, REJECT only (required there): unfinished (the goal and '
                             'the findings are agreed and the work is incomplete) or '
                             'disagreement (the sides disagree about the work itself)')
    parser.add_argument('--must', action='append', default=[],
                        help=f'ruling, REJECT --kind unfinished only (1 to {MUST_MAX}): one thing '
                             'the next round must do, citing the finding (repeatable)')
    parser.add_argument('--comment-file',
                        help=f'triage: one short comment ({TRIAGE_COMMENT_MAX} characters at '
                             'most), only when the loop allows one')
    return parser


def _open_pr(parser, args):
    """``open_pr``'s checks, the manifest built and the description read before anything is sent;
    returns the call to make (``--dry-run``: the summary instead)."""
    if args.manifest_file or args.verdict or args.label or args.comment_file:
        parser.error('open_pr takes --files, --message/--message-file, --title and --body-file')
    if not args.title or not args.body_file:
        parser.error('open_pr requires --title and --body-file (the PR description)')
    if not args.files or (args.message is None) == (not args.message_file):
        parser.error('open_pr requires --files <path>... and exactly one of --message or '
                     '--message-file')
    try:
        message = (Path(args.message_file).read_text().rstrip('\n') if args.message_file
                   else args.message)
        manifest = build_manifest(args.files, message)
        description = Path(args.body_file).read_text()
    except (ManifestError, OSError, UnicodeError) as exc:
        parser.error(f'open_pr refused before sending (your write is unspent): {exc}')
    if args.dry_run:
        summary = {'ok': True, 'dry_run': True, 'base_head': manifest['base_head'],
                   'title': args.title, 'repro': args.repro,
                   'as': 'diff' if 'patch_b64' in manifest else 'whole files',
                   'files': manifest_paths(manifest)}
        return lambda: summary
    return lambda: call('open_pr', manifest=manifest, verdict=args.title, body=description,
                        repro=args.repro)


def _file_issue(parser, args):
    """``file_issue``'s checks: one-line title and a bounded body, refused before sending."""
    if (args.files or args.message is not None or args.message_file or args.dry_run
            or args.verdict or args.manifest_file or args.comment_file
            or not args.title or not args.body_file):
        parser.error('file_issue takes --title, --body-file and optional --label (repeatable)')
    title = args.title.strip()
    body = Path(args.body_file).read_text()
    if not title or len(title) > ISSUE_TITLE_MAX or any(ord(ch) < 32 for ch in title):
        parser.error(f'file_issue refused before sending: the title must be one line of 1-'
                     f'{ISSUE_TITLE_MAX} characters')
    if not body.strip() or len(body.encode()) > FILED_ISSUE_BODY_MAX:
        parser.error(f'file_issue refused before sending: the body must be non-empty and at '
                     f'most {FILED_ISSUE_BODY_MAX} bytes')
    return lambda: call('file_issue', verdict=title, body=body, labels=args.label)


def _note(parser, args):
    """``note``'s checks (#2789): one bounded, non-empty text file, read before sending."""
    if (args.files or args.message is not None or args.message_file or args.dry_run
            or args.verdict or args.manifest_file or not args.body_file):
        parser.error('note takes only --body-file')
    with open(args.body_file, 'rb') as stream:
        raw = stream.read(MAX_NOTE + 1)
    try:
        body = raw.decode('utf-8')
    except UnicodeError:
        body = ''
    if len(raw) > MAX_NOTE or not body.strip() or '\x00' in body:
        parser.error(f'note refused before sending: it must be non-empty text of at most '
                     f'{MAX_NOTE} bytes')
    return lambda: call('note', body=body)


def _ruling_terms(parser, args) -> None:
    """Refuse ``--kind``/``--must`` where the broker would (#2793), before anything is sent."""
    if (args.kind or args.must) and args.operation != 'ruling':
        parser.error('--kind and --must are ruling options')
    if args.operation != 'ruling':
        return
    if args.verdict != 'REJECT' and (args.kind or args.must):
        parser.error('only a REJECT takes --kind and --must (your ruling is unspent)')
    if args.verdict == 'REJECT' and not args.kind:
        parser.error('a REJECT needs --kind unfinished or --kind disagreement (your ruling is '
                     'unspent)')
    if args.kind == 'disagreement' and args.must:
        parser.error('a disagreement takes no --must (your ruling is unspent)')
    if args.kind == 'unfinished' and not 1 <= len(args.must) <= MUST_MAX:
        parser.error(f'an unfinished REJECT needs 1 to {MUST_MAX} --must items (your ruling is '
                     'unspent)')
    # #2935: what the broker would refuse in an item, refused here too, measured as it measures
    # (whitespace collapsed).
    if any(not item.strip() for item in args.must):
        parser.error('a --must item is empty (your ruling is unspent)')
    if any(len(' '.join(item.split())) > MUST_ITEM_MAX for item in args.must):
        parser.error(f'each --must item is at most {MUST_ITEM_MAX} characters; keep its reason '
                     'in the body (your ruling is unspent)')


def _request_review(parser, args):
    """``request_review``'s checks: the answers read (and bounded) before anything is sent."""
    if (args.files or args.message is not None or args.message_file or args.dry_run
            or args.verdict or args.body_file or args.manifest_file):
        parser.error('request_review takes only --answers-file')
    body = ''
    if args.answers_file:
        try:
            body = read_answers(args.answers_file)
        except (ManifestError, OSError, UnicodeError) as exc:
            parser.error(f'request_review refused before sending (your request is unspent): {exc}')
    extra = ({'verdict': 'DISPUTE'} if args.dispute else
             {'verdict': f'DECLINE:{args.decline}'} if args.decline else {})
    if args.findings is not None:
        try:
            extra['findings'] = finding_statuses(args.findings)
        except ValueError as exc:
            parser.error(f'request_review refused before sending (your request is unspent): '
                         f'--findings: {exc}')
    return lambda: call('request_review', body=body, **extra)


def _answers_options(parser, args) -> None:
    """The options that ride on request_review's answers, each refused anywhere else."""
    if args.answers_file and args.operation != 'request_review':
        parser.error('--answers-file is a request_review option')
    if args.dispute and (args.operation != 'request_review' or not args.answers_file):
        parser.error('--dispute is a request_review option and needs --answers-file')
    if args.decline and (args.operation != 'request_review' or not args.answers_file
                         or args.dispute):
        parser.error('--decline is a request_review option, needs --answers-file, and is not a '
                     '--dispute')
    if args.findings is not None and (args.operation != 'request_review'
                                      or not args.answers_file or args.decline):
        parser.error('--findings is a request_review option, needs --answers-file, and is not '
                     'a --decline')


def main() -> None:
    parser = _parser()
    args = parser.parse_args()
    _answers_options(parser, args)
    _ruling_terms(parser, args)
    if args.comment_file and args.operation != 'triage':
        parser.error('--comment-file is a triage option')
    if args.label and args.operation not in ('triage', 'file_issue'):
        parser.error('--label is a triage or file_issue option')
    if args.title is not None and args.operation not in ('open_pr', 'file_issue'):
        parser.error('--title is an open_pr or file_issue option')
    if args.repro and args.operation != 'open_pr':
        parser.error('--repro is an open_pr option')
    if args.operation == 'open_pr':
        operation = _open_pr(parser, args)
    elif args.operation == 'file_issue':
        operation = _file_issue(parser, args)
    elif args.operation == 'issue_comment':
        if (args.files or args.message is not None or args.message_file or args.dry_run
                or args.verdict or args.manifest_file or not args.body_file):
            parser.error('issue_comment takes only --body-file (and optionally --ask)')
        body = Path(args.body_file).read_text()
        operation = lambda: call('issue_comment', body=body, ask=args.ask or '')  # noqa: E731
    elif args.operation == 'triage':
        if (args.files or args.message is not None or args.message_file or args.dry_run
                or args.verdict or args.body_file or args.manifest_file):
            parser.error('triage takes only --label (repeatable) and --comment-file')
        comment = ''
        if args.comment_file:
            comment = Path(args.comment_file).read_text().strip()
            if len(comment) > TRIAGE_COMMENT_MAX:
                parser.error(f'triage refused before sending (your write is unspent): the '
                             f'comment is over {TRIAGE_COMMENT_MAX} characters')

        def operation():
            return call('triage', labels=args.label, body=comment)
    elif args.operation == 'push':
        operation = _push(parser, args)
    elif args.operation == 'request_review':
        operation = _request_review(parser, args)
    elif args.operation == 'note':
        operation = _note(parser, args)
    else:
        if args.files or args.message is not None or args.message_file or args.dry_run:
            parser.error('--files, --message, --message-file and --dry-run are push options')
        if args.operation == 'ruling' and (args.verdict not in ('ACCEPT', 'REJECT', 'RESPEC')
                                           or not args.body_file or args.manifest_file):
            parser.error('ruling requires --verdict ACCEPT|REJECT|RESPEC and --body-file')
        if args.manifest_file or (args.operation == 'review' and not args.body_file):
            parser.error('invalid review arguments')
        if args.operation == 'review' and args.verdict not in ('APPROVE', 'REQUEST_CHANGES'):
            parser.error('review requires --verdict APPROVE|REQUEST_CHANGES (COMMENT is not a verdict)')
        body = Path(args.body_file).read_text() if args.body_file else ''
        if len(body.encode()) > 12 * 1024:
            parser.error('body too large')
        if args.operation in ('review', 'ruling') and not body.strip():   # the broker refuses
            op = args.operation                                         # both (#2983, #2988)
            parser.error(f'a {op} needs a body, and this one is blank (your {op} is unspent)')

        def operation():
            return call(args.operation, verdict=args.verdict, body=body,
                        kind=args.kind or '', must=args.must)
    try:
        result = operation()
    except TimeoutError:
        result = {'ok': False, 'error': 'broker response timed out: write outcome unknown; do not retry or report success'}
    print(json.dumps(result))
    if not result['ok']:
        raise SystemExit(1)


if __name__ == '__main__':
    main()
