"""Create a loop's GitHub Apps from manifests (#1163 M4): one browser click per App, no form to
fill in, no key or secret ever copied by hand.

GitHub's App-manifest flow: the operator's browser POSTs a manifest (name, permissions, events,
webhook URL, the URL to come back to) to ``github.com/settings/apps/new``; after the operator's
"Create GitHub App" click, GitHub sends the browser back with a one-time ``code`` (valid one hour);
the host exchanges it (``POST /app-manifests/{code}/conversions``, no credential) for the App's id,
slug, private key and webhook secret.

The browser comes back to a server on ``127.0.0.1`` that this module runs for one App at a time:
it answers only requests addressed to that exact host and port (a DNS-rebinding page cannot reach
it), only ``/`` (the page that posts the manifest) and ``/callback``, and accepts a code only with
the random ``state`` it issued. A browser on another machine cannot reach it, so the code can be
pasted instead (``--no-browser`` writes the one-click page to a file). Private keys are written ``0600``, never over an existing file,
never printed. A session file without secrets records the Apps already made, so a rerun resumes.
"""
from __future__ import annotations

import hmac
import html
import json
import os
import re
import secrets
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from .config import APP_ROUTE_PREFIX
from .util import write_all

GITHUB = "https://github.com"
ROLES = ("reader", "reviewer", "fixer", "adjudicator")
WAIT_S = 600                    # how long one App's browser round trip may take
SESSION = "apps-wizard.json"

# Each identity's repository permissions and events, as the live trial proved them (#1163,
# docs/accounts.md). Metadata read is always granted. Only the reader's webhook can be active: it
# is the App whose webhook delivers the loop's events (ingress app-webhook, reader_hook_active),
# and it is the hook admin. It gets Issues: write because it files the issues a shadow review or
# a ruling found (shadow.file_issues, adjudicator_file_issues; #1623): the broker still decides
# every write, and a loop can turn either on after its Apps exist.
PERMISSIONS = {
    "reader": {"contents": "read", "pull_requests": "read", "checks": "read", "statuses": "read",
               "issues": "write", "repository_hooks": "write", "administration": "write"},
    "reviewer": {"contents": "read", "pull_requests": "write", "issues": "write",
                 "checks": "write"},
    "fixer": {"contents": "write", "pull_requests": "write", "issues": "write"},
    "adjudicator": {"pull_requests": "write"},
}
EVENTS = {"reader": ["pull_request", "pull_request_review", "issues"]}


class WizardError(Exception):
    """The wizard stopped; the message says why and how to resume."""


def slug_of(name: str) -> str:
    """The slug GitHub gives an App named ``name`` (lowercase, runs of anything else to one ``-``)."""
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")


def app_name(prefix: str, role: str) -> str:
    name = f"{prefix}-{role}"
    if len(name) > 34:                     # GitHub's App-name limit
        raise WizardError(f"{name!r} is longer than GitHub allows for an App name (34): use a "
                          "shorter --prefix")
    return name


def reader_hook_active(loop: dict | None) -> bool:
    """Whether the reader App's webhook is made active (#1623): only when it delivers the loop's
    events, so for a new loop (no ``--loop``: ``create-apps`` sets it up for App ingress) or a
    loop on ``ingress: app-webhook``. A loop on repo hooks has no App route, so an active
    webhook there would post every event to a dead URL."""
    from . import config
    return loop is None or config.app_ingress(loop)


