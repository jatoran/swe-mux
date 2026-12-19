import { locale as uiLocale } from './localization/index.ts'
import { t } from './localization/index.ts'
import { clockLabel, cronPhrase, zoneSuffix } from './scheduleCadence.ts'
import { serverNow } from './serverClock.ts'

// Types and pure presentation helpers for the Schedule tab.
//
// Everything here is a function of data the daemon already sent. The one thing the
// browser deliberately does NOT do is compute a next fire time: cron plus a timezone
// plus daylight saving is exactly the arithmetic that must have one implementation,
// and it lives in `schedules.py`. The editor asks `/api/schedules/preview` instead,
// so what the user is shown before saving is produced by the same code that will
// actually fire it.

export type ScheduleTrigger = 'cron' | 'interval' | 'once'
export type ScheduleOverlap = 'skip' | 'allow'

/** What the trigger is attached to. */
export type ScheduleAction = 'spawn' | 'resume'

/** Which conversation a resume reopens, and how the answer is allowed to move.
 *
 *  Three, because "resume this session later" has three genuinely different answers
 *  and picking one for the author would be picking wrong. See `TARGET_KIND_COPY`. */
export type ScheduleTargetKind = 'run' | 'latest_of_session' | 'fork_point'

/** What the daemon says a resume schedule currently points at.
 *
 *  Resolved on read, never stored beside the id: a label kept with the schedule would
 *  go on naming a conversation that has since been deleted, and `missing` is the
 *  honest answer to that. `resolved_*` differs from the pinned row only for a rolling
 *  continuation, which is the one kind whose target moves. */
export type ScheduleTarget = {
  run_id: string
  missing: boolean
  backend?: string
  name?: string
  resolved_run_id?: string
  resolved_name?: string
  resolved_at?: number | null
  context_pct?: number | null
}

export type ScheduleFollowUp = {
  body: string
  delay_seconds: number
  armed: boolean
}

/** What a resume does when its conversation is already open at fire time. */
export type ScheduleWhenLive = 'skip' | 'deliver'

/** Who wrote a schedule. Every row from before agents could write one is a person's. */
export type ScheduleAuthorKind = 'user' | 'agent'

/** How an agent's schedule came to be armed, or why it is not. Empty for a person's. */
export type ScheduleApproval = '' | 'granted' | 'pending' | 'approved' | 'dismissed'

export type ScheduleRun = {
  id: string
  schedule_id: string
  project_id: string
  fire_key: string
  due_at: number | null
  started_at: number
  finished_at: number | null
  /** `delivered`: a resume found its conversation already open and queued the prompt into it. */
  outcome: 'started' | 'spawned' | 'delivered' | 'skipped' | 'failed' | 'missed'
  reason: string
  session_id: string | null
  /** `manual` is a person's Run now; `agent` is an agent running it on demand. */
  origin: 'timer' | 'manual' | 'agent'
  /** The agent session that asked for an `agent` run; '' for any other origin. */
  requested_by: string
  /** That session's display name when it asked; '' for any other origin. */
  requested_by_name: string
  queued_messages: number
}

/** `schedule` names its own; `conversation` is a resume keeping the one it has;
 *  `project` and `harness` are defaults that apply because it names none; `last_run` is
 *  what its last session reported; '' is nothing known. */
export type ScheduleRunsWith = {
  backend: string
  model: string
  source: '' | 'schedule' | 'conversation' | 'project' | 'harness' | 'last_run'
}

