/**
 * The sidebar's rolled-up ended sessions.
 *
 * Ended sessions stay listed until they are dismissed, so a wave of finished worktree
 * agents used to push a Project's live rows off the screen. Each Project instead draws one
 * `Ended (N)` row standing for all of them, stood-down sessions included: what they share is
 * that nothing is running, and telling them apart is the expanded rows' job.
 *
 * Pure: no DOM, no state, so every rule here is tested under the node runner.
 */
import { clearableEndedSessions, type KillTombstones } from './sessionKills.ts'
import type { Session } from './types.ts'

/** The fields the ordering needs, so a caller holding a lighter shape can share it. */
export type EndedFacts = {
  id: string
  state?: string
  state_since?: number
  last_activity_ts?: number
  created_at?: number
}

/** Nothing is running behind this session: it exited, crashed, or was stood down. */
export function isEnded(session: Pick<EndedFacts, 'state'>): boolean {
  return session.state === 'exited' || session.state === 'crashed'
}

const endedAt = (session: EndedFacts): number =>
  session.state_since || session.last_activity_ts || session.created_at || 0

/** Newest ending first, because the row somebody expands the list for is usually the last
 *  one to stop. The id settles ties so two devices draw one order. */
export function compareEnded(left: EndedFacts, right: EndedFacts): number {
  return endedAt(right) - endedAt(left) || left.id.localeCompare(right.id)
}

/** Reading order for a list holding both kinds: live sessions as they stand, then the
 *  rolled-up ones. `live` must already be in the order the sidebar draws it. */
export function endedLast<T extends EndedFacts>(sessions: readonly T[]): T[] {
  return [
    ...sessions.filter(session => !isEnded(session)),
    ...sessions.filter(isEnded).sort(compareEnded),
  ]
}

/** Everything one Project's `Ended (N)` row stands for, in the order it expands to. */
export function endedSessionsFor(sessions: readonly Session[], projectId: string): Session[] {
  return sessions
    .filter(session => session.project_id === projectId && !session.pending && isEnded(session))
    .sort(compareEnded)
}

export type EndedSweep = {
  /** What "in this project" removes. */
  project: Session[]
  /** What "across N projects" removes: every sidebar Project's, this one's included. */
  everywhere: Session[]
  /** How many Projects `everywhere` reaches. */
  projectCount: number
  /** Whether the wider sweep is a different act from the narrower one. False hides it. */
  reachesOthers: boolean
}

/**
 * The two bulk removals offered from a Project's ended rows.
 *
 * The wide one is bounded by the Projects the sidebar is showing. A Project hidden from it
 * has no rows to clear, and removal deletes what a session printed, so sweeping one from
 * here would destroy something nobody was looking at. The Project the menu was opened on is
 * always included, since the palette can name one that is hidden.
 */
export function endedSweep(
  sessions: readonly Session[],
  projectId: string,
  sidebarProjectIds: readonly string[],
  tombstones: KillTombstones,
): EndedSweep {
  const project = clearableEndedSessions(sessions, projectId, tombstones)
  const everywhere = [...new Set([projectId, ...sidebarProjectIds])]
    .flatMap(id => id === projectId ? project : clearableEndedSessions(sessions, id, tombstones))
  return {
    project,
    everywhere,
    projectCount: new Set(everywhere.map(session => session.project_id)).size,
    reachesOthers: everywhere.length > project.length,
  }
}

/**
 * Forget the expansion of every Project that has no ended sessions left.
 *
 * The row always starts folded. Without this a Project expanded once, swept clean, and left
 * overnight would greet the next wave already open. Returns the same set when nothing
 * changed, so it is safe to run on every fleet update.
 */
export function pruneExpandedEnded(expanded: Set<string>, sessions: readonly Session[]): Set<string> {
  if (expanded.size === 0) return expanded
  const holding = new Set(sessions.filter(isEnded).map(session => session.project_id))
  const kept = [...expanded].filter(id => holding.has(id))
  return kept.length === expanded.size ? expanded : new Set(kept)
}
