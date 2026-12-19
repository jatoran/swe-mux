import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { join } from 'node:path'
import test from 'node:test'
import {
  CRON_PRESETS, TARGET_KIND_COPY, actionLabel, advancedOptionsSet, armedSections, attentionReason,
  authorLabel, cadenceLabel, draftFromSchedule, draftToBody, durationLabel, emptyDraft,
  frequencyLabel, groupByProject, inactiveLabel, isAwaitingApproval, needsAttention,
  orderSchedules, outcomeLabel, parseSectionFolds, presetForCron, resumeDraft, scheduleGroupNames,
  scheduleSections, targetIsMissing, toggleSectionFold, untilLabel, type Schedule,
} from '../src/schedules.ts'

const schedule = (overrides: Partial<Schedule> = {}): Schedule => ({
  id: 'sch_1',
  project_id: 'p1',
  project_name: 'Main',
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
  prompt: 'Check health.',
  follow_ups: [],
  daily_run_cap: 0,
  next_fire_at: 2_000,
  last_fire_at: null,
  last_session_id: null,
  last_outcome: '',
  last_reason: '',
  disabled_reason: '',
  blocked: '',
  run_in_progress: false,
  runs: [],
  revision: 1,
  created_at: 0,
  updated_at: 0,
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
  ...overrides,
})

/** Newer ICU data puts a narrow no-break space before AM and PM. */
const plain = (text: string): string => text.replace(/[\u00a0\u202f]/g, ' ')

const resuming = (overrides: Partial<Schedule> = {}): Schedule => schedule({
  action: 'resume',
  target_run_id: 'run_a',
  target: {
    run_id: 'run_a', missing: false, backend: 'claude', name: 'Storage migration',
    resolved_run_id: 'run_a', resolved_name: 'Storage migration',
  },
  ...overrides,
})

test('the draft round-trips through a schedule without changing its trigger', () => {
  const source = schedule({ trigger_kind: 'interval', cron: '', interval_seconds: 21_600 })
  const draft = draftFromSchedule(source)
  assert.equal(draft.interval_minutes, 360)
  const body = draftToBody(draft)
  assert.equal(body.trigger_kind, 'interval')
  assert.equal(body.interval_seconds, 21_600)
  // A cron field left over from another trigger must not travel: the daemon would
  // then hold two contradictory definitions of when to fire.
  assert.equal(body.cron, undefined)
})

test('editing an agent schedule keeps its model, its end date and its live policy', () => {
  // A full replacement that dropped any of these would silently change what an agent's
  // schedule does the moment a person opened and saved it.
  // Minute-aligned, because the editor's `datetime-local` field holds minutes.
  const spawn = draftToBody(draftFromSchedule(schedule({ model: 'opus', expires_at: 1_899_999_960 })))
  assert.equal(spawn.model, 'opus')
  assert.equal(spawn.expires_at, 1_899_999_960)
  const resume = draftToBody(draftFromSchedule(resuming({ when_live: 'deliver' })))
  assert.equal(resume.when_live, 'deliver')
  assert.equal(resume.model, undefined)
  // Clearing the end date in the editor sends none, which is "no end".
  assert.equal(draftToBody({ ...draftFromSchedule(schedule({ expires_at: 1_900_000_000 })), expires_local: '' }).expires_at, undefined)
  // A model names one harness's vocabulary, so it never travels without a backend.
  assert.equal(draftToBody({ ...emptyDraft(), backend: '', model: 'opus' }).model, undefined)
})

