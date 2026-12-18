// What the Schedule tab asks the daemon for, and what it remembers between mounts.
//
// Paused and finished schedules are a record that only grows: one Project held 175 of them
// behind 31 live ones, and they were 88% of every answer, re-sent each half minute to draw
// a folded heading. So the tab asks for the active rows, takes the folded section's number
// from `counts`, and asks for the rest when that section is opened.
//
// The tab is not `keepMounted`, so leaving it drops its state. The last answer per scope is
// kept here and painted on the next visit while the same read runs again underneath, which
// is the trade `gitTabCache.ts` makes: the worst an entry can do is show a real answer that
// is a moment old instead of a blank tab.

import type { Schedule, ScheduleProjectCounts, ScheduleStatus } from './schedules.ts'

/** `GET /api/schedules`. `counts` covers every schedule in scope, whatever was asked for. */
export type ScheduleListing = {
  schedules: Schedule[]
  counts: ScheduleProjectCounts
  status: ScheduleStatus
}

/** The listing for one scope ('' is every Project), with or without what is off. */
export function scheduleListingPath(scope: string, includeOff: boolean): string {
  const query = new URLSearchParams()
  if (scope) query.set('project_id', scope)
  if (!includeOff) query.set('state', 'active')
  const text = query.toString()
  return `/api/schedules${text ? `?${text}` : ''}`
}

/** A handful of scopes is the working set; an evicted entry costs one blank paint. */
export const SCHEDULE_LISTING_LIMIT = 8

const MEMORY = new Map<string, ScheduleListing>()

export function rememberedScheduleListing(scope: string): ScheduleListing | null {
  return MEMORY.get(scope) || null
}

export function rememberScheduleListing(scope: string, listing: ScheduleListing): void {
  // Re-inserted so the Map stays in least-recently-written order for the eviction below.
  MEMORY.delete(scope)
  MEMORY.set(scope, listing)
  while (MEMORY.size > SCHEDULE_LISTING_LIMIT) {
    const oldest = MEMORY.keys().next().value
    if (oldest === undefined) break
    MEMORY.delete(oldest)
  }
}

/** For tests. */
export function resetScheduleListings(): void {
  MEMORY.clear()
}
