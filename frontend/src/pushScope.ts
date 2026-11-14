// Which sessions may send a Web Push at all.
//
// The per-profile alert settings decide *how* a device is alerted: its master, its push
// channel, which events, quiet hours, presence. None of them can say *which sessions* are
// worth a push, so a fleet of twenty pushed for all twenty or for none. The push scope is
// that missing answer: an install-wide default - every session, or only the chosen ones -
// plus the operator's own choice for one session or one Project, made from its context menu.
//
// It is one document under the canonical `desktop` profile (the arrangement `noticePrefs.ts`
// uses, and for the same reason): "tell me about this session" is said at the desk and has
// to be honoured by the phone, and a menu can only draw one effective state if there is one.
//
// The daemon enforces it (`push_scope_decision` in `src/swe_mux/push.py`); this module only
// draws and edits it. The two share `test/fixtures/pushScopeCases.json`, so the state a menu
// shows is the state the sender acts on.
//
// The scope is a filter and never a grant. A session that is in scope still needs a
// subscribed device whose profile has alerts and push on; `PushReach` is how a surface that
// just switched a session on finds out nothing would hear it.
import { useEffect, useState } from 'preact/hooks'
import { rawDomain, saveDomain } from './deviceSettings.ts'

const PROFILE = 'desktop' as const
const DOMAIN = 'pushScope' as const

/** `all` pushes for every session nobody chose; `selected` only for the chosen ones. */
export type PushScopeMode = 'all' | 'selected'
export type PushChoice = 'on' | 'off'
export interface PushScope {
  mode: PushScopeMode
  sessions: Record<string, PushChoice>
  projects: Record<string, PushChoice>
}

/** Why a session is in or out of scope. The daemon's decision telemetry carries the same
 *  codes, so a row in `/api/diagnostics/notifications` names what a menu showed. */
export type PushScopeReason =
  | 'scope_session_on' | 'scope_session_off'
  | 'scope_project_on' | 'scope_project_off'
  | 'scope_all' | 'scope_unselected' | 'scope_sessionless'
export interface PushScopeState { on: boolean; reason: PushScopeReason }

export const pushScopeModes: PushScopeMode[] = ['all', 'selected']

const isChoice = (value: unknown): value is PushChoice => value === 'on' || value === 'off'

function choices(value: unknown): Record<string, PushChoice> {
  const result: Record<string, PushChoice> = {}
  if (!value || typeof value !== 'object' || Array.isArray(value)) return result
  for (const [id, choice] of Object.entries(value as Record<string, unknown>)) if (id && isChoice(choice)) result[id] = choice
  return result
}

/** The stored document, or the shape of one. An unknown mode reads as `all`: the failure
 *  mode of this machinery has to be a redundant push, never a silenced one. */
export function normalizePushScope(value: unknown): PushScope {
  const raw = value && typeof value === 'object' && !Array.isArray(value) ? value as Record<string, unknown> : {}
  return {
    mode: raw.mode === 'selected' ? 'selected' : 'all',
    sessions: choices(raw.sessions),
    projects: choices(raw.projects),
  }
}

/** A session's own choice beats its Project's, which beats the install default. */
export function sessionPushState(scope: PushScope, sessionId: string, projectId?: string | null): PushScopeState {
  if (!sessionId) return { on: true, reason: 'scope_sessionless' }
  const own = scope.sessions[sessionId]
  if (own) return { on: own === 'on', reason: `scope_session_${own}` }
  return projectPushState(scope, projectId)
}

/** What a session in this Project gets when it has no choice of its own. */
export function projectPushState(scope: PushScope, projectId?: string | null): PushScopeState {
  const own = projectId ? scope.projects[projectId] : undefined
  if (own) return { on: own === 'on', reason: `scope_project_${own}` }
  return scope.mode === 'selected' ? { on: false, reason: 'scope_unselected' } : { on: true, reason: 'scope_all' }
}

function withChoice(entries: Record<string, PushChoice>, id: string, choice: PushChoice | null): Record<string, PushChoice> {
  const next = { ...entries }
  if (choice) next[id] = choice
  else delete next[id]
  return next
}

/** Make one session push, or not. The choice is stored only when it differs from what the
 *  session would inherit, so asking for the inherited state *removes* the session's entry:
 *  it goes back to following its Project and the default instead of pinning today's answer
 *  against tomorrow's change to either. */
export function withSessionPush(scope: PushScope, sessionId: string, projectId: string | null | undefined, on: boolean): PushScope {
  const inherited = projectPushState(scope, projectId).on
  return { ...scope, sessions: withChoice(scope.sessions, sessionId, on === inherited ? null : on ? 'on' : 'off') }
}

/** Make one Project's sessions push, or not, by the same store-only-the-difference rule.
 *  Sessions inside it that carry their own choice keep it. */
export function withProjectPush(scope: PushScope, projectId: string, on: boolean): PushScope {
  const inherited = scope.mode === 'all'
  return { ...scope, projects: withChoice(scope.projects, projectId, on === inherited ? null : on ? 'on' : 'off') }
}

/** Change the default. Choices are kept as written: one that now restates the default is
 *  inert, and dropping it would lose the choice if the default is switched back. */
export function withPushScopeMode(scope: PushScope, mode: PushScopeMode): PushScope {
  return { ...scope, mode }
}

/** Forget every per-session and per-Project choice, leaving the default. */
export function withoutPushChoices(scope: PushScope): PushScope {
  return { mode: scope.mode, sessions: {}, projects: {} }
}

export const pushChoiceCounts = (scope: PushScope): { sessions: number; projects: number } =>
  ({ sessions: Object.keys(scope.sessions).length, projects: Object.keys(scope.projects).length })

export const pushScope = (): PushScope => normalizePushScope(rawDomain(PROFILE, DOMAIN))

/** Optimistic like every settings write: the cache updates and republishes before the
 *  daemon answers. A failed write is retried by the next edit. */
export function savePushScope(next: PushScope): Promise<void> {
  return saveDomain(PROFILE, DOMAIN, normalizePushScope(next) as unknown as Record<string, unknown>).catch(() => {
    /* UI already updated optimistically; a later edit retries persistence. */
  })
}

/** The scope, kept current across every device's edits and the daemon's own pruning of
 *  ended sessions (both republish `settings_changed`). */
export function usePushScope(): PushScope {
  const [scope, setScope] = useState(pushScope)
  useEffect(() => {
    const sync = () => setScope(pushScope())
    sync(); window.addEventListener('mux:settings-changed', sync)
    return () => window.removeEventListener('mux:settings-changed', sync)
  }, [])
  return scope
}

/** `GET /api/push/reach`: whether any subscribed device would currently be sent a push. */
export interface PushReach {
  profiles?: Record<string, { subscriptions: number; enabled: boolean }>
  subscribed?: boolean
  deliverable?: boolean
}

/** Which notice, if any, to show after switching a session or Project on. Only an explicit
 *  `false` counts: an answer that did not come, or one from a daemon without the endpoint,
 *  is no evidence that nothing would arrive. */
export function pushReachProblem(reach: PushReach | null | undefined): 'unsubscribed' | 'disabled' | null {
  if (!reach || reach.deliverable !== false) return null
  return reach.subscribed === true ? 'disabled' : 'unsubscribed'
}
