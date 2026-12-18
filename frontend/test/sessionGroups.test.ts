import assert from 'node:assert/strict'
import test from 'node:test'
import {
  foldedAwaySessions, groupOfSession, inPaneOrder, pruneFoldedSessionGroups, sessionGroupsFor,
  sidebarSessionOrder, type SessionGroupsDocument,
} from '../src/sessionGroups.ts'
import type { Session } from '../src/types.ts'

const session = (id: string, extra: Partial<Session> = {}) => ({
  id, name: id, project_id: 'p1', backend: 'claude', state: 'idle', created_at: 1, ...extra,
}) as unknown as Session

const ids = (sessions: readonly Session[]) => sessions.map(item => item.id)
const nameOf = (item: Session) => item.name
const project = (session_groups?: SessionGroupsDocument) => ({ id: 'p1', session_groups })
const inGroup = (group: string, ...members: string[]) =>
  Object.fromEntries(members.map(id => [id, { group }]))

test('groups come in the stored order with their live members in tab order', () => {
  const fleet = [session('a'), session('b', { created_at: 2 }), session('c'), session('loose')]
  const groups = sessionGroupsFor(
    project({
      groups: [{ id: 'g2', name: 'Docs' }, { id: 'g1', name: 'Auth' }],
      sessions: { ...inGroup('g1', 'a', 'b'), ...inGroup('g2', 'c') },
    }),
    fleet, ['b', 'a', 'c'], nameOf,
  )
  assert.deepEqual(groups.map(group => [group.name, ids(group.sessions)]), [
    ['Docs', ['c']], ['Auth', ['b', 'a']],
  ])
  assert.equal(groupOfSession(groups).get('a')?.id, 'g1')
  assert.equal(groupOfSession(groups).has('loose'), false)
})

test('a group is not drawn for ended, launching or foreign sessions', () => {
  const fleet = [
    session('done', { state: 'exited' }), session('new', { pending: true }),
    session('elsewhere', { project_id: 'p2' }),
  ]
  const document = {
    groups: [{ id: 'g1', name: 'Auth' }], sessions: inGroup('g1', 'done', 'new', 'elsewhere'),
  }
  assert.deepEqual(sessionGroupsFor(project(document), fleet, [], nameOf), [])
})

test('an older daemon with no document, or an empty one, draws no groups', () => {
  for (const document of [undefined, {}, { groups: [], sessions: {} }, { groups: [{ id: 'g' }] }]) {
    assert.deepEqual(sessionGroupsFor(project(document), [session('a')], [], nameOf), [])
  }
})

test('a workers group follows its owner name, keeps it once the owner is gone, and yields to a rename', () => {
  const record = { id: 'g1', origin: 'auto' as const, owner: 'lead', label: 'claude-1a2b' }
  const sessions = inGroup('g1', 'w1')
  const named = (groups: SessionGroupsDocument['groups'], fleet: Session[]) =>
    sessionGroupsFor(project({ groups, sessions }), fleet, [], nameOf)[0]
  const withOwner = [session('lead', { name: 'Ship auth' }), session('w1')]
  assert.equal(named([record], withOwner).name, 'Ship auth')
  assert.equal(named([record], withOwner).owner, 'lead')
  assert.equal(named([record], [session('w1')]).name, 'claude-1a2b')
  assert.equal(named([{ ...record, name: 'Login' }], withOwner).name, 'Login')
  // Only a group mux made for a session says who started it.
  assert.equal(named([{ ...record, origin: 'agent', name: 'Login' }], withOwner).owner, '')
})

test('the sidebar reads loose sessions, then each group, then the ended ones newest first', () => {
  const fleet = [
    session('old-end', { state: 'exited', state_since: 1 }), session('w1'), session('loose'),
    session('new-end', { state: 'crashed', state_since: 9 }), session('first'),
  ]
  const groups = sessionGroupsFor(
    project({ groups: [{ id: 'g1', name: 'Auth' }], sessions: inGroup('g1', 'w1', 'old-end') }),
    fleet, [], nameOf,
  )
  assert.deepEqual(ids(sidebarSessionOrder(fleet, ['first', 'w1', 'old-end'], groups)), [
    'first', 'loose', 'w1', 'new-end', 'old-end',
  ])
})

test('sessions with no pane follow the ones with one, oldest first', () => {
  const fleet = [session('young', { created_at: 9 }), session('paned'), session('old', { created_at: 2 })]
  assert.deepEqual(ids(inPaneOrder(fleet, ['paned'])), ['paned', 'old', 'young'])
})

test('a folded group is stepped over, unless the session in hand is in it', () => {
  const fleet = [session('w1'), session('w2'), session('x')]
  const groups = sessionGroupsFor(
    project({ groups: [{ id: 'g1', name: 'A' }, { id: 'g2', name: 'B' }], sessions: { ...inGroup('g1', 'w1', 'w2'), ...inGroup('g2', 'x') } }),
    fleet, [], nameOf,
  )
  const folded = new Set(['g1'])
  assert.deepEqual([...foldedAwaySessions(groups, folded, 'x')], ['w1', 'w2'])
  assert.deepEqual([...foldedAwaySessions(groups, folded, 'w1')], [])
  assert.deepEqual([...foldedAwaySessions(groups, new Set(), 'x')], [])
})

test('a fold is forgotten with its group, and nothing is written while none went', () => {
  const projects = [project({ groups: [{ id: 'g1' }], sessions: {} }), project()]
  const folded = new Set(['g1'])
  assert.equal(pruneFoldedSessionGroups(folded, projects), folded)
  assert.deepEqual([...pruneFoldedSessionGroups(new Set(['g1', 'gone']), projects)], ['g1'])
  const none = new Set<string>()
  assert.equal(pruneFoldedSessionGroups(none, projects), none)
})
