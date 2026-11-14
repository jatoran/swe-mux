import { USAGE_SEGMENTS, type UsageSegment } from './usageSegments.ts'

// Where the Usage & activity dialog was last left. Persisted per device rather than held
// in App state so it survives a reload, for the reason Settings remembers its tab
// (`settingsTabs.ts`): the dialog is opened, read, and closed many times a day, and an
// operator who lives on Quota re-pays the same click on every open when it always lands
// on Overview. A deep link (`usage.quota`, `fleetActivity.open`) still wins: that caller
// named where it is going.
export const USAGE_SEGMENT_KEY = 'mux.usage.segment.v1'
export const USAGE_VIEW_KEY = 'mux.usage.view.v1'

/** The secondary views of each segment that has them. The first is where the segment
 *  opens with nothing remembered, and where a deep link into the segment lands. */
export const USAGE_VIEWS = {
  agents: ['summary', 'trends', 'models'],
  quota: ['current', 'history', 'resets', 'attribution'],
  activity: ['workloads', 'tools', 'skills', 'context', 'inefficiencies'],
} as const

export type UsageViewSegment = keyof typeof USAGE_VIEWS
export type UsageView<S extends UsageViewSegment> = (typeof USAGE_VIEWS)[S][number]

/** A stored segment id, or null when it names nothing the dialog still has. Validated
 *  against the live list so a renamed or removed segment degrades to the caller's
 *  fallback instead of opening an empty dialog. */
export const parseUsageSegment = (stored: string | null): UsageSegment | null =>
  USAGE_SEGMENTS.find(item => item.id === stored)?.id ?? null

/** The stored view per segment, keeping only pairs that are still real. */
export const parseUsageViews = (stored: string | null): Partial<Record<UsageViewSegment, string>> => {
  let parsed: unknown
  try { parsed = JSON.parse(stored || '{}') } catch { return {} }
  if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) return {}
  const views: Partial<Record<UsageViewSegment, string>> = {}
  for (const segment of Object.keys(USAGE_VIEWS) as UsageViewSegment[]) {
    const view = (parsed as Record<string, unknown>)[segment]
    if (typeof view === 'string' && (USAGE_VIEWS[segment] as readonly string[]).includes(view)) views[segment] = view
  }
  return views
}

const read = (key: string): string | null => {
  try { return localStorage.getItem(key) } catch { return null }
}

/** The segment the dialog was last on, or `fallback` when this device has never opened it. */
export const rememberedUsageSegment = (fallback: UsageSegment): UsageSegment =>
  parseUsageSegment(read(USAGE_SEGMENT_KEY)) ?? fallback

export const rememberUsageSegment = (segment: UsageSegment): void => {
  try { localStorage.setItem(USAGE_SEGMENT_KEY, segment) } catch { /* private mode */ }
}

/** The view `segment` was last on, or its first view. */
export const rememberedUsageView = <S extends UsageViewSegment>(segment: S): UsageView<S> =>
  (parseUsageViews(read(USAGE_VIEW_KEY))[segment] ?? USAGE_VIEWS[segment][0]) as UsageView<S>

export const rememberUsageView = <S extends UsageViewSegment>(segment: S, view: UsageView<S>): void => {
  try {
    const all = parseUsageViews(read(USAGE_VIEW_KEY))
    if (all[segment] === view) return
    all[segment] = view
    localStorage.setItem(USAGE_VIEW_KEY, JSON.stringify(all))
  } catch { /* private mode */ }
}

/** The view a segment mounts on: its first view when the dialog was opened by a deep
 *  link into it, otherwise wherever it was left. */
export const openingUsageView = <S extends UsageViewSegment>(segment: S, deepLinked: boolean | undefined): UsageView<S> =>
  deepLinked ? USAGE_VIEWS[segment][0] : rememberedUsageView(segment)