export type Schedule = {
  id: string
  project_id: string
  project_name: string
  label: string
  enabled: boolean
  trigger_kind: ScheduleTrigger
  cron: string
  interval_seconds: number | null
  run_at: number | null
  timezone: string
  catch_up: boolean
  overlap: ScheduleOverlap
  backend: string
  profile_id: string
  cwd: string
  session_name: string
  /** The wider system it belongs to, per Project; '' for none. A spawn's sessions are
   *  filed under the sidebar heading of this name, and the tab lists it in a section of
   *  this name. The daemon normalizes it (whitespace collapsed, at most 60 characters). */
  group: string
  prompt: string
  follow_ups: ScheduleFollowUp[]
  daily_run_cap: number
  next_fire_at: number | null
  last_fire_at: number | null
  last_session_id: string | null
  last_outcome: string
  last_reason: string
  disabled_reason: string
  /** Live permission answer, not a stored flag. Empty means it can fire. */
  blocked: '' | 'project_missing' | 'automation_disabled' | 'install_disabled'
  /** Whether the session its last run started is still open, read live. It is what
   *  the overlap policy reads at the next fire, so the row can say it first. */
  run_in_progress: boolean
  runs: ScheduleRun[]
  revision: number
  created_at: number
  updated_at: number
  action: ScheduleAction
  target_run_id: string
  target_kind: ScheduleTargetKind
  target_cut_message_id: string
  target_cut_mode: '' | 'before' | 'after'
  context_ceiling_pct: number
  /** Null on a spawn, which has nothing to point at. */
  target: ScheduleTarget | null
  /** A spawn's model in its CLI's own spelling; empty leaves it to the profile. */
  model: string
  /** The model its next run will actually use, and how the daemon knows. Only the
   *  listing resolves it, so a request card has none. */
  runs_with?: ScheduleRunsWith
  /** When it stops being armed, as epoch seconds. Null for no end date. */
  expires_at: number | null
  when_live: ScheduleWhenLive
  author_kind: ScheduleAuthorKind
  author_session_id: string
  author_run_id: string
  author_name: string
  /** The agent's own account of why, shown to whoever approves it. */
  request_reason: string
  approval_state: ScheduleApproval
  /** Why an agent's schedule needs a person, in the daemon's words. */
  approval_reason: string
  decided_by: string
  /** The most fires in any 24 hours, measured by the daemon. 97 means "more than 96". */
  fires_per_day: number
}

export type ScheduleStatus = {
  enabled: boolean
  total: number
  armed: number
}

/** One Project's schedules, counted by the daemon for the Schedule tab's badge.
 *
 *  `active` is what the tab leads with: armed, waiting on a decision, or stopped on a
 *  failure - everything `scheduleSections` does not fold under "Paused and finished".
 *  The daemon counts it (`schedule_store.counts_as_active`) from stored columns alone,
 *  so the badge costs no listing; `test/fixtures/scheduleActiveCases.json` holds the two
 *  rules to one table. */
export type ScheduleProjectCounts = { total: number; active: number }

/** `GET /api/schedules/summary`. A Project with no schedules has no entry. */
export type ScheduleSummary = { projects: Record<string, ScheduleProjectCounts> }

export type ScheduleDraft = {
  label: string
  prompt: string
  trigger_kind: ScheduleTrigger
  cron: string
  /** Minutes in the editor; seconds on the wire. A field measured in seconds
   *  invites `3600` typed as `360`. */
  interval_minutes: number
  run_at_local: string
  timezone: string
  catch_up: boolean
  overlap: ScheduleOverlap
  backend: string
  profile_id: string
  session_name: string
  /** '' for none. Sent on every save, so clearing the field clears the group. */
  group: string
  daily_run_cap: number
  follow_ups: string[]
  action: ScheduleAction
  target_run_id: string
  target_kind: ScheduleTargetKind
  target_cut_message_id: string
  target_cut_mode: '' | 'before' | 'after'
  /** 0-1. Only a rolling continuation reads it. */
  context_ceiling_pct: number
  /** Display only, never sent: what the target conversation is called, so the editor
   *  can name what it is about to reopen without a second fetch. */
  target_label: string
  target_backend: string
  /** A spawn's model. Round-tripped so editing an agent's schedule cannot drop it. */
  model: string
  /** A resume's answer to "the conversation is already open". */
  when_live: ScheduleWhenLive
  /** `datetime-local` text, or '' for no end date. */
  expires_local: string
}

/** A named cron expression, and the piece of the syntax it demonstrates.
 *
 *  The list is short and each entry earns its place twice: it is a rhythm people
 *  actually want, and between them they cover every part of the five-field grammar -
 *  fixed values, names, ranges, lists, steps, and the day-of-month field. Picking one
 *  fills the field, so the next thing a person does is edit a working expression
 *  rather than write one from a blank box.
 *
 *  `teaches` is shown under the row for whichever preset the current expression
 *  matches, which is why matching is by exact string: a paraphrase of what the user
 *  typed would be a second, weaker cron implementation in the browser. */
export type CronPreset = { label: string; cron: string; teaches: string }

