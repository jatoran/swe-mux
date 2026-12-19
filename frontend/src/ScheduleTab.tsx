import { catalogRevision, rich, t, locale as uiLocale } from './localization/index.ts'
import { useEffect, useMemo, useRef, useState } from 'preact/hooks'
import { api } from './api'
import { Dropdown } from './Dropdown'
import { CompactGrantFlag, GrantButton } from './GrantGate'
import { harnessMark } from './harnessIcons'
import { harnessDisplayName, promptDeliveryHarnesses } from './harnessRegistry'
import { ModelName } from './ModelName'
import {
  branchModeFor, branchPointEligible, branchPointPreview, branchPointsEmptyMessage,
  orderedBranchPoints, type BranchPoint, type HistoryBranchPoints,
} from './branchPoints'
import type { ProjectScope } from './processFleet'
import {
  rememberScheduleListing, rememberedScheduleListing, scheduleListingPath, type ScheduleListing,
} from './scheduleListing'
import {
  BLOCKED_LABELS, CRON_PRESETS, OUTCOME_LABELS, SCHEDULE_SECTION_FOLDS_KEY, TARGET_KIND_COPY,
  absoluteLabel, actionLabel, advancedOptionsSet, armedSections, attentionReason, authorLabel,
  cadenceLabel, draftFromSchedule, draftToBody, emptyDraft, frequencyLabel, groupByProject,
  inactiveLabel, isAgentAuthored, isAwaitingApproval, parseSectionFolds, presetForCron,
  scheduleGroupName, scheduleGroupNames, scheduleSections, targetIsMissing, toggleSectionFold,
  untilLabel,
  type ArmedSection, type Schedule, type ScheduleDraft, type ScheduleRun, type ScheduleTargetKind,
  type ScheduleWhenLive,
} from './schedules'
import { transcriptSpeaker } from './transcriptView'
import type { LaunchProfile, Project } from './types'

// The drawer's Schedule tab: what this Project starts on its own, and what happened
// last time it did.
//
// It sits beside Processes because the two answer the same question at different
// times - what is running now, and what will run later - and it is a tab rather than a
// modal because the decisions it offers (pause this, run it now, is last night's
// session still open) are judgements about live sessions, which are legible in the
// workspace behind the drawer.
//
// The list leads with what needs the reader and ends with what is off. Between them, what
// is armed is cut by the system each schedule belongs to: one foldable section per named
// group, then the ungrouped ones split into Recurring and One-off, because a long armed
// list mixed standing machinery with errands and hid which schedules work together. A
// folded row is two lines. Everything a row has to say beyond that waits for the row to
// be opened, except the one thing it must not hide: that it cannot fire, that it failed,
// or that an agent is waiting on a decision. A list where every row is quiet is what lets
// the row with a problem be seen.
//
// Two things it deliberately does not do:
//
//  * It never computes a fire time. Cron plus a timezone plus daylight saving has one
//    implementation, in the daemon, and the editor asks `/api/schedules/preview` so the
//    times shown before saving come from the code that will actually fire.
//  * It never presents a schedule as working when it cannot fire. `blocked` is a live
//    permission answer, rendered as a row-level warning with the way to fix it, because
//    an armed-looking row that is silently inert is the failure this surface exists to
//    prevent. A resume whose conversation has been deleted is the same class of lie and
//    is rendered the same way.
//
// A *resume* schedule is never authored from a blank form here. It is seeded from the
// conversation it reopens - the History row's "Resume later…", or a pane's own menu -
// because the one thing this tab cannot offer is a way to find a conversation, and an
// editor with an empty "run id" box would be a worse conversation picker than the one
// that already exists. What it does own is everything about the seeded schedule: when,
// how the target may move, and what to say on arrival.

type Props = {
  /** The active Project. Unscoped means "this one", like every Project-scoped tab. */
  project?: Project
  projects: Project[]
  /** Every enabled launch profile; the editor filters to the chosen harness. */
  profiles: LaunchProfile[]
  /** '' = every Project, anything else that Project. Already resolved by the caller,
   *  which owns it so the scope survives a tab switch. */
  scope: ProjectScope
  /** `null` hands the scope back: "the Project the drawer sits beside", which follows a
   *  Project switch. '' asks for every Project, and has to stay distinct from `null` -
   *  collapsing the two is what once made "All projects" snap straight back. */
  onScope: (scope: ProjectScope | null) => void
  onOpenSession: (sessionId: string) => void
  /** A resume seeded from elsewhere, opened straight into the editor. Consumed once:
   *  the caller clears it, so re-opening the tab does not reopen the form. */
  seed?: ScheduleDraft | null
  onSeedConsumed?: () => void
  onDone: () => void
}

const NO_SCHEDULES: Schedule[] = []

/** Why a schedule that names no model runs with the one shown. One it names itself, or a
 *  conversation's own, needs no explaining. */
const MODEL_SOURCE_LABELS: Record<string, string> = {
  get project() { return t("ScheduleTab.modelFromProject") },
  get harness() { return t("ScheduleTab.modelFromHarness") },
  get last_run() { return t("ScheduleTab.modelFromLastRun") },
}

const REFRESH_MS = 30_000

const readSectionFolds = (): Record<string, true> => {
  try { return parseSectionFolds(localStorage.getItem(SCHEDULE_SECTION_FOLDS_KEY)) } catch { return {} }
}

const writeSectionFolds = (folds: Record<string, true>): void => {
  try { localStorage.setItem(SCHEDULE_SECTION_FOLDS_KEY, JSON.stringify(folds)) }
  catch { /* private mode: the fold still holds for this mount */ }
}

/** What a run's line adds after its time: who ran it, when a timer did not. */
function runOriginLabel(run: ScheduleRun): string {
  if (run.origin === 'manual') return t("ScheduleTab.c79d3fa09e")
  if (run.origin !== 'agent') return ''
  return run.requested_by_name
    ? t("ScheduleTab.runByAgentNamed", { name: run.requested_by_name })
    : t("ScheduleTab.runByAgent")
}

