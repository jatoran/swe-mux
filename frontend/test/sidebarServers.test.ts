import assert from 'node:assert/strict'
import test from 'node:test'
import { pruneExpandedServers, SERVER_ROWS_BEFORE_FOLD, sidebarServerRows } from '../src/sidebarServers.ts'

const servers = (...ports: number[]) => ports.map(port => ({ id: `p${port}`, port }))
const ports = (rows: Array<{ port: number }>) => rows.map(row => row.port)

test('a few servers are drawn in port order and never fold', () => {
  const rows = sidebarServerRows(servers(18240, 5173, 18221), () => false, false)
  assert.deepEqual(ports(rows.shown), [5173, 18221, 18240])
  assert.equal(rows.folded, 0)
  assert.equal(rows.foldable, false)
  assert.equal(SERVER_ROWS_BEFORE_FOLD, 3)
})

test('past the threshold they fold, keeping the ones a pane is showing', () => {
  const many = servers(18240, 18221, 18230, 18251, 18211, 18250)
  const rows = sidebarServerRows(many, id => id === 'p18230', false)
  assert.deepEqual(ports(rows.shown), [18230])
  assert.equal(rows.folded, 5)
  assert.equal(rows.foldable, true)
})

test('an open fold draws every server and still offers to close', () => {
  const many = servers(18240, 18221, 18230, 18251)
  const rows = sidebarServerRows(many, () => false, true)
  assert.deepEqual(ports(rows.shown), [18221, 18230, 18240, 18251])
  assert.equal(rows.folded, 0)
  assert.equal(rows.foldable, true)
})

test('a fold that would hide nothing is not drawn', () => {
  const many = servers(1, 2, 3, 4)
  const rows = sidebarServerRows(many, () => true, false)
  assert.equal(rows.shown.length, 4)
  assert.equal(rows.foldable, false)
})

test('open folds of ended sessions are forgotten', () => {
  const expanded = new Set(['a', 'b'])
  assert.deepEqual([...pruneExpandedServers(expanded, ['a', 'c'])], ['a'])
  assert.equal(pruneExpandedServers(expanded, ['a', 'b']), expanded)
})
