import assert from 'node:assert/strict'
import test from 'node:test'
import { withholdLinkPress } from '../src/terminalLinkPress.ts'

const ctrlClick = { button: 0, ctrlKey: true, metaKey: false, shiftKey: false }
const overLink = { overLink: true, applicationHoldsMouse: true }

test('a Ctrl or Cmd press on a link is withheld from an application holding the mouse', () => {
  assert.equal(withholdLinkPress(ctrlClick, overLink), true)
  assert.equal(withholdLinkPress({ ...ctrlClick, ctrlKey: false, metaKey: true }, overLink), true)
})

test('a press the pane will not open is never withheld', () => {
  assert.equal(withholdLinkPress(ctrlClick, { ...overLink, overLink: false }), false)
})

test('with no application holding the mouse there is nothing to withhold', () => {
  assert.equal(withholdLinkPress(ctrlClick, { ...overLink, applicationHoldsMouse: false }), false)
})

test('plain, Shift and non-primary presses keep the meaning they had', () => {
  assert.equal(withholdLinkPress({ ...ctrlClick, ctrlKey: false }, overLink), false)
  assert.equal(withholdLinkPress({ ...ctrlClick, shiftKey: true }, overLink), false)
  assert.equal(withholdLinkPress({ ...ctrlClick, button: 1 }, overLink), false)
  assert.equal(withholdLinkPress({ ...ctrlClick, button: 2 }, overLink), false)
})