/** An armed section's heading: its group's name, or which kind of ungrouped it holds. */
function armedSectionHeading(section: ArmedSection): string {
  const count = section.rows.length
  if (section.kind === 'group') return t("ScheduleTab.sectionGroup", { name: section.name, count: count })
  if (section.kind === 'oneoff') return t("ScheduleTab.sectionOneOff", { count: count })
  return t("ScheduleTab.sectionRecurring", { count: count })
}

export function ScheduleTab({
  project, projects, profiles, scope, onScope, onOpenSession, seed, onSeedConsumed, onDone,
}: Props) {
  // Held with the scope it answers, so a scope change never draws the last scope's rows
  // under the new one's name: it draws what that scope last answered, or nothing yet.
  const [held, setHeld] = useState<{ scope: string; listing: ScheduleListing } | null>(null)
  const listing = held && held.scope === scope ? held.listing : rememberedScheduleListing(scope)
  const schedules = listing?.schedules || NO_SCHEDULES
  const status = listing?.status || null
  const [error, setError] = useState('')
  const [loading, setLoading] = useState(true)
  const [busy, setBusy] = useState('')
  // The schedule itself rather than its id: a one-time schedule can fire while it is being
  // edited and leave the list, and Save must still change it instead of writing a second.
  const [editing, setEditing] = useState<Schedule | 'new' | null>(null)
  const [draft, setDraft] = useState<ScheduleDraft>(emptyDraft)
  const [expanded, setExpanded] = useState<string | null>(null)
  // A delete takes the run history with it and cannot be undone, so it is two presses
  // rather than one. Held per row, and dropped when the row folds or anything else is
  // pressed, so a confirmation never outlives the moment it was asked in.
  const [confirmingDelete, setConfirmingDelete] = useState<string | null>(null)
  // Paused and finished schedules are a record rather than something to act on, so
  // they start folded. Per mount on purpose: reopening the tab leads with what is live.
  // They are also not read until they are opened (`scheduleListing.ts`).
  const [showOff, setShowOff] = useState(false)
  // The armed sections' folds outlive the mount, unlike the record's: a person who folds a
  // system away has said they do not need to watch it, and that holds until they unfold it.
  const [folds, setFolds] = useState(readSectionFolds)
  const generation = useRef(0)

  const load = async () => {
    const ticket = ++generation.current
    try {
      const payload = await api<ScheduleListing>('GET', scheduleListingPath(scope, showOff), undefined, { timeoutMs: 15_000 })
      if (ticket !== generation.current) return
      rememberScheduleListing(scope, payload)
      setHeld({ scope, listing: payload })
      setError('')
    } catch (cause) {
      if (ticket !== generation.current) return
      setError(cause instanceof Error ? cause.message : String(cause))
    } finally {
      if (ticket === generation.current) setLoading(false)
    }
  }

  useEffect(() => {
    setLoading(true)
    void load()
    // One cheap GET while the tab is open. Nothing here polls the daemon's process
    // tree or its transcripts, so an open tab costs a query per half minute. There is
    // no refresh button because there is nothing for one to do that this does not.
    const timer = setInterval(() => void load(), REFRESH_MS)
    // And one more whenever a schedule changes or fires anywhere, so an agent's new
    // request, a decision taken on the phone, or an expiry shows without the wait.
    const onChanged = () => void load()
    window.addEventListener('mux:schedules-changed', onChanged)
    return () => {
      clearInterval(timer)
      window.removeEventListener('mux:schedules-changed', onChanged)
    }
  }, [scope, showOff])

  // A seed is a request to author one schedule, so it opens the editor once and is
  // handed back immediately. Keeping it would reopen the form every time the tab
  // remounted, over a schedule the user may already have saved.
  useEffect(() => {
    if (!seed) return
    setDraft(seed)
    setEditing('new')
    onSeedConsumed?.()
  }, [seed])

  const sections = useMemo(() => scheduleSections(schedules), [schedules, uiLocale.value, catalogRevision.value])
  const armed = useMemo(() => armedSections(sections.armed), [sections])
  // The Project the list is scoped to, or - while it shows every Project - the one the
  // drawer sits beside, which is where a new schedule would be written.
  const activeProject = projects.find(item => item.id === scope) || project

  const toggleFold = (key: string) => setFolds(current => {
    const next = toggleSectionFold(current, key)
    writeSectionFolds(next)
    return next
  })

  const act = async <T,>(key: string, operation: () => Promise<T>): Promise<T | null> => {
    setBusy(key)
    try {
      const result = await operation()
      setError('')
      await load()
      return result
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause))
      return null
    } finally {
      setBusy('')
    }
  }

  const startNew = () => {
    setDraft({ ...emptyDraft(), timezone: '' })
    setEditing('new')
  }

  const startEdit = (schedule: Schedule) => {
    setDraft(draftFromSchedule(schedule))
    setEditing(schedule)
  }

  const save = async (schedule: Schedule | null) => {
    const body = draftToBody(draft)
    const saved = await act('save', async () => {
      if (schedule) {
        return api<Schedule>('PATCH', `/api/schedules/${schedule.id}`, { ...body, revision: schedule.revision })
      }
      const target = scope || project?.id || ''
      if (!target) throw new Error(t("ScheduleTab.68047b1692"))
      return api<Schedule>('POST', `/api/projects/${target}/schedules`, body)
    })
    if (saved) setEditing(null)
  }

  if (editing !== null) {
    const schedule = editing === 'new' ? null : schedules.find(item => item.id === editing.id) || editing
    // Groups are per Project, so the names offered are the ones the schedule's own Project
    // already uses - which in the every-Project view is not every name on the screen.
    const home = schedule ? schedule.project_id : scope || project?.id || ''
    return <ScheduleEditor
      draft={draft}
      onDraft={setDraft}
      groupNames={scheduleGroupNames(schedules.filter(item => item.project_id === home))}
      profiles={profiles}
      busy={busy === 'save'}
      error={error}
      projectName={(schedule ? projects.find(item => item.id === schedule.project_id)?.name : activeProject?.name) || ''}
      onCancel={() => { setEditing(null); setError('') }}
      onSave={() => void save(schedule)}
    />
  }

  const toggle = (schedule: Schedule) => {
    setConfirmingDelete(null)
    setExpanded(current => current === schedule.id ? null : schedule.id)
  }

  const openSession = (sessionId: string) => { onOpenSession(sessionId); onDone() }

  // What its next run uses. A model is drawn beside its harness's mark everywhere, and a
  // harness whose default is written down nowhere is named rather than left blank.
  const modelOf = (schedule: Schedule) => {
    const runs = schedule.runs_with
    const backend = runs?.backend || schedule.backend
    if (!backend && !runs?.model) return null
    return <span class="schedule-model">
      {backend && <i class={`provider-glyph ${backend}`} aria-hidden="true">{harnessMark(backend)}</i>}
      <ModelName model={runs?.model || schedule.model} fallback={t("ScheduleTab.modelDefault", { harness: harnessDisplayName(backend) })} />
    </span>
  }

  // One schedule. Folded, it is its name on up to two lines with when it next fires, then
  // when it runs and with which model. Starting a new session is what a schedule does, so
  // only a resume says what it does instead. Another line appears only for the
  // row that has something to say - a request to decide, a reason it cannot fire, a
  // run that failed - which is what lets a problem stand out in a list where every
  // other row is quiet. Everything else waits for the row to be opened.
  //
  // `tagGroup` is for the sections that are not cut by group: there the row names its
  // group on its cadence line, so a failing schedule still says which system it belongs
  // to. Under its own group's heading that would say the heading again.
  const row = (schedule: Schedule, tagGroup: boolean) => {
    const open = expanded === schedule.id
    const group = tagGroup ? scheduleGroupName(schedule) : ''
    const pending = isAwaitingApproval(schedule)
    const missing = targetIsMissing(schedule)
    // The install-wide stop silences every schedule at once and is stated once, above
    // the list, with its switch. Repeating it on each row would bury the rows that have
    // a problem of their own.
    const blocked = schedule.blocked !== '' && schedule.blocked !== 'install_disabled'
    const failed = attentionReason(schedule) === 'failed'
    const confirming = confirmingDelete === schedule.id
    // A request is not paused: nobody decided to stop it, it is waiting on a decision.
    // Dimming it like a paused row would make the one row that needs reading the
    // faintest in the list.
    return <section
      class={`schedule-row ${schedule.enabled || pending ? '' : 'paused'} ${blocked || missing ? 'blocked' : ''} ${pending ? 'awaiting' : ''} ${failed ? 'failed' : ''}`}
      key={schedule.id}
    >
      <div class="schedule-line">
        {/* An agent's pending request has no switch. Arming one is approving it, and
            that is offered as a button naming the act rather than as a toggle a stray
            press could flip. */}
        {pending ? <span class="schedule-switch-gap" aria-hidden="true" /> : <button
          type="button"
          role="switch"
          class="schedule-switch"
          aria-checked={schedule.enabled}
          aria-label={t("ScheduleTab.switchLabel", { label: schedule.label })}
          title={schedule.enabled ? t("ScheduleTab.switchPause") : t("ScheduleTab.switchArm")}
          disabled={busy !== ''}
          onClick={() => void act(`arm:${schedule.id}`, () => api('PATCH', `/api/schedules/${schedule.id}`, { enabled: !schedule.enabled }))}
        ><span /></button>}
        <button type="button" class="schedule-heading" aria-expanded={open} onClick={() => toggle(schedule)}>
          <span>
            <strong>{schedule.label}</strong>
            {/* Said before the next fire is skipped for it, rather than left for the
                run history to explain afterwards. */}
            {schedule.run_in_progress && <i
              class="schedule-open"
              title={schedule.overlap === 'skip' ? t("ScheduleTab.sessionOpenSkips") : t("ScheduleTab.sessionOpenAllows")}
            >{t("ScheduleTab.sessionOpen")}</i>}
            <em class="schedule-when">{schedule.enabled ? untilLabel(schedule.next_fire_at) : inactiveLabel(schedule)}</em>
          </span>
          <small>
            <span>{cadenceLabel(schedule)}</span>
            {modelOf(schedule)}
            {schedule.action === 'resume' && <span>{actionLabel(schedule)}</span>}
            {group && <span class="schedule-group-tag" title={t("ScheduleTab.groupTagTitle", { group: group })}>{group}</span>}
          </small>
        </button>
      </div>
      {/* Who wrote it and why, on the row itself while it waits: an agent's stated
          reason is the one piece of context the person deciding cannot get anywhere
          else. Once decided it moves into the opened row with everything else. */}
      {pending && <>
        <p class="schedule-approval">
          <strong>{t("ScheduleTab.approvalHeading")}</strong>
          {' '}
          <small>{schedule.approval_reason}{schedule.trigger_kind !== 'once' ? ` (${frequencyLabel(schedule.fires_per_day)})` : ''}</small>
        </p>
        <p class="schedule-author">
          <span>{authorLabel(schedule)}</span>
          {schedule.request_reason && <em>{schedule.request_reason}</em>}
        </p>
        <div class="schedule-actions">
          <button
            class="primary"
            disabled={busy !== ''}
            onClick={() => void act(`decide:${schedule.id}`, () => api('POST', `/api/schedules/${schedule.id}/decide`, { decision: 'approve' }))}
          >{t("ScheduleTab.approve")}</button>
          <button
            disabled={busy !== ''}
            onClick={() => void act(`decide:${schedule.id}`, () => api('POST', `/api/schedules/${schedule.id}/decide`, { decision: 'dismiss' }))}
          >{t("ScheduleTab.dismiss")}</button>
        </div>
      </>}
      {/* A resume against a conversation that has been deleted reads armed and can
          never fire, which is the same lie `blocked` exists to prevent. Said on the
          row rather than left for the run history, because the next fire that would
          record it may be a week away. */}
      {missing && <p class="schedule-blocked">{t("ScheduleTab.c40ee4fea2")}</p>}
      {blocked && <p class="schedule-blocked">
        {BLOCKED_LABELS[schedule.blocked] || schedule.blocked}
        {' '}
        {schedule.blocked === 'automation_disabled' && <GrantButton
          id="project.scheduledRuns" projectId={schedule.project_id} onGranted={load}
        >{t("ScheduleTab.2d70ba1a2d")}</GrantButton>}
      </p>}
      {failed && <p class="schedule-failed">
        <span>{t("ScheduleTab.lastFailed", { when: absoluteLabel(schedule.last_fire_at) })}</span>
        {schedule.last_reason && <em title={schedule.last_reason}>{schedule.last_reason}</em>}
      </p>}
      {open && <div class="schedule-detail">
        <div class="schedule-actions">
          {confirming ? <>
            <span class="schedule-confirm">{t("ScheduleTab.deletePrompt")}</span>
            <button
              class="danger armed"
              disabled={busy !== ''}
              onClick={() => { setConfirmingDelete(null); void act(`delete:${schedule.id}`, () => api('DELETE', `/api/schedules/${schedule.id}`)) }}
            >{t("ScheduleTab.deleteConfirm")}</button>
            <button disabled={busy !== ''} onClick={() => setConfirmingDelete(null)}>{t("ScheduleTab.deleteKeep")}</button>
          </> : <>
            {!pending && <button
              disabled={busy !== ''}
              title={t("ScheduleTab.755ae1c9b1")}
              onClick={() => void act(`run:${schedule.id}`, () => api('POST', `/api/schedules/${schedule.id}/run`))}
            >{busy === `run:${schedule.id}` ? t("ScheduleTab.407944301e") : t("ScheduleTab.2bb215f2a2")}</button>}
            <button disabled={busy !== ''} onClick={() => startEdit(schedule)}>{t("ScheduleTab.262121c537")}</button>
            <button
              class="danger"
              disabled={busy !== ''}
              onClick={() => setConfirmingDelete(schedule.id)}
            >{t("ScheduleTab.6197595503")}</button>
          </>}
        </div>
        <dl class="schedule-facts">
          {schedule.enabled && !!schedule.next_fire_at && <div>
            <dt>{t("ScheduleTab.factNext")}</dt>
            <dd>{absoluteLabel(schedule.next_fire_at)}</dd>
          </div>}
          <div>
            <dt>{t("ScheduleTab.factLast")}</dt>
            <dd>
              <span title={schedule.last_reason || undefined}>
                {schedule.last_outcome ? t("ScheduleTab.4040b7c06c", { value1: OUTCOME_LABELS[schedule.last_outcome] || schedule.last_outcome, value2: absoluteLabel(schedule.last_fire_at) }) : t("ScheduleTab.de5f9d00b8")}
              </span>
              {schedule.last_session_id && <button
                class="link"
                title={t("ScheduleTab.5a8c65ccf7")}
                onClick={() => openSession(schedule.last_session_id as string)}
              >{t("ScheduleTab.bf8caf6677")}</button>}
            </dd>
          </div>
          {!!schedule.runs_with?.model && <div>
            <dt>{t("ScheduleTab.factModel")}</dt>
            <dd>
              <span>{schedule.runs_with.model}</span>
              {MODEL_SOURCE_LABELS[schedule.runs_with.source] && <em class="schedule-model-source">{MODEL_SOURCE_LABELS[schedule.runs_with.source]}</em>}
            </dd>
          </div>}
          {!!schedule.expires_at && <div>
            <dt>{t("ScheduleTab.factEnds")}</dt>
            <dd>{absoluteLabel(schedule.expires_at)}</dd>
          </div>}
        </dl>
        {/* An agent's schedule carries the authority its Project granted agents, which
            is worth knowing before pausing or editing it. */}
        {!pending && isAgentAuthored(schedule) && <p class="schedule-author">
          <span>{authorLabel(schedule)}</span>
          {schedule.request_reason && <em>{schedule.request_reason}</em>}
        </p>}
        {schedule.action === 'resume' && schedule.target && !schedule.target.missing && <p class="schedule-target">
          <strong>{TARGET_KIND_COPY[schedule.target_kind].label}</strong>
          <small>
            {t("ScheduleTab.1770faf36f", { backend: schedule.target.backend, name: schedule.target.name })}
            {/* Only worth a second line when the two differ, which is exactly when
                the pinned row is no longer where the work is. */}
            {schedule.target_kind === 'latest_of_session'
              && schedule.target.resolved_run_id !== schedule.target.run_id && t("ScheduleTab.d50db6315d", { resolved_name: schedule.target.resolved_name })}
            {schedule.context_ceiling_pct > 0 && t("ScheduleTab.4043075b82", { value1: Math.round(schedule.context_ceiling_pct * 100) })}
          </small>
        </p>}
        <p class="schedule-prompt">{schedule.prompt}</p>
        {schedule.follow_ups.length > 0 && <p class="schedule-followups">{rich("ScheduleTab.0267b83808", { length: schedule.follow_ups.length, value2: (schedule.follow_ups.length === 1) ? 'yes' : 'no' })}</p>}
        <ol class="schedule-runs">
          {!schedule.runs.length && <li class="schedule-empty">{t("ScheduleTab.c13e0702db")}</li>}
          {schedule.runs.map(run => <li key={run.id} class={`schedule-run ${run.outcome}`}>
            <span>{OUTCOME_LABELS[run.outcome] || run.outcome}</span>
            <small title={run.requested_by || undefined}>{absoluteLabel(run.started_at)}{runOriginLabel(run)}</small>
            {run.reason && <em title={run.reason}>{run.reason}</em>}
            {run.session_id && <button class="link" onClick={() => openSession(run.session_id as string)}>{t("ScheduleTab.3f3af1eceb")}</button>}
          </li>)}
        </ol>
      </div>}
    </section>
  }

  // One Project's rows are a flat list. Every Project's are grouped under the Project
  // they belong to, in the order the list arrived in, so the Project whose schedule
  // fires soonest leads and a name is said once instead of on every row.
  const rows = (items: Schedule[], tagGroup: boolean) => scope
    ? items.map(item => row(item, tagGroup))
    : groupByProject(items).map(group => <div class="schedule-group" key={group.project_id}>
        <h5>{group.project_name || group.project_id}</h5>
        {group.rows.map(item => row(item, tagGroup))}
      </div>)

  // What is off is counted by the daemon and only its rows wait to be asked for, so the
  // heading is right before the section is ever opened.
  const offCount = listing ? Math.max(listing.counts.total - listing.counts.active, sections.off.length) : 0
  const empty = !schedules.length && !offCount

  return <div class="schedule-tab">
    <div class="schedule-filters">
      {/* Two states, so two buttons: one Project or all of them. The first names the
          Project being shown, and choosing it again after "All" follows the Project
          the drawer sits beside rather than pinning whichever was active then. */}
      <div class="schedule-scope" role="group" aria-label={t("ScheduleTab.b57822813c")}>
        <button
          type="button"
          aria-pressed={scope !== ''}
          disabled={!activeProject}
          title={activeProject?.name}
          onClick={() => onScope(null)}
        >{activeProject ? activeProject.name : t("ScheduleTab.f34c2be0d1")}</button>
        <button type="button" aria-pressed={scope === ''} onClick={() => onScope('')}>{t("ScheduleTab.4b87271b6b")}</button>
      </div>
      <button class="primary" disabled={!scope && !project} onClick={startNew}>{t("ScheduleTab.d74acc791a")}</button>
    </div>
    {/* The install stop is not a row-level condition - it silences every schedule in
        every Project at once - so it is stated once above the list rather than repeated
        on each row that happens to be loaded. */}
    {status && !status.enabled && <CompactGrantFlag id="schedules.install"
      heading={t("ScheduleTab.b98637f58f")}
      consequence={t("ScheduleTab.5463ec94b3")}
      onGranted={load}/>}
    <div class="schedule-body">
      {loading && !listing && <p class="schedule-empty">{t("ScheduleTab.10646fb3fb")}</p>}
      {error && <p class="schedule-error" role="alert">{error}</p>}
      {listing && empty && <p class="schedule-empty">
        {scope ? t("ScheduleTab.2f5f825f0d") : t("ScheduleTab.beb4d49009")}
      </p>}
      {sections.attention.length > 0 && <section class="schedule-section attention">
        <h4>{t("ScheduleTab.sectionAttention", { count: sections.attention.length })}</h4>
        {rows(sections.attention, true)}
      </section>}
      {/* Every armed section folds, and the count stays on the heading while it is
          folded, so a system put out of the way still says how much of it is armed. */}
      {armed.map(section => {
        const open = !folds[section.key]
        return <section class={`schedule-section armed ${section.kind}`} key={section.key}>
          <h4><button type="button" aria-expanded={open} onClick={() => toggleFold(section.key)}>
            {armedSectionHeading(section)}
          </button></h4>
          {open && rows(section.rows, false)}
        </section>
      })}
      {offCount > 0 && <section class="schedule-section off">
        <h4><button type="button" aria-expanded={showOff} onClick={() => setShowOff(value => !value)}>
          {t("ScheduleTab.sectionOff", { count: offCount })}
        </button></h4>
        {showOff && !sections.off.length && loading && <p class="schedule-empty">{t("ScheduleTab.10646fb3fb")}</p>}
        {showOff && rows(sections.off, true)}
      </section>}
    </div>
  </div>
}