export const CRON_PRESETS: CronPreset[] = [
  {
    get label() { return t("schedules.b197114114") },
    cron: '0 9 * * *',
    get teaches() { return t("schedules.73dd29e19f") },
  },
  {
    get label() { return t("schedules.3378bdf2d0") },
    cron: '0 9 * * mon-fri',
    get teaches() { return t("schedules.8b1213c219") },
  },
  {
    get label() { return t("schedules.50d9d0daf5") },
    cron: '0 9 * * mon',
    get teaches() { return t("schedules.df2b3ea4e1") },
  },
  {
    get label() { return t("schedules.0e0a21cc23") },
    cron: '0 13 * * wed',
    get teaches() { return t("schedules.47c8ba91c6") },
  },
  {
    get label() { return t("schedules.4de22ed297") },
    cron: '0 13 1,15 * *',
    get teaches() { return t("schedules.5d578caf6a") },
  },
  {
    get label() { return t("schedules.81c3c81990") },
    cron: '*/30 * * * *',
    get teaches() { return t("schedules.d8aa1f5f70") },
  },
  {
    get label() { return t("schedules.ab290dae5c") },
    cron: '0 3 1 * *',
    get teaches() { return t("schedules.48f19d9cc4") },
  },
]

/** The preset one expression matches exactly, if any. Whitespace-tolerant, because
 *  the daemon normalizes the expression it stores and the field is free text. */
export function presetForCron(cron: string): CronPreset | undefined {
  const normalized = cron.trim().split(/\s+/).join(' ').toLowerCase()
  return CRON_PRESETS.find(preset => preset.cron === normalized)
}

/** The three target kinds, said in the words of what each one does and costs.
 *
 *  The trade-off is the whole content of the choice, so it is stated on the option
 *  rather than hidden in a doc: a pinned run cannot drift, a rolling continuation
 *  accumulates until compaction eats its own early context, and a pinned point is the
 *  only one a recurring trigger repeats without run N+1 inheriting run N. */
export const TARGET_KIND_COPY: Record<ScheduleTargetKind, { label: string; detail: string }> = {
  run: {
    get label() { return t("schedules.4e2f4255db") },
    get detail() { return t("schedules.c4dd16f041") },
  },
  latest_of_session: {
    get label() { return t("schedules.f2a83b116c") },
    get detail() { return t("schedules.e723a800b1") },
  },
  fork_point: {
    get label() { return t("schedules.f8dbb8e013") },
    get detail() { return t("schedules.0a490b3488") },
  },
}

export const BLOCKED_LABELS: Record<string, string> = {
  get project_missing() { return t("schedules.7211f79522") },
  get automation_disabled() { return t("schedules.bedf1e6863") },
  get install_disabled() { return t("schedules.c38bc66ebf") },
}

export const OUTCOME_LABELS: Record<string, string> = {
  get started() { return t("schedules.59dbf36d99") },
  get spawned() { return t("schedules.c8fc6bf296") },
  get delivered() { return t("schedules.outcomeDelivered") },
  get skipped() { return t("schedules.389595a44d") },
  get failed() { return t("schedules.5d28a90f44") },
  get missed() { return t("schedules.1c33629a93") },
}

/** What a disarmed row says instead of a countdown, by the reason it was disarmed.
 *  "Paused" for anything a person paused, or a reason this table does not know. */
export const INACTIVE_LABELS: Record<string, string> = {
  get awaiting_approval() { return t("schedules.inactiveAwaiting") },
  get dismissed() { return t("schedules.inactiveDismissed") },
  get cancelled() { return t("schedules.inactiveCancelled") },
  get expired() { return t("schedules.inactiveExpired") },
  get completed() { return t("schedules.inactiveCompleted") },
}

export const isAwaitingApproval = (schedule: Pick<Schedule, 'approval_state'>): boolean =>
  schedule.approval_state === 'pending'

export const isAgentAuthored = (schedule: Pick<Schedule, 'author_kind'>): boolean =>
  schedule.author_kind === 'agent'

/** The countdown's stand-in on a row that is not armed. */
export function inactiveLabel(schedule: Schedule): string {
  if (isAwaitingApproval(schedule)) return INACTIVE_LABELS.awaiting_approval
  return INACTIVE_LABELS[schedule.disabled_reason] || t("schedules.inactivePaused")
}