def manifest(prefix: str, role: str, host: str, redirect: str, homepage: str,
             hook_active: bool = True) -> dict:
    """The manifest for one role's App; ``hook_active`` is ``reader_hook_active``'s answer and
    only the reader's webhook follows it (every other App's stays inactive)."""
    name = app_name(prefix, role)
    body = {"name": name, "url": homepage, "redirect_url": redirect, "public": False,
            "default_permissions": {"metadata": "read", **PERMISSIONS[role]},
            "default_events": EVENTS.get(role, [])}
    if role == "reader":
        # The route the reader's webhook delivers to (config.app_route: dk-app-<slug>; the prefix
        # is config's one spelling, #2296). Its secret is GitHub's here; `hermes dk app-webhook
        # --set` replaces it with the route's.
        route = APP_ROUTE_PREFIX + slug_of(name)
        body["hook_attributes"] = {"url": f"{host.rstrip('/')}/webhooks/{route}",
                                   "active": bool(hook_active)}
    else:
        body["hook_attributes"] = {"url": f"{host.rstrip('/')}/webhooks/none", "active": False}
    return body


def new_app_url(owner: str, org: bool, state: str) -> str:
    base = (f"{GITHUB}/organizations/{urllib.parse.quote(owner)}/settings/apps/new" if org
            else f"{GITHUB}/settings/apps/new")
    return f"{base}?state={urllib.parse.quote(state)}"


def form_page(action: str, body: dict) -> bytes:
    """The page that posts the manifest to GitHub (one click, or by itself with JavaScript)."""
    value = html.escape(json.dumps(body), quote=True)
    return (f"""<!doctype html><meta charset="utf-8"><title>Create {html.escape(body['name'])}</title>
<form id="f" method="post" action="{html.escape(action, quote=True)}">
<input type="hidden" name="manifest" value="{value}">
<p>Create the GitHub App <b>{html.escape(body['name'])}</b> for Diaktoros.</p>
<button type="submit">Continue to GitHub</button></form>
<script>document.getElementById("f").submit()</script>""").encode()


def convert(code: str, post=None) -> dict:
    """Exchange a manifest ``code`` for the App: ``id``, ``slug``, ``pem``, ``webhook_secret``…"""
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", code or ""):
        raise WizardError("that is not a manifest code (GitHub's redirect carries ?code=…)")
    if post is None:
        import urllib.request
        from .config.host_guards import guard_network

        def post(url):
            req = urllib.request.Request(url, data=b"", method="POST", headers={
                "Accept": "application/vnd.github+json", "User-Agent": "diaktoros"})
            guard_network(req.full_url)
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode() or "null")
    try:
        data = post(f"https://api.github.com/app-manifests/{code}/conversions")
    except Exception as exc:
        raise WizardError(f"GitHub did not convert the code ({type(exc).__name__}: {exc}); a code "
                          "is single-use and expires after an hour: rerun to make it again") from None
    if not (isinstance(data, dict) and type(data.get("id")) is int and data.get("slug")
            and str(data.get("pem") or "").startswith("-----BEGIN")):
        raise WizardError("GitHub's answer did not carry the App's id, slug and key")
    return data


def write_key(key_dir: Path, slug: str, pem: str) -> Path:
    """The App's private key, 0600, never over an existing file (it is the App's only copy)."""
    key_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(key_dir, 0o700)
    path = key_dir / f"{slug}.pem"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        write_all(fd, pem.encode(), f"short write to the App key {path}")
    finally:
        os.close(fd)
    return path