/** The part of the editor that only a resume has: what it reopens, and how.
 *
 *  The conversation itself is fixed - it came from the row or pane this was seeded
 *  from, and there is no picker here to change it. What is open is the *kind*, which is
 *  the real decision: pin the conversation, follow it, or pin a moment in it. Each
 *  option states its own cost, because the costs are what distinguish them.
 *
 *  The branch-point list is the daemon's, read from the History row. Nothing here
 *  recomputes eligibility: whether a cut is legal depends on the provider's rule about
 *  unanswered tool calls, and a browser that guessed would eventually offer a schedule
 *  a cut that fails every night at 3 a.m. */
function ResumeTargetFields({ draft, onDraft }: {
  draft: ScheduleDraft
  onDraft: (draft: ScheduleDraft) => void
}) {
  const [points, setPoints] = useState<HistoryBranchPoints | null>(null)
  const [loading, setLoading] = useState(false)
  const [failure, setFailure] = useState('')

  // Only fetched when a fixed point is actually being chosen: reading a conversation to
  // list its cuts parses the whole transcript, and a form that did it on open would pay
  // that for every resume schedule whether or not it forks.
  useEffect(() => {
    if (draft.target_kind !== 'fork_point' || !draft.target_run_id) return
    let live = true
    setLoading(true)
    setFailure('')
    api<HistoryBranchPoints>('GET', `/api/history/${encodeURIComponent(draft.target_run_id)}/branch-points`)
      .then(result => { if (live) setPoints(result) })
      .catch(cause => live && setFailure(cause instanceof Error ? cause.message : String(cause)))
      .finally(() => { if (live) setLoading(false) })
    return () => { live = false }
  }, [draft.target_kind, draft.target_run_id])

  const ordered = useMemo(() => orderedBranchPoints(points?.points || []), [points, uiLocale.value, catalogRevision.value])
  const chosen = ordered.find(item => item.message_id === draft.target_cut_message_id) || null
  const pick = (point: BranchPoint) => onDraft({
    ...draft,
    target_cut_message_id: point.message_id,
    target_cut_mode: branchModeFor(point),
  })

  return <>
    <p class="schedule-target-summary">
      <strong>{t("ScheduleTab.2c501fc3ba")}</strong>
      <span>{draft.target_backend ? t("ScheduleTab.bb15fba8fd", { target_backend: draft.target_backend }) : ''}{draft.target_label || draft.target_run_id}</span>
    </p>
    <label>{rich("ScheduleTab.2d755819c7", { value1: <Dropdown
      value={draft.target_kind}
      onChange={value => onDraft({
        ...draft,
        target_kind: value as ScheduleTargetKind,
        // Each kind reads a different field, and carrying the other one across would
        // let a saved schedule keep a cut point it no longer forks at.
        target_cut_message_id: '',
        target_cut_mode: '',
        context_ceiling_pct: value === 'latest_of_session'
          ? (draft.context_ceiling_pct || 0.7)
          : 0,
      })}
      options={(Object.keys(TARGET_KIND_COPY) as ScheduleTargetKind[]).map(kind =>
        ({ value: kind, label: TARGET_KIND_COPY[kind].label }))}
    />, value2: <small>{TARGET_KIND_COPY[draft.target_kind].detail}</small> })}</label>
    {draft.target_kind === 'latest_of_session' && <label>{rich("ScheduleTab.f5a1aa9723", { value1: <input
      type="number"
      min={0}
      max={100}
      value={Math.round(draft.context_ceiling_pct * 100)}
      onInput={event => onDraft({
        ...draft,
        context_ceiling_pct: Math.max(0, Math.min(100, Number(event.currentTarget.value))) / 100,
      })}
    />, value2: <small>{t("ScheduleTab.d5f1008ae1")}</small> })}</label>}
    {draft.target_kind === 'fork_point' && <fieldset class="schedule-branch-points">
      <legend>{t("ScheduleTab.7b231f8651")}</legend>
      {loading && <p class="schedule-empty">{t("ScheduleTab.65c280a9a0")}</p>}
      {failure && <p class="schedule-error" role="alert">{failure}</p>}
      {!loading && !failure && !ordered.length && <p class="schedule-empty">
        {branchPointsEmptyMessage(points?.reason ?? null, points?.backend || draft.target_backend)}
      </p>}
      {points?.truncated && !!ordered.length && <p class="schedule-note">{t("ScheduleTab.346e11112f")}</p>}
      {ordered.map(point => {
        const mode = branchModeFor(point)
        const eligible = branchPointEligible(point, mode)
        return <label
          key={point.message_id}
          class={`schedule-branch-point ${point.role} ${chosen?.message_id === point.message_id ? 'active' : ''} ${eligible ? '' : 'blocked'}`}
        >
          <input
            type="radio"
            name="schedule-branch-point"
            value={point.message_id}
            checked={chosen?.message_id === point.message_id}
            disabled={!eligible}
            onChange={() => pick(point)}
          />
          <span>
            <strong>{transcriptSpeaker(point.role)} · {mode === 'before' ? t("ScheduleTab.4062a9f595") : t("ScheduleTab.a3d7a6bf20")}</strong>
            <small>{branchPointPreview(point.text) || t("ScheduleTab.66d85990a4")}</small>
          </span>
        </label>
      })}
    </fieldset>}
  </>
}

