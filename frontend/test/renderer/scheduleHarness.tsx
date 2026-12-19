// The real Schedule tab over a stubbed daemon, inside a column the width of the drawer.
//
// The unit tests prove the strings; this proves they fit. The drawer column is the
// narrowest surface in the app, and this tab puts a label, a cron expression, a
// countdown, a verdict and four buttons in it - the exact shape that reads fine at
// 1200 px and overflows at 300.
//
// The daemon is a small in-memory one rather than a fixed response: the tab's switch,
// its two-step delete and an approval all change the list, and a stub that answered the
// same rows whatever was pressed could only prove that a button exists. Every request is
// recorded on `window.__scheduleCalls`, so a spec can also assert what was *not* sent.
//
// The scope is owned the way `App.tsx` owns it - a stored value that may be unset,
// resolved through `resolveProjectScope` - because the bug this harness has to be able
// to catch lived in that ownership: "All projects" stored the value that meant
// "unscoped". `?scope=` seeds it ('' for every Project); with no query it is unset.
import { render } from 'preact'
import { useState } from 'preact/hooks'
import { resolveProjectScope, type ProjectScope } from '../../src/processFleet'
import { ScheduleTab } from '../../src/ScheduleTab'
import type { Schedule } from '../../src/schedules'
import type { LaunchProfile, Project } from '../../src/types'
import '../../src/deviceMode'
import '../../src/style.css'

const NOW = Math.floor(Date.now() / 1000)

const schedule = (overrides: Partial<Schedule>): Schedule => ({
  id: 'sch_1',
  project_id: 'p1',
  project_name: 'swe-mux',
  label: 'Nightly health check',
  enabled: true,
  trigger_kind: 'cron',
  cron: '0 3 * * *',
  interval_seconds: null,
  run_at: null,
  timezone: '',
  catch_up: false,
  overlap: 'skip',
  backend: 'claude',
  profile_id: '',
  cwd: '',
  session_name: '',
  group: '',
  prompt: 'Check every deployed surface for errors, then report PASS or the findings.',
  follow_ups: [],
  daily_run_cap: 0,
  next_fire_at: NOW + 7_200,
  last_fire_at: NOW - 79_200,
  last_session_id: 'claude-d92695',
  last_outcome: 'spawned',
  last_reason: '',
  disabled_reason: '',
  blocked: '',
  run_in_progress: false,
  runs: [],
  revision: 1,
  created_at: NOW - 800_000,
  updated_at: NOW - 79_200,
  action: 'spawn',
  target_run_id: '',
  target_kind: 'run',
  target_cut_message_id: '',
  target_cut_mode: '',
  context_ceiling_pct: 0,
  target: null,
  model: '',
  expires_at: null,
  when_live: 'skip',
  author_kind: 'user',
  author_session_id: '',
  author_run_id: '',
  author_name: '',
  request_reason: '',
  approval_state: '',
  approval_reason: '',
  decided_by: '',
  fires_per_day: 1,
  runs_with: { backend: 'claude', model: 'opus', source: 'harness' },
  ...overrides,
})