test('a pending agent request needs attention and reads as awaiting approval', () => {
  const pending = schedule({
    enabled: false, author_kind: 'agent', author_name: 'planner',
    approval_state: 'pending', disabled_reason: 'awaiting_approval',
  })
  assert.deepEqual(needsAttention([pending]).map(item => item.id), ['sch_1'])
  assert.equal(isAwaitingApproval(pending), true)
  assert.equal(inactiveLabel(pending), 'awaiting approval')
  assert.equal(authorLabel(pending), 'set up by agent planner')
  assert.equal(authorLabel(schedule()), '')
  assert.equal(inactiveLabel(schedule({ enabled: false, disabled_reason: 'expired' })), 'expired')
  assert.equal(inactiveLabel(schedule({ enabled: false, disabled_reason: 'paused' })), 'paused')
  assert.equal(frequencyLabel(1), 'up to 1 time a day')
  assert.equal(frequencyLabel(24), 'up to 24 times a day')
  assert.equal(frequencyLabel(97), 'more than 96 times a day')
})

test('a cron draft sends only its expression, and blank follow-ups are dropped', () => {
  const draft = { ...emptyDraft(), label: ' Nightly ', cron: ' 0 3 * * * ', follow_ups: ['do this', '  '] }
  const body = draftToBody(draft)
  assert.equal(body.cron, '0 3 * * *')
  assert.equal(body.label, 'Nightly')
  assert.deepEqual(body.follow_ups, ['do this'])
  assert.equal(body.interval_seconds, undefined)
  assert.equal(body.run_at, undefined)
})

test('cadence reads as words rather than as stored fields', () => {
  assert.equal(plain(cadenceLabel(schedule({ timezone: 'Europe/Oslo' }), 'Europe/Oslo')), 'Daily 3 AM')
  assert.equal(cadenceLabel(schedule({ cron: '1-59/2 3 * * *' })), 'Custom schedule')
  const at = new Date(2027, 0, 7, 12, 30).getTime() / 1000
  assert.equal(
    plain(cadenceLabel(schedule({ trigger_kind: 'once', cron: '', run_at: at }))), 'Once, Jan 7, 12:30 PM')
  assert.equal(
    cadenceLabel(schedule({ trigger_kind: 'interval', cron: '', interval_seconds: 21_600 })),
    'Every 6 h',
  )
  assert.equal(durationLabel(900), '15 min')
  assert.equal(durationLabel(172_800), '2 d')
})

test('a fire time in the future reads as a countdown and a past one as due', () => {
  assert.equal(untilLabel(1_000, 950), 'in under a minute')
  assert.equal(untilLabel(4_000, 1_000), 'in 50m')
  assert.equal(untilLabel(1_000, 4_000), 'due')
  assert.equal(untilLabel(null, 1_000), 'not scheduled')
})

test('a schedule that never ran says so rather than showing an empty verdict', () => {
  assert.equal(outcomeLabel(schedule()), 'never run')
  assert.match(outcomeLabel(schedule({ last_outcome: 'failed', last_fire_at: 1_700_000_000 })), /^failed /)
})

test('attention counts failures and armed-but-blocked, never a deliberate pause', () => {
  const rows = [
    schedule({ id: 'a', last_outcome: 'failed' }),
    schedule({ id: 'b', blocked: 'automation_disabled' }),
    // Paused on purpose: someone already decided this, so badging it would train
    // the reader to ignore the badge.
    schedule({ id: 'c', enabled: false, blocked: 'automation_disabled' }),
    schedule({ id: 'd', last_outcome: 'spawned' }),
    // The install-wide stop silences every schedule at once and is stated once, above
    // the list. Counting it per row would move the whole list under "needs you" and
    // bury the rows that have a reason of their own.
    schedule({ id: 'e', blocked: 'install_disabled' }),
  ]
  assert.deepEqual(needsAttention(rows).map(row => row.id), ['a', 'b'])
})

