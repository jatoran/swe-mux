// Which session the operator was on *before* this one, per Project.
//
// Closing the focused pane has to hand focus somewhere, and layout order is the wrong
// answer: it lands on whatever happens to be leftmost, which is almost never the thing
// the operator was working in a moment ago. A back-and-forth between two panes -
// paste in one, read the other, close the first - used to dump focus on a third
// session that had been sitting untouched since the morning.
//
// So this keeps a small most-recently-focused stack. Deliberately:
//
//  * **Per Project.** Focus never crosses a Project boundary on a close
//    (`nextActiveAfterKill` filters by `project_id`), so a fleet-wide stack would
//    only ever offer candidates that are then discarded.
//  * **Not keyed by pane.** A session moves between panes - dragged into a split,
//    stacked as a tab, dissolved back out - so a pane-keyed stack would strand its
//    entries the moment the layout changed. A reader that wants one pane's answer (which
//    tab a pane shows once its active one closes, `layout.removeLeaf`) takes the first
//    entry that pane holds, against the layout as it stands.
//  * **Kept across a reload.** It was in memory only, on the argument that a reload ends
//    the sitting. It does not: a redeploy or a daemon restart reloads the page under
//    somebody mid-work, and the next close then had no history and landed on the leftmost
//    tab. It is per device, like the focused view it sits beside (`mux.focus.v1`).
//
// Entries are claims about what was focused, never about what still exists. Every reader
// checks an id against the fleet or the layout before using it.
//
// Kept free of runtime imports so it can be unit tested under the node runner.

/** Ids per Project, most recently focused first. */
export type SessionFocusHistory = Readonly<Record<string, readonly string[]>>

export const SESSION_FOCUS_HISTORY_KEY = 'mux.session-focus.v1'

/**
 * How many sessions back one Project remembers.
 *
 * A layout's own leaf ceiling (`MAX_LAYOUT_LEAVES`), so closing every tab one after
 * another walks all the way back and never runs out of history. It was 8, which a run of
 * closes in a busy Project exhausts, and the ninth landed on the leftmost tab.
 */
export const SESSION_FOCUS_HISTORY_LIMIT = 64

/** Read a stored history, dropping anything that is not a list of ids. */
export function parseSessionFocusHistory(raw: string | null): SessionFocusHistory {
  if (!raw) return {}
  try {
    const value: unknown = JSON.parse(raw)
    if (!value || typeof value !== 'object' || Array.isArray(value)) return {}
    const history: Record<string, readonly string[]> = {}
    for (const [projectId, ids] of Object.entries(value)) {
      if (!Array.isArray(ids)) continue
      const kept = [...new Set(ids.filter((id): id is string => typeof id === 'string' && id !== ''))]
      if (kept.length) history[projectId] = kept.slice(0, SESSION_FOCUS_HISTORY_LIMIT)
    }
    return history
  } catch {
    return {}
  }
}

/** Push a session to the front of its Project's stack, moving it if already present. */
export function recordFocusedSession(
  history: SessionFocusHistory, projectId: string, sessionId: string,
): SessionFocusHistory {
  if (!projectId || !sessionId) return history
  const current = history[projectId] || []
  if (current[0] === sessionId) return history
  const next = [sessionId, ...current.filter(id => id !== sessionId)].slice(0, SESSION_FOCUS_HISTORY_LIMIT)
  return { ...history, [projectId]: next }
}

/** Drop a session from every Project's stack. Called when it is killed, so a dead id
 *  cannot sit at the head of the stack shadowing the live session behind it. */
export function forgetFocusedSession(
  history: SessionFocusHistory, sessionId: string,
): SessionFocusHistory {
  const next: Record<string, readonly string[]> = {}
  let changed = false
  for (const [projectId, ids] of Object.entries(history)) {
    const kept = ids.filter(id => id !== sessionId)
    if (kept.length !== ids.length) changed = true
    if (kept.length) next[projectId] = kept
  }
  return changed ? next : history
}

/** Carry a session's place to the id that replaced it.
 *
 *  A restart, a relaunch and a launch finishing all give the same tab a new session id.
 *  Without this the old id names nothing, and a session restarted from the sidebar stops
 *  being where a close returns to. */
export function replaceFocusedSession(
  history: SessionFocusHistory, fromId: string, toId: string,
): SessionFocusHistory {
  if (!toId || fromId === toId) return history
  const next: Record<string, readonly string[]> = {}
  let changed = false
  for (const [projectId, ids] of Object.entries(history)) {
    if (!ids.includes(fromId)) {
      next[projectId] = ids
      continue
    }
    changed = true
    // The newer of the two places wins when the new id was already focused.
    next[projectId] = [...new Set(ids.map(id => id === fromId ? toId : id))]
  }
  return changed ? next : history
}

/** One Project's stack, most recent first. Empty when nothing has been focused there. */
export function recentFocusedSessions(
  history: SessionFocusHistory, projectId: string,
): readonly string[] {
  return history[projectId] || []
}
