// diaktoros: the Hermes Desktop half (#369, #630, #371). A Diaktoros page, a status-bar summary,
// a drawer showing what would move one PR, and the installation's own preflight — all fed by
// this plugin's own backend (dashboard/plugin_api.py) through ctx.rest. Reads never mutate state.
// Writes require confirmation: Retry re-arms an eligible run; Pause/Resume changes webhook
// delivery only; one-shot escalation and cancel require an independent host preview and opaque
// confirmation (a cancel's confirmation binds the exact runs its preview listed).
// Issue dependencies (#1301) are listed from their own GitHub-reading read (never polled), with
// who waived each removed one, and are declared or waived through that same preview and
// confirmation. The drawer shows its issue's rows from that cached read and never starts one.
// Set up (#2967) is the first-run wizard's guide: it reads the steps and builds a command to run
// in a terminal, takes no token and runs no step. A Hermes profile the first step lacks can be made
// there (#3372): the host runs Hermes's own commands, after a confirmation that lists them.
// Re-review and drain are refused here: the core binds the confirmed head and queue, but the page's
// controls for them are not wired yet.
// Plain ESM, loaded uncompiled: jsx() calls, not JSX syntax, and only the three specifiers the
// loader allows. Theme variables only, never a hardcoded color.
import {
  Badge,
  Button,
  ConfirmDialog,
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
  Input,
  PALETTE_AREA,
  ROUTES_AREA,
  SIDEBAR_NAV_AREA,
  STATUSBAR_AREAS,
  StatusDot,
  host,
  queryClient,
  useQuery
} from '@hermes/plugin-sdk'
import { useEffect, useRef, useState } from 'react'
import { jsx, jsxs } from 'react/jsx-runtime'

const ID = 'diaktoros'
const PATH = '/diaktoros'
const SINCE = ['24h', '7d', '30d']
const SEATS = ['reviewer', 'fixer', 'issue_fixer', 'triage', 'adjudicator']
// The six seats a confirmed cancel may name (one_shot_action.CANCEL_SEATS, #1148).
const CANCEL_SEATS = ['reviewer', 'fixer', 'adjudicator', 'triage', 'issue_fixer', 'shadow']
// desktop_api.action_perform_view's detail for a stale or refused confirmation: no write happened.
const ACTION_STALE = 'Action confirmation is stale or unavailable; preview again.'
// Where the chip remembers each loop's last announced "needs you" count, keyed by loop id, so a
// rise in any loop toasts once and the first read after a reload only records the baseline.
const NEEDS_YOU_PREFIX = 'needsYou:'
// The health view is the slow one (it stats profiles, the cron store and the venvs), so it is
// read once and kept, not polled like the run views.
const HEALTH_STALE_MS = 600000
// The dependency list reads GitHub once per prerequisite (#1301): read on selection and on an
// explicit Refresh, kept five minutes, never polled and never socket-invalidated.
const DEPS_STALE_MS = 300000
// The confirmed one-shot actions that name a second issue: pr is the issue that waits, on the
// issue it waits on.
const DEPS_ACTIONS = ['depends', 'waive']

// Set in register(), cleared on dispose: components reach the backend through them.
let rest = null
let storage = null
let disposeRegistration = null
// What a socket hint refreshes (#3036). The hint does not say what changed, and while a worker
// runs one comes every 5 s. The views a run changes follow every hint, and so does loop
// discovery: a hint may be a removed or broken loop, and controls must not act on the old read.
// Settings and hooks change rarely: a hint refreshes them at once, then at most once per
// HINT_GAP_MS, with a hint inside that gap answered when it ends, never dropped. Stats has its
// minute poll and Refresh. Loops and settings also poll, for a client with no socket.
// Never the client focus handoff or the doctor sweep (token/GitHub diagnostics).
const HINT_QUERIES = ['now', 'overview', 'pr', 'records', 'loops']
const GAPPED_QUERIES = ['settings', 'hooks']
const HINT_GAP_MS = 30000
// The status chip reports the loop it highlights and the page must open that loop, but the SDK
// hands a route's render no location. Both halves live in this one file and share the app's query
// cache, so the chip writes the loop here and the page observes it: the handoff works when the
// page mounts afterwards and when it is already open, and it stays inside the SDK surface.
const FOCUS_KEY = [ID, 'focus']

function useFocus() {
  // Client-side only: nothing to fetch, the chip writes it. Observed so an open page follows.
  return useQuery({ queryKey: FOCUS_KEY, queryFn: () => ({ loop: '' }), staleTime: Infinity,
    refetchOnMount: false, refetchOnWindowFocus: false })
}

function call(path, options) {
  if (!rest) return Promise.reject(new Error('plugin not loaded'))
  return rest(path, options)
}

function useLoops() {
  return useQuery({ queryKey: [ID, 'loops'], queryFn: async () => {
    const data = await call('/loops')
    // ``refused`` (#3085) is the host's account of a refusal, "" when none; an older host omits
    // it, and an unreadable loop, which has no repository to refuse, never carries one.
    if (!Array.isArray(data?.loops) || data.loops.some(loop => !loop || typeof loop.id !== 'string' || !loop.id ||
      (loop.unreadable !== undefined && typeof loop.unreadable !== 'boolean') ||
      (loop.refused !== undefined && typeof loop.refused !== 'string') ||
      (loop.unreadable && loop.refused))) throw invalidResponse('loops')
    return data
  }, staleTime: 60000, refetchInterval: 60000 })
}

function useNow(loop) {
  return useQuery({
    queryKey: [ID, 'now', loop || ''],
    queryFn: () => readView('/now?loop=' + encodeURIComponent(loop), 'now'),
    enabled: !!loop,
    staleTime: 30000,
    refetchInterval: 30000
  })
}

// One read for every configured loop: the chip and the cross-loop block both answer "what is
// waiting on me" from it, so a chip never fetches once per loop.
function useOverview() {
  return useQuery({
    queryKey: [ID, 'overview'],
    queryFn: () => readView('/overview', 'overview'),
    staleTime: 30000,
    refetchInterval: 30000
  })
}

// Reject malformed successful responses rather than manufacturing a verified zero.
function invalidResponse(kind) {
  const error = new Error('Invalid ' + kind + ' response')
  error.code = 'INVALID_RESPONSE'
  return error
}

function safeError(error) {
  return error?.code === 'INVALID_RESPONSE'
    ? 'Backend response could not be verified. Retry the read.'
    : 'Backend read failed. Check the connection and retry.'
}

async function readView(path, kind) {
  const data = await call(path)
  const object = value => value && typeof value === 'object' && !Array.isArray(value)
  const count = value => Number.isSafeInteger(value) && value >= 0
  const counts = value => object(value) && Object.values(value).every(count)
  const text = value => typeof value === 'string' && value.length > 0
  const nonnegative = value => typeof value === 'number' && Number.isFinite(value) && value >= 0
  const durationStats = value => value == null || (object(value) &&
    nonnegative(value.median) && nonnegative(value.max) && Object.values(value).every(nonnegative))
  const pacing = value => value == null || (object(value) &&
    (value.seats === undefined || (object(value.seats) && Object.values(value.seats).every(entry =>
      object(entry) && count(entry.turns) && count(entry.tokens) &&
      ['turns_cap', 'tokens_cap'].every(key => entry[key] == null || count(entry[key]))))) &&
    (value.holds === undefined || (Array.isArray(value.holds) && value.holds.every(hold =>
      object(hold) && text(hold.provider) && text(hold.profile) && nonnegative(hold.until) && typeof hold.reason === 'string'))))
  // The backend's retry verdict for one row (#371): whether a click would re-arm it, the head a
  // retry would target, and — when it would not — the host's own bounded reason. The page draws
  // the button from this and decides nothing itself.
  // An issue seat's run has no commit (#1696): its target is the issue, and the identity the
  // backend binds its confirmation to is one plain word, never a SHA-shaped claim.
  const sha = value => typeof value === 'string' && /^[0-9a-f]{7,40}$/.test(value)
  const word = value => typeof value === 'string' && /^[a-z]{1,16}$/.test(value)
  const retry = value => value === undefined || (object(value) &&
    typeof value.eligible === 'boolean' && typeof value.reason === 'string' &&
    [undefined, 'head', 'issue'].includes(value.target) &&
    (value.target === 'issue'
      ? (value.eligible ? word(value.head) : (value.head === '' || word(value.head)))
      : (value.eligible ? sha(value.head) : (value.head === '' || sha(value.head)))))
  // A withheld recorded head arrives as '' (the backend never echoes a malformed one): admitted,
  // and read as unknown, so one bad ledger row cannot blank the whole list. Any other head is a
  // short SHA or an issue seat's word (#2475), never free text painted verbatim.
  const run = value => object(value) && count(value.pr) && value.pr > 0 &&
    text(value.seat) && (value.head === '' || sha(value.head) || value.head === 'issue') && text(value.state) &&
    ['pending', 'claimed', 'launching', 'running', 'waiting', 'uncertain', 'failed',
      'cancelled'].includes(value.state) &&
    typeof value.why === 'string' && retry(value.retry)
  const turn = value => object(value) && count(value.turns) && count(value.retried) &&
    counts(value.states) && durationStats(value.ran) && durationStats(value.waited)
  // One loop of the /overview read: its identity, whether its ledger could be read at all, and —
  // only then — its counts. Unavailable or failed must carry no counts, so a missing ledger can
  // never be read as a verified zero.
  // A loop whose config file did not load (#701) has no repo and no ledger: it is named with
  // ``unreadable`` true and a reason, and can never be available or carry counts.
  const loop = value => object(value) && text(value.id) &&
    (value.unreadable === undefined || typeof value.unreadable === 'boolean') &&
    (value.unreadable === true ? value.repo === '' && typeof value.reason === 'string' &&
      value.available === false && value.error === true : text(value.repo)) &&
    typeof value.available === 'boolean' && typeof value.error === 'boolean' &&
    counts(value.counts) && count(value.needs_you) &&
    (value.available && !value.error
      ? true
      : Object.keys(value.counts).length === 0 && value.needs_you === 0)
  if (!object(data)) throw invalidResponse(kind)
  if (kind === 'now') {
    if (typeof data.available !== 'boolean' || !Array.isArray(data.runs) || !data.runs.every(run) ||
      !counts(data.counts) || !pacing(data.pacing)) throw invalidResponse(kind)
    // A ledger that could not be read must come back empty, never with manufactured counts.
    if (!data.available && (data.runs.length || Object.keys(data.counts).length)) throw invalidResponse(kind)
  } else if (kind === 'overview') {
    if (!Array.isArray(data.loops) || !data.loops.every(loop) || !nonnegative(data.read_at)) throw invalidResponse(kind)
  } else if (data.turns !== null && (!object(data.turns) || !Object.values(data.turns).every(turn))) throw invalidResponse(kind)
  return data
}

// The page's one write (#371): POST /retry {loop, pr, seat, head}. The head is what the operator
// confirmed — not a claim about the run. The backend re-reads the ledger and refuses a confirmation
// whose head has moved, so a stale click can never re-arm a different run.
function postRetry(payload) {
  return call('/retry', { method: 'POST', body: payload })
}

// The Desktop transport rejects across IPC with "<status>: <json body>"; anything else (a dead
// gateway, a shape nobody promised) becomes a safe category. The raw message is never rendered.
function retryFailure(error) {
  const message = typeof error?.message === 'string' ? error.message : ''
  const match = /(?:^|\s)(\d{3}):\s*(\{[\s\S]*\})\s*$/.exec(message)
  if (!match) return { status: 0, detail: '' }
  let detail = ''
  try {
    const body = JSON.parse(match[2])
    if (body && typeof body.detail === 'string') detail = body.detail.slice(0, 400)
  } catch {
    detail = ''
  }
  return { status: Number(match[1]), detail }
}

// The answer line's heading: "refused" only for the host's own refusal (#3037), which is one of
// the statuses ``desktop_api`` answers a refused retry with, carrying its reason.
const RETRY_REFUSALS = [400, 403, 404, 409]
const RETRY_HEADINGS = { pending: 'Re-arming…', rearmed: 'Re-armed', refused: 'Retry refused',
  unknown: 'Retry outcome unknown' }

// A successful answer must carry the host's own line and the state it read back. Anything less is
// not a verified write and is never shown as one.
function verifiedRetry(data) {
  const object = value => value && typeof value === 'object' && !Array.isArray(value)
  return object(data) && typeof data.answer === 'string' && data.answer.length > 0 &&
    typeof data.head === 'string' && Array.isArray(data.rearmed) && data.rearmed.length > 0 &&
    Array.isArray(data.runs) &&
    data.runs.every(run => object(run) && typeof run.seat === 'string' &&
      typeof run.state === 'string')
}


// Query cache timestamps are the last successful fetch, not the latest failed attempt.
function viewState(q, empty, maxAge = 120000) {
  const hasData = q.data !== undefined && q.data !== null
  if (!hasData) return q.isError ? 'unavailable' : 'loading'
  if (q.isError || !q.dataUpdatedAt || Date.now() - q.dataUpdatedAt >= maxAge) return 'stale'
  return empty ? 'verified-empty' : 'verified'
}

// Shared local freshness metadata, never a query-cache/backend write. Weak keys let
// removed cache data be collected; each age keeps only its latest timestamp. Cache
// events anchor elapsed time even if neither page, chip nor palette has rendered.
// Imperative reads need no timers; mounted components own one cancellable wake-up.
let freshness = new WeakMap()

function freshRead(q, maxAge) {
  if (q.data == null || !q.dataUpdatedAt) return null
  let ages = freshness.get(q.data)
  if (!ages) { ages = new Map(); freshness.set(q.data, ages) }
  let read = ages.get(maxAge)
  if (!read || read.updatedAt !== q.dataUpdatedAt) {
    const remaining = Math.max(0, Math.min(maxAge, q.dataUpdatedAt + maxAge - Date.now()))
    read = { updatedAt: q.dataUpdatedAt, deadline: performance.now() + remaining, expired: remaining === 0 }
    ages.set(maxAge, read)
  }
  // A forward wall jump is also sticky; neither a later backwards jump nor a
  // fetch/error/observer notification can make the same successful read current.
  if (performance.now() >= read.deadline || Date.now() - q.dataUpdatedAt >= maxAge) read.expired = true
  return read
}

function trackedViewState(q, empty, maxAge = 120000) {
  return freshRead(q, maxAge)?.expired ? 'stale' : viewState(q, empty, maxAge)
}

function observeFreshness(query) {
  if (query.queryKey[0] !== ID) return
  const kind = query.queryKey[1]
  if (kind === 'now' || kind === 'overview' || kind === 'hooks') freshRead(query.state, 60000)
  else if (kind === 'loops' || kind === 'stats' || kind === 'settings') freshRead(query.state, 120000)
  else if (kind === 'deps') freshRead(query.state, DEPS_STALE_MS)
}

function useViewState(q, empty, maxAge = 120000) {
  const [, wake] = useState(0)
  const read = freshRead(q, maxAge)
  useEffect(() => {
    if (!read || read.expired) return
    const timer = setTimeout(() => {
      // This callback owns only this read, never its replacement. Even an already
      // queued old callback cannot mark a newer timestamp expired.
      read.expired = true
      wake(n => n + 1)
    }, Math.max(0, read.deadline - performance.now()))
    return () => clearTimeout(timer)
  }, [read])
  return trackedViewState(q, empty, maxAge)
}

function lastGood(q) {
  return q.dataUpdatedAt ? new Date(q.dataUpdatedAt).toLocaleString() : 'time unavailable'
}

// A verified read is one quiet line: no box, no button and no in-flight flicker, so background
// refreshes cannot move the page. Only a read that failed or went stale gets the bordered
// disclosure and a Retry control; a first load has nothing to retry yet.
function QueryStatus({ query, state, label, noLedger = false }) {
  const trouble = query.isError || state === 'stale' || state === 'unavailable'
  if (!trouble) {
    return jsxs('div', {
      role: 'status',
      className: 'flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1 text-xs text-(--ui-text-tertiary)',
      children: [
        jsx(Badge, { size: 'xs', variant: 'muted', children: state }),
        jsx('span', { className: 'min-w-0', children: label + (state === 'loading' ? ': loading…' : ': backend read succeeded.') }),
        query.data != null ? jsx('span', { className: 'min-w-0', children: 'Last good read: ' + lastGood(query) }) : null,
        noLedger ? jsx('div', { className: 'basis-full text-(--ui-text-secondary)', children: typeof noLedger === 'string' ? noLedger : 'No run ledger available in the last successful backend read. Seat-turn counts are unavailable, not zero.' }) : null
      ]
    })
  }
  return jsxs('div', {
    role: query.isError ? 'alert' : 'status',
    className: 'flex flex-wrap items-center gap-2 rounded-md border border-(--ui-stroke-secondary) p-4',
    children: [
      jsx(Badge, { size: 'xs', variant: 'warn', children: state }),
      jsxs('div', {
        className: 'min-w-0 flex-1 text-xs text-(--ui-text-secondary)',
        children: [
          label + (state === 'unavailable' ? ': no verified data available.' : state === 'stale' ? ': showing last good data, not current status.' : ': backend read succeeded.'),
          // ``noLedger`` is the missing-ledger disclosure; a caller may pass its own sentence, else
          // it reads as the seat-turns default. Either way it is a disclosure, never a zero.
          noLedger ? jsx('div', { className: 'mt-1', children: typeof noLedger === 'string' ? noLedger : 'No run ledger available in the last successful backend read. Seat-turn counts are unavailable, not zero.' }) : null,
          query.data != null ? jsx('div', { className: 'mt-1 text-(--ui-text-tertiary)', children: 'Last good read: ' + lastGood(query) + (query.isFetching ? ' · refreshing…' : '') }) : null,
          query.isError ? jsx('div', { className: 'mt-1 break-words', children: safeError(query.error) }) : null
        ]
      }),
      jsx(Button, { size: 'xs', variant: 'ghost', disabled: query.isFetching, onClick: () => query.refetch(), children: query.isFetching ? 'Reading…' : 'Retry' })
    ]
  })
}

// Validate the additive ledger contract before admitting it to the shared PR cache.
// These are wire vocabulary/copy checks, not gate predicates or retry eligibility.
// The copy and pairings mirror the host's HOLD_COPY, WAITING_FOR_COPY and HOLD_REASONS
// (run_supervisor/views.py, #674): a structured reason and its words must agree.
function validHoldExplanation(value, head7) {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return false
  const copy = {
    external_write_guard: 'Recorded run has external write evidence or an uncertain outcome.',
    run_waiting: 'Recorded run is waiting; the policy-specific reason is not structured yet.',
    ci_wait: 'Recorded run is held for CI at its recorded head; this wait ends at the CI wait limit at the latest, but failed required checks can still hold it after that, with no time limit; a new head queues a fresh run instead.',
    ci_fixer_first_wait: 'Recorded run is held for failed required checks at its recorded head while the fixer takes them first; the fixer goes first for at most the CI wait limit; the failed checks still hold it after that, with no time limit; a new head queues a fresh run instead.',
    ci_failed_wait: 'Recorded run is held for failed required checks at its recorded head, with no time limit; a new head queues a fresh run instead.',
    provider_window: 'Recorded run is held: its provider account is closed (a usage window or an unavailable provider).',
    daily_cap: "Recorded run is held: its seat's daily turn cap or token budget is reached.",
    token_refused: "Recorded run is held: GitHub refused a login's token; it runs once that token is accepted again.",
    run_failed: 'Recorded run failed.',
    run_cancelled: 'Recorded run was cancelled.',
    unknown: 'The ledger does not establish a supported hold explanation.'
  }
  const waitingCopy = {
    host_recheck: 'host recheck', operator_inspection: 'operator inspection', unknown: 'unknown',
    ci_checks_or_new_head: 'CI checks to settle or a new head',
    failed_checks_pass_or_new_head: 'the failed checks to pass or a new head',
    provider_window_reset: 'the provider account to reopen', daily_cap_reset: 'the daily cap to reset',
    token_accepted: 'GitHub to accept the token'
  }
  // reason_code: [waiting_for, automatic_resume, whether a recorded recheck time may be named]
  const pairs = {
    external_write_guard: ['operator_inspection', 'never', false],
    run_waiting: ['host_recheck', 'unknown', true],
    ci_wait: ['ci_checks_or_new_head', 'after_event_or_timeout', true],
    ci_fixer_first_wait: ['failed_checks_pass_or_new_head', 'after_event', true],
    ci_failed_wait: ['failed_checks_pass_or_new_head', 'after_event', true],
    provider_window: ['provider_window_reset', 'after_recorded_time', true],
    daily_cap: ['daily_cap_reset', 'after_recorded_time', true],
    token_refused: ['token_accepted', 'after_event', true],
    run_failed: ['unknown', 'unknown', false],
    run_cancelled: ['unknown', 'unknown', false],
    unknown: ['unknown', 'unknown', false]
  }
  const keys = ['schema', 'reason_code', 'run_id', 'head', 'evidence_source', 'completeness',
    'waiting_for', 'automatic_resume', 'next_eligible_start', 'operator_action', 'text']
  if (Object.keys(value).length !== keys.length || keys.some(key => !Object.hasOwn(value, key)) ||
      !Object.hasOwn(copy, value.reason_code) || value.schema !== 1 ||
      value.evidence_source !== 'run_ledger' || value.completeness !== 'partial' ||
      value.operator_action !== 'inspect' ||
      !(value.run_id === null || (typeof value.run_id === 'string' && /^[0-9a-f]{32}$/.test(value.run_id))) ||
      !(value.head === null && !/^[0-9a-f]{7}$/.test(head7) ||
        typeof value.head === 'string' && /^[0-9a-f]{40}$/.test(value.head) &&
        /^[0-9a-f]{7}$/.test(head7) && value.head.slice(0, 7) === head7) ||
      !(value.next_eligible_start === null || (typeof value.next_eligible_start === 'number' &&
        Number.isFinite(value.next_eligible_start) && value.next_eligible_start >= 0 && value.next_eligible_start <= 253402300799)) ||
      typeof value.text !== 'string' || value.text.length > 600) return false
  const [waiting, resume, timed] = pairs[value.reason_code]
  if (value.waiting_for !== waiting || value.automatic_resume !== resume ||
      (!timed && value.next_eligible_start !== null)) return false
  const stamp = value.next_eligible_start === null ? 'unknown' :
    new Date(value.next_eligible_start * 1000).toISOString().slice(0, 19) + 'Z'
  return value.text === copy[value.reason_code] + ' Ledger only (partial). Waiting for: ' +
    waitingCopy[value.waiting_for] + '. Recorded earliest recheck: ' + stamp + '.'
}