test('a row gives one reason for needing the reader, the most urgent one', () => {
  const pending = { enabled: false, approval_state: 'pending' as const, disabled_reason: 'awaiting_approval' }
  // A request that is also blocked and has also failed is first of all a request.
  assert.equal(attentionReason(schedule({ ...pending, blocked: 'automation_disabled', last_outcome: 'failed' })), 'approval')
  assert.equal(attentionReason(schedule({ blocked: 'automation_disabled', last_outcome: 'failed' })), 'blocked')
  assert.equal(attentionReason(resuming({ target: { run_id: 'run_a', missing: true }, last_outcome: 'failed' })), 'target_missing')
  assert.equal(attentionReason(schedule({ last_outcome: 'failed' })), 'failed')
  // A paused schedule that failed last time still says so: the failure happened.
  assert.equal(attentionReason(schedule({ enabled: false, last_outcome: 'failed' })), 'failed')
  assert.equal(attentionReason(schedule({ enabled: false, blocked: 'automation_disabled' })), '')
  assert.equal(attentionReason(schedule({ blocked: 'install_disabled' })), '')
  assert.equal(attentionReason(schedule()), '')
})

test('the list is cut into what needs the reader, what is armed, and what is off', () => {
  const rows = [
    schedule({ id: 'armed-late', next_fire_at: 9_000 }),
    schedule({ id: 'paused', enabled: false, next_fire_at: null, disabled_reason: 'paused' }),
    schedule({ id: 'failed', next_fire_at: 500, last_outcome: 'failed' }),
    schedule({ id: 'armed-soon', next_fire_at: 1_000 }),
    schedule({ id: 'expired', enabled: false, next_fire_at: null, disabled_reason: 'expired' }),
    schedule({ id: 'request', enabled: false, next_fire_at: null, approval_state: 'pending' }),
    schedule({ id: 'blocked', next_fire_at: 700, blocked: 'automation_disabled' }),
  ]
  const sections = scheduleSections(rows)
  // A request is waiting on a person, so it leads whatever its fire time; the rest of
  // what needs them stays soonest first.
  assert.deepEqual(sections.attention.map(row => row.id), ['request', 'failed', 'blocked'])
  assert.deepEqual(sections.armed.map(row => row.id), ['armed-soon', 'armed-late'])
  assert.deepEqual(sections.off.map(row => row.id).sort(), ['expired', 'paused'])
  // Every row lands in exactly one section, so nothing is drawn twice or dropped.
  const drawn = [...sections.attention, ...sections.armed, ...sections.off].map(row => row.id)
  assert.deepEqual([...drawn].sort(), rows.map(row => row.id).sort())
  assert.equal(new Set(drawn).size, rows.length)
  assert.deepEqual(scheduleSections([]), { attention: [], armed: [], off: [] })
})

test('the badge counts exactly the rows the tab does not fold away', () => {
  // The daemon counts the tab's badge from three stored columns
  // (`schedule_store.counts_as_active`), and the tab decides what to fold from the whole
  // row. This table is what holds the two to one answer; `tests/test_schedules_api.py`
  // reads the same file. A badge that counted a row the tab then hid under "Paused and
  // finished" would promise a number the tab does not show.
  const table = JSON.parse(
    readFileSync(join(import.meta.dirname, 'fixtures', 'scheduleActiveCases.json'), 'utf8'),
  ) as {
    cases: {
      name: string
      enabled: boolean
      approval_state: Schedule['approval_state']
      last_outcome: string
      blocked?: Schedule['blocked']
      target_missing?: boolean
      active: boolean
    }[]
  }
  assert.ok(table.cases.length > 0)
  for (const item of table.cases) {
    const row = (item.target_missing ? resuming : schedule)({
      enabled: item.enabled,
      next_fire_at: item.enabled ? 2_000 : null,
      approval_state: item.approval_state,
      last_outcome: item.last_outcome,
      blocked: item.blocked ?? '',
      ...(item.target_missing ? { target: { run_id: 'run_a', missing: true } } : {}),
    })
    const sections = scheduleSections([row])
    assert.equal(sections.off.length === 0, item.active, item.name)
  }
  // Both answers are in the table, or it could pass by never asking for one of them.
  assert.ok(table.cases.some(item => item.active))
  assert.ok(table.cases.some(item => !item.active))
})

