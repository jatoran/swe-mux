import assert from 'node:assert/strict'
import test from 'node:test'
import {
  endedLast, endedSessionsFor, endedSweep, isEnded, pruneExpandedEnded,
} from '../src/endedSessions.ts'
import type { Session } from '../src/types.ts'

const session = (id: string, extra: Partial<Session> = {}) => ({
  id, name: id, project_id: 'p1', backend: 'claude', state: 'idle', created_at: 1, ...extra,
}) as unknown as Session

const ids = (sessions: Session[]) => sessions.map(item => item.id)
const tombstone = (sessionId: string) => ({ [sessionId]: { sessionId, projectId: 'p1', startedAt: 0 } })

test('a rolled-up row holds exits, crashes and stood-down sessions of its own Project', () => {
  const fleet = [
    session('live'),
    session('waiting', { state: 'awaiting' }),
    session('exited', { state: 'exited', state_since: 10 }),
    session('crashed', { state: 'crashed', state_since: 30 }),
    session('stood-down', { state: 'exited', inactive: true, state_since: 20 }),
    session('elsewhere', { state: 'exited', project_id: 'p2', state_since: 40 }),
    session('launching', { state: 'exited', pending: true }),
  ]
  assert.deepEqual(ids(endedSessionsFor(fleet, 'p1')), ['crashed', 'stood-down', 'exited'])
  assert.deepEqual(ids(endedSessionsFor(fleet, 'p3')), [])
  assert.equal(isEnded(session('live')), false)
})

test('an ending the daemon never dated falls back to its last activity, and ties go by id', () => {
  const fleet = [
    session('b', { state: 'exited', state_since: 0, last_activity_ts: 5 }),
    session('a', { state: 'exited', state_since: 5 }),
    session('c', { state: 'exited', state_since: 0, last_activity_ts: 9 }),
  ]
  assert.deepEqual(ids(endedSessionsFor(fleet, 'p1')), ['c', 'a', 'b'])
})

test('reading order keeps the live rows as given and puts every ended one after them', () => {
  const fleet = [
    session('older', { state: 'exited', state_since: 1 }),
    session('second'),
    session('newer', { state: 'crashed', state_since: 2 }),
    session('first'),
  ]
  assert.deepEqual(ids(endedLast(fleet)), ['second', 'first', 'newer', 'older'])
})

test('the wide sweep counts every sidebar Project and says how many it reaches', () => {
  const fleet = [
    session('a1', { state: 'exited' }),
    session('a2', { state: 'exited', inactive: true }),
    session('b1', { state: 'crashed', project_id: 'p2' }),
    session('c1', { project_id: 'p3' }),
  ]
  const sweep = endedSweep(fleet, 'p1', ['p2', 'p1', 'p3'], {})
  assert.deepEqual(ids(sweep.project), ['a1', 'a2'])
  assert.deepEqual(ids(sweep.everywhere), ['a1', 'a2', 'b1'])
  assert.equal(sweep.projectCount, 2)
  assert.equal(sweep.reachesOthers, true)
})

test('with nothing ended in another Project the wide sweep is the narrow one, and is not offered', () => {
  const fleet = [session('a1', { state: 'exited' }), session('b1', { project_id: 'p2' })]
  const sweep = endedSweep(fleet, 'p1', ['p1', 'p2'], {})
  assert.deepEqual(ids(sweep.everywhere), ['a1'])
  assert.equal(sweep.projectCount, 1)
  assert.equal(sweep.reachesOthers, false)
})

test('a Project hidden from the sidebar is left alone unless it is the one asked about', () => {
  const fleet = [
    session('a1', { state: 'exited' }),
    session('h1', { state: 'exited', project_id: 'hidden' }),
  ]
  assert.deepEqual(ids(endedSweep(fleet, 'p1', ['p1'], {}).everywhere), ['a1'])
  assert.deepEqual(ids(endedSweep(fleet, 'hidden', ['p1'], {}).everywhere), ['h1', 'a1'])
})

test('a removal already in flight is in neither sweep', () => {
  const fleet = [session('a1', { state: 'exited' }), session('a2', { state: 'exited' })]
  const sweep = endedSweep(fleet, 'p1', ['p1'], tombstone('a1'))
  assert.deepEqual(ids(sweep.project), ['a2'])
  assert.deepEqual(ids(sweep.everywhere), ['a2'])
})

test('an expanded row is forgotten once its Project has nothing ended, so the next one starts folded', () => {
  const expanded = new Set(['p1', 'p2'])
  const fleet = [session('a1', { state: 'exited' }), session('b1', { project_id: 'p2' })]
  assert.deepEqual([...pruneExpandedEnded(expanded, fleet)], ['p1'])
})

test('pruning returns the same set when nothing changed, so a fleet update costs no render', () => {
  const expanded = new Set(['p1'])
  const none = new Set<string>()
  const fleet = [session('a1', { state: 'exited' })]
  assert.equal(pruneExpandedEnded(expanded, fleet), expanded)
  assert.equal(pruneExpandedEnded(none, fleet), none)
})