function usePr(loop, pr) {
  return useQuery({
    queryKey: [ID, 'pr', loop, pr],
    queryFn: async () => {
      const data = await call('/pr?pr=' + pr + (loop ? '&loop=' + encodeURIComponent(loop) : ''))
      const object = value => value && typeof value === 'object' && !Array.isArray(value)
      const count = value => Number.isSafeInteger(value) && value >= 0
      const stamp = value => value === null || Number.isFinite(value) && value >= 0
      const head = value => value === '' || typeof value === 'string' && /^[0-9a-f]{7}$/.test(value)
      if (!data || data.loop !== loop || data.pr !== pr || typeof data.repo !== 'string' ||
        typeof data.ledger_available !== 'boolean' || !stamp(data.read_at) || data.read_at === null ||
        !Array.isArray(data.stuck) || data.stuck.length > 100 || data.stuck.some(run =>
        !object(run) || !head(run.head) || typeof run.seat !== 'string' || typeof run.state !== 'string' ||
        typeof run.next !== 'string' || !stamp(run.since) || (run.explanation !== undefined &&
          !validHoldExplanation(run.explanation, run.head))) ||
        !['turns', 'rulings', 'findings', 'decisions'].every(key => Array.isArray(data[key])) ||
        !data.turns.every(row => object(row) && head(row.head) && typeof row.seat === 'string' &&
          typeof row.state === 'string' && stamp(row.created) && stamp(row.updated)) ||
        !data.rulings.every(row => object(row) && head(row.head) && typeof row.verdict === 'string' && stamp(row.created)) ||
        !object(data.verdicts) || !Object.values(data.verdicts).every(count) ||
        !['turns_total', 'rulings_total'].every(key => count(data[key])) ||
        // A maintainer's review grant (issue 2607): absent from an older host, null when none.
        !(data.grant === undefined || data.grant === null || (object(data.grant) &&
          ['by', 'author'].every(key => typeof data.grant[key] === 'string' &&
            /^(?:[A-Za-z0-9][A-Za-z0-9-]{0,38}(?:\[bot\])?)?$/.test(data.grant[key])) &&
          head(data.grant.head) && typeof data.grant.at === 'string' &&
          /^(?:\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z)?$/.test(data.grant.at))) ||
        // The issue this number speaks for (#1301): absent when the ledger could not say.
        !(data.issue === undefined || data.issue === null || (Number.isSafeInteger(data.issue) && data.issue > 0)) ||
        (!data.ledger_available && data.issue !== undefined) ||
        (!data.ledger_available && (data.stuck.length || data.turns.length || data.rulings.length ||
          data.turns_total || data.rulings_total || Object.keys(data.verdicts).length))) throw invalidResponse('pr')
      return data
    },
    enabled: !!pr,
    staleTime: 15000
  })
}

function useHealth(loop) {
  return useQuery({
    queryKey: [ID, 'health', loop, 'probe'],
    queryFn: async () => {
      const path = '/health?loop=' + encodeURIComponent(loop)
      // Validate each endpoint against its own contract. Never turn an unprobed answer
      // into a successful probe, or accept another loop's local checks.
      const validate = (data, offline) => {
      const object = value => value && typeof value === 'object' && !Array.isArray(value)
      if (!object(data) || data.loop !== loop || typeof data.repo !== 'string' ||
          data.offline !== offline || !Number.isFinite(data.read_at) || data.read_at < 0 ||
          !Array.isArray(data.checks) || !object(data.counts) ||
          !data.checks.every(check => object(check) && typeof check.name === 'string' &&
            ['verified', 'skipped', 'mismatch', 'absent', 'unknown'].includes(check.status) &&
            typeof check.detail === 'string' && typeof check.fix === 'string' &&
            typeof check.paused === 'boolean') ||
          !Object.values(data.counts).every(count => Number.isSafeInteger(count) && count >= 0)) throw invalidResponse('health')
      const counts = {}
      for (const check of data.checks) counts[check.status] = (counts[check.status] || 0) + 1
      if (Object.keys(data.counts).length !== Object.keys(counts).length ||
          Object.keys(counts).some(status => counts[status] !== data.counts[status])) throw invalidResponse('health')
      return data
      }
      let probed
      try {
        probed = await call(path + '&probe=1')
      } catch (error) {
        const { status } = retryFailure(error)
        // One bounded fallback, not a retry. Selection/auth refusals other than the
        // local-only probe guard remain errors; never render transport error text.
        if (status !== 0 && status !== 403 && status !== 503) throw error
        const offline = validate(await call(path), true)
        // A 503 names no origin: the host maps every unexpected error in the whole probed read to
        // it (a local read, or a network probe that raised), and a proxy can answer 503 too. So
        // it is disclosed as what it is, not as GitHub nor as local state (#1150, #2393 F1).
        return { ...offline, probeFailure: status === 403 ? 'caller' : status === 503 ? 'http503' : 'unreachable' }
      }
      return { ...validate(probed, false), probeFailure: null }
    },
    enabled: !!loop,
    // A full doctor read is automatic on page entry, not on each local poll/socket hint.
    // Share fresh reads for ten minutes; failures remain explicit/manual, never a retry storm.
    retry: false,
    retryOnMount: false,
    refetchOnReconnect: false,
    refetchOnWindowFocus: false,
    refetchInterval: false,
    staleTime: HEALTH_STALE_MS
  })
}

function duration(seconds) {
  if (seconds === null || seconds === undefined) return '—'
  if (seconds < 90) return Math.round(seconds) + ' s'
  if (seconds < 5400) return (seconds / 60).toFixed(1) + ' min'
  if (seconds < 172800) return (seconds / 3600).toFixed(1) + ' h'
  return (seconds / 86400).toFixed(1) + ' d'
}

function ago(seconds) {
  if (!seconds) return '—'
  const delta = Date.now() / 1000 - seconds
  if (delta < 90) return Math.max(0, Math.round(delta)) + ' s ago'
  if (delta < 5400) return Math.round(delta / 60) + ' min ago'
  if (delta < 172800) return Math.round(delta / 3600) + ' h ago'
  return Math.round(delta / 86400) + ' d ago'
}

function clock(seconds) {
  return seconds ? new Date(seconds * 1000).toLocaleString() : '—'
}

/** One seat's day: turns and tokens against their caps, as the loop counts them. */
function seatLine(seat, entry) {
  const cap = entry.turns_cap ? entry.turns_cap : 'no cap'
  const parts = [entry.turns + '/' + cap + ' today']
  if (entry.tokens || entry.tokens_cap) {
    parts.push((entry.tokens || 0).toLocaleString() + ' tokens')
  }
  return seat.replace('_', '-') + ' ' + parts.join(' · ')
}

/** The live usage-window state. A run's own held line is a snapshot from the moment it was
 *  held — it can name a reset that has already passed — so this is the answer that expires
 *  with the window, and it comes from the same read hermes dk status prints. */
function Pacing({ pacing }) {
  if (!pacing) return null
  const seats = Object.keys(pacing.seats || {})
  const holds = pacing.holds || []
  if (!seats.length && !holds.length) return null
  return jsxs('div', {
    className: 'flex flex-col gap-1',
    children: [
      holds.map(hold =>
        jsx('div', {
          className: 'text-xs text-(--ui-text-secondary)',
          children: 'held: ' + hold.provider + ' as profile ' + hold.profile +
            ' until ' + clock(hold.until) + ' (' + hold.reason + ')'
        }, hold.provider + hold.profile + hold.until)),
      seats.length
        ? jsx(Muted, { text: seats.map(seat => seatLine(seat, pacing.seats[seat])).join(' · ') })
        : null
    ]
  })
}

function summary(counts) {
  const parts = []
  if (counts.pending) parts.push(counts.pending + ' pending')
  if (counts.waiting) parts.push(counts.waiting + ' retry-waiting')
  if (counts.running) parts.push(counts.running + ' running')
  if (counts.held) parts.push(counts.held + ' held')
  if (counts.uncertain) parts.push(counts.uncertain + ' need you')
  // A fixer run the push policy cancelled waits for an operator: listed, never "idle" (#371).
  if (counts.cancelled) parts.push(counts.cancelled + ' cancelled')
  if (counts.failed) parts.push(counts.failed + ' failed')
  return parts.length ? parts.join(' · ') : 'idle'
}

/** doctor's own status vocabulary, as a badge and a dot. */
const CHECK_TONE = { verified: 'success', mismatch: 'destructive', absent: 'warn' }
const CHECK_DOT = { verified: 'good', mismatch: 'bad', absent: 'warn' }

function CheckRow({ check }) {
  return jsxs('div', {
    className: 'flex items-start gap-2 border-b border-(--ui-stroke-secondary) py-1.5 last:border-b-0',
    children: [
      jsx(StatusDot, { tone: CHECK_DOT[check.status] || 'muted', className: 'mt-1.5' }),
      jsxs('div', {
        className: 'flex min-w-0 flex-1 flex-col gap-0.5',
        children: [
          jsxs('div', {
            className: 'flex items-center gap-2',
            children: [
              jsx('span', { className: 'font-medium', children: check.name }),
              jsx(Badge, { size: 'xs', variant: CHECK_TONE[check.status] || 'muted', children: check.status })
            ]
          }),
          jsx('div', { className: 'text-xs text-(--ui-text-tertiary) break-words', children: check.detail }),
          check.fix
            ? jsx('div', { className: 'text-xs text-(--ui-text-quaternary) break-words', children: 'fix: ' + check.fix })
            : null
        ]
      })
    ]
  })
}

// ``children`` says what a failed read means when nothing is known about the answer (a transport
// failure). An INVALID_RESPONSE is different: the backend did answer and validation refused the
// answer, so saying it "did not answer" would be false. Only the error's code is read, never its
// message, so nothing the backend sent reaches the page.
function ErrorLine({ error, children }) {
  const rejected = error?.code === 'INVALID_RESPONSE'
  return jsxs('div', {
    className: 'text-xs text-(--ui-text-tertiary)',
    children: [error ? safeError(error) + ' — ' : '',
      rejected ? 'the loop backend answered, but the response was rejected by validation' : children]
  })
}

function Card({ value, label }) {
  return jsxs('div', {
    className: 'rounded-md border border-(--ui-stroke-secondary) px-3 py-2',
    children: [
      jsx('div', { className: 'text-lg font-medium text-(--ui-accent)', children: value }),
      jsx('div', { className: 'text-xs text-(--ui-text-tertiary)', children: label })
    ]
  })
}

function Table({ head, rows }) {
  const cell = (tag, text, i) =>
    jsx(tag, {
      className: (i === 0 ? 'text-left' : 'text-right') + ' px-2 py-1 whitespace-nowrap',
      children: text
    }, i)
  return jsx('div', {
    className: 'overflow-x-auto rounded-md border border-(--ui-stroke-secondary)',
    children: jsxs('table', {
      className: 'w-full text-xs',
      children: [
        jsx('thead', {
          className: 'text-(--ui-text-tertiary)',
          children: jsx('tr', { children: head.map((h, i) => cell('th', h, i)) })
        }),
        jsx('tbody', {
          children: rows.map((row, r) => jsx('tr', { children: row.map((c, i) => cell('td', c, i)) }, r))
        })
      ]
    })
  })
}

function Section({ title, children }) {
  return jsxs('section', {
    className: 'flex flex-col gap-2',
    children: [jsx('h2', { className: 'text-sm font-medium', children: title }), children]
  })
}

function Muted({ text }) {
  return jsx('div', { className: 'text-xs text-(--ui-text-tertiary)', children: text })
}

/** One live run: the row opens the drawer that answers "why is this not moving", and a run the
 *  backend says retry would re-arm carries the page's one write control (issue 371). The page decides
 *  nothing about eligibility itself: the verdict, the target head and the reason a row has no
 *  button all come from the backend, and the reason is shown on hover rather than invented. */
function RunRow({ run, onOpen, onRetry, retryBlocked = false }) {
  const retry = run.retry
  const canRetry = !!(retry && retry.eligible)
  return jsxs('div', {
    className:
      'flex flex-wrap items-center gap-x-2 gap-y-1 border-b border-(--ui-stroke-secondary) px-2 py-1.5 ' +
      'last:border-b-0',
    children: [
      jsxs('button', {
        type: 'button',
        className:
          'flex min-w-0 flex-1 flex-wrap items-center gap-x-3 gap-y-1 text-left text-xs ' +
          'hover:text-(--ui-accent)',
        onClick: () => onOpen(run.pr),
        children: [
          jsx('span', { className: 'w-14 shrink-0 font-mono text-(--ui-accent)', children: '#' + run.pr }),
          jsx('span', { className: 'w-20 shrink-0 text-(--ui-text-tertiary)', children: run.seat }),
          jsx('span', { className: 'w-16 shrink-0 font-mono text-(--ui-text-quaternary)', children: run.head || 'unknown' }),
          jsx('span', {
            title: retry && !canRetry && retry.reason ? retry.reason : undefined,
            children: jsx(Badge, { size: 'xs', variant: 'muted', children: run.state })
          }),
          jsx('span', { className: 'min-w-0 basis-full break-words text-(--ui-text-tertiary) sm:basis-auto sm:flex-1 sm:truncate', children: run.why })
        ]
      }),
      canRetry
        ? jsx(Button, {
            size: 'xs',
            variant: 'ghost',
            title: 'Re-arm this run — you will be asked to confirm',
            disabled: retryBlocked,
            onClick: () => onRetry(run),
            children: 'Retry'
          })
        : null
    ]
  })
}

/** The drawer: the host's own line for what moves each stuck run on this PR, what the ledger
 *  recorded about it, and — honestly — what this view cannot see. */
function Drawer({ loop, pr, onClose }) {
  const q = usePr(loop, pr)
  const d = q.data
  const state = useViewState(q, false, 60000)
  const stuck = (d && d.stuck) || []
  const turns = (d && d.turns) || []
  const rulings = (d && d.rulings) || []
  // The lists hold the newest rows only; the totals say how many the ledger has.
  const turnsTotal = (d && d.turns_total) || 0
  const rulingsTotal = (d && d.rulings_total) || 0
  const verdicts = (d && d.verdicts) || {}
  const counts = Object.keys(verdicts)
    .sort()
    .map(name => verdicts[name] + ' ' + name)
    .join(' · ')

  const findings = (d && d.findings) || []
  const openFindings = findings.filter(item => item.open)
  const decisions = ((d && d.decisions) || []).slice().reverse()
  // Shadow reviews (#218): a second model's would-be verdicts at heads the reviewer reviewed.
  // Recorded for comparison and never posted; nothing in the loop acts on them.
  const shadows = (d && Array.isArray(d.shadows) && d.shadows) || []
  const shadowsBlock = shadows.map((item, i) =>
    jsxs('div', {
      className: 'flex flex-col gap-0.5 border-b border-(--ui-stroke-secondary) py-1.5 last:border-b-0',
      children: [
        jsxs('div', {
          className: 'flex flex-wrap items-center gap-2',
          children: [
            jsx('span', { className: 'font-mono text-(--ui-text-quaternary)', children: item.head || 'unknown' }),
            jsx('span', { className: 'text-xs text-(--ui-text-secondary)', children: item.model }),
            jsx(Badge, { size: 'xs', variant: 'muted', children: 'would have ' + item.verdict }),
            jsx(Badge, {
              size: 'xs',
              variant: item.agrees === false ? 'warn' : 'muted',
              children: item.real == null
                ? 'no real verdict yet'
                : 'reviewer ' + item.real + (item.agrees ? ' · agrees' : ' · disagrees')
            })
          ]
        }),
        item.held ? jsx(Muted, { text: 'Approval left to a person: ' + item.held }) : null,
        ...(item.findings || []).map((text, j) =>
          jsx('span', { className: 'text-xs text-(--ui-text-tertiary)', children: text }, j)),
        item.more ? jsx(Muted, { text: '… ' + item.more + ' more' }) : null
      ]
    }, i))

  const findingsBlock = findings.length
    ? jsx('div', {
        className: 'flex flex-col gap-1',
        children: findings
          .slice()
          .sort((a, b) => (b.open ? 1 : 0) - (a.open ? 1 : 0))
          .map(item =>
            jsxs('div', {
              className: 'flex items-start gap-2 border-b border-(--ui-stroke-secondary) py-1.5 last:border-b-0',
              children: [
                jsx('span', { className: 'w-8 shrink-0 font-mono text-(--ui-text-quaternary)', children: item.id }),
                jsx(Badge, {
                  size: 'xs',
                  variant: item.open ? 'warn' : 'muted',
                  children: item.missed && item.open ? 'open (missed)' : item.state
                }),
                jsx('span', {
                  className: 'min-w-0 flex-1 text-xs text-(--ui-text-secondary)',
                  children: item.text + (item.head ? '  · at ' + item.head : '')
                })
              ]
            }, item.id))
      })
    : jsx(Muted, { text: 'The reviewer has raised no numbered findings on this PR.' })

  const decisionsBlock = decisions.length
    ? decisions.map(decision =>
        jsxs('div', {
          className: 'flex items-start gap-2 border-b border-(--ui-stroke-secondary) py-1.5 last:border-b-0',
          children: [
            jsx('span', { className: 'w-40 shrink-0 font-mono text-(--ui-text-quaternary)', children: decision.gate }),
            jsx(Badge, {
              size: 'xs',
              variant: decision.decision === 'accepted' ? 'success' : 'muted',
              children: decision.event + (decision.action ? '/' + decision.action : '')
            }),
            jsxs('span', {
              className: 'min-w-0 flex-1 text-xs text-(--ui-text-secondary)',
              children: [
                decision.decision + ': ' + decision.reason,
                decision.sender ? ' · by ' + decision.sender : ''
              ]
            })
          ]
        }, decision.gate + decision.event + decision.time))
    : jsx(Muted, { text: 'No gate saw an event for this PR — the loop never heard of it.' })

  const why = stuck.length
    ? jsx('div', {
        className: 'flex flex-col gap-2',
        children: stuck.map(run =>
          jsxs('div', {
            className: 'rounded-md border border-(--ui-stroke-secondary) px-3 py-2',
            children: [
              jsxs('div', {
                className: 'flex items-center gap-2 text-xs',
                children: [
                  jsx('span', { className: 'w-20 shrink-0 text-(--ui-text-tertiary)', children: run.seat }),
                  jsx('span', { className: 'w-16 shrink-0 font-mono text-(--ui-text-quaternary)', children: run.head || 'unknown' }),
                  jsx(Badge, { size: 'xs', variant: 'muted', children: run.state }),
                  jsx('span', { className: 'text-(--ui-text-quaternary)', children: ago(run.since) })
                ]
              }),
              jsx('div', { className: 'pt-1 text-xs text-(--ui-text-secondary)', children: run.next }),
              jsx('div', { className: 'pt-2 break-words text-xs text-(--ui-text-tertiary)',
                children: !/^[0-9a-f]{7}$/.test(run.head)
                  ? 'Shared explanation unavailable (recorded head unavailable).'
                  : run.explanation ? run.explanation.text : 'Shared explanation unavailable (older backend).' })
            ]
          }, run.seat + run.head + run.state))
      })
    : jsx(Muted, { text: q.isLoading ? 'Loading…' : d?.ledger_available
      ? 'No run on this PR is waiting on anything.' : 'Run ledger unavailable; waiting runs are unknown, not empty.' })

  return jsx(Dialog, {
    open: true,
    onOpenChange: open => {
      if (!open) onClose()
    },
    children: jsxs(DialogContent, {
      className: 'w-[min(58rem,94vw)] max-w-none',
      bodyClassName: 'max-h-[min(80vh,46rem)] overflow-y-auto',
      children: [
        jsx(DialogHeader, {
          children: jsxs('div', {
            className: 'flex flex-col gap-1',
            children: [
              jsx(DialogTitle, { children: '#' + pr + (d && d.repo ? ' · ' + d.repo : '') }),
              jsx(DialogDescription, {
                children:
                  'What moves it, from this machine’s ledger' +
                  (d && d.cap ? ' · verdict cap ' + d.cap : '') +
                  (d && d.read_at ? ' · read ' + ago(d.read_at) : '')
              })
            ]
          })
        }),
        q.isError && !d
          ? jsx(ErrorLine, { error: q.error, children: 'the loop backend did not answer' })
          : jsxs('div', {
              className: 'flex flex-col gap-5 pt-4',
              children: [
                state === 'stale' ? jsx(QueryStatus, { query: q, state, label: 'PR ledger explanation' }) : null,
                d && !d.ledger_available ? jsx(Muted, { text: 'Run ledger unavailable in the last successful backend read. Run counts, turns and verdicts are unknown, not zero.' }) : null,
                jsx(Pacing, { pacing: d && d.pacing }),
                jsx(Section, { title: 'Why it is not moving', children: why }),
                d ? jsx(DrawerDeps, { loop, pr, d }) : null,
                jsxs(Section, {
                  title: 'Findings (' + openFindings.length + ' open of ' + findings.length + ')',
                  children: findingsBlock
                }),
                shadows.length
                  ? jsxs(Section, {
                      title: 'Shadow reviews (' + shadows.length + ', recorded, never posted)',
                      children: [
                        ...shadowsBlock,
                        d && d.shadows_older > 0
                          ? jsx(Muted, { text: '… ' + d.shadows_older + ' older shadow review(s) not shown' }, 'older')
                          : null
                      ]
                    })
                  : null,
                jsx(Section, { title: 'Why the loop did or did not react', children: decisionsBlock }),
                d && d.grant
                  ? jsx(Muted, {
                      text:
                        'Under a review grant from ' + (d.grant.by || 'a maintainer') + ': ' +
                        (d.grant.author || 'its author') + "'s PR, granted at " + (d.grant.head || 'an unknown head') +
                        (d.grant.at ? ' on ' + d.grant.at : '') +
                        '. Served as review-only; the host never pushes to it.'
                    }, 'grant')
                  : null,
                d && d.breach
                  ? jsx(Muted, {
                      text:
                        'Cap spent on ' + (d.breach.head || 'unknown') + ' (' + d.breach.status + ')' +
                        (d.breach.rounds ? ' after ' + d.breach.rounds + ' round(s)' : '')
                    })
                  : null,
                jsxs(Section, {
                  title: 'Recorded here',
                  children: [
                    jsx(Muted, {
                      text: !d?.ledger_available ? 'Reviewer verdicts unavailable: no run ledger was read.' : counts
                        ? 'Reviewer verdicts this ledger recorded: ' + counts
                        : 'No reviewer verdict recorded for this PR.'
                    }),
                    rulings.length
                      ? jsx(Muted, {
                          text:
                            (rulingsTotal > rulings.length
                              ? 'Adjudicator rulings (newest ' + rulings.length + ' of ' + rulingsTotal + '): '
                              : 'Adjudicator rulings: ') +
                            rulings.map(r => r.verdict + ' on ' + (r.head || 'unknown')).join(' · ')
                        })
                      : null,
                    jsx(Muted, {
                      text:
                        'The gates count every verdict on GitHub, a person’s included, so the live ' +
                        'round count can be higher than this.'
                    })
                  ]
                }),
                jsxs(Section, {
                  title:
                    turnsTotal > turns.length
                      ? 'Turns (newest ' + turns.length + ' of ' + turnsTotal + ')'
                      : !d?.ledger_available ? 'Turns (unavailable)' : 'Turns (' + turns.length + ')',
                  children: turns.length
                    ? [
                        turnsTotal > turns.length
                          ? jsx(Muted, {
                              text: '… ' + (turnsTotal - turns.length) + ' older turn(s) not shown'
                            }, 'older')
                          : null,
                        jsx(Table, {
                          head: ['when', 'seat', 'head', 'state'],
                          rows: turns
                            .slice()
                            .reverse()
                            .map(t => [clock(t.created), t.seat, t.head || 'unknown', t.state])
                        }, 'turns')
                      ]
                    : jsx(Muted, { text: d?.ledger_available ? 'No turn recorded for this PR.' : 'Turn history unavailable: no run ledger was read.' })
                }),
                jsx(Muted, {
                  text:
                    'This view is the ledger and the loop’s own files. For the GitHub half — CI, ' +
                    'reviews, rulesets — run: hermes dk explain --pr ' + pr +
                    (loop ? ' --loop ' + loop : '') + '.'
                })
              ]
            })
      ]
    })
  })
}

