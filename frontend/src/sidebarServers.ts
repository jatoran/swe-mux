/**
 * Which of a session's listed servers the sidebar draws, and whether they fold.
 *
 * A session's Previews are drawn as child rows under it. Past
 * `SERVER_ROWS_BEFORE_FOLD` they fold into one row, because a session that starts
 * servers by the dozen buries every session below it: a sharded browser-test run put
 * sixteen `server :182xx` rows under one session (open-calc, 2026-12-20). Test fixtures
 * no longer list at all (`processes.command_test_runner`), so the fold is the backstop
 * for whatever else starts many - a monorepo's dev servers, a load test.
 *
 * Folded, the servers a pane is showing stay drawn, because those are the ones in use
 * and folding them would hide the row that says where the tab came from.
 */

export const SERVER_ROWS_BEFORE_FOLD = 3

export type ServerRows<T> = {
  /** Drawn as rows, in port order. */
  shown: T[]
  /** How many the fold stands for while folded; 0 while open. */
  folded: number
  /** Whether a fold row is drawn at all (open or folded). */
  foldable: boolean
}

export function sidebarServerRows<T extends { id: string; port: number }>(
  previews: readonly T[],
  isShowing: (id: string) => boolean,
  expanded: boolean,
): ServerRows<T> {
  const ordered = [...previews].sort((a, b) => a.port - b.port || a.id.localeCompare(b.id))
  if (ordered.length <= SERVER_ROWS_BEFORE_FOLD) return { shown: ordered, folded: 0, foldable: false }
  if (expanded) return { shown: ordered, folded: 0, foldable: true }
  const shown = ordered.filter(item => isShowing(item.id))
  const folded = ordered.length - shown.length
  return { shown, folded, foldable: folded > 0 }
}

/** Forget the open folds of sessions that are gone; the same set when nothing changed. */
export function pruneExpandedServers(expanded: Set<string>, sessionIds: Iterable<string>): Set<string> {
  if (expanded.size === 0) return expanded
  const live = new Set(sessionIds)
  const kept = [...expanded].filter(id => live.has(id))
  return kept.length === expanded.size ? expanded : new Set(kept)
}