def write_page(key_dir: Path, name: str, page: bytes) -> Path:
    """The --no-browser manifest page (it carries the state, so 0600 like the keys)."""
    key_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = key_dir / f"{name}-manifest.html"
    path.unlink(missing_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as out:
        out.write(page)
    return path


def run_key(owner: str, org: bool, prefix: str, host: str) -> str:
    """What identifies one run's Apps in the session: a rerun resumes only the same run, never
    another loop's Apps made into the same key directory."""
    return json.dumps([owner.lower(), bool(org), prefix, host.rstrip("/")])


def load_session(key_dir: Path) -> dict:
    try:
        data = json.loads((key_dir / SESSION).read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_session(key_dir: Path, session: dict) -> None:
    """What was made, per run (``run_key``), without a key or secret: a rerun skips these."""
    from .util import atomic_write
    key_dir.mkdir(parents=True, exist_ok=True)
    atomic_write(key_dir / SESSION, json.dumps(session, indent=2, sort_keys=True))


class _Round:
    """One App's browser round trip on 127.0.0.1: the manifest page, then the callback."""

    def __init__(self, action: str, body_for, state: str):
        self.action, self.body_for, self.state = action, body_for, state
        self.code: str | None = None
        self.error = ""
        self.done = threading.Event()
        round_ = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):        # nothing about the request reaches stdout
                pass

            def _send(self, status: int, body: bytes, kind: str = "text/html; charset=utf-8"):
                self.send_response(status)
                self.send_header("Content-Type", kind)
                self.send_header("Cache-Control", "no-store")
                self.send_header("Referrer-Policy", "no-referrer")
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):                     # noqa: N802 - http.server's name
                host = self.headers.get("Host", "")
                if host != f"127.0.0.1:{self.server.server_port}":
                    return self._send(403, b"wrong host")        # a rebinding page, or a proxy
                url = urllib.parse.urlsplit(self.path)
                if url.path == "/":
                    return self._send(200, form_page(round_.action, round_.body_for(
                        f"http://127.0.0.1:{self.server.server_port}/callback")))
                if url.path == "/callback":
                    query = urllib.parse.parse_qs(url.query)
                    state = (query.get("state") or [""])[0]
                    if not hmac.compare_digest(state.encode(), round_.state.encode()):
                        return self._send(403, b"state does not match: this callback is not ours")
                    if round_.done.is_set():
                        return self._send(409, b"already received")
                    round_.code = (query.get("code") or [""])[0]
                    round_.done.set()
                    return self._send(200, b"<p>Done: return to the terminal.</p>")
                return self._send(404, b"not found")

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_port

    def run(self, timeout: float) -> str | None:
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        try:
            self.done.wait(timeout)
        finally:
            self.server.shutdown()
            self.server.server_close()
        return self.code


def code_from(text: str, state: str) -> str:
    """The code from a pasted redirect URL, once its state is this App's."""
    text = text.strip()
    # Only the whole address: its state proves the code came back from this App's page.
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(text).query)
    if not (query.get("state") or [""])[0]:
        raise WizardError("paste the whole address GitHub sent you to (it carries ?code= and "
                          "&state=), not the code alone")
    if not hmac.compare_digest(((query.get("state") or [""])[0]).encode(), state.encode()):
        raise WizardError("that URL's state is not this App's: paste the URL GitHub sent you "
                          "back to for this App")
    return (query.get("code") or [""])[0]


def refuse_unrecorded_key(key_dir: Path, prefix: str, role: str) -> None:
    """Checked before the click: a key this run did not record (a lost session, or a run stopped
    between the key and the session) is never overwritten, and an App made now would have nowhere
    to put its key."""
    key_path = key_dir / f"{slug_of(app_name(prefix, role))}.pem"
    if key_path.exists():
        raise WizardError(f"{key_path} already exists, but this run has no record of making "
                          f"{app_name(prefix, role)}: if it is that App's key, map it by hand "
                          "(its App id is on the App's settings page); otherwise move it "
                          "aside and rerun")