/** One loop's live state as a short phrase: its run counts, or why they could not be read. */
function loopLine(entry) {
  // The config file did not load: fix the file. Distinct from ``not read`` (this read did not
  // name a loop that is configured): wait or retry.
  if (entry.unreadable) return 'config unreadable'
  // The file loads but the host refuses its repository (#3085): every gate declines, so the run
  // counts alone would read as a quiet loop.
  const refused = entry.refused ? 'config refused · ' : ''
  if (entry.missing) return refused + 'not read'
  if (entry.error) return refused + 'read failed'
  if (!entry.available) return refused + 'no ledger'
  return refused + summary(entry.counts)
}

/** #3085: the selected loop's file loads, but the host refuses its repository (a stray sibling
 *  file that won't load and may name it, or a second loop file for it), so every gate for it
 *  declines without a decision. Said above everything else, with the host's own account and fix. */
function RefusedBanner({ loop, refused }) {
  if (!refused) return null
  return jsxs('div', {
    role: 'alert',
    className: 'flex flex-col gap-1 rounded-md border border-(--ui-red) px-2 py-1.5 text-xs',
    children: [
      jsx('span', { className: 'font-medium text-(--ui-red)', children: 'Config refused · ' + loop }),
      jsx('span', { className: 'min-w-0 break-words text-(--ui-text-secondary)', children: refused }),
      jsx(Muted, { text: 'Every gate for this loop declines until the config loads: no review or fix starts.' })
    ]
  })
}

/** How many runs across an /overview read are waiting on the operator, ignoring unreadable loops. */
function needsYouTotal(entries) {
  return entries.reduce((n, entry) => n + (entry.available && !entry.error ? entry.needs_you || 0 : 0), 0)
}

function StatusChip() {
  const loops = useLoops()
  const overview = useOverview()
  const list = (loops.data && loops.data.loops) || []
  const entries = (overview.data && overview.data.loops) || []
  const noLoops = loops.data && !loops.data.loops?.length
  const loopsState = useViewState(loops, !!noLoops)
  // The overview is empty only when every loop was read and every one is idle: a loop whose
  // ledger could not be read is unknown, not empty.
  const overviewEmpty = entries.length > 0 &&
    entries.every(entry => entry.available && !entry.error && !Object.values(entry.counts).some(n => n > 0))
  const overviewState = useViewState(overview, overviewEmpty, 60000)
  const byId = {}
  entries.forEach(entry => { byId[entry.id] = entry })
  // A configured loop the read did not name is unknown, not idle: it keeps its own line rather
  // than disappearing from the chip.
  // An unreadable loop is named by /loops itself, whatever this overview read says about it.
  // A refusal is named by /loops too (#3085): the overview's counts can't say it.
  const live = list.map(loop => loop.unreadable
    ? { id: loop.id, repo: '', available: false, error: true, unreadable: true, reason: loop.reason || '', counts: {}, needs_you: 0 }
    : { ...(byId[loop.id] ||
      { id: loop.id, repo: loop.repo, available: false, error: true, missing: true, counts: {}, needs_you: 0 }),
      refused: loop.refused || '' })
  const total = needsYouTotal(entries)
  // Announce a rise in any loop's uncertain count, once, naming the loop. The first read of a
  // session only records each loop's baseline, so a reload is never news; a loop whose ledger
  // could not be read keeps its previous baseline and is left out rather than compared to zero.
  useEffect(() => {
    if (!overview.data || loopsState !== 'verified' || !overviewState.startsWith('verified')) return
    const risen = []
    for (const entry of overview.data.loops) {
      if (!entry.available || entry.error || !storage) continue
      const key = NEEDS_YOU_PREFIX + entry.id
      const seen = storage.get(key)
      if (typeof seen === 'number' && entry.needs_you > seen) risen.push(entry.id)
      storage.set(key, entry.needs_you)
    }
    if (risen.length) host.notify({ kind: 'warn',
      message: 'Diaktoros: ' + total + ' run(s) need you (' + risen.join(', ') + ')' })
  }, [overview.data, overviewState, loopsState])
  const state = !loops.data || noLoops ? loopsState
    : loopsState === 'stale' ? overview.data ? 'stale' : 'unavailable'
    : overviewState
  const named = list.length > 1
  const text = state === 'loading' || state === 'unavailable' ? state
    : noLoops ? state + (state === 'verified-empty' ? ' · no loops configured' : ' · loop discovery not current')
    : named ? state + ' · ' + live.map(entry => entry.id + ' ' + loopLine(entry)).join(' · ')
    : live.length ? state + ' · ' + loopLine(live[0])
    : state
  // The chip reports the loop that needs you first, else the first loop; the page opens it.
  // The page can only open a loop whose config loads, so an unreadable one is never the focus
  // unless nothing else exists.
  const focus = live.find(entry => entry.available && !entry.error && entry.needs_you > 0) ||
    live.find(entry => !entry.unreadable) || live[0] || list[0]
  const retryQuery = loopsState === 'stale' || !loops.data || noLoops ? loops : overview
  const names = named ? list.map(loop => loop.id).join(', ') : (focus?.id || 'no loop selected')
  return jsxs('div', {
    className: 'flex items-center gap-1',
    children: [
      jsx('button', {
        type: 'button',
        className: 'px-2 text-xs text-(--ui-text-secondary)',
        title: 'Diaktoros · ' + names +
          (noLoops ? ' · Last good loop read: ' + lastGood(loops) : overview.data ? ' · Last good read: ' + lastGood(overview) : '') +
          (retryQuery.isError ? ' · ' + safeError(retryQuery.error) : ''),
        onClick: () => {
          // Write the handoff before navigating: an open page follows the cache, a page that
          // mounts next reads it. The route also names the loop, for the URL.
          queryClient.setQueryData(FOCUS_KEY, { loop: focus ? focus.id : '' })
          host.navigate(PATH + (focus ? '?loop=' + encodeURIComponent(focus.id) : ''))
        },
        children: (named ? 'loops: ' : 'loop: ') + text
      }),
      state === 'stale' || state === 'unavailable'
        ? jsx(Button, { size: 'xs', variant: 'ghost', disabled: retryQuery.isFetching,
            onClick: () => retryQuery.refetch(), children: 'Retry' }) : null
    ]
  })
}

/** The cross-loop answer to "what is waiting on me": one entry per loop that needs the operator,
 *  each opening that loop on this page. Only shown when more than one loop is configured. */
function NeedsYou({ overview, state, onPick }) {
  const entries = (overview.data && overview.data.loops) || []
  const waiting = entries.filter(entry => entry.available && !entry.error && entry.needs_you > 0)
  const broken = entries.filter(entry => entry.error || !entry.available)
  // Without a verified read there is nothing to claim: no "nothing is waiting" line, no entries.
  // "Nothing is waiting" is only honest when every loop was read — a broken loop is not idle.
  const unread = !overview.data || state === 'unavailable'
  const readable = entries.length > 0 && !broken.length
  return jsx(Section, {
    title: 'Needs you',
    children: jsxs('div', {
      className: 'flex flex-col gap-2',
      children: [
        state === 'stale' || state === 'unavailable'
          ? jsx(QueryStatus, { query: overview, state, label: 'Across all loops' }) : null,
        unread ? null : waiting.length
          ? jsx('div', {
              className: 'rounded-md border border-(--ui-stroke-secondary)',
              children: waiting.map(entry => jsxs('button', {
                type: 'button',
                className: 'flex w-full flex-wrap items-center gap-x-3 gap-y-1 border-b border-(--ui-stroke-secondary) px-2 py-1.5 text-left text-xs last:border-b-0 hover:text-(--ui-accent)',
                onClick: () => onPick(entry.id),
                children: [
                  jsx('span', { className: 'w-24 shrink-0 font-mono text-(--ui-accent)', children: entry.id }),
                  jsx('span', { className: 'min-w-0 flex-1 text-(--ui-text-secondary)', children: summary(entry.counts) })
                ]
              }, entry.id))
            })
          : readable ? jsx(Muted, { text: 'No run in any loop is waiting on you.' }) : null,
        unread || !broken.length ? null
          : jsx(Muted, { text: 'Could not read: ' + broken.map(entry => entry.id + ' (' + loopLine(entry) + ')').join(', ') })
      ]
    })
  })
}

/** The one line a clean install gets: nothing wrong, and how many checks could not be read offline. */
function cleanLine(counts, total) {
  const unknown = counts.unknown || 0
  return 'No mismatch or absent check (' + total + ' checked' +
    (unknown ? ', ' + unknown + ' unknown: the offline ones, see Show all' : '') + ').'
}

/** Turn states that have no column of their own, so the row still adds up to its turns. */
function otherStates(states) {
  const own = ['succeeded', 'failed', 'waiting']
  const rest = Object.keys(states || {}).filter(k => !own.includes(k) && states[k] > 0).sort()
  return rest.length ? rest.map(k => states[k] + ' ' + k).join(', ') : '—'
}

function Health({ loop }) {
  const [showAll, setShowAll] = useState(false)
  const health = useHealth(loop)
  const state = useViewState(health, false, HEALTH_STALE_MS)
  const checks = (health.data && health.data.checks) || []
  const counts = (health.data && health.data.counts) || {}

  // The failures first: an install is read for what is wrong with it, not for its 40 verified
  // lines. Then what could not be read at all — an unprobed check is not a passing one, and an
  // offline response is disclosed rather than hidden. "Show all" reaches the rest without hiding
  // that they were checked.
  const attention = checks.filter(c => c.status === 'mismatch' || c.status === 'absent')
  const unprobed = checks.filter(c => c.status === 'unknown')
  const shown = showAll ? checks : attention.length ? attention : unprobed

  const button = (label, onClick, disabled) =>
    jsx(Button, { size: 'xs', variant: 'ghost', onClick, disabled, children: label })

  return jsx(Section, {
    title: 'Health',
    children: jsxs('div', {
      className: 'flex flex-col gap-2',
      children: [
        jsxs('div', {
          className: 'flex flex-wrap items-center gap-2',
          children: [
            Object.keys(counts)
              .sort()
              .map(name =>
                jsx(Badge, { size: 'xs', variant: CHECK_TONE[name] || 'muted', children: counts[name] + ' ' + name }, name)
              ),
            jsx('div', { className: 'flex-1' }),
            button(health.isFetching ? 'Checking…' : 'Refresh GitHub', () => health.refetch(), health.isFetching || !loop),
            checks.length
              ? button(showAll ? 'Only problems' : 'Show all ' + checks.length, () => setShowAll(!showAll), false)
              : null
          ]
        }),
        jsx(QueryStatus, { query: health, state, label: 'Health', noLedger: false }),
        health.data || health.isLoading
          ? jsx('div', {
              className: 'rounded-md border border-(--ui-stroke-secondary) px-3',
              children: health.isLoading
                ? jsx('div', { className: 'py-2', children: jsx(Muted, { text: 'Checking…' }) })
                : shown.length
                  ? shown.map(check => jsx(CheckRow, { check }, check.name + check.status))
                  : jsx('div', {
                      className: 'py-2',
                      children: jsx(Muted, { text: cleanLine(counts, checks.length) })
                    })
            }) : null,
        jsx(Muted, {
          text: health.data && health.data.offline
            ? (health.data.probeFailure === 'caller'
                ? 'GitHub not probed from this caller. '
                : health.data.probeFailure === 'http503'
                  ? 'Probed health read failed (HTTP 503); this response does not say where or why. '
                  : health.data.probeFailure === 'unreachable'
                    ? 'GitHub probe unavailable: the probe request could not be completed. '
                    : '') + 'Local checks only. This response came back offline: the gateway, the hooks, token expiry and scopes, ' +
              'and the labels were left unprobed. Refresh GitHub asks again for the probed set with ' +
              'this loop’s own tokens, from this machine only; hermes dk doctor does the same in a ' +
              'terminal.'
            : !health.data
              ? 'No verified health data available yet. Local and GitHub checks are unavailable until a read succeeds. Refresh GitHub retries the selected loop.'
              : 'Automatically read when this loop opens, using its own tokens on this machine: the gateway, every hook with its latest ' +
              'delivery and decision, token expiry and scopes, and the labels — the same set ' +
              'hermes dk doctor reads. Shared for ten minutes; Refresh GitHub checks again. Not polled.'
        })
      ]
    })
  })
}

// Settings is a read projection, not another editor. Unknown schema fields are enumerated,
// but structured/secret values are never stringified into the page.
const settingsObject = value => value !== null && typeof value === 'object' && !Array.isArray(value)
const settingsScalar = value => value === null || typeof value === 'string' || typeof value === 'boolean' ||
  (typeof value === 'number' && Number.isFinite(value))

function validateSettings(data) {
  const object = settingsObject
  const strings = value => Array.isArray(value) && value.every(item => typeof item === 'string')
  const fields = (value, keys) => object(value) && keys.every(key => typeof value[key] === 'string')
  const limit = value => Number.isSafeInteger(value) && value >= 0
  const credential = (seat, form) => fields(seat, ['credential_kind', 'token_file', 'key_file']) &&
    Object.keys(seat).every(key => ['profile', 'login', 'credential_kind', 'token_file', 'key_file', 'app_id',
      ...(form ? ['set'] : ['route', 'turn_budget_s', 'max_steps'])].includes(key)) &&
    ['none', 'pat', 'app'].includes(seat.credential_kind) && (form ?
      typeof seat.app_id === 'string' && seat.credential_kind === (seat.app_id || seat.key_file ? 'app' : seat.token_file ? 'pat' : 'none') :
      seat.credential_kind === 'app' ? Number.isSafeInteger(seat.app_id) && seat.app_id > 0 && !!seat.key_file && seat.token_file === '' :
      seat.app_id === null && seat.key_file === '' && (seat.credential_kind === 'pat' ? !!seat.token_file : seat.token_file === ''))
  const p = data?.plugin
  if (!object(data) || !object(p) || typeof p.available !== 'boolean' || typeof p.reason !== 'string' ||
      !object(p.schema) || !object(p.values) || !object(p.sources) || !object(p.seats) ||
      !strings(p.roles) || !strings(p.routed_roles) || !Array.isArray(data.loops) ||
      typeof data.read_at !== 'number' || !Number.isFinite(data.read_at) || data.read_at < 0) throw invalidResponse('settings')
  const sameKeys = value => Object.keys(value).length === Object.keys(p.schema).length &&
    Object.keys(p.schema).every(key => Object.hasOwn(value, key))
  if (!sameKeys(p.values) || !sameKeys(p.sources)) throw invalidResponse('settings')
  for (const [key, spec] of Object.entries(p.schema)) {
    if (!fields(spec, ['label', 'type', 'description']) || !Object.hasOwn(spec, 'default') ||
        !['set', 'default'].includes(p.sources[key])) throw invalidResponse('settings')
    const valid = value => spec.type === 'int' ? Number.isSafeInteger(value) :
      spec.type === 'bool' ? typeof value === 'boolean' : spec.type === 'str' ? typeof value === 'string' : true
    if (!valid(p.values[key]) || !valid(spec.default)) throw invalidResponse('settings')
  }
  if (!p.roles.every(role => Object.hasOwn(p.seats, role)) ||
      !Object.values(p.seats).every(seat => fields(seat, ['profile', 'login']) && credential(seat, true) && typeof seat.set === 'boolean')) throw invalidResponse('settings')
  const ids = new Set()
  for (const loop of data.loops) {
    if (!fields(loop, ['id', 'repo', 'base', 'reason']) || !loop.id || ids.has(loop.id) ||
        typeof loop.error !== 'boolean' || !object(loop.seats) || !object(loop.flags)) throw invalidResponse('settings')
    ids.add(loop.id)
    if (!loop.error && (!loop.repo || typeof loop.flags.review_after_ci !== 'boolean' ||
        typeof loop.flags.fix_ci !== 'boolean' || typeof loop.flags.fixer_check !== 'string' ||
        !limit(loop.flags.cap) || typeof loop.flags.base !== 'string')) throw invalidResponse('settings')
    if (!Object.values(loop.flags).every(settingsScalar) || !Object.values(loop.seats).every(seat =>
      fields(seat, ['profile', 'login', 'route']) && credential(seat, false) && limit(seat.turn_budget_s) && limit(seat.max_steps)) ||
      (!loop.error && !p.roles.every(role => Object.hasOwn(loop.seats, role)))) throw invalidResponse('settings')
  }
  return data
}

function settingsText(value) {
  // Defense in depth for recognizable credentials accidentally returned in a non-secret field.
  return String(value).replace(/(?:github_pat_[A-Za-z0-9_]+|gh[pousr]_[A-Za-z0-9_]+|Bearer\s+\S+)/gi, '[redacted]')
}

function settingValue(key, value) {
  if (key === 'credential_kind' && ['none', 'pat', 'app'].includes(value)) return value
  if (/(?:password|secret|credential|api[_-]?key|access[_-]?token|^token$)/i.test(key)) return 'Sensitive value withheld'
  if (/(?:^|_)(?:token_file|key_file)$/.test(key) && value !== '' &&
      (typeof value !== 'string' || !/^(?:\/|~\/)[^\r\n]+$/.test(value))) return /key_file$/.test(key) ? 'Invalid key path withheld' : 'Invalid token path withheld'
  if (!settingsScalar(value)) return 'Unsupported structured value (withheld)'
  return value === '' || value === null ? 'Not set here' : settingsText(value)
}