const SCHEDULES: Schedule[] = [
  schedule({
    id: 'sch_1',
    // Last night's session is still open, which is what the next fire's overlap guard
    // will read; the row says so before that fire is skipped for it.
    run_in_progress: true,
    runs: [
      {
        id: 'run_1', schedule_id: 'sch_1', project_id: 'p1', fire_key: '1', due_at: NOW - 79_200,
        started_at: NOW - 79_200, finished_at: NOW - 79_100, outcome: 'spawned', reason: '',
        session_id: 'claude-d92695', origin: 'timer', requested_by: '', requested_by_name: '',
        queued_messages: 1,
      },
      {
        id: 'run_2', schedule_id: 'sch_1', project_id: 'p1', fire_key: '2', due_at: NOW - 165_600,
        started_at: NOW - 165_600, finished_at: NOW - 165_590, outcome: 'skipped',
        reason: "the previous run's session is still live", session_id: null,
        origin: 'timer', requested_by: '', requested_by_name: '', queued_messages: 0,
      },
    ],
  }),
  // The long-everything row: a label that has no business fitting, and no known model.
  schedule({
    id: 'sch_2',
    label: 'Weekly dependency and vulnerability sweep across every workspace package, its transitive tree, and the licences that came with each of them',
    runs_with: { backend: 'codex', model: '', source: '' },
    cron: '30 4 1,15 * mon-fri',
    timezone: 'America/New_York',
    project_name: 'vaultspaces',
    project_id: 'p2',
    blocked: 'automation_disabled',
    last_outcome: 'failed',
    last_reason: 'ValueError: unknown launch profile claude-opus-nightly',
    next_fire_at: NOW + 400_000,
  }),
  schedule({
    id: 'sch_3',
    label: 'Hourly smoke test',
    trigger_kind: 'interval',
    cron: '',
    interval_seconds: 3_600,
    enabled: false,
    next_fire_at: null,
    last_outcome: 'missed',
    last_session_id: null,
  }),
  // A rolling resume: the row has to say what it reopens *and* where that conversation
  // has actually got to, which is a second name in a column that barely fits one.
  schedule({
    id: 'sch_4',
    label: 'Pick the migration back up',
    trigger_kind: 'cron',
    cron: '0 9 * * mon-fri',
    action: 'resume',
    prompt: 'Carry on with the migration and run the suite before you report.',
    target_run_id: 'run_a',
    target_kind: 'latest_of_session',
    context_ceiling_pct: 0.7,
    target: {
      run_id: 'run_a',
      missing: false,
      backend: 'claude',
      name: 'Storage migration',
      resolved_run_id: 'run_c',
      resolved_name: 'Storage migration (continued)',
      resolved_at: NOW - 3_600,
      context_pct: 0.42,
    },
    last_outcome: 'skipped',
    last_reason: 'the conversation is open in another session',
  }),
  // An agent's request waiting on the reader: no switch, its reason on the row, and the
  // two buttons that decide it.
  schedule({
    id: 'sch_5',
    label: 'Watch the deploy queue',
    cron: '0 * * * *',
    enabled: false,
    next_fire_at: null,
    last_fire_at: null,
    last_session_id: null,
    last_outcome: '',
    disabled_reason: 'awaiting_approval',
    author_kind: 'agent',
    author_session_id: 'pty-planner',
    author_run_id: 'run_planner',
    author_name: 'planner',
    request_reason: 'CI needs a second look after each deploy',
    approval_state: 'pending',
    approval_reason: 'this Project asks a person to approve every schedule an agent writes',
    fires_per_day: 24,
  }),
  // Armed, and its last run failed: the other thing a quiet list must not hide.
  schedule({
    id: 'sch_6',
    label: 'Refresh the fixtures',
    project_name: 'vaultspaces',
    project_id: 'p2',
    next_fire_at: NOW + 50_000,
    last_session_id: null,
    last_outcome: 'failed',
    last_reason: 'RuntimeError: no such profile',
  }),
]

// One of the branch points is ineligible, because that is the case the picker exists
// to render: a reply that asked for a tool whose result never arrived cannot be cut
// after, and a schedule offered that cut would fail every night rather than once.
const BRANCH_POINTS = {
  history_id: 'run_a',
  backend: 'claude',
  conversation_id: 'conv-a',
  strategy: 'transcript_fork',
  from_message: true,
  truncated: true,
  reason: null,
  points: [
    {
      message_id: 'm1', ordinal: 0, role: 'user', ts: null,
      text: 'Move the storage layer onto the new schema, one table at a time.',
      default_mode: 'before',
      modes: { after: { eligible: true, reason: null }, before: { eligible: false, reason: 'outside_window' } },
    },
    {
      message_id: 'm2', ordinal: 1, role: 'assistant', ts: null,
      text: 'Migrated the first two tables and left the third behind a flag.',
      default_mode: 'after',
      modes: { after: { eligible: true, reason: null }, before: { eligible: true, reason: null } },
    },
    {
      message_id: 'm3', ordinal: 2, role: 'assistant', ts: null,
      text: 'Reading the remaining migrations…',
      default_mode: 'after',
      modes: { after: { eligible: false, reason: 'unanswered_tool_calls' }, before: { eligible: true, reason: null } },
    },
  ],
}

// `?groups=1` files an armed row of the first Project and a failing row of the second
// under named groups, and adds an armed one-off, so every kind of armed section is drawn,
// a group is seen both as a heading and as a row's tag, and the editor's suggestions can
// be told apart by Project. Off by default, because every other spec counts the sections
// the plain list has.
const GROUPED = new URLSearchParams(location.search).has('groups')
const GROUP_OF: Record<string, string> = { sch_1: 'Health checks', sch_6: 'Fixture upkeep' }
const ONE_OFF = schedule({
  id: 'sch_7',
  label: 'Rotate the staging key',
  trigger_kind: 'once',
  cron: '',
  run_at: NOW + 90_000,
  next_fire_at: NOW + 90_000,
  last_fire_at: null,
  last_session_id: null,
  last_outcome: '',
})