def create(*, owner: str, org: bool, prefix: str, roles, host: str, key_dir: Path,
           browser: bool = True, emit=print, ask=input, open_url=None, post=None,
           wait_s: float = WAIT_S, hook_active: bool = True) -> dict:
    """Make each role's App (skipping ones the session already has); role -> made App record.
    ``hook_active`` is whether the reader's webhook is made active (``reader_hook_active``)."""
    for role in roles:                     # every name checked before any browser opens
        if role not in ROLES:
            raise WizardError(f"unknown role {role!r}: choose from {', '.join(ROLES)}")
        app_name(prefix, role)
    session = load_session(key_dir)
    runs = session.get("runs") if isinstance(session.get("runs"), dict) else {}
    this = run_key(owner, org, prefix, host)
    made = dict((runs.get(this) or {}).get("apps") or {})
    homepage = "https://github.com/coe0718/diaktoros"
    for role in roles:
        if role in made:
            emit(f"  {role}: {made[role]['slug']} (made earlier, key {made[role]['key_file']})")
            if role == "reader":
                emit_resumed_hook(made[role], hook_active, emit)
            continue
        refuse_unrecorded_key(key_dir, prefix, role)
        state = secrets.token_urlsafe(32)
        action = new_app_url(owner, org, state)
        if browser:
            round_ = _Round(action, lambda redirect, r=role: manifest(prefix, r, host, redirect,
                                                                     homepage, hook_active),
                            state)
            start = f"http://127.0.0.1:{round_.port}/"
            emit(f"  {role}: opening {start} — click 'Create GitHub App' on GitHub")
            if open_url is None:
                import webbrowser
                open_url = webbrowser.open
            open_url(start)
            code = round_.run(wait_s)
            if not code:
                raise WizardError(f"no answer from GitHub for the {role} App within "
                                  f"{int(wait_s)}s: rerun to try again (made Apps are kept)")
        else:
            # GitHub takes a manifest only as a form POST, so the one-click page goes to a file
            # any browser can open; GitHub then sends it to the homepage with ?code=&state=.
            page = write_page(key_dir, app_name(prefix, role),
                              form_page(action, manifest(prefix, role, host, homepage, homepage,
                                                         hook_active)))
            emit(f"  {role}: open {page} in a browser (copy it to that machine if needed), click "
                 f"'Create GitHub App', then paste the address GitHub sends you to")
            code = code_from(ask(f"  {role} redirect URL or code: "), state)
            page.unlink(missing_ok=True)
        app = convert(code, post=post)
        try:
            key = write_key(key_dir, str(app["slug"]), str(app["pem"]))
        except FileExistsError as exc:
            # GitHub gave another slug than the name's, and that file is already there: the key
            # is lost with this process, so say which App needs a new one.
            raise WizardError(f"{exc.filename} already exists, so App {app['slug']} (id "
                              f"{app['id']}) was made without a saved key: generate a new private "
                              "key on its settings page") from exc
        made[role] = {"slug": app["slug"], "id": app["id"], "login": f"{app['slug']}[bot]",
                      "key_file": str(key), "made_at": int(time.time())}
        if role == "reader":
            # What its manifest asked for, so a rerun reports the App it resumes, not the one this
            # run would have made (#1623): GitHub reads hook_attributes only at creation.
            made[role]["hook_active"] = bool(hook_active)
        runs[this] = {"apps": made, "owner": owner, "org": org, "prefix": prefix, "host": host}
        session["runs"] = runs
        save_session(key_dir, session)
        emit(f"  {role}: made {app['slug']} (App {app['id']}), key {key} (mode 600)")
    return made


def reader_hook_made_active(rec: dict) -> bool | None:
    """Whether the reader App this record describes was made with an active webhook: True or
    False as its manifest asked (``create`` records it), None when the record does not say (a
    session written before #1623). It is the state at creation: the operator can change it in the
    App's settings later, and nothing here reads it back from GitHub."""
    value = rec.get("hook_active")
    return value if isinstance(value, bool) else None


def emit_resumed_hook(rec: dict, hook_active: bool, emit) -> None:
    """Say when the reader a rerun resumes was made with another webhook state than this run asks
    for, or with none recorded (#1623): GitHub reads ``hook_attributes`` only at creation, so the
    resumed App keeps its own, and ``next_steps`` weighs that one against this run's (#2762)."""
    was = reader_hook_made_active(rec)
    settings = f"{GITHUB}/settings/apps/{rec['slug']}"
    if was is None:
        emit(f"  reader: {rec['slug']} was made before its webhook state was recorded: check "
             f"Active in {settings}")
    elif was != bool(hook_active):
        emit(f"  reader: {rec['slug']} was made with its webhook "
             f"{'active' if was else 'inactive'}, and a rerun does not change it: set it "
             f"{'Active' if hook_active else 'inactive'} in {settings} if this loop needs that")