function Settings() {
  const query = useQuery({ queryKey: [ID, 'settings'], queryFn: async () => validateSettings(await call('/settings')),
    staleTime: 120000, refetchInterval: 120000, refetchOnWindowFocus: false })
  const state = useViewState(query, !!query.data && !Object.keys(query.data.plugin.schema).length && !query.data.loops.length)
  const p = query.data?.plugin
  const row = (label, value) => jsxs('div', { className: 'flex min-w-0 flex-col gap-1', children: [
    jsx('dt', { className: 'text-xs text-(--ui-text-tertiary)', children: label }),
    jsx('dd', { className: 'm-0 break-words text-xs', children: value })] }, label)
  return jsx(Section, { title: 'Settings', children: jsxs('div', { className: 'flex min-w-0 flex-col gap-4', children: [
    jsx(Muted, { text: 'Read-only. Edit plugin defaults in Settings → Capabilities → Plugins. Existing loops keep their own effective settings until explicitly applied; reading changes nothing.' }),
    jsx(QueryStatus, { query, state: p?.available === false && state !== 'stale' ? 'unavailable' : state, label: 'Settings' }),
    !p ? null : jsxs('div', { className: 'flex min-w-0 flex-col gap-4', children: [
      jsx('h3', { className: 'text-sm font-medium', children: 'Plugin defaults' }),
      !p.available ? jsx('div', { role: 'status', className: 'text-xs text-(--ui-text-secondary)', children: 'Settings store unavailable. Schema defaults below are reference only, not verified effective plugin values.' }) : null,
      !Object.keys(p.schema).length ? jsx(Muted, { text: 'No settings fields returned in this read.' }) : null,
      jsx('div', { className: 'grid min-w-0 grid-cols-1 gap-4 lg:grid-cols-2', children: Object.entries(p.schema).map(([key, spec]) =>
        jsxs('article', { className: 'min-w-0 rounded-md border border-(--ui-stroke-secondary) p-4', children: [
          jsxs('div', { className: 'flex flex-wrap items-start gap-2', children: [
            jsx('h4', { className: 'min-w-0 flex-1 break-words text-sm font-medium', children: settingsText(spec.label) }),
            jsx(Badge, { size: 'xs', variant: 'muted', children: settingsText(spec.type) })] }),
          jsx('div', { className: 'mt-1 break-words font-mono text-xs text-(--ui-text-tertiary)', children: settingsText(key) }),
          jsx('p', { className: 'my-2 break-words text-xs text-(--ui-text-secondary)', children: settingsText(spec.description) }),
          jsx('dl', { className: 'm-0 flex flex-col gap-2', children: [
            row(p.available ? 'Effective plugin value' : 'Effective plugin value unavailable', p.available ? settingValue(key, p.values[key]) : 'Not verified'),
            row('Source', p.available ? p.sources[key] === 'set' ? 'Set in plugin form' : 'Schema default' : 'Unavailable'),
            row('Schema default (reference)', settingValue(key, spec.default))] })
        ] }, key)) }),
      jsx('h3', { className: 'text-sm font-medium', children: 'Existing loops · effective settings' }),
      jsx(Muted, { text: 'These are each loop’s own projected answers, not the plugin defaults above. Omitted settings, including shadow activation, are not reported as off. Token and App key files are paths only; credential contents are never read or displayed.' }),
      !query.data.loops.length ? jsx(Muted, { text: 'No loops returned in this settings read.' }) : null,
      query.data.loops.map(loop => jsxs('article', { className: 'min-w-0 rounded-md border border-(--ui-stroke-secondary) p-4', children: [
        jsx('h4', { className: 'break-words text-sm font-medium', children: settingsText(loop.id) + (loop.repo ? ' · ' + settingsText(loop.repo) : '') }),
        loop.error ? jsx('div', { role: 'status', className: 'mt-2 text-xs', children: 'Loop settings unavailable: config or effective settings could not be read. Other loops are unaffected.' }) : jsxs('div', { className: 'mt-4 flex min-w-0 flex-col gap-4', children: [
          jsx('dl', { className: 'm-0 grid grid-cols-1 gap-2 sm:grid-cols-2', children: Object.entries(loop.flags).map(([key, value]) => row(settingsText(key), settingValue(key, value))) }),
          Object.entries(loop.seats).map(([role, seat]) => jsxs('div', { className: 'min-w-0 border-t border-(--ui-stroke-secondary) pt-4', children: [
            jsx('h5', { className: 'mb-2 text-xs font-medium', children: settingsText(role) }),
            jsx('dl', { className: 'm-0 grid grid-cols-1 gap-2 sm:grid-cols-2 lg:grid-cols-3', children: Object.entries(seat).map(([key, value]) => row(settingsText(key), settingValue(key, value))) })
          ] }, role))] })
      ] }, loop.id))
    ] })
  ] }) })
}

// The first-run wizard's guide (#2967). The page takes no GitHub token, and every step after
// the host check needs one, so nothing here runs a step: it shows the steps as the terminal
// has them, where this host is, the host check, and the `hermes dk start` command to run in a
// terminal. The steps, their order, what is next and every check of an answer are the host's
// (GET /setup, POST /setup/command); the page holds none of them and adds no field of its own.
// A secret ask is never an input: it is named as what the terminal will ask for.
const SETUP_STATES = { check: 'Check any time', done: 'Done', next: 'Next', later: 'Later',
  blocked: 'Not from here', other: 'The other way in', declined: 'Declined' }
const SETUP_FIXER = {
  start: 'This loop only reviews. To give it a fixer, run in a terminal:',
  setup: 'This loop only reviews, and the wizard cannot tell it from another loop of its repository. To give it a fixer, run in a terminal:',
  sweep: 'This loop only reviews, and a fixer can be added only to a loop on the sweep. To move it there first, run in a terminal:' }
// The finish step (#3378): what a loop with a fixer may still be given, each part optional.
// Which parts a loop lacks and whether the terminal would offer one are the host's answers.
const SETUP_PARTS = { adjudicator: 'an adjudicator', triage: 'labels on new issues' }
const SETUP_FINISH_AFTER = 'If you say no to everything it offers, the wizard goes on to one review, which asks for a GitHub token and a pull request: Ctrl-C stops it there, and nothing is changed.'
const SETUP_FINISH = {
  start: 'To be asked about it, run in a terminal:',
  hand: 'The wizard cannot tell this loop from another loop of its repository, so it does not offer it here. hermes dk set and hermes dk triage add them by the loop\u2019s id.' }
// The host's bounds: a profile's name may be as long as a directory's, and is never cut to fit.
const SETUP_ANSWER_MAX = 200
const SETUP_PROFILE_MAX = 255
const SETUP_LIST_MAX = 2000       // a list of logins or of labels
const setupMax = key => key.endsWith('_profile') ? SETUP_PROFILE_MAX
  : ['triage_author', 'triage_labels'].includes(key) ? SETUP_LIST_MAX : SETUP_ANSWER_MAX

// Whether Hermes has each profile named, and Hermes's own commands that make one it lacks
// (the host's, from the terminal's own list). A profile that exists has no command.
function validProfiles(value, asked) {
  return settingsObject(value) && Object.entries(value).every(([key, p]) => asked.includes(key) &&
    settingsObject(p) && typeof p.name === 'string' && !!p.name && typeof p.valid === 'boolean' &&
    typeof p.exists === 'boolean' && Array.isArray(p.commands) &&
    p.commands.every(line => typeof line === 'string' && line.startsWith('hermes -p ')) &&
    (p.valid && !p.exists ? p.commands.length > 0 : p.commands.length === 0) && (p.valid || !p.exists))
}

function validateSetup(data) {
  const object = settingsObject
  const text = value => typeof value === 'string'
  const filled = value => typeof value === 'string' && value.length > 0
  if (!object(data) || !Array.isArray(data.steps) || !Array.isArray(data.loops) || !object(data.kept) ||
      typeof data.withheld !== 'boolean' || (data.withheld && Object.keys(data.kept).length > 0) ||
      !text(data.next) || !Object.values(data.kept).every(filled) ||
      !validProfiles(data.profiles, Object.keys(data.kept)) ||
      !Object.entries(data.profiles).every(([key, p]) => p.name === data.kept[key]) ||
      !Object.keys(data.kept).every(key => ['repo', 'pr', 'reviewer_profile'].includes(key))) throw invalidResponse('setup')
  const keys = new Set()
  for (const step of data.steps) {
    if (!object(step) || !filled(step.key) || keys.has(step.key) || !filled(step.title) || !text(step.needs) ||
        !Object.hasOwn(SETUP_STATES, step.state) || !Array.isArray(step.asks) ||
        !step.asks.every(ask => object(ask) && filled(ask.key) && filled(ask.question) && text(ask.why) &&
          typeof ask.secret === 'boolean' && typeof ask.optional === 'boolean') ||
        // The finish step's asks say which part each is for, and none is a secret: its boxes are
        // shown by what a loop lacks, and a box is never where a token goes.
        (step.key === 'finish' && !step.asks.every(ask => Object.hasOwn(SETUP_PARTS, ask.part) && !ask.secret))) throw invalidResponse('setup')
    keys.add(step.key)
  }
  // "Next" is said of exactly the step the host names, and of no step when it names none.
  if ((data.next && !keys.has(data.next)) ||
      data.steps.some(step => (step.state === 'next') !== (step.key === data.next))) throw invalidResponse('setup')
  for (const loop of data.loops) {
    if (!object(loop) || !filled(loop.id) || !text(loop.repo) || typeof loop.fixer !== 'boolean' ||
        !(loop.fixer ? loop.fixer_way === '' && loop.fixer_command === ''
          : Object.hasOwn(SETUP_FIXER, loop.fixer_way) && filled(loop.fixer_command) &&
            loop.fixer_command.startsWith('hermes dk '))) throw invalidResponse('setup')
    // The finish step: only a loop with a fixer lacks a part, a part is named once, and the
    // only command is the wizard's own, for the loop the terminal would offer it to.
    const lacks = loop.finish_lacks
    const no = loop.finish_declined
    if (!Array.isArray(lacks) || !lacks.every(part => Object.hasOwn(SETUP_PARTS, part)) ||
        new Set(lacks).size !== lacks.length || (lacks.length > 0 && !loop.fixer) ||
        // What was told no is among what is lacked; "declined" is every lacked part told no,
        // and a loop the terminal would offer a part has one that was not.
        !Array.isArray(no) || new Set(no).size !== no.length || !no.every(part => lacks.includes(part)) ||
        (loop.finish_way === 'declined') !== (lacks.length > 0 && no.length === lacks.length) ||
        !(lacks.length === 0 ? loop.finish_way === ''
          : ['start', 'hand', 'declined'].includes(loop.finish_way)) ||
        !(loop.finish_way === 'start' ? filled(loop.finish_command) &&
            loop.finish_command.startsWith('hermes dk start --repo=')
          : loop.finish_command === '')) throw invalidResponse('setup')
  }
  return data
}

function validatePreflight(data) {
  const lines = value => Array.isArray(value) && value.every(item => typeof item === 'string')
  if (!settingsObject(data) || typeof data.ready !== 'boolean' || !lines(data.runtimes) ||
      !Array.isArray(data.missing) || data.ready !== (data.missing.length === 0) ||
      !data.missing.every(item => settingsObject(item) && typeof item.name === 'string' && !!item.name &&
        typeof item.detail === 'string' && typeof item.fix === 'string')) throw invalidResponse('preflight')
  return data
}

// The answer to POST /setup/command for `step`: a command and no problems, or problems and no
// command. Anything else is not shown: a command beside a problem would be run by mistake.
function validateCommand(data, step, asked, loop = null) {
  // The finish step's command is for the loop that was asked about, by its repository.
  if (loop && (!settingsObject(data) || data.loop !== loop || (data.command !== '' &&
      !data.command.startsWith('hermes dk start --repo=')))) throw invalidResponse('command')
  if (!settingsObject(data) || data.step !== step || typeof data.command !== 'string' ||
      !settingsObject(data.problems) || !Array.isArray(data.terminal) || !validProfiles(data.profiles, asked) ||
      !Object.entries(data.problems).every(([key, why]) => asked.includes(key) && typeof why === 'string' && !!why) ||
      !data.terminal.every(item => settingsObject(item) && typeof item.question === 'string' && !!item.question) ||
      (Object.keys(data.problems).length ? data.command !== '' : !data.command.startsWith('hermes dk start'))) throw invalidResponse('command')
  return data
}

// Longer than the host may take by its own limits (diaktoros/profile_setup.py; a test there adds
// them up): a read of Hermes for a plan; to make the profile, that read again, three of Hermes's
// commands and a last read, 720 seconds. The desktop's own limit, 30 seconds, would give up on a
// create that is still running.
const SETUP_PLAN_MS = 200000
const SETUP_MAKE_MS = 780000
const hermesLines = value => Array.isArray(value) && value.every(line => typeof line === 'string' && line.startsWith('hermes -p '))

// The answer to POST /setup/profile/plan for this name and choice: something to confirm, or a
// profile that is there already and nothing to run.
function validateProfilePlan(data, name, provider) {
  if (!settingsObject(data) || data.name !== name || typeof data.exists !== 'boolean' || !hermesLines(data.commands) ||
      !['model', 'keys', 'terminal', 'confirmation'].every(key => typeof data[key] === 'string') ||
      !Array.isArray(data.providers) || !data.providers.every(row => settingsObject(row) &&
        typeof row.provider === 'string' && !!row.provider && typeof row.name === 'string' && Array.isArray(row.models) &&
        row.models.length > 0 && row.models.every(model => typeof model === 'string' && !!model)) ||
      data.commands.length !== (data.exists ? 0 : provider ? 3 : 1) ||
      (data.exists ? data.confirmation !== '' : !/^[0-9a-f]{64}$/.test(data.confirmation))) throw invalidResponse('profile plan')
  return data
}

// The answer to POST /setup/profile: the commands that finished (`ran`), the one that was started
// and failed (`stopped`), those never started (`left`), and whether the profile by that name is
// surely the one made (`ours`). "Ready" without that, or with a command unfinished, is no answer.
function validateProfileMade(data, name) {
  if (!settingsObject(data) || data.name !== name || !hermesLines(data.ran) || !hermesLines(data.left) ||
      (data.stopped !== '' && !hermesLines([data.stopped])) || typeof data.ours !== 'boolean' || (data.ours && !data.ran.length) ||
      typeof data.ready !== 'boolean' || typeof data.detail !== 'string' || !data.detail ||
      (data.ready && (data.left.length > 0 || !data.ours || data.stopped))) throw invalidResponse('profile')
  return data
}

// A command to run in a terminal, with a button that copies exactly what is shown. `copied` is
// the last attempt, { text, ok }: the answer is said beside the command it was for, and a copy
// that failed says to select the command, which a click on it does.
function SetupCommand({ text, copied, onCopy }) {
  const shown = settingsText(text)
  return jsxs('div', { className: 'flex min-w-0 flex-wrap items-center gap-2', children: [
    jsx('code', { className: 'block min-w-0 flex-1 select-all break-all rounded-md border border-(--ui-stroke-secondary) p-2 font-mono text-xs',
      children: shown }),
    jsx(Button, { size: 'xs', variant: 'ghost', 'aria-label': 'Copy the command', onClick: () => onCopy(shown), children: 'Copy' }),
    copied?.text === shown ? jsx('span', { role: 'status', className: 'text-xs', children: copied.ok ? 'Copied.'
      : 'Not copied: select the command and copy it.' }) : null] })
}

function SetupProfile({ profile, copied, onCopy }) {
  const name = settingsText(profile.name)
  if (profile.exists) return jsx(Muted, { text: 'Hermes has a profile named ' + name + '.' })
  if (!profile.valid) return jsx('span', { role: 'alert', children: 'Hermes has no profile named ' + name + ' and cannot make one with that name: a new profile’s name is lowercase letters, digits, - and _, starting with a letter or digit.' })
  return jsxs('div', { role: 'alert', className: 'flex min-w-0 flex-col gap-2', children: [
    'Hermes has no profile named ' + name + ' yet. The terminal offers to make it. You can also make it here, or run these and Check again:',
    ...profile.commands.map(line => jsx(SetupCommand, { text: line, copied, onCopy }, line))] })
}

// What came of making the profile: the host's answer (validateProfileMade).
function SetupMade({ result, onPlan, copied, onCopy }) {
  // The commands find a profile by its name. Unless the host saw that it is the one made here,
  // they are shown and not offered to copy: they could change someone else's.
  const ours = result.ours
  const line = text => ours ? jsx(SetupCommand, { text, copied, onCopy }, text)
    : jsx('code', { className: 'block min-w-0 break-all font-mono text-xs', children: settingsText(text) }, text)
  return jsxs('div', { role: result.ready ? 'status' : 'alert', className: 'flex min-w-0 flex-col gap-2', children: [
    result.ready ? 'Made, and Hermes says it can review with ' + settingsText(result.detail) + '.'
      : (ours ? 'Hermes made it, and it cannot review yet: ' : 'Not finished: ') + settingsText(result.detail),
    result.stopped ? 'Started and failed, and it may have changed something first:' : null,
    result.stopped ? line(result.stopped) : null,
    result.left.length ? 'Not run:' : null,
    ...result.left.map(line),
    result.ran.length ? null : jsx('div', { children: jsx(Button, { size: 'xs', variant: 'ghost', onClick: () => onPlan(false), children: 'Try again' }) })] })
}

// Making the profile a box names, here: ask Hermes what it can run on, choose, confirm. `making` is
// what is known of it, { plan, provider, model, reading, error, result }, or null before a click.
function SetupMake({ making, onPlan, onChoose, copied, onCopy }) {
  const { plan, provider = '', model = '', reading, error, result } = making || {}
  if (result) return jsx(SetupMade, { result, onPlan, copied, onCopy })
  const failed = error ? jsx('span', { role: 'alert', children: settingsText(error) }) : null
  if (!plan) return jsxs('div', { className: 'flex min-w-0 flex-col items-start gap-2', children: [
    jsx(Button, { size: 'xs', variant: 'ghost', disabled: !!reading, onClick: () => onPlan(false), children: reading ? 'Asking Hermes…' : 'Make it here' }), failed] })
  if (plan.terminal) return jsx('span', { role: 'status', children: settingsText(plan.terminal) })
  const row = plan.providers.find(item => item.provider === provider)
  const pick = (label, value, first, rows, onChange) => jsx('select', { 'aria-label': label, value, disabled: !!reading,
    className: 'min-w-0 max-w-full rounded border border-(--ui-stroke-secondary) bg-(--ui-bg-editor) text-xs',
    onChange: event => onChange(event.target.value),
    children: [jsx('option', { value: '', children: first }, ''),
      ...rows.map(([id, text]) => jsx('option', { value: id, children: settingsText(text) }, id))] })
  return jsxs('div', { className: 'flex min-w-0 flex-col items-start gap-2', children: [
    pick('Provider for the new profile', provider, 'The model of the default profile',
      plan.providers.map(item => [item.provider, item.name || item.provider]), id => onChoose({ provider: id, model: '' })),
    row ? pick('Model for the new profile', model, 'Choose a model', row.models.map(id => [id, id]), id => onChoose({ provider, model: id })) : null,
    jsx(Button, { size: 'xs', variant: 'ghost', disabled: !!reading || (!!provider && !model), onClick: () => onPlan(true),
      children: reading ? 'Asking Hermes…' : 'Make this profile…' }), failed] })
}

// The host refused the choice itself (400): Hermes's list has changed since it was shown, as it does
// the first time Hermes fetches one. The list shown is let go, and the next click reads it again.
const setupRelist = failure => ({ plan: null, provider: '', model: '',
  error: 'Nothing was run: ' + (failure.detail || 'the choice was refused') + '. Make it here asks for the list again.' })

// Hermes was asked to make the profile and its answer never came, or could not be read. That it is
// there now does not say the rest ran, so this stands beside what the re-check finds.
function SetupLost({ name, exists, copied, onCopy, onDismiss }) {
  return jsxs('div', { role: 'alert', className: 'flex min-w-0 flex-col items-start gap-2', children: [
    exists ? 'The answer about making ' + name + ' could not be read. The profile is there, but it is not known whether its model was set or whether it can review. Hermes may still be working on it. To see or choose its model, run this in a terminal:'
      : 'Whether the profile ' + name + ' was made is not known: the answer could not be read, and Hermes may still be working on it. Check again before trying again.',
    exists ? jsx(SetupCommand, { text: 'hermes -p ' + name + ' model', copied, onCopy }) : null,
    jsx(Button, { size: 'xs', variant: 'ghost', onClick: onDismiss, children: 'Dismiss' })] })
}