test('the every-Project view groups rows under their Project without reordering them', () => {
  const rows = orderSchedules([
    schedule({ id: 'b1', project_id: 'b', project_name: 'Beta', next_fire_at: 1_000 }),
    schedule({ id: 'a1', project_id: 'a', project_name: 'Alpha', next_fire_at: 2_000 }),
    schedule({ id: 'b2', project_id: 'b', project_name: 'Beta', next_fire_at: 3_000 }),
    // A Project that is no longer registered has no name; its rows are still shown.
    schedule({ id: 'g1', project_id: 'gone', project_name: '', next_fire_at: 4_000 }),
  ])
  const groups = groupByProject(rows)
  // The Project whose schedule fires soonest leads, not the alphabetically first one.
  assert.deepEqual(groups.map(group => group.project_name), ['Beta', 'Alpha', ''])
  assert.deepEqual(groups.map(group => group.rows.map(row => row.id)), [['b1', 'b2'], ['a1'], ['g1']])
  assert.equal(groups[2].project_id, 'gone')
  assert.deepEqual(groupByProject([]), [])
})

test('armed schedules are cut by group, then into recurring and one-off', () => {
  const once = { trigger_kind: 'once' as const, cron: '', run_at: 5_000 }
  const armed = scheduleSections(orderSchedules([
    schedule({ id: 'loose-cron', next_fire_at: 1_000 }),
    schedule({ id: 'intel-late', group: 'intelligence', next_fire_at: 9_000 }),
    schedule({ id: 'loose-once', ...once, next_fire_at: 1_500 }),
    schedule({ id: 'intel-soon', group: 'Intelligence', next_fire_at: 2_000 }),
    schedule({ id: 'backups', group: 'backups', next_fire_at: 3_000 }),
    schedule({ id: 'loose-interval', trigger_kind: 'interval', cron: '', interval_seconds: 3_600, next_fire_at: 4_000 }),
    // A one-off in a group belongs to its system first; being an errand is secondary.
    schedule({ id: 'intel-once', group: 'INTELLIGENCE', ...once, next_fire_at: 6_000 }),
  ])).armed
  const sections = armedSections(armed)
  // Named groups first, alphabetically whatever their case, then the two automatic ones.
  assert.deepEqual(sections.map(section => section.key), ['group:backups', 'group:intelligence', 'recurring', 'oneoff'])
  assert.deepEqual(sections.map(section => section.kind), ['group', 'group', 'recurring', 'oneoff'])
  // A group is named as its soonest row spells it, and every spelling lands in it.
  assert.equal(sections[1].name, 'Intelligence')
  // Rows keep the order they arrived in, which is soonest first.
  assert.deepEqual(sections.map(section => section.rows.map(row => row.id)), [
    ['backups'], ['intel-soon', 'intel-once', 'intel-late'], ['loose-cron', 'loose-interval'], ['loose-once'],
  ])
  // Every armed row is drawn exactly once.
  assert.equal(sections.flatMap(section => section.rows).length, armed.length)
})

test('an armed section is left out when nothing is in it, and keeps its key when rows move', () => {
  assert.deepEqual(armedSections([]), [])
  const onlyOnce = armedSections([schedule({ trigger_kind: 'once', cron: '', run_at: 5_000 })])
  assert.deepEqual(onlyOnce.map(section => section.key), ['oneoff'])
  const onlyRecurring = armedSections([schedule({ id: 'a' }), schedule({ id: 'b' })])
  assert.deepEqual(onlyRecurring.map(section => [section.key, section.rows.length]), [['recurring', 2]])
  // A fold is remembered by the key, so a group's must not change with its spelling or
  // with which row happens to fire first.
  const before = armedSections([schedule({ id: 'a', group: 'Nightly  Intel' })])
  const after = armedSections([schedule({ id: 'b', group: ' nightly intel ' }), schedule({ id: 'a', group: 'Nightly  Intel' })])
  assert.equal(before[0].key, 'group:nightly intel')
  assert.equal(after[0].key, before[0].key)
  assert.equal(after[0].name, 'nightly intel')
  // A row from a daemon that sends no group at all is ungrouped, not a group named
  // "undefined".
  const legacy = schedule()
  delete (legacy as Partial<Schedule>).group
  assert.deepEqual(armedSections([legacy]).map(section => section.key), ['recurring'])
})

