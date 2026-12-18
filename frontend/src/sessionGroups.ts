/**
 * Session groups: named, foldable sets of one Project's sessions in the sidebar.
 *
 * Not the sidebar's Groups of *Projects* (`sidebarProjects.ts`, `ProjectGroup`). The daemon
 * owns the document (`session_groups.py`), one per Project, and decides who may change it;
 * this module only reads it: which groups are drawn, what is in each, and the one reading
 * order that the sidebar, its filter, and spoken session numbers all share.
 *
 * Pure: no DOM, no state.
 */
import { endedLast, isEnded } from './endedSessions.ts'
import type { Session } from './types.ts'

export type SessionGroupRecord = {
  id: string
  /** Empty when the group goes by its owner's name. */
  name?: string
  /** The owner's name when the daemon last wrote the document, for an owner that has gone. */
  label?: string
  origin?: 'user' | 'agent' | 'auto'
  /** The session whose workers these are, or the agent that made the group. */
  owner?: string
}

export type SessionGroupsDocument = {
  groups?: SessionGroupRecord[]
  sessions?: Record<string, { group?: string }>
}

export type DrawnSessionGroup = {
  id: string
  name: string
  /** Set when mux gathered these because one session started them. */
  owner: string
  /** Live members in the order their rows are drawn. Never empty. */
  sessions: Session[]
}

type GroupedProject = { id: string; session_groups?: SessionGroupsDocument }

export const FOLDED_SESSION_GROUPS_KEY = 'mux.sidebar.sessionGroupsFolded.v1'

/** Sessions as the sidebar lists them: pane order first, then the ones with no pane by age. */
export function inPaneOrder(sessions: readonly Session[], paneOrder: readonly string[]): Session[] {
  const slot = new Map(paneOrder.map((id, index) => [id, index]))
  return [...sessions].sort((left, right) =>
    (slot.get(left.id) ?? Infinity) - (slot.get(right.id) ?? Infinity)
    || left.created_at - right.created_at || left.id.localeCompare(right.id))
}

/**
 * The groups one Project draws, in the daemon's order.
 *
 * A group with nothing live in it is not drawn: its ended sessions are in the Project's
 * `Ended (N)` row, and they bring it back if one is resumed.
 */
export function sessionGroupsFor(
  project: GroupedProject,
  sessions: readonly Session[],
  paneOrder: readonly string[],
  nameOf: (session: Session) => string,
): DrawnSessionGroup[] {
  const document = project.session_groups
  const places = document?.sessions
  if (!places || !document?.groups?.length) return []
  const members = new Map<string, Session[]>()
  for (const session of sessions) {
    const group = places[session.id]?.group
    if (!group || session.project_id !== project.id || session.pending || isEnded(session)) continue
    const held = members.get(group)
    if (held) held.push(session)
    else members.set(group, [session])
  }
  return document.groups.flatMap(record => {
    const held = members.get(record.id)
    if (!held) return []
    const owner = record.owner ? sessions.find(session => session.id === record.owner) : undefined
    return [{
      id: record.id,
      // Read live, because a session's title usually arrives after its workers do.
      name: record.name || (owner && nameOf(owner)) || record.label || '',
      owner: record.origin === 'auto' ? record.owner || '' : '',
      sessions: inPaneOrder(held, paneOrder),
    }]
  })
}

/** Which group each grouped session is in. */
export function groupOfSession(groups: readonly DrawnSessionGroup[]): Map<string, DrawnSessionGroup> {
  return new Map(groups.flatMap(group => group.sessions.map(session => [session.id, group] as const)))
}

/** A Project's sessions top to bottom: loose ones, each group's, then the ended ones. */
export function sidebarSessionOrder(
  sessions: readonly Session[], paneOrder: readonly string[], groups: readonly DrawnSessionGroup[],
): Session[] {
  const grouped = groupOfSession(groups)
  const loose = inPaneOrder(sessions.filter(session => !grouped.has(session.id)), paneOrder)
  const ended = loose.filter(isEnded)
  return [
    ...loose.filter(session => !isEnded(session)),
    ...groups.flatMap(group => group.sessions),
    ...endedLast(ended),
  ]
}

/**
 * Live sessions whose rows are folded out of sight, which next and previous step over.
 *
 * Not the group holding `activeId`: from inside a folded group the next worker is the
 * neighbour being asked for.
 */
export function foldedAwaySessions(
  groups: readonly DrawnSessionGroup[], folded: ReadonlySet<string>, activeId: string | null,
): Set<string> {
  return new Set(groups
    .filter(group => folded.has(group.id) && !group.sessions.some(session => session.id === activeId))
    .flatMap(group => group.sessions.map(session => session.id)))
}

/** Forget folds for groups no Project has any more. Returns the same set when none went. */
export function pruneFoldedSessionGroups(
  folded: Set<string>, projects: readonly GroupedProject[],
): Set<string> {
  if (folded.size === 0) return folded
  const known = new Set(projects.flatMap(project => (project.session_groups?.groups || []).map(group => group.id)))
  const kept = [...folded].filter(id => known.has(id))
  return kept.length === folded.size ? folded : new Set(kept)
}