function Setup() {
  const query = useQuery({ queryKey: [ID, 'setup'], queryFn: async () => validateSetup(await call('/setup')),
    staleTime: 60000, refetchOnWindowFocus: false })
  const state = useViewState(query, false)
  const [answers, setAnswers] = useState({})
  const [built, setBuilt] = useState(null)
  const [hostCheck, setHostCheck] = useState(null)
  const [copied, setCopied] = useState(null)
  const [making, setMaking] = useState(null)
  const [lost, setLost] = useState({})       // by name: made or not, the answer never said
  const asking = useRef(0)
  const makingTurn = useRef(0)
  const makingBusy = useRef(false)
  const data = query.data
  const first = data ? data.steps.find(item => item.key === data.next && item.key === 'try') : null
  // The finish step's boxes (#3378), when no first review is the next thing: for one loop the
  // terminal can reach, and only for the parts that loop lacks. A loop told no is among them:
  // a profile named in its box is what asks again.
  const [picked, setPicked] = useState('')
  const finish = data && !first ? data.steps.find(item => item.key === 'finish') : null
  const finishLoops = finish ? data.loops.filter(item => ['start', 'declined'].includes(item.finish_way)) : []
  const loop = finishLoops.find(item => item.id === picked) || finishLoops[0] || null
  const step = first || (loop ? finish : null)
  const asks = step ? step.asks.filter(ask => !ask.secret && (!loop || loop.finish_lacks.includes(ask.part))) : []
  // What the terminal kept from a run that stopped is the starting answer, until one is typed.
  const value = key => answers[key] ?? data?.kept?.[key] ?? ''
  const given = Object.fromEntries(asks.map(ask => [ask.key, value(ask.key).trim()]).filter(([, text]) => text))
  // An answer from the host is shown only for the answers it was asked about: a box that
  // changes, by typing or by a fresh read of what the terminal kept, takes it off the page.
  const asked = JSON.stringify([step?.key, loop?.id, given])
  const shown = built?.asked === asked ? built : null
  const checkHost = () => {
    setHostCheck({ reading: true })
    call('/setup/preflight').then(validatePreflight).then(result => setHostCheck({ result }),
      error => setHostCheck({ error: safeError(error) }))
  }
  // Only the newest question's answer is kept: one that comes back after a later question was
  // asked (Check again twice, a slow first reply) would put an older state back on the page.
  const build = () => {
    const mine = ++asking.current
    const newest = set => value => { if (asking.current === mine) setBuilt(set(value)) }
    setBuilt({ asked, reading: true })
    call('/setup/command', { method: 'POST', body: { step: step.key, answers: given, ...(loop ? { loop: loop.id } : {}) } })
      .then(result => validateCommand(result, step.key, asks.map(ask => ask.key), loop ? loop.id : null))
      .then(newest(result => ({ asked, result })), newest(error => ({ asked, error: safeError(error) })))
  }
  // Check again re-reads everything this section shows. What the host said about the boxes
  // (a command, a problem, whether Hermes has a profile) is asked again when it was showing or
  // a profile is named, so a profile made in a terminal since then is seen.
  const recheck = () => {
    query.refetch()
    if (step && (shown || asks.some(ask => ask.key.endsWith('_profile') && given[ask.key]))) build()
  }
  // Making a profile (#3372). Every question, choice and dismissal is a new turn: an answer, or a
  // confirmation, of an earlier one does nothing. `confirm` asks for the commands to confirm.
  const planProfile = (name, confirm) => {
    if (makingBusy.current) return
    const turn = ++makingTurn.current
    const { plan: before = null, provider = '', model = '' } = making?.name === name ? making : {}
    const known = { name, plan: before, provider, model }       // never an older result, error or offer
    const answer = part => { if (makingTurn.current === turn) setMaking({ ...known, ...part }) }
    setMaking({ ...known, reading: true })
    call('/setup/profile/plan', { method: 'POST', body: { name, provider, model }, timeoutMs: SETUP_PLAN_MS })
      .then(data => validateProfilePlan(data, name, provider))
      .then(plan => {
        if (plan.exists && makingTurn.current === turn) { setMaking(null); recheck() }      // made meanwhile, elsewhere
        else answer({ plan, offer: confirm && !plan.terminal ? { turn, plan, provider, model } : null })
      }, error => {
        const failure = retryFailure(error)
        answer(failure.status === 400 ? setupRelist(failure) : { error: 'Hermes was not asked, or did not answer. ' + (failure.detail || safeError(error)) })
      })
  }
  // The box, or everything here, was asked about anew: nothing said of making a profile still holds.
  const forgetMaking = () => { if (!makingBusy.current) { makingTurn.current++; setMaking(null) } }
  const chooseModel = choice => { makingTurn.current++; setMaking(old => ({ ...old, ...choice, error: '', offer: null })) }
  const dismissMake = offer => { if (offer.turn === makingTurn.current && !makingBusy.current) { makingTurn.current++; setMaking(old => ({ ...old, offer: null })) } }
  const makeProfile = async offer => {
    if (makingBusy.current || offer.turn !== makingTurn.current) return
    makingBusy.current = true
    const { name, confirmation } = offer.plan
    const keep = { name, plan: offer.plan, provider: offer.provider, model: offer.model }
    try {
      const result = validateProfileMade(await call('/setup/profile', { method: 'POST', timeoutMs: SETUP_MAKE_MS,
        body: { name, provider: offer.provider, model: offer.model, confirmation } }), name)
      setMaking({ name, result })
      if (result.ran.length) setLost(old => ({ ...old, [name]: false }))     // this answer says what ran
    } catch (error) {
      // The host refuses (4xx) before it runs anything. Any other failure is an unknown outcome.
      const failure = retryFailure(error)
      const refused = failure.status >= 400 && failure.status < 500
      setMaking({ ...keep, ...(failure.status === 400 ? setupRelist(failure) : { error: refused ? 'Nothing was run. ' + failure.detail : '' }) })
      if (!refused) setLost(old => ({ ...old, [name]: true }))
    } finally {
      makingBusy.current = false
      makingTurn.current++
      recheck()
    }
  }
  const checkAgain = () => { forgetMaking(); recheck() }
  const onCopy = text => {
    // Inside the promise, so a clipboard that is missing or throws is a copy that failed.
    Promise.resolve().then(() => globalThis.navigator.clipboard.writeText(text))
      .then(() => setCopied({ text, ok: true }), () => setCopied({ text, ok: false }))
  }
  // Whether Hermes has the profile a box names has one source at a time, and is never said from
  // an answer older than the question in flight. Once the host has been asked about the boxes
  // as they are, only that request speaks: its answer, "checking" while it is out, "not
  // checked" when it failed. Before that, the read of what the terminal kept speaks for a box
  // that still holds the kept name, and only while that read is neither in flight nor failed.
  // { profile } is a status to show; { checking } and { failed } say there is none.
  const profileOf = key => {
    if (!key.endsWith('_profile') || !given[key]) return null
    if (shown) {
      return shown.reading ? { checking: true } : shown.error ? { failed: true }
        : shown.result.profiles[key] ? { profile: shown.result.profiles[key] } : null
    }
    if (data?.profiles?.[key]?.name !== given[key]) return null
    return query.isFetching ? { checking: true } : query.isError ? { failed: true } : { profile: data.profiles[key] }
  }
  return jsx(Section, { title: 'Set up', children: jsxs('div', { className: 'flex min-w-0 flex-col gap-4', children: [
    jsx(Muted, { text: 'The first-run wizard, as hermes dk start runs it in a terminal. This page takes no GitHub token and runs no step: it shows where this host is and the command to run, and it can have Hermes make a profile. The terminal asks for each token and shows it to no one.' }),
    // The status line's own retry re-checks the same way Check again does.
    jsx(QueryStatus, { query: { ...query, refetch: checkAgain }, state, label: 'Set up' }),
    !data ? null : jsxs('div', { className: 'flex min-w-0 flex-col gap-4', children: [
      jsx('ol', { className: 'm-0 flex list-none flex-col gap-2 p-0', children: data.steps.map(item =>
        jsxs('li', { className: 'min-w-0 rounded-md border border-(--ui-stroke-secondary) p-3', children: [
          jsxs('div', { className: 'flex flex-wrap items-start gap-2', children: [
            jsx('h3', { className: 'min-w-0 flex-1 break-words text-sm font-medium', children: settingsText(item.title) }),
            jsx(Badge, { size: 'xs', variant: item.state === 'next' ? 'warn' : 'muted', children: SETUP_STATES[item.state] })] }),
          item.needs ? jsx('p', { className: 'my-1 break-words text-xs text-(--ui-text-secondary)', children: 'Needs ' + settingsText(item.needs) }) : null
        ] }, item.key)) }),
      jsxs('div', { className: 'flex min-w-0 flex-col gap-2', children: [
        jsxs('div', { className: 'flex flex-wrap items-center gap-2', children: [
          jsx(Button, { size: 'xs', variant: 'ghost', disabled: !!hostCheck?.reading, onClick: checkHost,
            children: hostCheck?.reading ? 'Checking…' : 'Check this host' }),
          jsx(Button, { size: 'xs', variant: 'ghost', disabled: query.isFetching, onClick: checkAgain,
            children: query.isFetching ? 'Reading…' : 'Check again' })] }),
        hostCheck?.error ? jsx('div', { role: 'alert', className: 'text-xs', children: 'Host check not read. ' + hostCheck.error }) : null,
        hostCheck?.result?.ready ? jsxs('div', { role: 'status', className: 'flex flex-col gap-1 text-xs', children: [
          'This host can run a sandboxed turn.', ...hostCheck.result.runtimes.map((line, i) => jsx(Muted, { text: settingsText(line) }, i))] }) : null,
        hostCheck?.result && !hostCheck.result.ready ? jsxs('div', { role: 'alert', className: 'flex flex-col gap-2 text-xs', children: [
          'This host cannot run a sandboxed turn yet. Missing:',
          ...hostCheck.result.missing.map((item, i) => jsxs('div', { className: 'flex flex-col gap-1', children: [
            settingsText(item.name) + ': ' + settingsText(item.detail),
            item.fix ? jsx(Muted, { text: 'Fix: ' + settingsText(item.fix) }) : null] }, i))] }) : null] }),
      data.loops.filter(loop => !loop.fixer).map(loop => jsxs('div', { className: 'flex min-w-0 flex-col gap-2 text-xs', children: [
        settingsText(loop.id) + (loop.repo ? ' · ' + settingsText(loop.repo) : '') + ': ' + SETUP_FIXER[loop.fixer_way],
        jsx(SetupCommand, { text: loop.fixer_command, copied, onCopy })] }, loop.id)),
      data.loops.filter(loop => Object.hasOwn(SETUP_FINISH, loop.finish_way)).map(loop => jsxs('div', { className: 'flex min-w-0 flex-col gap-2 text-xs', children: [
        // #3459: only what the terminal will ask about is promised. A part told no is named
        // apart, with how it is asked for again; the command alone does not ask about it.
        settingsText(loop.id) + (loop.repo ? ' · ' + settingsText(loop.repo) : '') + ': This loop can also have ' +
          loop.finish_lacks.filter(part => loop.finish_way !== 'start' || !loop.finish_declined.includes(part))
            .map(part => SETUP_PARTS[part]).join(' and ') + '. ' +
          (loop.finish_way === 'start' && loop.finish_declined.length ? 'You said no to ' +
            loop.finish_declined.map(part => SETUP_PARTS[part]).join(' and ') +
            ' for this loop, so the command below does not ask about that; to be asked again, name its profile in the boxes. ' : '') +
          SETUP_FINISH[loop.finish_way],
        loop.finish_way === 'start' ? jsx(SetupCommand, { text: loop.finish_command, copied, onCopy }) : null] }, 'finish:' + loop.id)),
      !step ? null : jsxs('div', { className: 'flex min-w-0 flex-col gap-3', children: [
        jsx('h3', { className: 'text-sm font-medium', children: loop
          ? settingsText(step.title) + ': ' + settingsText(loop.id) + (loop.repo ? ' · ' + settingsText(loop.repo) : '')
          : 'Next: ' + settingsText(step.title) }),
        // Another loop's boxes are another question: what was typed and said for this one goes.
        loop && finishLoops.length > 1 ? jsx('select', { 'aria-label': 'Loop to finish', value: loop.id,
          className: 'min-w-0 max-w-lg rounded border border-(--ui-stroke-secondary) bg-(--ui-bg-editor) text-xs',
          onChange: event => { forgetMaking(); setAnswers({}); setPicked(event.target.value) },
          children: finishLoops.map(item => jsx('option', { value: item.id,
            children: settingsText(item.id) + (item.repo ? ' · ' + settingsText(item.repo) : '') }, item.id)) }) : null,
        // #3475: the step asks for no token; the command can. Say no to everything it offers
        // and the wizard goes on to one review, which asks for a token and a pull request.
        loop ? jsx(Muted, { text: 'Every box is optional: the terminal asks for what is left out, and before it changes the loop. This step asks for no token. ' + SETUP_FINISH_AFTER }) : null,
        loop && loop.finish_declined.length ? jsx('div', { role: 'status', className: 'max-w-lg text-xs', children:
          'You said no to ' + loop.finish_declined.map(part => SETUP_PARTS[part]).join(' and ') +
          ' for this loop, so the wizard does not ask about it again by itself. Name its profile here and the command will ask.' }) : null,
        // Kept answers are shown together or not at all: some of them would build a command that
        // starts the kept review again without the rest.
        data.withheld && !loop ? jsx('div', { role: 'status', className: 'max-w-lg text-xs', children: 'The terminal kept answers from a run that stopped, and they are not shown here: one of them has the shape of a key, which this page never shows. Run hermes dk start with no flags in a terminal; it offers what it kept.' }) : null,
        ...asks.map(ask => jsx('label', { className: 'flex min-w-0 max-w-lg flex-col gap-1 text-xs', children: jsxs('span', { className: 'flex flex-col gap-1', children: [
          settingsText(ask.question) + (ask.optional ? ' · optional' : ''),
          jsx(Input, { 'aria-label': ask.question, value: value(ask.key), maxLength: setupMax(ask.key), disabled: !!shown?.reading,
            onChange: e => { if (ask.key.endsWith('_profile')) forgetMaking(); setAnswers(old => ({ ...old, [ask.key]: e.target.value })) } }),
          ask.why ? jsx(Muted, { text: settingsText(ask.why) }) : null,
          shown?.result?.problems?.[ask.key] ? jsx('span', { role: 'alert', children: settingsText(shown.result.problems[ask.key]) }) : null,
          profileOf(ask.key)?.profile ? jsx(SetupProfile, { profile: profileOf(ask.key).profile, copied, onCopy }) : null,
          lost[given[ask.key]] ? jsx(SetupLost, { name: given[ask.key], exists: !!profileOf(ask.key)?.profile?.exists, copied, onCopy,
            onDismiss: () => setLost(old => ({ ...old, [given[ask.key]]: false })) }) : null,
          // What came of making it stays while the box still names it, whatever the re-check is doing.
          given[ask.key] && (making?.name === given[ask.key] && making.result ||
              profileOf(ask.key)?.profile?.valid && !profileOf(ask.key).profile.exists)
            ? jsx(SetupMake, { making: making?.name === given[ask.key] ? making : null, onPlan: confirm => planProfile(given[ask.key], confirm),
              onChoose: chooseModel, copied, onCopy }) : null,
          profileOf(ask.key)?.checking ? jsx('span', { role: 'status', children: 'Checking whether Hermes has this profile…' }) : null,
          profileOf(ask.key)?.failed ? jsx('span', { role: 'alert', children: 'Whether Hermes has this profile was not checked. Check again.' }) : null] }) }, ask.key)),
        ...step.asks.filter(ask => ask.secret).map(ask => jsx(Muted, { text: settingsText(ask.question) + ': asked in the terminal, never here.' }, ask.key)),
        jsx('div', { children: jsx(Button, { size: 'xs', variant: 'ghost', disabled: !!shown?.reading, onClick: build,
          children: shown?.reading ? 'Checking…' : 'Show the command' }) }),
        shown?.error ? jsx('div', { role: 'alert', className: 'text-xs', children: 'Command not built. ' + shown.error }) : null,
        shown?.result?.command ? jsxs('div', { role: 'status', className: 'flex min-w-0 flex-col gap-2 text-xs', children: [
          // A finish command never says "nothing more": declined, it goes on to a review (#3475).
          loop ? 'Run this in a terminal. It asks for anything left out, and before it changes the loop. ' + SETUP_FINISH_AFTER
            : 'Run this in a terminal. It asks for anything left out, and for: ' +
              (shown.result.terminal.map(item => settingsText(item.question)).join('; ') || 'nothing more') + '.',
          jsx(SetupCommand, { text: shown.result.command, copied, onCopy })] }) : null] }),
      making?.offer && asks.some(ask => given[ask.key] === making.name) ? jsx(ConfirmDialog, { open: true, title: 'Make the Hermes profile ' + settingsText(making.name) + '?',
        description: 'This runs on the host, in this order:',
        children: jsxs('div', { className: 'flex min-w-0 flex-col gap-2 text-xs', children: [
          ...making.offer.plan.commands.map(line => jsx('code', { className: 'block min-w-0 break-all font-mono', children: settingsText(line) }, line)),
          making.offer.plan.keys ? jsx(Muted, { text: settingsText(making.offer.plan.keys) + '.' }) : null] }),
        confirmLabel: 'Make it', busyLabel: 'Hermes is making it…', cancelLabel: 'Cancel',
        onClose: () => dismissMake(making.offer), onConfirm: () => makeProfile(making.offer) }) : null
    ] })
  ] }) })
}

// Local records are intentionally not live policy/CI verdicts. Validate every nested row
// before caching; unavailable placeholders can never masquerade as verified empty history.
function validateRecords(data, loop) {
  const object = settingsObject
  const number = value => typeof value === 'number' && Number.isFinite(value) && value >= 0 && value <= 1e15
  const count = value => Number.isSafeInteger(value) && number(value)
  const sha = value => typeof value === 'string' && /^(?:[a-fA-F0-9]{40}|[a-fA-F0-9]{64})?$/.test(value)
  const category = (value, choices) => choices.includes(value)
  const label = value => typeof value === 'string' && value.length > 0 && value.length <= 100 &&
    !/[\x00-\x1f]|gh[pousr]_|github_pat_|sk-|:\/\/|^\/|\/home\/|\/etc\/|\\\\/i.test(value)
  if (!object(data) || data.loop !== loop || typeof data.repo !== 'string' || !data.repo || !number(data.read_at)) throw invalidResponse('records')
  for (const kind of ['failures', 'broker', 'main_ci', 'observer', 'watchdog']) {
    const s = data[kind]
    if (!object(s) || !category(s.status, ['available', 'missing', 'unreadable']) || !Array.isArray(s.items) || s.items.length > 50 ||
      !(s.status === 'available' ? s.reason === 'recorded' : !s.items.length && (s.status === 'missing' ? s.reason === 'not_recorded' :
        category(s.reason, ['malformed', 'unsafe_file', 'read_failed', 'too_large'])))) throw invalidResponse('records')
    for (const row of s.items) {
      if (!object(row)) throw invalidResponse('records')
      const valid = kind === 'failures' ? typeof row.id === 'string' && /^(?:[a-f0-9]{16}|ledger-[a-f0-9]{12})$/.test(row.id) &&
        category(row.gate, ['gate_reviewer', 'gate_fixer', 'gate_adjudicator', 'ledger', 'unknown']) &&
        category(row.kind, ['crash', 'timeout', 'stopped', 'incomplete', 'deferred', 'ledger', 'unknown']) &&
        (row.pr === null || count(row.pr)) && sha(row.head) && number(row.first_at) && number(row.last_at) && count(row.attempts) && count(row.redrives) :
        kind === 'broker' ? number(row.at) && count(row.pr) && sha(row.head) &&
          category(row.role, ['reviewer', 'fixer', 'triage', 'adjudicator', 'issue_fixer', 'reader', 'review_only_update', 'update_behind', 'unknown']) &&
          category(row.operation, ['review', 'push', 'answers', 'labels', 'comment', 'open_pr', 'request_review', 'remove_review_request', 'issue_comment', 'file_issue', 'ruling_comment', 'issue_branch', 'update_branch', 'labels_failed', 'ruled_approval', 'ruled_dismissal', 'file_shadow_issue', 'file_ruling_issue', 'shadow_issue_labels', 'shadow_issue_labels_missing', 'ruling_issue_labels', 'ruling_issue_labels_missing', 'issue_link', 'unknown']) &&
          category(row.phase, ['recorded', 'attempt', 'reconciled', 'unknown']) &&
          category(row.outcome, ['recorded', 'published', 'not_published', 'unchanged', 'unknown', 'published_pr_unverified']) :
        kind === 'observer' ? category(row.event, ['opened', 'handoff', 'verdict', 'approved', 'escalation', 'ruling', 'stall', 'closed', 'triaged', 'fixing', 'fixed', 'failed', 'held', 'conflict', 'ci_failed', 'updated', 'main_red', 'stale_approval', 'human_paths', 'ready_set', 'shadow', 'digest', 'report', 'unknown']) &&
          (row.number === null || count(row.number)) && sha(row.head) && number(row.at) && count(row.attempts) && (row.issue === null || typeof row.issue === 'boolean') &&
          category(row.status, ['queued', 'digesting', 'pending', 'delivered', 'failed', 'uncertain', 'unknown']) :
        kind === 'watchdog' ? number(row.at) && (row.kind === 'sweep' ||
          (count(row.pr) && row.pr > 0 && (category(row.kind, ['head', 'head_history']) ? sha(row.head) && (row.observed_at === null || number(row.observed_at)) :
            row.kind === 'stall' && typeof row.head7 === 'string' && /^[a-fA-F0-9]{7}$/.test(row.head7) && category(row.category, ['reviewer_missing', 'fixer_missing', 'awaiting_adjudication', 'adjudicating', 'fixer_push_disabled', 'missing_escalation', 'disputed', 'unknown'])))) :
          sha(row.green) && sha(row.notified) && !!(row.green || row.notified) && Array.isArray(row.required_checks) && row.required_checks.length <= 50 && row.required_checks.every(label)
      if (!valid) throw invalidResponse('records')
    }
    if (kind === 'main_ci' && s.status === 'available' && s.items.length !== 1) throw invalidResponse('records')
  }
  return data
}