/** "set up by agent planner", or '' for a person's own schedule. */
export function authorLabel(schedule: Pick<Schedule, 'author_kind' | 'author_name' | 'author_session_id'>): string {
  if (schedule.author_kind !== 'agent') return ''
  return t("schedules.authorAgent", { name: schedule.author_name || schedule.author_session_id || '?' })
}

/** The measured frequency, said the way a person reads it. */
export function frequencyLabel(firesPerDay: number): string {
  if (firesPerDay > 96) return t("schedules.frequencyMany")
  return t("schedules.frequencyCount", { count: firesPerDay, many: firesPerDay === 1 ? 'no' : 'yes' })
}

export const emptyDraft = (): ScheduleDraft => ({
  label: '',
  prompt: '',
  trigger_kind: 'cron',
  cron: '0 3 * * *',
  interval_minutes: 360,
  run_at_local: '',
  timezone: '',
  catch_up: false,
  overlap: 'skip',
  backend: '',
  profile_id: '',
  session_name: '',
  group: '',
  daily_run_cap: 0,
  follow_ups: [],
  action: 'spawn',
  target_run_id: '',
  target_kind: 'run',
  target_cut_message_id: '',
  target_cut_mode: '',
  context_ceiling_pct: 0,
  target_label: '',
  target_backend: '',
  model: '',
  when_live: 'skip',
  expires_local: '',
})

/** The conversation a resume schedule is seeded from, as the callers can describe it.
 *
 *  `run_id` is a **history run id**, never a session id, and both call sites have to
 *  pass one: History rows are keyed by it, and a live pane's is `agent_run_id` rather
 *  than its own id, because a pane that rolled its conversation owns a row keyed by
 *  the run. */
export type ResumeSeed = {
  run_id: string
  label: string
  backend: string
  /** Pre-selects the kind. A live pane seeds "wherever it has got to"; a History row
   *  seeds the pinned conversation, which is what the reader is looking at. */
  kind: ScheduleTargetKind
}

/** A one-off resume of `seed`, ready for the editor.
 *
 *  Defaults to `once` with an empty time rather than to a cron expression: the reason
 *  somebody reaches this from a conversation is almost always "pick this up on
 *  Tuesday", and offering `0 3 * * *` would arm a nightly agent by accident. */
export function resumeDraft(seed: ResumeSeed): ScheduleDraft {
  return {
    ...emptyDraft(),
    label: seed.label.slice(0, 80),
    trigger_kind: 'once',
    cron: '0 9 * * *',
    action: 'resume',
    target_run_id: seed.run_id,
    target_kind: seed.kind,
    context_ceiling_pct: seed.kind === 'latest_of_session' ? 0.7 : 0,
    target_label: seed.label,
    target_backend: seed.backend,
  }
}

export function draftFromSchedule(schedule: Schedule): ScheduleDraft {
  return {
    label: schedule.label,
    prompt: schedule.prompt,
    trigger_kind: schedule.trigger_kind,
    cron: schedule.cron || '0 3 * * *',
    interval_minutes: schedule.interval_seconds ? Math.round(schedule.interval_seconds / 60) : 360,
    run_at_local: schedule.run_at ? localInputValue(schedule.run_at) : '',
    timezone: schedule.timezone,
    catch_up: schedule.catch_up,
    overlap: schedule.overlap,
    backend: schedule.backend,
    profile_id: schedule.profile_id,
    session_name: schedule.session_name,
    group: scheduleGroupName(schedule),
    daily_run_cap: schedule.daily_run_cap,
    follow_ups: schedule.follow_ups.map(item => item.body),
    action: schedule.action,
    target_run_id: schedule.target_run_id,
    target_kind: schedule.target_kind,
    target_cut_message_id: schedule.target_cut_message_id,
    target_cut_mode: schedule.target_cut_mode,
    context_ceiling_pct: schedule.context_ceiling_pct,
    target_label: schedule.target?.name || '',
    target_backend: schedule.target?.backend || '',
    model: schedule.model || '',
    when_live: schedule.when_live || 'skip',
    expires_local: schedule.expires_at ? localInputValue(schedule.expires_at) : '',
  }
}