test('the every-Project view merges a group shared across Projects into one section', () => {
  // Groups are stored per Project, but one name on two Projects is one system spanning
  // them; the rows inside are still grouped by Project when drawn.
  const sections = armedSections([
    schedule({ id: 'b1', project_id: 'b', project_name: 'Beta', group: 'Release train', next_fire_at: 1_000 }),
    schedule({ id: 'a1', project_id: 'a', project_name: 'Alpha', group: 'release train', next_fire_at: 2_000 }),
  ])
  assert.equal(sections.length, 1)
  assert.equal(sections[0].name, 'Release train')
  assert.deepEqual(groupByProject(sections[0].rows).map(group => group.project_name), ['Beta', 'Alpha'])
})

test('a group round-trips through the editor, and an empty field clears it', () => {
  const draft = draftFromSchedule(schedule({ group: 'Intelligence' }))
  assert.equal(draft.group, 'Intelligence')
  assert.equal(draftToBody(draft).group, 'Intelligence')
  assert.equal(draftToBody({ ...draft, group: '  Nightly intel ' }).group, 'Nightly intel')
  // Sent even when empty: that is the person taking it out of the group.
  assert.equal(draftToBody({ ...draft, group: '' }).group, '')
  assert.equal(draftToBody(emptyDraft()).group, '')
  // Legal on a resume too, where it only places the schedule in this tab.
  const seeded = resumeDraft({ run_id: 'run_a', label: 'M', backend: 'claude', kind: 'run' })
  assert.equal(seeded.group, '')
  assert.equal(draftToBody({ ...seeded, group: 'Migrations' }).group, 'Migrations')
  assert.equal(draftFromSchedule(resuming({ group: 'Migrations' })).group, 'Migrations')
})

test('the editor suggests each group once, as the list spells it', () => {
  assert.deepEqual(scheduleGroupNames([
    schedule({ id: 'a', group: 'Intelligence' }),
    schedule({ id: 'b', group: 'backups' }),
    schedule({ id: 'c', group: 'intelligence' }),
    schedule({ id: 'd', group: '' }),
    schedule({ id: 'e', group: '   ' }),
  ]), ['backups', 'Intelligence'])
  assert.deepEqual(scheduleGroupNames([]), [])
})

test('section folds are read defensively and keep only what is folded', () => {
  assert.deepEqual(parseSectionFolds(null), {})
  assert.deepEqual(parseSectionFolds(''), {})
  assert.deepEqual(parseSectionFolds('{not json'), {})
  assert.deepEqual(parseSectionFolds('[true]'), {})
  assert.deepEqual(parseSectionFolds('"recurring"'), {})
  assert.deepEqual(
    parseSectionFolds('{"recurring":true,"oneoff":false,"group:intel":"yes","group:backups":true}'),
    { recurring: true, 'group:backups': true },
  )
  const folded = toggleSectionFold({}, 'group:intel')
  assert.deepEqual(folded, { 'group:intel': true })
  // Unfolding forgets the key, so the stored map does not grow with every group ever seen.
  assert.deepEqual(toggleSectionFold(folded, 'group:intel'), {})
  assert.deepEqual(parseSectionFolds(JSON.stringify(folded)), folded)
})