type EditorProps = {
  draft: ScheduleDraft
  onDraft: (draft: ScheduleDraft) => void
  /** The groups the schedule's Project already uses, offered as the field is typed in. */
  groupNames: string[]
  profiles: LaunchProfile[]
  busy: boolean
  error: string
  projectName: string
  onCancel: () => void
  onSave: () => void
}

function ScheduleEditor({ draft, onDraft, groupNames, profiles, busy, error, projectName, onCancel, onSave }: EditorProps) {
  const [fires, setFires] = useState<number[]>([])
  const [previewError, setPreviewError] = useState('')
  const harnesses = promptDeliveryHarnesses()
  const resuming = draft.action === 'resume'
  const advancedSet = advancedOptionsSet(draft)
  // Open from the start when the schedule being edited already uses one of them, and
  // from then on wherever the person leaves it: closing it by hand is their call.
  const [advancedOpen, setAdvancedOpen] = useState(advancedSet > 0)
  // Matched from the expression rather than remembered from the click, so an edit that
  // lands back on a preset is recognised and a hand-written one reads as Custom.
  const preset = presetForCron(draft.cron)
  const change = <K extends keyof ScheduleDraft>(key: K, value: ScheduleDraft[K]) =>
    onDraft({ ...draft, [key]: value })

  // The preview is the whole reason a cron field is usable. Debounced because it
  // runs while the expression is still half-typed, and a half-typed expression is
  // the normal state of the field. The deps are exactly what the daemon's preview
  // reads - the trigger, plus the action for a resume's shorter `once` horizon - so
  // an error it shows is always about the current trigger and clears when that does.
  useEffect(() => {
    let cancelled = false
    const timer = setTimeout(async () => {
      try {
        const payload = await api<{ next_fires: number[] }>('POST', '/api/schedules/preview', draftToBody(draft), { timeoutMs: 10_000 })
        if (cancelled) return
        setFires(payload.next_fires)
        setPreviewError(payload.next_fires.length ? '' : t("ScheduleTab.67d00d3c0f"))
      } catch (cause) {
        if (cancelled) return
        setFires([])
        setPreviewError(cause instanceof Error ? cause.message : String(cause))
      }
    }, 250)
    return () => { cancelled = true; clearTimeout(timer) }
  }, [draft.action, draft.trigger_kind, draft.cron, draft.interval_minutes, draft.run_at_local, draft.timezone])

  const profilesForBackend = profiles.filter(profile => (profile.backend || 'shell') === draft.backend)

  return <form class="schedule-editor" onSubmit={event => { event.preventDefault(); onSave() }}>
    <header>
      <strong>{projectName ? t("ScheduleTab.b668963d55", { projectName: projectName }) : t("ScheduleTab.f4830a1dae")}</strong>
      <small>{resuming ? t("ScheduleTab.d2e5ccdd55") : t("ScheduleTab.f1f211040b")}</small>
    </header>
    {error && <p class="schedule-error" role="alert">{error}</p>}
    {resuming && <ResumeTargetFields draft={draft} onDraft={onDraft} />}
    <label>{rich("ScheduleTab.5b326d4444", { value1: <input
      autofocus={!resuming}
      value={draft.label}
      maxLength={80}
      placeholder={resuming ? t("ScheduleTab.d69f2af4ac") : t("ScheduleTab.93ef25e0ef")}
      onInput={event => change('label', event.currentTarget.value)}
    /> })}</label>
    <label>{resuming ? t("ScheduleTab.77175c9878") : t("ScheduleTab.5c39123805")}<textarea
      rows={4}
      value={draft.prompt}
      placeholder={resuming ? t("ScheduleTab.d613487084") : t("ScheduleTab.e4bdb6ddde")}
      onInput={event => change('prompt', event.currentTarget.value)}
    />{resuming && <small>{t("ScheduleTab.c7a3712de4")}</small>}</label>
    <label>{rich("ScheduleTab.f61a238dc9", { value1: <Dropdown value={draft.trigger_kind} onChange={value => change('trigger_kind', value as ScheduleDraft['trigger_kind'])} options={[
      { value: 'cron', get label() { return t("ScheduleTab.a914ee0ca8") } },
      { value: 'interval', get label() { return t("ScheduleTab.025156c3d5") } },
      { value: 'once', get label() { return t("ScheduleTab.727af8e666") } },
    ]}/> })}</label>
    {draft.trigger_kind === 'cron' && <label>{rich("ScheduleTab.c9eb1a6329", { value1: <div class="schedule-cron-row">
        <input
          value={draft.cron}
          spellcheck={false}
          placeholder="0 3 * * *"
          onInput={event => change('cron', event.currentTarget.value)}
        />
        <Dropdown
          ariaLabel={t("ScheduleTab.0f6ef8da44")}
          value={preset?.cron || ''}
          onChange={value => { if (value) change('cron', value) }}
          options={[
            { value: '', label: preset ? t("ScheduleTab.d3c25d944a") : t("ScheduleTab.494ca78f73") },
            ...CRON_PRESETS.map(item => ({ value: item.cron, label: item.label })),
          ]}
        />
      </div>, value2: <small>{preset ? preset.teaches : t("ScheduleTab.11a7c2e9c8")}</small> })}</label>}
    {draft.trigger_kind === 'interval' && <label>{rich("ScheduleTab.dd5633797e", { value1: <input
      type="number"
      min={5}
      max={129_600}
      value={draft.interval_minutes}
      onInput={event => change('interval_minutes', Number(event.currentTarget.value))}
    />, value2: <small>{t("ScheduleTab.83556c8661")}</small> })}</label>}
    {draft.trigger_kind === 'once' && <label>{rich("ScheduleTab.e837be609d", { value1: <input
      type="datetime-local"
      value={draft.run_at_local}
      onInput={event => change('run_at_local', event.currentTarget.value)}
    /> })}</label>}
    <p class={`schedule-preview ${previewError ? 'bad' : ''}`}>
      {previewError || (fires.length ? t("ScheduleTab.634d8b810d", { value1: fires.slice(0, 3).map(absoluteLabel).join(' · ') }) : t("ScheduleTab.e58b9f1484"))}
    </p>
    {/* A resume runs the harness the conversation belongs to, with `--resume <id>` as
        its arguments, in the Project root the conversation resolves from. The daemon
        refuses a backend or a profile on one rather than ignoring it, so offering
        either here would be offering control this form does not have. */}
    {!resuming && <label>{rich("ScheduleTab.84887d3897", { value1: <Dropdown value={draft.backend} onChange={value => onDraft({ ...draft, backend: value, profile_id: '' })} options={[
      { value: '', get label() { return t("ScheduleTab.a6f70f181e") } },
      ...harnesses.map(harness => ({ value: harness.name, label: harness.display_name })),
    ]}/> })}</label>}
    {!resuming && draft.backend && profilesForBackend.length > 0 && <label>{rich("ScheduleTab.1fc22339bf", { value1: <Dropdown
      value={draft.profile_id}
      onChange={value => change('profile_id', value)}
      options={[
        { value: '', get label() { return t("ScheduleTab.db10a8733c") } },
        ...profilesForBackend.map(profile => ({ value: profile.id, label: profile.label })),
      ]}
    />, value2: <small>{t("ScheduleTab.5a94ad7fea")}</small> })}</label>}
    {!resuming && draft.backend && <label>{rich("ScheduleTab.modelField", { value1: <em>{t("ScheduleTab.ec91fdd925")}</em>, value2: <input
      value={draft.model}
      spellcheck={false}
      maxLength={100}
      placeholder={t("ScheduleTab.modelPlaceholder")}
      onInput={event => change('model', event.currentTarget.value)}
    />, value3: <small>{t("ScheduleTab.modelHint")}</small> })}</label>}
    {/* What, when and who lead the form; everything a schedule works without is folded
        here. The fold says how many of its options are set and opens itself when any
        is, because an option that is set and out of sight is how a schedule surprises
        the person who wrote it. */}
    <details
      class="schedule-advanced"
      open={advancedOpen}
      onToggle={event => setAdvancedOpen(event.currentTarget.open)}
    >
    <summary>{t("ScheduleTab.moreOptions", { count: advancedSet, set: advancedSet > 0 ? 'yes' : 'no' })}</summary>
    <div class="schedule-advanced-body">
    <label>{rich("ScheduleTab.5a784e199d", { value1: <em>{t("ScheduleTab.ec91fdd925")}</em>, value2: <input
      value={draft.timezone}
      spellcheck={false}
      placeholder={t("ScheduleTab.49144769a4")}
      onInput={event => change('timezone', event.currentTarget.value)}
    />, value3: <small>{t("ScheduleTab.1dbfa8e49a")}</small> })}</label>
    {/* An end date belongs to a recurring trigger: a one-off ends by firing. It is
        the author's choice for a person and an agent alike, and empty means none. */}
    {draft.trigger_kind !== 'once' && <label>{rich("ScheduleTab.endsField", { value1: <em>{t("ScheduleTab.ec91fdd925")}</em>, value2: <input
      type="datetime-local"
      value={draft.expires_local}
      onInput={event => change('expires_local', event.currentTarget.value)}
    />, value3: <small>{t("ScheduleTab.endsHint")}</small> })}</label>}
    <label>{rich("ScheduleTab.2bd076e3aa", { value1: <em>{t("ScheduleTab.ec91fdd925")}</em>, value2: <input
      value={draft.session_name}
      maxLength={80}
      placeholder={resuming ? t("ScheduleTab.ef1c3fe8bc") : t("ScheduleTab.f4435ba1d9")}
      onInput={event => change('session_name', event.currentTarget.value)}
    /> })}</label>
    {/* One name does two jobs, so the hint says which apply. A spawn's sessions are filed
        under it in the sidebar; a resume reopens a conversation that already has a place
        there, and moving it would override where somebody put it. */}
    <label>{rich("ScheduleTab.groupField", { value1: <em>{t("ScheduleTab.ec91fdd925")}</em>, value2: <input
      value={draft.group}
      maxLength={60}
      list="schedule-group-names"
      autocomplete="off"
      placeholder={t("ScheduleTab.groupPlaceholder")}
      onInput={event => change('group', event.currentTarget.value)}
    />, value3: <small>{resuming ? t("ScheduleTab.groupHintResume") : t("ScheduleTab.groupHintSpawn")}</small> })}</label>
    <datalist id="schedule-group-names">
      {groupNames.map(name => <option key={name} value={name} />)}
    </datalist>
    {!resuming && <label>{rich("ScheduleTab.2823892840", { value1: <Dropdown value={draft.overlap} onChange={value => change('overlap', value as ScheduleDraft['overlap'])} options={[
      { value: 'skip', get label() { return t("ScheduleTab.d0fc7b77ee") } },
      { value: 'allow', get label() { return t("ScheduleTab.c86ae1e9af") } },
    ]}/> })}</label>}
    {resuming && draft.target_kind !== 'fork_point' && <label>{rich("ScheduleTab.whenLiveField", { value1: <Dropdown
      value={draft.when_live}
      onChange={value => change('when_live', value as ScheduleWhenLive)}
      options={[
        { value: 'skip', get label() { return t("ScheduleTab.whenLiveSkip") } },
        { value: 'deliver', get label() { return t("ScheduleTab.whenLiveDeliver") } },
      ]}
    />, value2: <small>{draft.when_live === 'deliver' ? t("ScheduleTab.whenLiveDeliverHint") : t("ScheduleTab.aef2e66c6b")}</small> })}</label>}
    <label class="schedule-check">{rich("ScheduleTab.9c8dacba78", { value1: <input
      type="checkbox"
      checked={draft.catch_up}
      onChange={event => change('catch_up', event.currentTarget.checked)}
    />, value2: <small>{t("ScheduleTab.8ebbe60f79")}</small> })}</label>
    <label>{rich("ScheduleTab.75c989b56f", { value1: <input
      type="number"
      min={0}
      max={500}
      value={draft.daily_run_cap}
      onInput={event => change('daily_run_cap', Number(event.currentTarget.value))}
    />, value2: <small>{t("ScheduleTab.b53747cb33")}</small> })}</label>
    <fieldset class="schedule-followup-editor">
      <legend>{t("ScheduleTab.a41e6e5b6f")}</legend>
      <small>{t("ScheduleTab.11d0752243")}</small>
      {draft.follow_ups.map((body, index) => <div key={index}>
        <textarea
          rows={2}
          value={body}
          onInput={event => change('follow_ups', draft.follow_ups.map((item, position) => position === index ? event.currentTarget.value : item))}
        />
        <button type="button" onClick={() => change('follow_ups', draft.follow_ups.filter((_item, position) => position !== index))}>{t("ScheduleTab.7e5608ab61")}</button>
      </div>)}
      {draft.follow_ups.length < 20 && <button
        type="button"
        onClick={() => change('follow_ups', [...draft.follow_ups, ''])}
      >{t("ScheduleTab.bef78f4933")}</button>}
    </fieldset>
    </div>
    </details>
    <div class="schedule-editor-actions">
      <button type="button" onClick={onCancel}>{t("ScheduleTab.19766ed6cc")}</button>
      {/* A fork schedule with no chosen point has nothing to cut at, and the daemon
          would refuse it. Held here so the refusal is a disabled button with a visible
          empty list rather than an error after a save. */}
      <button
        class="primary"
        type="submit"
        disabled={busy || (resuming && draft.target_kind === 'fork_point' && !draft.target_cut_message_id)}
      >{busy ? t("ScheduleTab.23e39291d6") : t("ScheduleTab.1509f561f2")}</button>
    </div>
  </form>
}