/** `datetime-local` wants the browser's own wall clock, without a zone suffix. */
export function localInputValue(epochSeconds: number): string {
  const moment = new Date(epochSeconds * 1000)
  const pad = (value: number) => String(value).padStart(2, '0')
  return `${moment.getFullYear()}-${pad(moment.getMonth() + 1)}-${pad(moment.getDate())}`
    + `T${pad(moment.getHours())}:${pad(moment.getMinutes())}`
}

export function draftToBody(draft: ScheduleDraft): Record<string, unknown> {
  const resuming = draft.action === 'resume'
  const body: Record<string, unknown> = {
    label: draft.label.trim(),
    prompt: draft.prompt,
    trigger_kind: draft.trigger_kind,
    timezone: draft.timezone.trim(),
    catch_up: draft.catch_up,
    // A conversation opens once, so a resume has no overlap policy to choose and the
    // daemon refuses one. Sent as the only legal value rather than omitted, so a draft
    // that was a spawn a moment ago cannot carry `allow` across the switch.
    overlap: resuming ? 'skip' : draft.overlap,
    session_name: draft.session_name.trim(),
    // Always sent, for a spawn and a resume alike: the editor shows the group it was
    // opened with, so an empty field is the person taking the schedule out of it.
    group: draft.group.trim(),
    daily_run_cap: draft.daily_run_cap || 0,
    follow_ups: draft.follow_ups.map(body => body.trim()).filter(Boolean),
    action: draft.action,
  }
  if (resuming) {
    // The harness, its arguments and the working directory all come from the
    // conversation's own History row. Sending any of them is refused rather than
    // ignored, so they are left off entirely.
    body.target_run_id = draft.target_run_id
    body.target_kind = draft.target_kind
    if (draft.target_kind === 'fork_point') {
      body.target_cut_message_id = draft.target_cut_message_id
      body.target_cut_mode = draft.target_cut_mode || 'after'
    }
    body.context_ceiling_pct = draft.target_kind === 'latest_of_session'
      ? draft.context_ceiling_pct
      : 0
    body.when_live = draft.when_live
  } else {
    body.backend = draft.backend
    body.profile_id = draft.profile_id
    // A model names a harness's own vocabulary, so it only travels with a backend.
    if (draft.backend && draft.model.trim()) body.model = draft.model.trim()
  }
  // Sent only when set: the editor shows the end date it was opened with, so leaving
  // the field empty is the person clearing it, and an absent value means "no end".
  const expires = draft.expires_local ? Date.parse(draft.expires_local) : NaN
  if (!Number.isNaN(expires)) body.expires_at = expires / 1000
  if (draft.trigger_kind === 'cron') body.cron = draft.cron.trim()
  if (draft.trigger_kind === 'interval') body.interval_seconds = Math.round(draft.interval_minutes * 60)
  if (draft.trigger_kind === 'once') {
    const parsed = draft.run_at_local ? Date.parse(draft.run_at_local) : NaN
    body.run_at = Number.isNaN(parsed) ? 0 : parsed / 1000
  }
  return body
}

/** What a row does, in one phrase: the half of a schedule the cadence does not say. */
export function actionLabel(schedule: Schedule): string {
  if (schedule.action !== 'resume') return t("schedules.2edb5380a8")
  const target = schedule.target
  if (!target || target.missing) return t("schedules.19fcb1e1d0")
  if (schedule.target_kind === 'fork_point') return t("schedules.c166c10d2c", { value1: target.name || 'a conversation' })
  if (schedule.target_kind === 'latest_of_session') {
    // Names where the conversation actually is, not where it was pinned. That is the
    // one thing about a rolling target a reader cannot work out from the row.
    return t("schedules.46551c6312", { value1: target.resolved_name || target.name || 'a conversation' })
  }
  return t("schedules.76119080f5", { value1: target.name || 'a conversation' })
}

/** Whether this schedule needs a conversation to exist, and it does not. */
export const targetIsMissing = (schedule: Schedule): boolean =>
  schedule.action === 'resume' && !!schedule.target?.missing

/** Anything that carries a trigger: a saved row, an agent's request card, or a draft. */
export type CadenceSource =
  | Pick<Schedule, 'trigger_kind' | 'cron' | 'interval_seconds' | 'run_at' | 'timezone'>
  | ScheduleDraft