def next_steps(made: dict, owner: str, org: bool, loop_id: str | None,
               hook_active: bool | None = None) -> list[str]:
    """What the operator runs next: install each App, then map the identities. The App ingress
    steps weigh the reader App as it was made (``reader_hook_made_active``), which a resumed run
    may have made with another state than this run asks for, against ``hook_active``: the state
    the loop needs (``reader_hook_active``; None when the caller does not say, and the made state
    is then taken to be the loop's). See ``_reader_ingress_steps``."""
    steps = ["install each App on the repository (only that one): " +
             " · ".join(f"{GITHUB}/apps/{rec['slug']}/installations/new" for rec in made.values())]
    reader = made.get("reader")
    if loop_id:
        for role, rec in made.items():
            seat = "read" if role == "reader" else role
            steps.append(f"hermes dk identity --loop {loop_id} --seat {seat} --app "
                         f"\"{rec['login']}={rec['id']}:{rec['key_file']}\"")
        if reader:
            steps += _reader_ingress_steps(reader, loop_id, hook_active)
        if "reviewer" in made:
            # The ruleset admin is the reader App this run made (Administration: write), else
            # whoever administers the repo: never the reviewer, which has no such permission.
            admin = reader["login"] if reader else "<admin-login>"
            steps.append(f"hermes dk protect --loop {loop_id} --admin-token \"{admin}\"")
    else:
        apps = " ".join(f"--app \"{rec['login']}={rec['id']}:{rec['key_file']}\""
                        for rec in made.values())
        # App ingress needs the reader's webhook Active: say so when it was not made that way.
        first = (f", after making sure the reader's webhook is Active in {GITHUB}/settings/apps/"
                 f"{reader['slug']}" if reader and reader_hook_made_active(reader) is not True
                 else "")
        steps.append(f"hermes dk setup --repo OWNER/REPO {apps}   (or `init`, with --ingress "
                     f"app-webhook --ingress-app <reader login>{first})")
    return steps


def _reader_ingress_steps(reader: dict, loop_id: str, wanted: bool | None) -> list[str]:
    """``next_steps``' App ingress steps for a loop's reader App (#1623, #2762). Made inactive:
    no switch (it first needs the webhook set Active), and the line says why the loop needs it
    or not. Made active (or unrecorded) on a loop that needs it: the switch, after a check when
    unrecorded. Made active (or unrecorded) on a repo-hooks loop (``wanted`` False): a choice,
    keep repo hooks and set it inactive, or switch and keep it Active; the switch follows that
    second choice, never right after the advice to set it inactive."""
    made = reader_hook_made_active(reader)
    settings = f"{GITHUB}/settings/apps/{reader['slug']}"
    switch = [f"hermes dk set --loop {loop_id} --ingress app-webhook --ingress-app "
              f"\"{reader['login']}\"", f"hermes dk app-webhook --loop {loop_id} --set"]
    if made is False and wanted:
        return [f"the reader's webhook was made inactive, but this loop is on App ingress: it "
                f"delivers nothing until you set it Active in {settings}; move this loop's "
                "ingress to this App only after that"]
    if made is False:
        return [f"the reader's webhook was made inactive (this loop's events come through repo "
                f"hooks); to move to App ingress later, first set it Active in {settings}"]
    if wanted is False:
        state, keep = (("was made active", "leave it Active") if made else
                       ("may be active (this App's record does not say)", "set it Active there"))
        return [f"the reader's webhook {state}, but this loop's events come through repo hooks. "
                f"Either keep repo hooks: set the webhook inactive in {settings} and skip the "
                f"next two steps. Or move this loop to App ingress: {keep} and run the next two "
                "steps"] + switch
    if made is None:
        return [f"check that the reader's webhook is Active in {settings} (this App's record "
                "does not say): the next two steps deliver nothing while it is inactive"] + switch
    return switch
