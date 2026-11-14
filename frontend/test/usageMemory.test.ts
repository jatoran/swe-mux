import assert from 'node:assert/strict'
import test from 'node:test'
import {
  USAGE_SEGMENT_KEY,
  USAGE_VIEW_KEY,
  USAGE_VIEWS,
  openingUsageView,
  parseUsageSegment,
  parseUsageViews,
  rememberUsageSegment,
  rememberUsageView,
  rememberedUsageSegment,
  rememberedUsageView,
} from '../src/usageMemory.ts'
import { USAGE_SEGMENTS } from '../src/usageSegments.ts'

/** Run `body` against an in-memory `localStorage`, restoring whatever was there. */
const withStorage = (seed: Record<string, string>, body: (store: Map<string, string>) => void) => {
  const store = new Map(Object.entries(seed))
  const holder = globalThis as { localStorage?: unknown }
  const previous = Object.getOwnPropertyDescriptor(globalThis, 'localStorage')
  Object.defineProperty(globalThis, 'localStorage', {
    configurable: true,
    value: {
      getItem: (key: string) => store.get(key) ?? null,
      setItem: (key: string, value: string) => { store.set(key, value) },
    },
  })
  try { body(store) } finally {
    if (previous) Object.defineProperty(globalThis, 'localStorage', previous)
    else delete holder.localStorage
  }
}

test('a stored segment is honoured only while the dialog still has it', () => {
  for (const segment of USAGE_SEGMENTS) assert.equal(parseUsageSegment(segment.id), segment.id)
  assert.equal(parseUsageSegment('spend'), null)
  assert.equal(parseUsageSegment(''), null)
  assert.equal(parseUsageSegment(null), null)
})

test('the dialog reopens on the segment it was left on, and on the fallback before that', () => {
  withStorage({}, store => {
    assert.equal(rememberedUsageSegment('agents'), 'agents')
    rememberUsageSegment('quota')
    assert.equal(store.get(USAGE_SEGMENT_KEY), 'quota')
    assert.equal(rememberedUsageSegment('agents'), 'quota')
    assert.equal(rememberedUsageSegment('overview'), 'quota')
  })
})

test('a retired segment id falls back instead of opening an empty dialog', () => {
  withStorage({ [USAGE_SEGMENT_KEY]: 'spend' }, () => {
    assert.equal(rememberedUsageSegment('overview'), 'overview')
  })
})

test('each segment keeps its own view, and the others are untouched by a write', () => {
  withStorage({}, store => {
    assert.equal(rememberedUsageView('quota'), 'current')
    rememberUsageView('quota', 'history')
    rememberUsageView('activity', 'tools')
    assert.equal(rememberedUsageView('quota'), 'history')
    assert.equal(rememberedUsageView('activity'), 'tools')
    assert.equal(rememberedUsageView('agents'), 'summary')
    assert.deepEqual(JSON.parse(store.get(USAGE_VIEW_KEY) || '{}'), { quota: 'history', activity: 'tools' })
  })
})

test('stored views are validated per segment and junk is dropped', () => {
  assert.deepEqual(
    parseUsageViews(JSON.stringify({ quota: 'attribution', agents: 'history', activity: 7, overview: 'x' })),
    { quota: 'attribution' },
  )
  assert.deepEqual(parseUsageViews('not json'), {})
  assert.deepEqual(parseUsageViews('[]'), {})
  assert.deepEqual(parseUsageViews(null), {})
})

test('a deep link lands on the first view, and a resume on the remembered one', () => {
  withStorage({ [USAGE_VIEW_KEY]: JSON.stringify({ quota: 'attribution' }) }, () => {
    assert.equal(openingUsageView('quota', true), USAGE_VIEWS.quota[0])
    assert.equal(openingUsageView('quota', false), 'attribution')
    assert.equal(openingUsageView('quota', undefined), 'attribution')
  })
})

test('storage that throws reads as never opened and writes as a no-op', () => {
  const previous = Object.getOwnPropertyDescriptor(globalThis, 'localStorage')
  Object.defineProperty(globalThis, 'localStorage', {
    configurable: true,
    get() { throw new Error('denied') },
  })
  try {
    assert.equal(rememberedUsageSegment('agents'), 'agents')
    assert.equal(rememberedUsageView('quota'), 'current')
    assert.doesNotThrow(() => rememberUsageSegment('quota'))
    assert.doesNotThrow(() => rememberUsageView('quota', 'history'))
  } finally {
    if (previous) Object.defineProperty(globalThis, 'localStorage', previous)
    else delete (globalThis as { localStorage?: unknown }).localStorage
  }
})