/** What the row says under the label: the trigger, in words (`scheduleCadence.ts`). */
export function cadenceLabel(schedule: CadenceSource, viewerZone?: string): string {
  const kind = schedule.trigger_kind
  if (kind === 'cron') {
    const phrase = cronPhrase('cron' in schedule ? schedule.cron : '')
    return phrase ? phrase + zoneSuffix(schedule.timezone, viewerZone) : t("schedules.cadenceCustom")
  }
  if (kind === 'interval') {
    const seconds = 'interval_seconds' in schedule
      ? Number(schedule.interval_seconds || 0)
      : Math.round(schedule.interval_minutes * 60)
    return t("schedules.917f8cddb8", { value1: durationLabel(seconds) })
  }
  const at = 'run_at' in schedule ? schedule.run_at : null
  if (!at) return t("schedules.200651a8b2")
  const moment = new Date(at * 1000)
  return t("schedules.cadenceOnce", {
    date: moment.toLocaleDateString(uiLocale.value, { month: 'short', day: 'numeric' }),
    time: clockLabel(moment.getHours(), moment.getMinutes()),
  })
}

export function durationLabel(seconds: number): string {
  if (!seconds || seconds < 0) return '—'
  if (seconds < 3600) return t("schedules.ef4135f675", { value1: Math.round(seconds / 60) })
  if (seconds < 86_400) {
    const hours = seconds / 3600
    return t("schedules.b30c713499", { value1: Number.isInteger(hours) ? hours : hours.toFixed(1) })
  }
  const days = seconds / 86_400
  return t("schedules.0e28352d24", { value1: Number.isInteger(days) ? days : days.toFixed(1) })
}

/** "in 4h" / "in 3d" / "now" for a future instant, using the daemon's clock. */
export function untilLabel(epochSeconds: number | null, now: number = serverNow()): string {
  if (!epochSeconds) return t("schedules.a497cf81d9")
  const delta = epochSeconds - now
  if (delta <= 0) return t("schedules.458a4770df")
  if (delta < 90) return t("schedules.5ac462fcf9")
  if (delta < 3600) return t("schedules.7618f5958a", { value1: Math.round(delta / 60) })
  if (delta < 86_400) return t("schedules.4c9882b696", { value1: Math.round(delta / 3600) })
  return t("schedules.ca2efafdf7", { value1: Math.round(delta / 86_400) })
}

export function absoluteLabel(epochSeconds: number | null): string {
  if (!epochSeconds) return '—'
  return new Date(epochSeconds * 1000).toLocaleString(uiLocale.value, {
    month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit',
  })
}

/** The one-line verdict a row leads with. */
export function outcomeLabel(schedule: Schedule): string {
  if (!schedule.last_outcome) return t("schedules.de5f9d00b8")
  const label = OUTCOME_LABELS[schedule.last_outcome] || schedule.last_outcome
  return t("schedules.e2d7978faa", { label: label, value2: absoluteLabel(schedule.last_fire_at) })
}

/** Rows that need a human: a request to decide, a failure, or armed-but-cannot-fire.
 *
 *  A paused schedule is deliberately not included - pausing is a decision someone
 *  already made, and counting it would train people to ignore the count. Defined by
 *  `attentionReason` so the list's first section and this cannot disagree. */
export function needsAttention(schedules: Schedule[]): Schedule[] {
  return schedules.filter(schedule => attentionReason(schedule) !== '')
}

/** Sort for display: armed and soonest first, then paused, then unarmed. */
export function orderSchedules(schedules: Schedule[]): Schedule[] {
  return [...schedules].sort((left, right) => {
    if (left.enabled !== right.enabled) return left.enabled ? -1 : 1
    const leftFire = left.next_fire_at ?? Number.POSITIVE_INFINITY
    const rightFire = right.next_fire_at ?? Number.POSITIVE_INFINITY
    if (leftFire !== rightFire) return leftFire - rightFire
    return left.label.localeCompare(right.label)
  })
}

/** Why a row is asking for the reader, most urgent first, or '' when it is not.
 *
 *  One reason per row, in the order a person would act on them: an agent's request is
 *  waiting on a decision only they can make, a blocked or orphaned row looks armed and
 *  is inert, and a failure already happened. The order matters because the row draws
 *  exactly one exception line, and a pending request that is also blocked is first of
 *  all a request. */
export type AttentionReason = '' | 'approval' | 'blocked' | 'target_missing' | 'failed'