function Records({ loop, known }) {
  const query = useQuery({ queryKey: [ID, 'records', loop || ''], enabled: !!loop && known,
    queryFn: async () => validateRecords(await call('/records?loop=' + encodeURIComponent(loop)), loop),
    staleTime: 30000, refetchInterval: 30000 })
  const state = useViewState(query, false, 60000)
  const data = known && query.data?.loop === loop ? query.data : null
  const reason = { malformed: 'malformed record', unsafe_file: 'unsafe file type', read_failed: 'read failed', too_large: 'read bound exceeded' }
  const group = (key, title, description, empty, render) => {
    const s = data?.[key]
    return jsxs('article', { className: 'min-w-0 rounded-md border border-(--ui-stroke-secondary) p-4', children: [
      jsx('h3', { className: 'm-0 text-sm font-medium', children: title }),
      jsx('p', { className: 'my-2 text-xs text-(--ui-text-secondary)', children: description }),
      !s ? null : s.status !== 'available' ? jsx(Muted, { text: s.status === 'missing' ? 'Missing · not recorded. History not read; no empty-history claim.' : 'Unreadable · ' + (reason[s.reason] || 'read failed') + '. History not read; no empty-history claim.' }) :
        !s.items.length ? jsx(Muted, { text: empty }) : jsxs('div', { className: 'flex min-w-0 flex-col gap-2', children: [
          s.items.length === 50 ? jsx(Muted, { text: 'Showing at most 50 recent records; older records may be omitted.' }) : null,
          s.items.map((item, index) => jsx('div', { className: 'min-w-0 break-words border-t border-(--ui-stroke-secondary) pt-2 text-xs', children: render(item) }, index))] })
    ] }, key)
  }
  return jsx(Section, { title: 'Local loop records', children: jsxs('div', { role: 'region', 'aria-label': 'Local loop records', className: 'flex min-w-0 flex-col gap-4', children: [
    jsx(Muted, { text: 'Read-only · ' + (loop || 'No loop selected') + '. Bounded local artifacts; no GitHub reads. Raw errors, payloads and credentials are withheld.' }),
    loop && known ? jsx(QueryStatus, { query, state, label: 'Local records' }) : jsx(Muted, { text: 'Local records: unavailable · no readable selected identity; records not read.' }),
    loop && !known ? jsx(Muted, { text: 'Selected loop is not readable in current discovery; records not read.' }) : null,
    group('failures', 'Unresolved gate failures', 'Failures to finish, not quiet gate declines. Includes repository-matched fallback records. Failure kind is the safe reason category.', 'No unresolved failures in the read stores.', item =>
      item.gate + ' · ' + item.kind + ' · ' + (item.pr ? '#' + item.pr : 'No PR') + (item.head ? ' @ ' + item.head.slice(0, 7) : '') + ' · ' + item.attempts + ' attempts · ' + item.redrives + ' re-drives · Last failure: ' + clock(item.last_at)),
    group('broker', 'Broker write audit', 'Recorded writes and push attempts, not a complete authorization-decision log. Attempts do not prove publication. Latest appends first; only the bounded tail is read.', 'No audit entries in the bounded read.', item =>
      item.role + ' · ' + item.operation + ' · #' + item.pr + ' · ' + item.phase + ' · ' + item.outcome + (item.head ? ' @ ' + item.head.slice(0, 7) : '') + ' · ' + clock(item.at)),
    group('main_ci', 'Main CI · local memory', 'Remembered watchdog heads, not current main CI. Their order and age are not recorded; no live check conclusions are implied.', '', item => jsxs('div', { className: 'flex min-w-0 flex-col gap-2', children: [
      jsx('div', { children: 'Last recorded green: ' + (item.green ? item.green.slice(0, 7) : 'Not recorded') }),
      jsx('div', { children: 'Last red notice: ' + (item.notified ? item.notified.slice(0, 7) : 'Not recorded') }),
      jsx('div', { children: 'Required checks (configured): ' + (item.required_checks.length ? item.required_checks.join(', ') : 'No explicit checks; host uses all checks') })] })),
    group('observer', 'Observer · local feed', 'Recorded notices and delivery memory, not independent proof of delivery. Digests may have no single target. Bodies, destinations and delivery identifiers are withheld.', 'No entries in the read observer memory.', item =>
      item.event + ' · ' + (item.number ? (item.issue ? 'Issue #' : '#') + item.number : 'No single target') + (item.head ? ' @ ' + item.head.slice(0, 7) : '') + ' · Recorded status: ' + item.status + ' · ' + item.attempts + ' attempts · Recorded at: ' + clock(item.at)),
    group('watchdog', 'Watchdog · local memory', 'Sweep stamps, retained heads and stall cooldown memory; not live running or health, nor current stalls. Cooldown heads have only seven characters and are not joined to current heads. Queue/lock keys and log prose are omitted.', 'No sweep, head or stall marks in the read memory.', item =>
      item.kind === 'sweep' ? 'Last recorded sweep: ' + clock(item.at) : item.kind === 'stall' ?
        'Stall memory · #' + item.pr + ' @ ' + item.head7 + ' · ' + item.category + ' · Cooldown stamp: ' + clock(item.at) :
        item.kind + ' · #' + item.pr + (item.head ? ' @ ' + item.head.slice(0, 7) : '') + ' · First observed: ' + (item.observed_at === null ? 'Not recorded' : clock(item.observed_at)) + ' · Last seen: ' + clock(item.at))
  ] }) })
}

// Hook status is host-owned; unknown never means paused, and the confirmation is opaque.
function validateHooks(data, loop, write = false) {
  const object = data && typeof data === 'object' && !Array.isArray(data)
  const bounded = value => typeof value === 'string' && value.length <= 400 && !/[\r\n\x00-\x1f]/.test(value)
  if (!object || data.loop !== loop || typeof data.repo !== 'string' ||
      !['armed', 'paused', 'unknown'].includes(data.state) || typeof data.eligible !== 'boolean' ||
      !bounded(data.reason) || typeof data.read_at !== 'number' || !Number.isFinite(data.read_at) || data.read_at < 0 ||
      !(data.confirmation === null || (typeof data.confirmation === 'string' && data.confirmation.length > 0 && data.confirmation.length <= 4096)) ||
      (data.eligible && (data.state === 'unknown' || !data.repo || !data.confirmation)) ||
      (data.state === 'unknown' && data.confirmation !== null) ||
      (write && (typeof data.ok !== 'boolean' || !bounded(data.answer) || !data.answer))) throw invalidResponse('hooks')
  // Only arm_action.plan's fixed public categories may reach the page, never diagnostics.
  const reasons = ['Hook state could not be verified.', 'Required loop hooks are missing.',
    'Loop hooks are mixed or not correctly wired; inspect them first.',
    'Hooks are paused; repair hook wiring before resuming.',
    'All loop hooks are active; repair hook wiring before resuming.',
    'All loop hooks are paused.', 'All loop hooks are armed.']
  return { ...data, reason: reasons.includes(data.reason) ? data.reason : reasons[0] }
}

// ``discoveryCurrent`` is the last verified loop read naming this loop; ``discoveryReading`` is a
// background re-read in flight. A re-read never hides what is shown (that made the section jump
// on every refresh): it only disables the write until the read lands.
function HooksControl({ loop, discoveryCurrent, discoveryReading = false }) {
  const q = useQuery({ queryKey: [ID, 'hooks', loop], enabled: !!loop,
    queryFn: async () => validateHooks(await call('/hooks?loop=' + encodeURIComponent(loop)), loop),
    refetchInterval: 30000 })
  const state = useViewState(q, false, 60000)
  const [pending, setPending] = useState(null)
  const [answer, setAnswer] = useState(null)
  const current = useRef(null)
  const targetRef = useRef(null)
  const busy = useRef(false)
  const consumed = useRef(null)
  const mounted = useRef(true)
  useEffect(() => { mounted.current = true; return () => { mounted.current = false } }, [])
  // Latest render is authoritative even for callbacks retained by a closing dialog.
  current.current = { loop, q, discoveryCurrent, discoveryReading }
  const offered = () => {
    const latest = current.current
    return mounted.current && latest.loop === loop && latest.discoveryCurrent &&
      trackedViewState(latest.q, false, 60000) === 'verified' &&
      latest.q.data?.loop === loop && latest.q.data?.eligible === true &&
      ['armed', 'paused'].includes(latest.q.data.state) &&
      !(consumed.current?.data === latest.q.data && consumed.current?.at === latest.q.dataUpdatedAt)
  }
  const allowed = () => offered() && !current.current.discoveryReading && !current.current.q.isFetching
  const cancel = () => { targetRef.current = null; setPending(null) }
  useEffect(() => { cancel(); setAnswer(null) }, [loop])
  const ask = () => {
    if (busy.current || !allowed()) return
    const target = { loop, action: q.data.state === 'armed' ? 'pause' : 'resume',
      confirmation: q.data.confirmation, data: q.data, at: q.dataUpdatedAt }
    targetRef.current = target
    setAnswer(null)
    setPending(target)
  }
  const confirm = async target => {
    if (busy.current || !target || targetRef.current !== target) return
    const latest = current.current.q
    if (!allowed() || target.loop !== current.current.loop || target.data !== latest.data ||
        target.at !== latest.dataUpdatedAt || target.confirmation !== latest.data?.confirmation) {
      cancel()
      setAnswer('Confirmation expired. Read hook status again before confirming.')
      return
    }
    busy.current = true
    consumed.current = { data: latest.data, at: latest.dataUpdatedAt }
    try {
      const result = validateHooks(await call('/hooks', { method: 'POST', body: {
        loop: target.loop, action: target.action, confirmation: target.confirmation } }), target.loop, true)
      if (mounted.current && current.current.loop === target.loop && targetRef.current === target) {
        setAnswer(result.ok && result.state === (target.action === 'pause' ? 'paused' : 'armed')
          ? 'Backend verified webhook delivery ' + result.state + ' for loop ' + target.loop + '.'
          : 'The backend could not confirm the requested change. Read hook status again.')
      }
    } catch (error) {
      const failure = retryFailure(error)
      const text = error?.code === 'INVALID_RESPONSE' ? 'The hook answer could not be verified. Read hook status again.'
        : failure.status === 409 ? 'HTTP 409 · Confirmation refused: hook state changed. Read hook status and confirm again.'
        : failure.status === 422 ? 'HTTP 422 · Hook change refused. Read hook status before trying again.'
        : 'Hook change could not be verified. Check the connection and read hook status again.'
      if (mounted.current && current.current.loop === target.loop && targetRef.current === target) setAnswer(text)
    } finally {
      busy.current = false
      if (targetRef.current === target) cancel()
      queryClient.invalidateQueries({ queryKey: [ID, 'hooks', target.loop] })
      queryClient.invalidateQueries({ queryKey: [ID, 'health', target.loop] })
    }
  }
  const awaitingRead = consumed.current?.data === q.data && consumed.current?.at === q.dataUpdatedAt
  const verified = state === 'verified' && discoveryCurrent && !awaitingRead
  return jsx(Section, { title: 'Webhook delivery', children: jsxs('div', {
    className: 'flex min-w-0 flex-col gap-2', children: [
      jsx(QueryStatus, { query: q, state: awaitingRead ? 'stale' : state, label: 'Webhook delivery' }),
      jsx(Muted, { text: verified ? 'Loop ' + loop + ' · ' + (q.data?.state || 'unknown') + ' · ' + q.data.reason : 'Current webhook delivery state unknown. Read status before changing it.' }),
      jsx(Muted, { text: 'Pausing stops webhook delivery, not in-flight turns. The sweeper may recover events while hooks are paused; this is not a full execution stop.' }),
      offered() && !busy.current ? jsx(Button, { size: 'xs', variant: 'ghost', onClick: ask, disabled: !allowed(),
        children: q.data.state === 'armed' ? 'Pause webhook delivery' : 'Resume webhook delivery' }) : null,
      answer ? jsx('div', { role: 'status', className: 'break-words text-xs text-(--ui-text-secondary)', children: answer }) : null,
      pending && pending.loop === loop ? jsx(ConfirmDialog, { open: true,
        title: pending.action === 'pause' ? 'Pause webhook delivery?' : 'Resume webhook delivery?',
        description: (pending.action === 'pause' ? 'Pause' : 'Resume') + ' webhook delivery for loop ' + pending.loop +
          '. Pausing stops GitHub webhook delivery, not in-flight turns. Paused hooks deliver no new events to queue. The sweeper may recover events even while paused. Resuming allows new webhook delivery; it does not restart completed turns.',
        confirmLabel: pending.action === 'pause' ? 'Pause delivery' : 'Resume delivery',
        busyLabel: 'Checking hook change…', cancelLabel: 'Cancel', onClose: () => { if (targetRef.current === pending) cancel() }, onConfirm: () => confirm(pending) }) : null
    ] }) })
}

// The host owns every one-shot eligibility decision. A preview is consumed on submission,
// including uncertain outcomes; a new explicit read is required before any next action.
function validateAction(data, target, write = false) {
  const bounded = v => typeof v === 'string' && v.length <= 400 && !/[\x00-\x1f]/.test(v)
  const sha = v => typeof v === 'string' && /^[0-9a-fA-F]{40}$/.test(v)
  // A dependency action names a second issue and binds no PR head; every other action has no on.
  const deps = DEPS_ACTIONS.includes(target.action)
  if (!data || typeof data !== 'object' || Array.isArray(data) || data.loop !== target.loop ||
      !bounded(data.repo) || !bounded(data.reason) || !Number.isFinite(data.read_at) || data.read_at < 0 ||
      !(data.head === '' || sha(data.head))) throw invalidResponse('action')
  if (write) {
    if (!['verified', 'partial', 'unknown', 'stale', 'refused'].includes(data.status) ||
        typeof data.ok !== 'boolean' || data.ok !== (data.status === 'verified') ||
        (data.status === 'verified' && (data.head !== target.head || data.repo !== target.repo))) throw invalidResponse('action')
  } else if (data.action !== target.action || data.pr !== target.pr || data.seat !== target.seat ||
      (deps ? data.on !== target.on : data.on !== undefined && data.on !== null) ||
      typeof data.eligible !== 'boolean' || !(data.confirmation === null || (!data.eligible && data.confirmation === '') ||
        (typeof data.confirmation === 'string' && data.confirmation.length > 0 && data.confirmation.length <= 4096)) ||
      (data.eligible && (!data.repo || !data.confirmation ||
        (deps ? data.head !== '' : !sha(data.head) || !['escalate', 'cancel'].includes(data.action)))) ||
      (!data.eligible && data.confirmation !== null && data.confirmation !== '')) throw invalidResponse('action')
  return data
}

function actionReason(reason) {
  // Reasons are host-bounded, but never echo paths, credentials or arbitrary transport text.
  return reason && !/(?:\/|\\|gh[pousr]_|github_pat_|Bearer|token=)/i.test(reason)
    ? reason : 'The host refused this action. Read a fresh preview for the current target.'
}

const ACTION_NOUN = { escalate: 'escalation', cancel: 'cancel', depends: 'dependency', waive: 'waiver' }

// What a dependency target says, in the preview and the dialog: B waits on A, or the waiver.
function depsLine(t) {
  return t.action === 'depends' ? '#' + t.pr + ' waits on #' + t.on : 'waive: #' + t.pr + ' no longer waits on #' + t.on
}

// ``discoveryReading`` is a background loop re-read: controls stay in place but cannot confirm.
function ActionsControl({ loop, discoveryCurrent, discoveryReading = false }) {
  const [action, setAction] = useState('escalate')
  const [prText, setPrText] = useState('')
  const [onText, setOnText] = useState('')
  const [seat, setSeat] = useState('reviewer')
  const [preview, setPreview] = useState(null)
  const [pending, setPending] = useState(null)
  const [answer, setAnswer] = useState('')
  const [reading, setReading] = useState(false)
  // What the user sees reads writing; busy is the synchronous guard handlers check, so a second
  // click in the same tick, before writing has rendered, cannot submit again (#371, #3043).
  const [writing, setWriting] = useState(false)
  const current = useRef(null)
  const generation = useRef(0)
  const busy = useRef(false)
  const mounted = useRef(true)
  const activeDialog = useRef(null)
  const number = text => /^[1-9][0-9]*$/.test(text) && Number.isSafeInteger(Number(text)) ? Number(text) : null
  const pr = number(prText)
  const deps = DEPS_ACTIONS.includes(action)
  const cancelling = action === 'cancel'
  const on = deps ? number(onText) : null
  // Only the dependency actions carry on: every other body keeps exactly its five keys. Cancel
  // takes an optional seat (null: every open run at the PR's head); escalation takes none. Every
  // action this page offers needs a PR or issue number (#3042: drain and re-review stay on the CLI).
  const target = deps ? { loop, action, pr, seat: null, on }
    : { loop, action, pr, seat: cancelling ? seat : null }
  current.current = { target, discoveryCurrent, discoveryReading, preview }
  useEffect(() => { mounted.current = true; return () => { mounted.current = false; generation.current++ } }, [])
  const reset = () => {
    generation.current++; activeDialog.current = null; setPending(null); setPreview(null); setAnswer(''); setReading(false)
  }
  useEffect(() => { reset(); setPrText(''); setOnText('') }, [loop])
  const choose = next => {
    reset()
    if (next !== action) { setAction(next); setOnText(''); if (DEPS_ACTIONS.includes(next) !== deps) setPrText('') }
    setSeat(next === 'cancel' ? null : 'reviewer')
  }
  const state = useViewState(preview || { data: undefined }, false, 60000)
  const sameTarget = t => [...new Set([...Object.keys(current.current.target), ...Object.keys(t)])]
    .every(key => current.current.target[key] === t[key])
  const offered = p => mounted.current && p && current.current.preview === p && sameTarget(p.target) &&
    current.current.discoveryCurrent && trackedViewState(p, false, 60000) === 'verified' && p.data.eligible
  const allowed = p => offered(p) && !current.current.discoveryReading
  const read = async () => {
    if (busy.current || !discoveryCurrent || discoveryReading || !pr || (deps && !on)) return
    reset(); const version = generation.current; const selected = { ...target }; setReading(true)
    try {
      const path = '/actions?loop=' + encodeURIComponent(loop) + '&action=' + action +
        '&pr=' + pr + (cancelling && seat ? '&seat=' + seat : '') + (deps ? '&on=' + on : '')
      const data = validateAction(await call(path), selected)
      if (mounted.current && generation.current === version && sameTarget(selected))
        setPreview({ data, target: selected, dataUpdatedAt: Date.now(), isError: false })
    } catch (error) {
      if (mounted.current && generation.current === version) setAnswer(safeError(error))
    } finally { if (mounted.current && generation.current === version) setReading(false) }
  }
  const ask = () => {
    if (busy.current || !allowed(preview)) return
    const dialog = { offer: preview }
    activeDialog.current = dialog; setPending(dialog)
  }
  const cancel = p => { if (activeDialog.current === p) { activeDialog.current = null; setPending(null) } }
  const confirm = async dialog => {
    const p = dialog.offer
    if (busy.current || activeDialog.current !== dialog || !allowed(p)) { cancel(dialog); return }
    busy.current = true; setWriting(true)
    const version = ++generation.current
    activeDialog.current = null; setPending(null); setPreview(null)
    setAnswer('Checking action outcome…')
    try {
      const data = validateAction(await call('/actions', { method: 'POST', body: {
        ...p.target, confirmation: p.data.confirmation } }), { ...p.target, head: p.data.head, repo: p.data.repo }, true)
      const t = p.target
      if (mounted.current && generation.current === version && sameTarget(t)) setAnswer(data.status === 'verified'
        ? (t.action === 'depends' ? 'Backend verified the dependency for loop ' + t.loop + ': #' + t.pr + ' waits on #' + t.on + '.'
          : t.action === 'waive' ? 'Backend verified the waiver for loop ' + t.loop + ': #' + t.pr + ' no longer waits on #' + t.on + '.'
            : 'Backend verified ' + (t.action === 'cancel' ? 'cancel' : 'escalation') + ' for loop ' + t.loop + ' · #' + t.pr + ' @ ' + data.head + '.' +
              (t.action === 'cancel' ? ' Only Retry re-arms a cancelled run.' : ''))
        : t.action === 'cancel' && data.status === 'partial'
          ? 'Cancel outcome: partial. The stop was requested, not finished: the worker stops the running turn within seconds. No follow-up action is available until a fresh safe preview.'
          : 'Action outcome: ' + data.status + '. No follow-up action is available until a fresh safe preview. ' + actionReason(data.reason))
    } catch (error) {
      // Only the host's stale/refused detail proves nothing was written: both are refused before
      // any write. Every other failure, including another 409, may have written.
      const failure = retryFailure(error)
      if (mounted.current && generation.current === version) setAnswer(failure.status === 409 && failure.detail === ACTION_STALE
        ? 'HTTP 409 · Confirmation refused: the target changed since the preview, so nothing was ' +
          ({ cancel: 'cancelled', escalate: 'escalated' }[p.target.action] || 'recorded') + '. Read a fresh preview.'
        : 'Action outcome could not be verified. It may have written. Read a fresh safe preview before any follow-up action.')
    } finally {
      busy.current = false
      if (mounted.current) setWriting(false)
      for (const kind of ['now', 'pr', 'overview']) queryClient.invalidateQueries({ queryKey: kind === 'overview' ? [ID, kind] : [ID, kind, p.target.loop] })
      // A dependency write (or one that may have written) re-reads the list it changed.
      if (DEPS_ACTIONS.includes(p.target.action)) queryClient.invalidateQueries({ queryKey: [ID, 'deps', p.target.loop] })
    }
  }
  const button = (label, onClick, disabled = false, pressed) => jsx(Button, { size: 'xs',
    variant: pressed ? 'secondary' : 'ghost', 'aria-pressed': pressed, className: 'self-start', onClick, disabled, children: label }, label)
  const scope = t => t.seat ? 'seat ' + t.seat : 'every seat'
  return jsx(Section, { title: 'One-shot actions', children: jsxs('div', {
    className: 'flex min-w-0 flex-col gap-4 rounded-md border border-(--ui-stroke-secondary) p-4', children: [
      jsx(Muted, { text: 'Preview a target independently of Right now — including an open PR whose previous turn completed. The host checks eligibility; a run label is not permission.' }),
      // Escalation, cancel and the issue-dependency actions can be honoured from this host (see
      // one_shot_action.plan). A control that can never be eligible is not drawn: re-review and
      // drain are named as unavailable and stay on the CLI rather than offering a button whose
      // only outcome is a refusal.
      jsxs('div', { className: 'flex flex-wrap items-center gap-2', children: [
        button('Escalate', () => choose('escalate'), writing, action === 'escalate'),
        button('Cancel runs', () => choose('cancel'), writing, cancelling),
        button('Declare dependency', () => choose('depends'), writing, action === 'depends'),
        button('Waive dependency', () => choose('waive'), writing, action === 'waive'),
        ...['Re-review', 'Drain queue'].map(label => jsx(Badge, { size: 'xs', variant: 'muted', children: label + ' · host CLI only' }, label))] }),
      jsx('label', { className: 'flex min-w-0 max-w-sm flex-col gap-2 text-xs', children: jsxs('span', { className: 'flex flex-col gap-2', children: [
        deps ? 'Issue number · the issue that waits' : 'PR number · required',
        jsx(Input, { 'aria-label': deps ? 'Waiting issue number' : 'Action PR number', inputMode: 'numeric', value: prText,
          disabled: writing, placeholder: deps ? 'e.g. 42' : 'e.g. 937', onChange: e => { reset(); setPrText(e.target.value) } })] }) }),
      deps ? jsx('label', { className: 'flex min-w-0 max-w-sm flex-col gap-2 text-xs', children: jsxs('span', { className: 'flex flex-col gap-2', children: [
        'Waits on issue · the prerequisite', jsx(Input, { 'aria-label': 'Waits on issue', inputMode: 'numeric', value: onText,
          disabled: writing, placeholder: 'e.g. 41', onChange: e => { reset(); setOnText(e.target.value) } })] }) }) : null,
      cancelling ? jsxs('div', { className: 'flex min-w-0 flex-col gap-2 text-xs', children: [
        'Which runs · every open run at the PR\'s head, or one seat\'s',
        jsx('div', { role: 'group', 'aria-label': 'Cancel seat', className: 'flex flex-wrap items-center gap-1', children:
          [null, ...CANCEL_SEATS].map(choice => button(choice || 'All seats', () => { reset(); setSeat(choice) }, writing, seat === choice)) })] }) : null,
      jsx(Muted, { text: action === 'depends'
        ? 'Declaring records that the waiting issue\'s fix is held until the prerequisite\'s implementation is merged into the loop\'s base. The host refuses a self-dependency, a cycle, a pull request or an issue it cannot read in this repository, and writes nothing. Confirmation is bound to the issue\'s current dependency record.'
        : action === 'waive'
          ? 'Waiving removes a declared dependency and records the waiver as desktop, with when; the next watchdog sweep releases the waiting issue if nothing else holds it. Confirmation is bound to the issue\'s current dependency record.'
          : cancelling
            ? 'Cancel stops exactly the runs the preview lists: queued runs end at once and a running turn is asked to stop. Only Retry re-arms a cancelled run. If any of those runs starts, ends or appears after the preview, the confirmation is refused and nothing is cancelled.'
            : 'Escalation parks this head against further review and fix, and spends an adjudicator turn to request a ruling. Confirmation names the exact head. The core already binds a confirmed head (re-review) and queue (drain), but the page\'s controls for them are not wired yet; hermes dk review and hermes dk drain still run them.' }),
      button(reading ? 'Reading preview…' : 'Preview ' + ACTION_NOUN[action], read, reading || writing || !discoveryCurrent || discoveryReading || !pr || (deps && !on)),
      preview ? jsxs('div', { role: 'status', className: 'flex min-w-0 flex-col gap-2 break-words text-xs', children: [
        jsx(Badge, { size: 'xs', variant: state === 'verified' && preview.data.eligible ? 'muted' : 'warn', children: state !== 'verified' ? 'Preview expired · read again' : preview.data.eligible ? 'Host eligible' : 'Host refused' }),
        jsx('div', { className: 'break-words', children: 'Loop ' + preview.target.loop + ' · ' + preview.data.repo + (DEPS_ACTIONS.includes(preview.target.action)
          ? ' · ' + depsLine(preview.target)
          : (preview.target.pr ? ' · #' + preview.target.pr : ' · ' + preview.target.seat) +
            (preview.target.action === 'cancel' ? ' · ' + scope(preview.target) : '') + ' · head ' + (preview.data.head || 'unavailable')) }),
        // A cancel or dependency preview's reason says exactly what it would do; show it when eligible too.
        !preview.data.eligible || preview.target.action === 'cancel' || DEPS_ACTIONS.includes(preview.target.action)
          ? jsx('div', { children: actionReason(preview.data.reason) }) : null,
        offered(preview) ? button('Confirm ' + ACTION_NOUN[preview.target.action], ask, !allowed(preview)) : null] }) : null,
      answer ? jsx('div', { role: 'status', className: 'break-words text-xs text-(--ui-text-secondary)', children: answer }) : null,
      pending && offered(pending.offer) ? jsx(ConfirmDialog, { open: true, ...actionDialogText(pending.offer),
        busyLabel: 'Checking action…', onClose: () => cancel(pending), onConfirm: () => confirm(pending) }) : null
    ] }) })
}
// The confirmation each one-shot action asks for, naming exactly what the host will do.
function actionDialogText(offer) {
  const t = offer.target
  const where = 'Loop ' + t.loop + ' · ' + offer.data.repo + ' · '
  if (t.action === 'depends') return { title: 'Declare this dependency?', confirmLabel: 'Record dependency', cancelLabel: 'Cancel',
    description: where + depsLine(t) + '. Records that issue ' + t.pr + '\'s fix waits until issue ' + t.on + '\'s implementation is merged into the loop\'s base. A fix turn already queued for it is held at launch and publish until then; one already running is not recalled. A waiver releases it. If the issue\'s dependency record changes before you confirm, nothing is written. Equivalent CLI: hermes dk depends --loop ' + t.loop + ' --issue ' + t.pr + ' --on ' + t.on + '.' }
  if (t.action === 'waive') return { title: 'Waive this dependency?', confirmLabel: 'Remove dependency', cancelLabel: 'Cancel',
    description: where + depsLine(t) + '. Removes the declared dependency and records the waiver as desktop, with when; the next watchdog sweep releases issue ' + t.pr + ' if nothing else holds it. If the issue\'s dependency record changes before you confirm, nothing is written. Equivalent CLI: hermes dk depends --loop ' + t.loop + ' --issue ' + t.pr + ' --waive ' + t.on + '.' }
  if (t.action === 'cancel') return { title: 'Cancel these runs?', confirmLabel: 'Cancel runs', cancelLabel: 'Keep runs',
    description: where + 'PR #' + t.pr + ' · head ' + offer.data.head + ' · ' + (t.seat ? 'seat ' + t.seat : 'every seat') + '. ' +
      actionReason(offer.data.reason) + '. Queued runs end at once; a running turn is asked to stop, and a partial result means the stop was requested, not finished. Only Retry re-arms a cancelled run. If any of these runs changed since the preview, nothing is cancelled. Equivalent CLI: hermes dk cancel --loop ' + t.loop + ' --pr ' + t.pr + (t.seat ? ' --seat ' + t.seat : '') + '.' }
  return { title: 'Escalate this PR?', confirmLabel: 'Escalate PR', cancelLabel: 'Cancel',
    description: where + 'PR #' + t.pr + ' · head ' + offer.data.head +
      ' · seat adjudicator. Escalation parks this head against further review and fix, and spends an adjudicator turn to request a ruling. Queued review or fix work is retired when the adjudicator claims it. A verified result means parked awaiting adjudication, not a completed ruling. This is not a re-review and does not replace a reviewer verdict. Equivalent CLI: hermes dk escalate --loop ' + t.loop + ' --pr ' + t.pr + '.' }
}