test('the editor counts the folded options a draft has set, and only ones it can use', () => {
  assert.equal(advancedOptionsSet(emptyDraft()), 0)
  assert.equal(advancedOptionsSet({ ...emptyDraft(), timezone: 'Europe/Oslo', catch_up: true, daily_run_cap: 3 }), 3)
  assert.equal(advancedOptionsSet({ ...emptyDraft(), overlap: 'allow', session_name: 'nightly', follow_ups: ['then this'] }), 3)
  // A blank follow-up box is not a message, and whitespace is not a timezone or a group.
  assert.equal(advancedOptionsSet({ ...emptyDraft(), follow_ups: ['  '], timezone: '  ', group: ' ' }), 0)
  // A group is set on a spawn and a resume alike, since both use it.
  assert.equal(advancedOptionsSet({ ...emptyDraft(), group: 'Intelligence' }), 1)
  assert.equal(advancedOptionsSet({ ...resumeDraft({ run_id: 'run_a', label: 'M', backend: 'claude', kind: 'run' }), group: 'Migrations' }), 1)
  // An end date belongs to a recurring trigger, so a one-off does not count a stale one.
  assert.equal(advancedOptionsSet({ ...emptyDraft(), expires_local: '2027-01-01T09:00' }), 1)
  assert.equal(advancedOptionsSet({ ...emptyDraft(), trigger_kind: 'once', expires_local: '2027-01-01T09:00' }), 0)
  // A resume has no overlap policy and a spawn has no `when_live`, so neither counts the
  // other's field, whatever a draft that switched action still holds.
  const seeded = resumeDraft({ run_id: 'run_a', label: 'M', backend: 'claude', kind: 'run' })
  assert.equal(advancedOptionsSet({ ...seeded, overlap: 'allow' }), 0)
  assert.equal(advancedOptionsSet({ ...seeded, when_live: 'deliver' }), 1)
  assert.equal(advancedOptionsSet({ ...emptyDraft(), when_live: 'deliver' }), 0)
})

test('the schedule scope keeps "every Project" distinct from "not scoped"', () => {
  // The tab's scope was a plain string defaulting to '', and the caller resolved a falsy
  // scope to the active Project - so choosing All projects stored the one value that
  // meant "unscoped" and the list snapped straight back. `resolveProjectScope` is the
  // resolver the Processes tab already uses for exactly this, and `processFleet.test.ts`
  // covers its three states; what has to hold here is that the Schedule tab goes
  // through it, and that the tab can hand the scope back with `null`.
  const app = readFileSync(join(import.meta.dirname, '..', 'src', 'App.tsx'), 'utf8')
  assert.ok(app.includes('useState<ProjectScope|null>(null)'), 'the stored scope must be able to be unset')
  assert.ok(
    app.includes("scheduleScope={resolveProjectScope(scheduleScope,projectId||'',projects)}"),
    'the Schedule tab must resolve its scope through the shared resolver',
  )
  const tab = readFileSync(join(import.meta.dirname, '..', 'src', 'ScheduleTab.tsx'), 'utf8')
  assert.ok(tab.includes('onClick={() => onScope(null)}'), 'choosing the Project follows the active one')
  assert.ok(tab.includes("onClick={() => onScope('')}"), 'choosing All asks for every Project')
})

test('ordering puts armed schedules first, soonest first', () => {
  const rows = [
    schedule({ id: 'later', next_fire_at: 5_000 }),
    schedule({ id: 'paused', enabled: false, next_fire_at: null }),
    schedule({ id: 'soon', next_fire_at: 1_000 }),
    schedule({ id: 'unarmed', next_fire_at: null }),
  ]
  assert.deepEqual(orderSchedules(rows).map(row => row.id), ['soon', 'later', 'unarmed', 'paused'])
})

test('the tab never computes a fire time of its own', () => {
  // Cron plus a timezone plus daylight saving has exactly one implementation, in the
  // daemon. A second one in the browser would disagree with it twice a year, and the
  // editor would then promise a time the schedule does not keep.
  const tab = readFileSync(join(import.meta.dirname, '..', 'src', 'ScheduleTab.tsx'), 'utf8')
  const helpers = readFileSync(join(import.meta.dirname, '..', 'src', 'schedules.ts'), 'utf8')
  assert.ok(tab.includes("'/api/schedules/preview'"), 'the editor must ask the daemon for its preview')
  for (const source of [tab, helpers]) {
    // Calendar arithmetic over an expression is the thing being forbidden - working out
    // which weekday or hour a field lands on. Splitting one to normalize whitespace for an
    // exact preset match is not that: it decides which label to show, never when to fire.
    for (const arithmetic of ['getDay(', 'getUTCDay(', 'setHours(', 'setDate(', 'setMonth(']) {
      assert.ok(!source.includes(arithmetic), arithmetic)
    }
  }
})