let rows: Schedule[] = (GROUPED ? [...SCHEDULES, ONE_OFF] : SCHEDULES)
  .map(item => ({ ...item, group: GROUPED ? GROUP_OF[item.id] || '' : item.group }))
const calls: string[] = []
;(window as unknown as { __scheduleCalls: string[] }).__scheduleCalls = calls

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })

const patchRow = (id: string, change: (row: Schedule) => Schedule): Schedule | undefined => {
  rows = rows.map(row => row.id === id ? change(row) : row)
  return rows.find(row => row.id === id)
}

window.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
  const raw = String(typeof input === 'string' ? input : input instanceof URL ? input.href : input.url)
  const url = new URL(raw, location.origin)
  const path = url.pathname
  const method = (init?.method || 'GET').toUpperCase()
  const sent = typeof init?.body === 'string' ? init.body : ''
  calls.push(`${method} ${path}${url.search}${sent ? ` ${sent}` : ''}`)
  if (path === '/api/schedules/preview') {
    return json({ next_fires: [NOW + 7_200, NOW + 93_600, NOW + 180_000], now: NOW })
  }
  if (path.includes('/branch-points')) return json(BRANCH_POINTS)
  const one = path.match(/^\/api\/schedules\/([^/]+)(?:\/(run|decide))?$/)
  if (one) {
    const [, id, verb] = one
    if (method === 'DELETE') {
      rows = rows.filter(row => row.id !== id)
      return json({ deleted: true, id })
    }
    if (verb === 'decide') {
      const approve = JSON.parse(sent || '{}').decision === 'approve'
      return json(patchRow(id, row => approve
        ? { ...row, enabled: true, approval_state: 'approved', disabled_reason: '', next_fire_at: NOW + 3_600 }
        : { ...row, enabled: false, approval_state: 'dismissed', disabled_reason: 'dismissed', next_fire_at: null }))
    }
    if (verb === 'run') return json({ run: null, schedule: rows.find(row => row.id === id) })
    if (method === 'PATCH') {
      const body = JSON.parse(sent || '{}') as { enabled?: boolean }
      return json(patchRow(id, row => typeof body.enabled === 'boolean'
        ? {
            ...row,
            enabled: body.enabled,
            next_fire_at: body.enabled ? NOW + 3_600 : null,
            disabled_reason: body.enabled ? '' : 'paused',
          }
        : row))
    }
  }
  const project = url.searchParams.get('project_id')
  const inScope = project ? rows.filter(row => row.project_id === project) : rows
  // The daemon's `counts_as_active`, which `scheduleActiveCases.json` holds to the tab.
  const active = inScope.filter(row =>
    row.enabled || row.approval_state === 'pending' || row.last_outcome === 'failed')
  return json({
    schedules: url.searchParams.get('state') === 'active' ? active : inScope,
    counts: { total: inScope.length, active: active.length },
    status: { enabled: true, total: rows.length, armed: rows.filter(row => row.enabled).length },
  })
}) as typeof fetch

const PROJECTS = [
  { id: 'p1', name: 'swe-mux', position: 0 },
  { id: 'p2', name: 'vaultspaces', position: 1 },
] as unknown as Project[]

const PROFILES = [
  { id: 'claude-plan', label: 'Claude (plan)', backend: 'claude', args: ['--permission-mode', 'plan'] },
] as unknown as LaunchProfile[]

document.body.style.margin = '0'
document.documentElement.style.setProperty('--ui-scale', '1')
// The drawer column, not the viewport: the tab never gets more room than this on desktop.
const column = document.createElement('div')
column.id = 'drawer-column'
column.className = 'drawer-body drawer-body-schedule'
column.style.cssText = 'width:380px;height:100vh;display:flex;flex-direction:column;overflow:hidden'
document.querySelector('#root')!.append(column)

function Harness() {
  const [stored, setStored] = useState<ProjectScope | null>(
    () => new URLSearchParams(location.search).get('scope'),
  )
  return <ScheduleTab
    project={PROJECTS[0]}
    projects={PROJECTS}
    profiles={PROFILES}
    scope={resolveProjectScope(stored, PROJECTS[0].id, PROJECTS)}
    onScope={setStored}
    onOpenSession={() => {}}
    onDone={() => {}}
  />
}

render(<Harness />, column)
