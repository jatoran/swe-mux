import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { join } from 'node:path'
import test from 'node:test'
import {
  normalizePushScope,
  projectPushState,
  pushChoiceCounts,
  pushReachProblem,
  sessionPushState,
  withProjectPush,
  withPushScopeMode,
  withSessionPush,
  withoutPushChoices,
  type PushScope,
} from '../src/pushScope.ts'

// The one table both suites read (`tests/test_push_scope.py` is the other reader), so the
// state a menu draws is the state the daemon's sender acts on.
type DecisionCase = { name: string; scope: unknown; session: string; project: string | null; on: boolean; reason: string }
type NormalizedCase = { name: string; stored: unknown; scope: PushScope }
const cases = JSON.parse(readFileSync(join(import.meta.dirname, 'fixtures', 'pushScopeCases.json'), 'utf8')) as {
  decisions: DecisionCase[]
  normalized: NormalizedCase[]
}

test('the scope rule matches the table the daemon is tested against', () => {
  assert.ok(cases.decisions.length > 0)
  for (const item of cases.decisions) {
    assert.deepEqual(
      sessionPushState(normalizePushScope(item.scope), item.session, item.project),
      { on: item.on, reason: item.reason },
      item.name,
    )
  }
})

test('a stored scope is read through the same normalization as the daemon', () => {
  assert.ok(cases.normalized.length > 0)
  for (const item of cases.normalized) assert.deepEqual(normalizePushScope(item.stored), item.scope, item.name)
})

const scope = (value: Partial<PushScope> = {}): PushScope => normalizePushScope(value)

test('switching a session stores only a difference from what it would inherit', () => {
  // Every session pushes: turning one off is a choice, and turning it back on removes
  // the choice rather than pinning "on" against a later change of the default.
  const muted = withSessionPush(scope(), 's1', 'p1', false)
  assert.deepEqual(muted.sessions, { s1: 'off' })
  assert.deepEqual(withSessionPush(muted, 's1', 'p1', true).sessions, {})

  // Only chosen sessions push: the same press now means the opposite entry.
  const chosen = withSessionPush(scope({ mode: 'selected' }), 's1', 'p1', true)
  assert.deepEqual(chosen.sessions, { s1: 'on' })
  assert.deepEqual(withSessionPush(chosen, 's1', 'p1', false).sessions, {})
})

test('a session inherits from its Project before the default', () => {
  // The Project is on, so "off" for one of its sessions is the difference worth storing,
  // and "on" is the inherited state and stores nothing.
  const base = scope({ mode: 'selected', projects: { p1: 'on' } })
  assert.deepEqual(withSessionPush(base, 's1', 'p1', true).sessions, {})
  const opted = withSessionPush(base, 's1', 'p1', false)
  assert.deepEqual(opted.sessions, { s1: 'off' })
  assert.deepEqual(sessionPushState(opted, 's1', 'p1'), { on: false, reason: 'scope_session_off' })
  // A sibling with no choice of its own still follows the Project.
  assert.deepEqual(sessionPushState(opted, 's2', 'p1'), { on: true, reason: 'scope_project_on' })
  // A session elsewhere follows the default.
  assert.deepEqual(sessionPushState(opted, 's3', 'p2'), { on: false, reason: 'scope_unselected' })
})

test('switching a Project leaves the choices of its sessions alone', () => {
  const base = scope({ mode: 'selected', sessions: { s1: 'on' } })
  const on = withProjectPush(base, 'p1', true)
  assert.deepEqual(on.projects, { p1: 'on' })
  assert.deepEqual(on.sessions, { s1: 'on' })
  assert.deepEqual(projectPushState(on, 'p1'), { on: true, reason: 'scope_project_on' })
  // Back to the default: the entry is removed, not written as "off".
  assert.deepEqual(withProjectPush(on, 'p1', false).projects, {})
  // With every session pushing, muting a Project is the stored difference.
  assert.deepEqual(withProjectPush(scope(), 'p1', false).projects, { p1: 'off' })
  assert.deepEqual(withProjectPush(scope(), 'p1', true).projects, {})
})

test('changing the default keeps every choice, and clearing choices keeps the default', () => {
  const base = scope({ mode: 'all', sessions: { s1: 'off' }, projects: { p1: 'off' } })
  const selected = withPushScopeMode(base, 'selected')
  // Inert now, and still there if the default is switched back.
  assert.deepEqual(selected, { mode: 'selected', sessions: { s1: 'off' }, projects: { p1: 'off' } })
  assert.deepEqual(pushChoiceCounts(selected), { sessions: 1, projects: 1 })
  assert.deepEqual(withoutPushChoices(selected), { mode: 'selected', sessions: {}, projects: {} })
})

test('no edit mutates the scope it was given', () => {
  const base = scope({ mode: 'selected', sessions: { s1: 'on' }, projects: { p1: 'on' } })
  const snapshot = JSON.stringify(base)
  withSessionPush(base, 's2', 'p2', true)
  withProjectPush(base, 'p2', true)
  withPushScopeMode(base, 'all')
  withoutPushChoices(base)
  assert.equal(JSON.stringify(base), snapshot)
})

test('only an explicit "nothing would receive it" raises the reach notice', () => {
  assert.equal(pushReachProblem({ deliverable: true, subscribed: true }), null)
  assert.equal(pushReachProblem({ deliverable: false, subscribed: false }), 'unsubscribed')
  assert.equal(pushReachProblem({ deliverable: false, subscribed: true }), 'disabled')
  // No answer, or one from a surface without the endpoint (the demo's fallback answers
  // `{}`), is not evidence that a push would go nowhere.
  assert.equal(pushReachProblem(null), null)
  assert.equal(pushReachProblem({}), null)
})