test('the tab renders a blocked schedule as blocked and offers the fix', () => {
  const tab = readFileSync(join(import.meta.dirname, '..', 'src', 'ScheduleTab.tsx'), 'utf8')
  assert.ok(tab.includes('{blocked && <p class="schedule-blocked">'), 'a row that cannot fire must say so')
  // Both reasons a row cannot fire are switches, and each *grants* the one that is
  // holding it rather than linking to an overlay: a blocked row is exactly the moment
  // the decision is being made, and walking to a settings panel and back to make it is
  // the cost this replaced.
  assert.ok(tab.includes("id=\"project.scheduledRuns\" projectId={schedule.project_id}"), 'and grant the opt-in')
  assert.ok(tab.includes("id=\"schedules.install\""), 'and the install switch')
  assert.ok(tab.includes('<GrantButton'), 'through the shared grant control')
  // Revealing a session or opening settings is acting on something other than the
  // terminal underneath, so the mobile drawer gets out of the way.
  assert.ok(tab.includes('onDone()'))
})

test('every cron preset is a legal expression the field can hold, and each teaches something', () => {
  // The daemon parses these, so a typo here is a preset that produces a 400 on save.
  // Five fields, and nothing our parser does not accept: values, names, ranges, lists,
  // steps, and `*`.
  const FIELD = /^(\*|[0-9a-z]+(-[0-9a-z]+)?)(\/\d+)?(,(\*|[0-9a-z]+(-[0-9a-z]+)?)(\/\d+)?)*$/
  for (const preset of CRON_PRESETS) {
    const fields = preset.cron.split(' ')
    assert.equal(fields.length, 5, preset.label)
    for (const field of fields) assert.match(field, FIELD, `${preset.label}: ${field}`)
    assert.ok(preset.teaches.length > 20, preset.label)
    assert.equal(preset.cron, preset.cron.trim().toLowerCase())
  }
  // Between them they cover every part of the grammar, which is the point of the list.
  const all = CRON_PRESETS.map(preset => preset.cron).join(' ')
  for (const token of ['*', ',', '-', '/', 'mon', 'wed']) {
    assert.ok(all.includes(token), `no preset demonstrates ${token}`)
  }
  assert.equal(new Set(CRON_PRESETS.map(preset => preset.cron)).size, CRON_PRESETS.length)
})

test('a preset is matched from the expression, not remembered from the click', () => {
  // Which is what makes an edited expression read as Custom, and an edit that lands back
  // on a preset read as that preset again.
  assert.equal(presetForCron('0 9 * * *')?.label, 'Every day at 09:00')
  assert.equal(presetForCron('  0   9  *  *  * ')?.label, 'Every day at 09:00')
  assert.equal(presetForCron('0 9 * * MON')?.label, 'Every Monday at 09:00')
  assert.equal(presetForCron('0 10 * * *'), undefined)
  assert.equal(presetForCron(''), undefined)
})

test('the fortnightly case is named rather than faked', () => {
  // Cron counts days and months, never weeks, so "every other Wednesday" cannot be an
  // expression. The preset people ask for says so and points at the two things that do
  // work, instead of shipping a lookalike that quietly fires weekly.
  const weekly = CRON_PRESETS.filter(preset => preset.cron === '0 13 * * wed')
  assert.equal(weekly.length, 1, 'the Wednesday preset must exist')
  assert.match(weekly[0].teaches, /never weeks/)
  assert.match(weekly[0].teaches, /interval/)
  assert.ok(CRON_PRESETS.some(preset => preset.cron === '0 13 1,15 * *'))
})