// Declared issue dependencies (#1301). Every nested row is validated before caching; an
// unavailable record is never a verified empty list, and why is a bounded host sentence.
function validateDeps(data, loop) {
  const object = settingsObject
  const count = v => Number.isSafeInteger(v) && v >= 0
  const issue = v => Number.isSafeInteger(v) && v > 0
  const line = v => typeof v === 'string' && v.length > 0 && v.length <= 240 &&
    !/[\x00-\x1f\x7f/\\]|gh[pousr]_|github_pat_|bearer|token/i.test(v)
  const who = v => v === null || (typeof v === 'string' && /^[a-z][a-z0-9_-]{0,31}$/.test(v))
  const when = v => v === null || (typeof v === 'string' && /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$/.test(v))
  // Waivers (#1301) arrive as a group or not at all (an older host); never half of one.
  const waivers = ['waivers', 'waivers_available', 'waivers_total'].filter(key => data?.[key] !== undefined).length
  if (object(data) && waivers && (waivers !== 3 || typeof data.waivers_available !== 'boolean' ||
      !count(data.waivers_total) || !Array.isArray(data.waivers) || data.waivers.length !== Math.min(data.waivers_total, 50) ||
      (!data.waivers_available && data.waivers_total !== 0) || data.waivers.some(w => !object(w) || !issue(w.issue) ||
      !issue(w.on) || w.issue === w.on || !who(w.by) || !when(w.at)))) throw invalidResponse('deps')
  if (!object(data) || data.loop !== loop || typeof data.repo !== 'string' || !data.repo ||
      typeof data.available !== 'boolean' || !count(data.total) || !Array.isArray(data.deps) ||
      data.deps.length !== Math.min(data.total, 50) || typeof data.read_at !== 'number' ||
      !Number.isFinite(data.read_at) || data.read_at < 0 || (!data.available && data.total !== 0)) throw invalidResponse('deps')
  for (const row of data.deps) {
    if (!object(row) || !issue(row.issue) || !issue(row.on) || row.issue === row.on ||
        !['met', 'waiting', 'unknown'].includes(row.state) || !line(row.why) || !who(row.by) || !when(row.at)) throw invalidResponse('deps')
  }
  return data
}

// One query for the dependency list: the page section reads it, the drawer only subscribes.
function depsQuery(loop, enabled) {
  return { queryKey: [ID, 'deps', loop || ''], enabled,
    queryFn: async () => validateDeps(await call('/deps?loop=' + encodeURIComponent(loop)), loop),
    staleTime: DEPS_STALE_MS, refetchOnWindowFocus: false }
}

const DEPS_TONE = { met: 'success', waiting: 'muted', unknown: 'warn' }

function depsRows(rows) {
  return jsx('div', { className: 'flex min-w-0 flex-col gap-2', children: rows.map(row => jsxs('div', {
    className: 'flex min-w-0 flex-wrap items-center gap-2 border-t border-(--ui-stroke-secondary) pt-2 text-xs', children: [
      jsx(Badge, { size: 'xs', variant: DEPS_TONE[row.state], children: row.state }),
      jsx('span', { className: 'font-medium', children: '#' + row.issue + ' waits on #' + row.on }),
      jsx('span', { className: 'min-w-0 flex-1 break-words text-(--ui-text-secondary)', children: row.why }),
      jsx('span', { className: 'text-(--ui-text-tertiary)', children: 'Declared by ' + (row.by || 'not recorded') + (row.at ? ' · ' + row.at : '') })] }, row.issue + ':' + row.on)) })
}

// A waiver as the CLI lists it: who waived it and when, or that either was not recorded.
function waiverLine(w) {
  return '#' + w.issue + ' no longer waits on #' + w.on + ' — waived by ' + (w.by || 'not recorded') + ' at ' + (w.at || 'a time not recorded')
}

function waiverRows(waivers) {
  return jsx('div', { className: 'flex min-w-0 flex-col gap-1', children: waivers.map(w =>
    jsx('div', { className: 'break-words text-xs text-(--ui-text-secondary)', children: waiverLine(w) }, 'waived:' + w.issue + ':' + w.on)) })
}

function Dependencies({ loop, known }) {
  // Its own key and policy: GitHub is read per prerequisite, so no polling, no socket
  // invalidation (not in HINT_QUERIES or GAPPED_QUERIES) and no focus refetch; Refresh asks again.
  const query = useQuery(depsQuery(loop, !!loop && known))
  const data = known && query.data?.loop === loop ? query.data : null
  const state = useViewState(query, !!data && data.available && data.total === 0, DEPS_STALE_MS)
  const waived = data && data.waivers_available ? data.waivers : []
  return jsx(Section, { title: 'Issue dependencies', children: jsxs('div', { role: 'region', 'aria-label': 'Issue dependencies', className: 'flex min-w-0 flex-col gap-2', children: [
    jsx(Muted, { text: 'Declared by an operator: the waiting issue\'s fix is held until the prerequisite\'s implementation is merged into the base. Each row reads GitHub, so this list is read when the loop is selected and on Refresh, never polled. Unknown means GitHub could not answer, and it holds the issue too.' }),
    loop && known ? jsx(QueryStatus, { query, state, label: 'Issue dependencies' }) : jsx(Muted, { text: 'Issue dependencies: unavailable · no readable selected identity; not read.' }),
    loop && known ? jsx(Button, { size: 'xs', variant: 'ghost', className: 'self-start', disabled: query.isFetching, onClick: () => query.refetch(),
      children: query.isFetching ? 'Refreshing…' : 'Refresh dependencies' }) : null,
    data && !data.available ? jsx(Muted, { text: 'Dependency record unavailable · not read. This is not a claim that none are declared.' }) : null,
    data && data.available && !data.total ? jsx(Muted, { text: state === 'verified-empty' ? 'No issue dependencies declared for this loop.' : 'No issue dependencies were declared in the last good read; not current.' }) : null,
    data && data.deps.length < data.total ? jsx(Muted, { text: 'Showing ' + data.deps.length + ' of ' + data.total + ' declared dependencies.' }) : null,
    data && data.deps.length ? depsRows(data.deps) : null,
    data && data.waivers_available === false ? jsx(Muted, { text: 'Waiver history unavailable · not read. This is not a claim that none were waived.' }) : null,
    waived.length ? waiverRows(waived) : null,
    data && waived.length < (data.waivers_total || 0) ? jsx(Muted, { text: 'Showing ' + waived.length + ' of ' + data.waivers_total + ' waivers.' }) : null,
    data && data.waivers_available === undefined ? jsx(Muted, { text: 'Waivers are not reported by this host version.' }) : null,
    jsx(Muted, { text: 'A waiver removes the dependency and keeps who waived it and when. Declare or waive one under One-shot actions.' })
  ] }) })
}

/** The drawer's issue dependencies (#1301): the issue this number speaks for, as the host's
 *  ledger says (the number itself for an issue the fixer worked, or the issue a fix PR was opened
 *  for), and its rows from the page's dependency read. The drawer subscribes to that cached read
 *  and never starts one, so opening it reads GitHub no more than the page already did. */
function DrawerDeps({ loop, pr, d }) {
  const query = useQuery(depsQuery(loop, false))
  const data = query.data?.loop === loop ? query.data : null
  const state = useViewState(query, false, DEPS_STALE_MS)
  const n = d.issue
  const body = []
  if (n === undefined) body.push(jsx(Muted, { text: 'Issue context unknown: the ledger did not say which issue #' + pr + ' belongs to, so no issue dependencies are shown.' }, 'unknown'))
  else if (n === null) body.push(jsx(Muted, { text: 'No issue context: the ledger records no issue fix for #' + pr + ', so no issue dependencies are shown.' }, 'none'))
  else {
    body.push(jsx(Muted, { text: (n === pr ? 'Issue #' + n + ', worked by the issue fixer.' : 'This PR is the issue fix for #' + n + ', as the ledger recorded it.') }, 'context'))
    const involved = rows => rows.filter(row => row.issue === n || row.on === n)
    if (!data) body.push(jsx(Muted, { text: 'Dependencies for #' + n + ': not read · the page section Issue dependencies reads them; the drawer does not start a read.' }, 'unread'))
    else {
      body.push(jsx(Muted, { text: state === 'stale' ? 'From the last good dependency read; not current. Refresh under Issue dependencies.'
        : 'From the page dependency read · read ' + ago(data.read_at) }, 'read'))
      const rows = data.available ? involved(data.deps) : []
      if (!data.available) body.push(jsx(Muted, { text: 'Dependency record unavailable · not read. This is not a claim that #' + n + ' has none.' }, 'unavailable'))
      else if (rows.length) body.push(jsx('div', { children: depsRows(rows) }, 'rows'))
      else if (data.deps.length === data.total) body.push(jsx(Muted, { text: 'No declared dependency involves #' + n + '.' }, 'empty'))
      else body.push(jsx(Muted, { text: 'None of the ' + data.deps.length + ' dependencies read involve #' + n + '; ' + (data.total - data.deps.length) + ' more were not read.' }, 'partial'))
      if (rows.length && data.deps.length < data.total) body.push(jsx(Muted, { text: 'Only ' + data.deps.length + ' of ' + data.total + ' dependencies were read; #' + n + ' may have more.' }, 'cut'))
      const waived = data.waivers_available ? involved(data.waivers) : []
      if (data.waivers_available === false) body.push(jsx(Muted, { text: 'Waiver history unavailable · not read.' }, 'waivers-unavailable'))
      if (waived.length) body.push(jsx('div', { children: waiverRows(waived) }, 'waivers'))
      // The host lists the first 50 waivers only (#2476): say so here, as for declared ones.
      const unread = data.waivers_available ? data.waivers_total - data.waivers.length : 0
      if (unread > 0) body.push(jsx(Muted, { text: waived.length
        ? 'Only ' + data.waivers.length + ' of ' + data.waivers_total + ' waivers were read; #' + n + ' may have more.'
        : 'None of the ' + data.waivers.length + ' waivers read involve #' + n + '; ' + unread + ' more were not read.' }, 'waivers-cut'))
    }
  }
  return jsx(Section, { title: 'Issue dependencies', children: jsx('div', { role: 'region', 'aria-label': 'Drawer issue dependencies', className: 'flex min-w-0 flex-col gap-2', children: body }) })
}

/** Passive strip: independent discovery and the exact page query, never page action rows.
 * Selection is local; no focus handoff, toast baseline, navigation or mutation is mounted. */
function RightNowPane() {
  const loops = useLoops()
  const configured = loops.data?.loops || []
  const readable = configured.filter(item => !item.unreadable)
  const [chosen, setChosen] = useState('')
  const selected = chosen ? readable.find(item => item.id === chosen) : readable[0]
  const loop = selected?.id || ''
  const now = useNow(loop)
  const loopsState = useViewState(loops, !configured.length)
  const runs = now.data?.runs || []
  const state = useViewState(now, !runs.length && !Object.values(now.data?.counts || {}).some(n => n > 0), 60000)
  const noLedger = now.data?.available === false
  const displayState = noLedger ? 'unavailable' : state
  // Remember the first displayed identity too: discovery reorder/removal must not silently
  // replace its runs with another loop before the operator ever touches the selector.
  useEffect(() => { if (!chosen && loop) setChosen(loop) }, [chosen, loop])
  return jsxs('div', {
    className: 'h-full min-h-0 min-w-0 overflow-y-auto p-2 text-xs',
    role: 'region',
    'aria-label': 'Diaktoros Right now',
    tabIndex: 0,
    children: [
      jsxs('div', { className: 'flex flex-wrap items-center gap-2', children: [
        jsx('h2', { className: 'font-medium', children: 'Right now' }),
        jsx(Muted, { text: 'Read-only · ' + (loop || chosen || 'no readable loop') }),
        readable.length > 1 || (chosen && !selected) ? jsx('select', {
          'aria-label': 'Right now loop', value: chosen || loop,
          className: 'min-w-0 max-w-full rounded border border-(--ui-stroke-secondary) bg-(--ui-bg-editor) text-xs',
          onChange: event => setChosen(event.target.value),
          children: [chosen && !selected ? jsx('option', { value: chosen, children: chosen + ' · not read' }, chosen) : null,
            ...readable.map(item => jsx('option', { value: item.id, children: item.id }, item.id))]
        }) : null
      ] }),
      loopsState !== 'verified' ? jsx(PassiveReadStatus, { query: loops, state: loopsState, label: 'Configured loops' }) : null,
      configured.filter(item => item.unreadable).map(item => jsx(Muted, {
        text: item.id + ' · config unreadable' + (item.reason ? ': ' + item.reason : '')
      }, item.id)),
      !loop ? jsx(Muted, { text: chosen ? chosen + ' · not read: selected loop is no longer readable or configured.' :
        loopsState === 'verified-empty' ? 'No loops configured.' : 'No readable loop selected; run status is not read.' }) : jsxs('div', {
        className: 'mt-2 flex min-w-0 flex-col gap-2', children: [
          jsx(PassiveReadStatus, { query: now, state: displayState, label: 'Right now', noLedger }),
          now.data && !noLedger ? jsx(Muted, { text: summary(now.data.counts) }) : null,
          !noLedger ? runs.map((run, index) => jsxs('div', {
            className: 'min-w-0 border-t border-(--ui-stroke-secondary) py-1', children: [
              jsxs('div', { className: 'flex flex-wrap items-center gap-2', children: [
                jsx('span', { className: 'font-mono text-(--ui-accent)', children: '#' + run.pr }),
                jsx('span', { children: run.seat }),
                jsx('span', { className: 'break-all font-mono text-(--ui-text-tertiary)', children: run.head || 'unknown' }),
                jsx(Badge, { size: 'xs', variant: 'muted', children: run.state })
              ] }),
              jsx('div', { className: 'mt-1 break-words text-(--ui-text-secondary)', children: run.why })
            ]
          }, index)) : null,
          displayState === 'verified-empty' ? jsx(Muted, { text: 'No active or recent failed runs recorded in this backend read.' }) : null
        ]
      })
    ]
  })
}

// Only read disclosure is reused: QueryStatus adds a Retry button to a failed, stale or
// unavailable read, and RunRow includes drawer/retry affordances. Neither belongs in a passive
// pane.
function PassiveReadStatus({ query, state, label, noLedger = false }) {
  return jsxs('div', { className: 'flex min-w-0 flex-col gap-1 py-1', children: [
    jsxs('div', { className: 'flex flex-wrap items-center gap-2', children: [
      jsx(Badge, { size: 'xs', variant: state === 'stale' || state === 'unavailable' ? 'warn' : 'muted', children: state }),
      jsx(Muted, { text: label + (state === 'loading' ? ': loading…' : state === 'unavailable' ? ': no verified data available.' :
        state === 'stale' ? ': showing last good data, not current status.' : ': backend read succeeded.') })
    ] }),
    noLedger ? jsx(Muted, { text: 'No run ledger available in the last successful backend read. Run counts are unavailable, not zero.' }) : null,
    query.data != null ? jsx(Muted, { text: 'Last good read: ' + lastGood(query) }) : null,
    query.isError ? jsx(Muted, { text: safeError(query.error) }) : null
  ] })
}