export function attentionReason(schedule: Schedule): AttentionReason {
  // An agent's request is waiting on exactly one thing, and it is the reader.
  if (isAwaitingApproval(schedule)) return 'approval'
  // The install-wide stop is not a row's problem: it silences every schedule at once
  // and is stated once, above the list, with its switch. Counting it here would move
  // the whole list under "needs you" and hide the rows that have a reason of their own.
  if (schedule.enabled && schedule.blocked !== '' && schedule.blocked !== 'install_disabled') return 'blocked'
  // An armed resume whose conversation has been deleted can never fire. It is the
  // same class of failure as `blocked` - a row that looks armed and is inert - and it
  // is worth saying *before* the next fire disables it, because that fire may be a
  // week away.
  if (schedule.enabled && targetIsMissing(schedule)) return 'target_missing'
  if (schedule.last_outcome === 'failed') return 'failed'
  return ''
}

/** The list, cut into the three things a reader comes to it for.
 *
 *  `attention` is what needs them, `armed` is what will fire on its own, and `off` is
 *  everything that will not - paused, expired, cancelled, dismissed, completed. Every
 *  row lands in exactly one, the first it qualifies for, so nothing is drawn twice and
 *  a failing armed schedule is found under what needs them rather than under what is
 *  fine. `off` is drawn folded: it is a record, not something to act on. */
export type ScheduleSections = { attention: Schedule[]; armed: Schedule[]; off: Schedule[] }

export function scheduleSections(schedules: Schedule[]): ScheduleSections {
  const sections: ScheduleSections = { attention: [], armed: [], off: [] }
  for (const schedule of orderSchedules(schedules)) {
    if (attentionReason(schedule)) sections.attention.push(schedule)
    else if (schedule.enabled) sections.armed.push(schedule)
    else sections.off.push(schedule)
  }
  // A request is waiting on a person, so it leads what needs them whenever it fires.
  sections.attention.sort((left, right) =>
    Number(isAwaitingApproval(right)) - Number(isAwaitingApproval(left)))
  return sections
}

/** Rows under the Project they belong to, for the every-Project view.
 *
 *  Groups keep the order their first row arrived in, and rows keep theirs, so a list
 *  sorted soonest-first stays soonest-first at both levels: the Project whose next
 *  schedule fires first is first. A row whose Project is no longer registered has no
 *  name, and is grouped under its id rather than dropped. */
export type ScheduleGroup = { project_id: string; project_name: string; rows: Schedule[] }

export function groupByProject(schedules: Schedule[]): ScheduleGroup[] {
  const groups = new Map<string, ScheduleGroup>()
  for (const schedule of schedules) {
    let group = groups.get(schedule.project_id)
    if (!group) {
      group = { project_id: schedule.project_id, project_name: schedule.project_name, rows: [] }
      groups.set(schedule.project_id, group)
    }
    group.rows.push(schedule)
  }
  return [...groups.values()]
}

/** A schedule's group, as the tab compares it. The daemon already normalizes what it
 *  stores; this repeats the whitespace half so a row from an older daemon, which sends no
 *  group at all, reads as ungrouped rather than as `undefined`. */
export function scheduleGroupName(schedule: Pick<Schedule, 'group'>): string {
  return (schedule.group || '').trim().replace(/\s+/g, ' ')
}

/** Two spellings of one name are one group: "Intel" typed once and "intel" the next
 *  time are the same system to the person who typed them. */
const groupKey = (name: string): string => name.toLowerCase()

const byGroupName = (left: string, right: string): number =>
  left.localeCompare(right, undefined, { sensitivity: 'base' }) || (left < right ? -1 : left > right ? 1 : 0)

/** One of the sections armed schedules are drawn in.
 *
 *  `key` is what a fold is remembered by, so it must not move when the rows do: a named
 *  group's is its case-folded name, and the two automatic sections have fixed ones. */
export type ArmedSection =
  | { kind: 'group'; key: `group:${string}`; name: string; rows: Schedule[] }
  | { kind: 'recurring'; key: 'recurring'; name: ''; rows: Schedule[] }
  | { kind: 'oneoff'; key: 'oneoff'; name: ''; rows: Schedule[] }