test('a resume body carries its target and never a harness', () => {
  // The conversation's History row already fixes the harness, its arguments and the
  // working directory; the daemon refuses all three on a resume rather than ignoring
  // them, so a body that sent one would be rejected outright.
  const seeded = resumeDraft({ run_id: 'run_a', label: 'Migration', backend: 'claude', kind: 'run' })
  const body = draftToBody({ ...seeded, backend: 'codex', profile_id: 'p' })
  assert.equal(body.action, 'resume')
  assert.equal(body.target_run_id, 'run_a')
  assert.equal(body.target_kind, 'run')
  assert.equal(body.backend, undefined)
  assert.equal(body.profile_id, undefined)
  // A conversation opens once, so there is no overlap policy to choose.
  assert.equal(body.overlap, 'skip')
})

test('a resume seeded from a pane follows the work; one seeded from History pins it', () => {
  // The difference is the whole point of the two entry points: a row somebody is reading
  // is *that* conversation, while a live pane's conversation is still moving.
  const fromPane = resumeDraft({ run_id: 'run_a', label: 'Migration', backend: 'claude', kind: 'latest_of_session' })
  assert.equal(fromPane.target_kind, 'latest_of_session')
  assert.ok(fromPane.context_ceiling_pct > 0, 'a rolling target must carry a ceiling')
  const fromHistory = resumeDraft({ run_id: 'run_a', label: 'Migration', backend: 'claude', kind: 'run' })
  assert.equal(fromHistory.target_kind, 'run')
  assert.equal(fromHistory.context_ceiling_pct, 0)
  // `once` rather than a cron expression: "pick this up on Tuesday" must not arm a
  // nightly agent by accident.
  assert.equal(fromHistory.trigger_kind, 'once')
})

test('only the accumulating target carries a ceiling onto the wire', () => {
  const seeded = resumeDraft({ run_id: 'run_a', label: 'M', backend: 'claude', kind: 'latest_of_session' })
  const body = draftToBody({
    ...seeded,
    target_kind: 'fork_point',
    target_cut_message_id: 'm2',
    target_cut_mode: 'after',
  })
  assert.equal(body.context_ceiling_pct, 0, 'a fork starts fresh, so a ceiling would do nothing')
  assert.equal(body.target_cut_message_id, 'm2')
  assert.equal(body.target_cut_mode, 'after')
})

test('a resume row says what it does, and names where rolling work has got to', () => {
  assert.equal(actionLabel(schedule()), 'starts a new session')
  assert.equal(actionLabel(resuming()), 'resumes Storage migration')
  const rolled = resuming({
    target_kind: 'latest_of_session',
    target: {
      run_id: 'run_a', missing: false, backend: 'claude', name: 'Storage migration',
      resolved_run_id: 'run_c', resolved_name: 'Storage migration (continued)',
    },
  })
  assert.equal(actionLabel(rolled), 'continues Storage migration (continued)')
  assert.equal(actionLabel(resuming({ target_kind: 'fork_point' })), 'forks Storage migration')
})

test('a resume whose conversation is gone reads as broken rather than as armed', () => {
  const orphan = resuming({ target: { run_id: 'run_a', missing: true } })
  assert.equal(targetIsMissing(orphan), true)
  assert.equal(actionLabel(orphan), 'resumes a conversation that is gone')
  // Badged before the next fire records it, which may be a week away.
  assert.deepEqual(needsAttention([orphan]).map(item => item.id), ['sch_1'])
  // And a paused one is still somebody's decision, not an alarm.
  assert.deepEqual(needsAttention([{ ...orphan, enabled: false }]), [])
})

test('every target kind states its own cost', () => {
  // The kinds differ only in what they trade, so options that did not say so would be
  // three identical-looking choices with very different consequences at 3 a.m.
  assert.match(TARGET_KIND_COPY.run.detail, /Nothing drifts/)
  assert.match(TARGET_KIND_COPY.latest_of_session.detail, /compacted/)
  assert.match(TARGET_KIND_COPY.fork_point.detail, /identical context/)
})