// The seat-turn window for one loop: its own /stats read and presentation. Page keeps the window
// selector and the loop selection and passes both in, so the query key is unchanged. It asks for
// the turns view only (#3035): the full report's usage, prices and cache would be read for nothing.
function SeatTurns({ loop, since }) {
  const stats = useQuery({
    queryKey: [ID, 'stats', loop, since],
    queryFn: () => readView('/stats?view=turns&since=' + since + '&loop=' + encodeURIComponent(loop), 'stats'),
    refetchInterval: 60000,
    enabled: !!loop
  })
  const turns = (stats.data && stats.data.turns) || {}
  const seats = Object.keys(turns).sort((a, b) => {
    const ia = SEATS.indexOf(a), ib = SEATS.indexOf(b)
    return (ia < 0 ? 99 : ia) - (ib < 0 ? 99 : ib)
  })
  const ran = seat => (turns[seat] && turns[seat].ran) || null
  const cards = []
  ;['reviewer', 'issue_fixer', 'fixer'].forEach(seat => {
    const r = ran(seat)
    if (r) cards.push(jsx(Card, { value: duration(r.median), label: 'median ' + seat.replace('_', ' ') + ' turn' }, seat))
  })
  const total = seats.reduce((n, seat) => n + turns[seat].turns, 0)
  cards.unshift(jsx(Card, { value: String(total), label: 'seat turns' }, 'total'))
  const seatRows = seats.map(seat => {
    const t = turns[seat], s = t.states || {}, r = t.ran, w = t.waited
    return [seat, String(t.turns), String(s.succeeded || 0), String(s.failed || 0),
      String(s.waiting || 0), otherStates(s), String(t.retried), duration(r && r.median), duration(r && r.max),
      duration(w && w.median)]
  })
  const statsReadState = useViewState(stats, total === 0)
  const noLedger = stats.data?.turns === null
  const statsState = noLedger ? 'unavailable' : statsReadState
  return jsx(Section, {
    title: 'Seat turns (' + since + ')',
    children: jsxs('div', {
      className: 'flex flex-col gap-2',
      children: [
        jsx(QueryStatus, { query: stats, state: statsState, label: 'Seat turns · ' + since, noLedger }),
        stats.data && !noLedger ? jsx('div', { className: 'grid grid-cols-2 gap-2 sm:grid-cols-4', children: cards }) : null,
        seatRows.length
        ? jsx(Table, {
            head: ['seat', 'turns', 'ok', 'failed', 'waiting', 'other', 'retried', 'ran (median)', 'ran (max)', 'waited (median)'],
            rows: seatRows
          })
        : statsState === 'verified-empty' ? jsx(Muted, { text: 'No turns in this window.' }) : null,
        jsx(Muted, {
          text: 'The table is the window above; today’s counts and any closed usage window are in Right now.'
        })]
    })
  })
}

function Page() {
  const [since, setSince] = useState('7d')
  const focus = useFocus()
  // The loop the chip reported: read once at mount, then followed through the same observed key,
  // so a handoff to an already-open page moves it too.
  const [chosen, setChosen] = useState(() => (focus.data && focus.data.loop) || '')
  // The drawer remembers which loop it was opened on, so switching loops closes it rather than
  // showing another loop's record for the same PR number.
  const [openPr, setOpenPr] = useState(null)
  // The run the operator asked to re-arm, holding the exact target the confirmation names; the
  // backend's answer to the last attempt, kept with the loop it was for (#3037); and whether one is
  // in flight (no double submission).
  const [pendingRetry, setPendingRetry] = useState(null)
  const [retryAnswer, setRetryAnswer] = useState(null)
  // A ref, not state: two clicks in the same tick both read the render's state, and only a ref
  // that is set synchronously stops the second request (#371: no double submission).
  const retryInFlight = useRef(false)
  // The one confirmation still open, by identity: a callback an older render kept posts only while
  // its own dialog is this one (#3037). Closing, replacing or a loop switch ends it at once. And
  // which attempt may still set the answer line (a newer confirmation supersedes a late reply).
  const openRetry = useRef(null)
  const retrySeq = useRef(0)
  const initialLoop = useRef('')
  const loops = useLoops()
  const overview = useOverview()
  const configured = (loops.data && loops.data.loops) || []
  // A loop whose config file did not load (#701) is shown by name and reason, but it is never
  // selectable: it has no repo, so every per-loop read for it would only fail.
  const list = configured.filter(l => !l.unreadable)
  const unreadable = configured.filter(l => l.unreadable)
  useEffect(() => {
    const id = focus.data && focus.data.loop
    if (id) setChosen(id)
  }, [focus.data])
  // Preserve the first displayed identity too: discovery reorder/removal never selects a new loop.
  if (!initialLoop.current && list[0]) initialLoop.current = list[0].id
  const loop = chosen || initialLoop.current || ''
  if (openRetry.current && openRetry.current.loop !== loop) openRetry.current = null
  // A confirmation is for the loop it was opened on: a switch, the chip's handoff included,
  // closes it (#3037).
  useEffect(() => { setPendingRetry(target => target && target.loop !== loop ? null : target) }, [loop])
  const now = useNow(loop)
  const runs = (now.data && now.data.runs) || []
  const loopsState = useViewState(loops, !configured.length)
  const overviewState = useViewState(overview, false, 60000)
  const nowState = useViewState(now, !runs.length && !Object.values(now.data?.counts || {}).some(n => n > 0), 60000)
  // /now carries whether its own ledger could be read; a missing ledger renders unavailable,
  // never a verified-empty "nothing running".
  const nowNoLedger = now.data?.available === false
  const nowDisplayState = nowNoLedger ? 'unavailable' : nowState
  // Every write control acts only on a verified loop read that still names the selected loop, and
  // not while discovery is read again (#3036): a hint may mean the loop was removed or broke.
  const discoveryCurrent = loopsState === 'verified' && list.some(item => item.id === loop)
  const discoveryOk = discoveryCurrent && !loops.isFetching
  const retryDiscovery = useRef(false)
  retryDiscovery.current = discoveryOk

  // Every Retry click goes through the SDK's ConfirmDialog, which names the real target: the loop,
  // PR, seat and head the backend would re-arm. The handler throws the backend's own refusal so the
  // dialog keeps it in view; on success the page shows the host's answer and the state read back,
  // and invalidates the reads that are now out of date.
  const askRetry = run => {
    if (!run.retry || !run.retry.eligible || !retryDiscovery.current) return
    retrySeq.current++
    setRetryAnswer(null)
    const target = { loop, pr: run.pr, seat: run.seat, head: run.retry.head, state: run.state,
      target: run.retry.target === 'issue' ? 'issue' : 'head' }
    openRetry.current = target
    setPendingRetry(target)
  }
  // A close is for its own dialog: one an older render kept leaves a newer dialog open (#3037).
  const closeRetry = target => {
    if (openRetry.current === target) openRetry.current = null
    setPendingRetry(current => current === target ? null : current)
  }
  const confirmRetry = async () => {
    const target = pendingRetry
    // A dialog a stale callback still holds, closed, replaced or left by a loop switch, sends
    // nothing, also after a return to its loop (#3037).
    if (!target || target !== openRetry.current || retryInFlight.current) return
    // Discovery changed or is being read again since the dialog opened: send nothing (#3036).
    if (!retryDiscovery.current) throw new Error('The loop list is being read again. Confirm once it has loaded.')
    retryInFlight.current = true
    const attempt = ++retrySeq.current
    const answered = (kind, text, runs = '') => {
      if (attempt === retrySeq.current) setRetryAnswer({ loop: target.loop, kind, text, runs })
    }
    answered('pending', 'Asking the host to re-arm #' + target.pr + ' ' + target.seat + '.')
    try {
      const answer = await postRetry({ loop: target.loop, pr: target.pr, seat: target.seat,
        head: target.head })
      if (!verifiedRetry(answer)) throw invalidResponse('retry')
      if (openRetry.current === target) openRetry.current = null
      answered('rearmed', answer.answer,
        (answer.runs || []).map(run => run.seat + ' ' + run.state).join(' · '))
      queryClient.invalidateQueries({ queryKey: [ID, 'now', target.loop] })
      queryClient.invalidateQueries({ queryKey: [ID, 'pr', target.loop, target.pr] })
      queryClient.invalidateQueries({ queryKey: [ID, 'overview'] })
    } catch (error) {
      const failure = retryFailure(error)
      // Only the host's own refusal, one of its documented statuses with its reason, is made
      // before any write. Any other answer (a malformed success, another 4xx such as a 429, a 5xx,
      // no reply) leaves the outcome unknown: it may have re-armed (#3037).
      const refused = error?.code !== 'INVALID_RESPONSE' && RETRY_REFUSALS.includes(failure.status) &&
        !!failure.detail
      const text = refused ? failure.detail || 'The host refused the retry.'
        : (error?.code === 'INVALID_RESPONSE' ? 'The retry answer could not be verified.'
          : 'The host did not confirm the retry.') + ' Refresh and check the run before trying again.'
      answered(refused ? 'refused' : 'unknown', (failure.status ? 'HTTP ' + failure.status + ' · ' : '') + text)
      throw new Error(text)
    } finally {
      retryInFlight.current = false
    }
  }
  const retryTarget = pendingRetry && pendingRetry.loop === loop ? pendingRetry : null
  // Mounted only while a target exists: a closed dialog in the tree would put its text into the
  // page for a reader (and a test) to trip over.
  const retryDialog = retryTarget ? jsx(ConfirmDialog, {
    open: true,
    title: 'Re-arm this run?',
    // The target first, then what it means; the equivalent command on its own line (the dialog
    // keeps paragraph breaks) so a long command is never broken mid-flag by wrapping.
    // An issue seat's run is named by its issue, not by a head it does not have (#1696).
    description: (retryTarget.target === 'issue'
      ? 'Retry the ' + retryTarget.seat + ' on issue #' + retryTarget.pr + ' in loop ' + retryTarget.loop +
        '. It re-runs that seat for that issue, under the loop budget in force now, and asks the '
      : 'Retry the ' + retryTarget.seat + ' on #' + retryTarget.pr + ' @ ' +
        String(retryTarget.head).slice(0, 7) + ' in loop ' + retryTarget.loop +
        '. It re-runs that seat at that head, under the loop budget in force now, and asks the ') +
        'host to start a worker. A run that may have written is refused, and the host says ' +
        'why.\nSame as: hermes dk retry --loop ' + retryTarget.loop + ' --pr ' +
        retryTarget.pr + ' --seat ' + retryTarget.seat,
    confirmLabel: 'Retry run',
    busyLabel: 'Re-arming…',
    cancelLabel: 'Cancel',
    onClose: () => closeRetry(retryTarget),
    onConfirm: confirmRetry
  }) : null
  const shownAnswer = retryAnswer && retryAnswer.loop === loop ? retryAnswer : null
  const retryAnswerLine = shownAnswer
    ? jsxs('div', {
        role: 'status',
        className:
          'flex flex-wrap items-baseline gap-x-2 gap-y-1 rounded-md border border-(--ui-stroke-secondary) ' +
          'px-2 py-1.5 text-xs',
        children: [
          jsx('span', {
            className: 'font-medium ' + ({ rearmed: 'text-(--ui-accent)', pending: 'text-(--ui-text-secondary)' }[shownAnswer.kind] || 'text-(--ui-red)'),
            children: RETRY_HEADINGS[shownAnswer.kind]
          }),
          jsx('span', {
            className: 'min-w-0 flex-1 break-words text-(--ui-text-secondary)',
            children: shownAnswer.text
          }),
          shownAnswer.runs
            ? jsx('span', {
                className: 'font-mono text-(--ui-text-quaternary)',
                children: 'now: ' + shownAnswer.runs
              })
            : null
        ]
      })
    : null

  const header = jsxs('div', {
    className: 'flex flex-wrap items-center gap-2',
    children: [
      jsx('h1', { className: 'text-base font-medium', children: 'Diaktoros' }),
      list.length > 1 && jsx('div', {
        className: 'flex gap-1',
        children: list.map(l => jsx('button', {
          type: 'button',
          className: 'rounded px-2 py-0.5 text-xs ' + (l.id === loop ? 'text-(--ui-accent)' : l.refused ? 'text-(--ui-red)' : 'text-(--ui-text-tertiary)'),
          onClick: () => setChosen(l.id),
          children: l.id + (l.refused ? ' · refused' : '')
        }, l.id))
      }),
      jsx('div', { className: 'flex-1' }),
      jsx('div', {
        className: 'flex gap-1',
        children: SINCE.map(s => jsx('button', {
          type: 'button',
          className: 'rounded px-2 py-0.5 text-xs ' + (s === since ? 'text-(--ui-accent)' : 'text-(--ui-text-tertiary)'),
          onClick: () => setSince(s),
          children: s
        }, s))
      })
    ]
  })

  // Names every loop whose config did not load, with the host's bounded reason: the operator's
  // next action is to fix the file, which is not what ``not read`` (wait/retry) asks for.
  const unreadableBlock = unreadable.length
    ? jsx(Section, {
        title: 'Config unreadable',
        children: jsx(Muted, { text: 'Could not load the config of: ' +
          unreadable.map(l => l.id + (l.reason ? ' (' + l.reason + ')' : '')).join(', ') +
          '. Fix the file, then run: hermes dk list.' })
      })
    : null
  let body
  if (!list.length) body = jsxs('div', {
    className: 'flex flex-col gap-4',
    children: [jsx(QueryStatus, { query: loops, state: loopsState, label: 'Configured loops' }),
      unreadableBlock,
      loopsState === 'verified-empty' ? jsx(Muted, { text: 'No loops configured. Set up, below, shows the first step; or run: hermes dk start, in a terminal.' }) : null]
  })
  else body = jsxs('div', {
    className: 'flex flex-col gap-5',
    children: [
      loopsState === 'stale' ? jsx(QueryStatus, { query: loops, state: loopsState, label: 'Configured loops' }) : null,
      unreadableBlock,
      configured.length > 1
        ? jsx(NeedsYou, { overview, state: overviewState, onPick: setChosen })
        : null,
      jsx(Section, {
        title: 'Right now',
        children: jsxs('div', {
          className: 'flex flex-col gap-2',
          children: [
            jsx(QueryStatus, { query: now, state: nowDisplayState, label: 'Right now',
              noLedger: nowNoLedger ? 'No run ledger available in the last successful backend read. Run counts are unavailable, not zero.' : false }),
            now.data && !nowNoLedger ? jsx(Muted, { text: summary(now.data.counts) }) : null,
            jsx(Pacing, { pacing: now.data && now.data.pacing }),
            retryAnswerLine, runs.length
          ? jsxs('div', {
              className: 'flex flex-col',
              children: [
                jsx('div', {
                  className: 'rounded-md border border-(--ui-stroke-secondary)',
                  children: runs.map(run => jsx(RunRow, {
                    run,
                    onOpen: pr => setOpenPr({ loop, pr }),
                    onRetry: askRetry,
                    retryBlocked: !discoveryOk
                  }, run.pr + run.seat + run.head + run.state))
                }),
                jsx(Muted, { text: 'Click a row for what would move it. Retry re-arms a failed run that never wrote; it asks first.' })
              ]
            })
            : nowDisplayState === 'verified-empty'
              ? jsx(Muted, { text: 'No active or recent failed runs recorded in this backend read.' }) : null]
        })
      }),
      jsx(SeatTurns, { loop, since }),
      jsx(ActionsControl, { loop, discoveryCurrent, discoveryReading: !!loops.isFetching }),
      jsx(HooksControl, { loop, discoveryCurrent, discoveryReading: !!loops.isFetching }),
      jsx(Health, { loop }),
      jsx(Muted, { text: 'Writes require confirmation: Retry re-arms a run that never wrote; Pause/Resume changes webhook delivery only; escalation, cancel and issue dependencies (declare or waive) use an exact host preview. Re-review and drain are not wired to this page yet (host CLI only). Data is this machine\'s run ledger; for PRs and reviews from GitHub, run: hermes dk stats --github' })
    ]
  })

  return jsxs('div', {
    className: 'flex h-full flex-col gap-4 overflow-y-auto p-4 text-sm',
    children: [
      header,
      jsx(RefusedBanner, { loop, refused: list.find(item => item.id === loop)?.refused }),
      body,
      jsx(Dependencies, { loop, known: list.some(item => item.id === loop) }),
      jsx(Records, { loop, known: list.some(item => item.id === loop) }),
      jsx(Settings, {}),
      jsx(Setup, {}),
      retryDialog,
      openPr && openPr.loop === loop
        ? jsx(Drawer, { loop, pr: openPr.pr, onClose: () => setOpenPr(null) }, 'drawer-' + openPr.loop + '-' + openPr.pr)
        : null
    ]
  })
}

/** The palette rows read the same cache the page paints from, through the app's one query
 *  client — no second poll of the backend. */
function liveDetail() {
  // The chip answers for the whole install from its own read; the palette shares it first, then
  // falls back to a page's single-loop read. Still clock-safe: freshness goes through the same
  // tracked read, never a wall-clock comparison here.
  for (const query of queryClient.getQueryCache().findAll({ queryKey: [ID, 'overview'] })) {
    if (query.state.data && Array.isArray(query.state.data.loops)) {
      const q = { ...query.state, isError: query.state.status === 'error' }
      const total = needsYouTotal(q.data.loops)
      return trackedViewState(q, total === 0, 60000) + ' · ' + total + ' need you · Last good read: ' + lastGood(q)
    }
  }
  for (const query of queryClient.getQueryCache().findAll({ queryKey: [ID, 'now'] })) {
    if (query.state.data && query.state.data.counts) {
      const q = { ...query.state, isError: query.state.status === 'error' }
      return trackedViewState(q, !Object.values(q.data.counts).some(n => n > 0), 60000) + ' · ' + summary(q.data.counts) + ' · Last good read: ' + lastGood(q)
    }
  }
  return 'not read yet'
}

export default {
  id: ID,
  name: 'Diaktoros',
  defaultEnabled: false,
  register(ctx) {
    // Hosts normally dispose before reloading; also make a repeated register safe in this module.
    disposeRegistration?.()
    let disposed = false
    rest = ctx.rest
    storage = ctx.storage
    const cache = queryClient.getQueryCache()
    // TanStack emits added (including initial/hydrated data) and updated after
    // replacing query.state. Subscribe before seeding already-cached reads.
    const unsubscribe = cache.subscribe(event => {
      if (event.type === 'added' || event.type === 'updated') observeFreshness(event.query)
    })
    cache.findAll({ queryKey: [ID] }).forEach(observeFreshness)
    // The SDK owns reconnect/backoff and is a no-op on OAuth remotes. Polling remains enabled.
    // The server sends this same hint on every connect, repairing changes missed while offline.
    // No view data comes over the socket: active observers re-read their validated REST queries.
    let gap = null
    let gapHint = false
    const refresh = kinds => queryClient.invalidateQueries({ queryKey: [ID],
      predicate: query => kinds.includes(query.queryKey[1]) })
    const refreshGapped = () => {
      gapHint = false
      refresh(GAPPED_QUERIES)
      gap = setTimeout(() => { gap = null; if (gapHint && !disposed) refreshGapped() }, HINT_GAP_MS)
    }
    const closeSocket = ctx.socket('/events', message => {
      if (disposed || !message || typeof message !== 'object' || Array.isArray(message) ||
          message.event !== 'invalidate' || message.version !== 1 || Object.keys(message).length !== 2) return
      refresh(HINT_QUERIES)
      if (gap === null) refreshGapped()
      else gapHint = true
    })
    const dispose = () => {
      if (disposed) return
      disposed = true
      clearTimeout(gap)
      gap = null
      closeSocket()
      unsubscribe()
      freshness = new WeakMap()
      rest = null
      storage = null
      if (disposeRegistration === dispose) disposeRegistration = null
    }
    disposeRegistration = dispose
    ctx.onDispose(dispose)
    ctx.registerMany([
      { id: 'right-now-pane', area: 'panes', title: 'Diaktoros · Right now',
        data: { placement: 'bottom', dock: { pane: 'workspace', pos: 'bottom' }, height: '200px' },
        render: () => jsx(RightNowPane, {}) },
      { id: 'page', area: ROUTES_AREA, data: { path: PATH }, render: () => jsx(Page, {}) },
      { id: 'nav', area: SIDEBAR_NAV_AREA, data: { path: PATH, label: 'Diaktoros', codicon: 'git-pull-request' } },
      { id: 'status', area: STATUSBAR_AREAS.right, order: 140, render: () => jsx(StatusChip, {}) },
      {
        id: 'open',
        area: PALETTE_AREA,
        data: {
          id: 'diaktoros.open',
          label: 'Diaktoros: open the loop page',
          keywords: ['diaktoros', 'loop', 'review', 'diaktoros page'],
          detail: liveDetail,
          detailVariant: 'state',
          run: () => host.navigate(PATH)
        }
      },
      {
        id: 'refresh',
        area: PALETTE_AREA,
        data: {
          id: 'diaktoros.refresh',
          label: 'Diaktoros: refresh now',
          keywords: ['diaktoros', 'refresh', 'reload', 'loop'],
          detail: liveDetail,
          detailVariant: 'state',
          keepOpen: true,
          run: () => queryClient.invalidateQueries({ queryKey: [ID] })
        }
      },
      {
        id: 'health',
        area: PALETTE_AREA,
        data: {
          id: 'diaktoros.health',
          label: 'Diaktoros: re-run the health checks',
          keywords: ['diaktoros', 'health', 'doctor', 'preflight'],
          run: () => {
            queryClient.invalidateQueries({ queryKey: [ID, 'health'] })
            host.navigate(PATH)
          }
        }
      }
    ])
  }
}