/** The armed rows, cut by the system each belongs to.
 *
 *  A schedule with a group is listed under it, because "these five belong to the nightly
 *  intelligence run" is what a reader of a long list cannot otherwise reconstruct. The
 *  rest split by whether they come back: a recurring schedule is standing machinery, and a
 *  one-off is an errand that will be gone after it fires, and mixing the two is what made
 *  a long armed list hard to read.
 *
 *  Named groups come first, alphabetically, then Recurring, then One-off. A group is
 *  shown in the first spelling met, which is the soonest-firing row's. Groups are per
 *  Project, but in the every-Project view one name is one section: a name shared across
 *  Projects is the same system spanning them, and the rows inside are still grouped by
 *  Project. Rows keep the order they arrived in, soonest first. Empty sections are left
 *  out. */
export function armedSections(armed: readonly Schedule[]): ArmedSection[] {
  const named = new Map<string, Extract<ArmedSection, { kind: 'group' }>>()
  const recurring: Schedule[] = []
  const oneoff: Schedule[] = []
  for (const schedule of armed) {
    const name = scheduleGroupName(schedule)
    if (!name) {
      (schedule.trigger_kind === 'once' ? oneoff : recurring).push(schedule)
      continue
    }
    const key = groupKey(name)
    const section = named.get(key)
    if (section) section.rows.push(schedule)
    else named.set(key, { kind: 'group', key: `group:${key}`, name, rows: [schedule] })
  }
  const sections: ArmedSection[] = [...named.values()].sort((left, right) => byGroupName(left.name, right.name))
  if (recurring.length) sections.push({ kind: 'recurring', key: 'recurring', name: '', rows: recurring })
  if (oneoff.length) sections.push({ kind: 'oneoff', key: 'oneoff', name: '', rows: oneoff })
  return sections
}

/** Every group these schedules use, once each, in the order the sections are drawn.
 *
 *  What the editor offers as it is typed into, so joining an existing system is picking
 *  its name rather than retyping it - and a near-miss spelling, which would quietly start
 *  a second section, is the thing the list is there to prevent. */
export function scheduleGroupNames(schedules: readonly Schedule[]): string[] {
  const names = new Map<string, string>()
  for (const schedule of schedules) {
    const name = scheduleGroupName(schedule)
    if (name && !names.has(groupKey(name))) names.set(groupKey(name), name)
  }
  return [...names.values()].sort(byGroupName)
}

/** Where the armed sections' folds are kept: per device, like every other fold in the
 *  drawer, because which systems a person wants out of the way is a property of how they
 *  read this screen and not of the schedules. */
export const SCHEDULE_SECTION_FOLDS_KEY = 'mux.schedule.sectionFolds.v1'

/** The stored folds, by section key. Only folded sections are kept, so the map holds what
 *  a person closed rather than one entry per group that ever existed; anything unreadable
 *  is no folds at all, which draws every section open. */
export function parseSectionFolds(raw: string | null): Record<string, true> {
  if (!raw) return {}
  let parsed: unknown
  try { parsed = JSON.parse(raw) } catch { return {} }
  if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) return {}
  const folds: Record<string, true> = {}
  for (const [key, value] of Object.entries(parsed)) if (value === true) folds[key] = true
  return folds
}

/** `folds` with one section's fold flipped, as a new object. */
export function toggleSectionFold(folds: Readonly<Record<string, true>>, key: string): Record<string, true> {
  const next = { ...folds }
  if (next[key]) delete next[key]
  else next[key] = true
  return next
}

/** How many of the editor's folded options a draft has moved off their defaults.
 *
 *  The editor leads with what, when and who, and folds the rest. A folded option that
 *  is set and invisible is how a schedule surprises its author, so the fold says how
 *  many are set and opens by itself when any is. Only options the current action can
 *  actually use are counted: a resume has no overlap policy, a spawn no `when_live`. */
export function advancedOptionsSet(draft: ScheduleDraft): number {
  const resuming = draft.action === 'resume'
  const recurring = draft.trigger_kind !== 'once'
  return [
    draft.timezone.trim() !== '',
    recurring && draft.expires_local !== '',
    draft.session_name.trim() !== '',
    draft.group.trim() !== '',
    !resuming && draft.overlap !== 'skip',
    resuming && draft.target_kind !== 'fork_point' && draft.when_live !== 'skip',
    draft.catch_up,
    draft.daily_run_cap > 0,
    draft.follow_ups.some(body => body.trim() !== ''),
  ].filter(Boolean).length
}
