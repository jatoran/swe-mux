import assert from 'node:assert/strict'
import test from 'node:test'
import { NEW_ISSUE_URL, feedbackBody, feedbackUrl } from '../src/feedback.ts'

test('a feedback issue names the version and the device, and nothing else about the person', () => {
  const body = feedbackBody({ version: '0.4.4', host: 'desktop', platform: 'win', phone: false })
  assert.deepEqual(body.split('---\n')[1].split('\n'), ['swe-mux 0.4.4', 'Opened from: Windows, desktop app'])
})

test('a browser or a phone may be on another machine, so it asks where swe-mux runs', () => {
  const phone = feedbackBody({ version: null, host: 'browser', platform: 'mac', phone: true })
  assert.match(phone, /swe-mux \(version unknown\)/)
  assert.match(phone, /Opened from: phone layout, browser/)
  assert.match(phone, /swe-mux runs on \(Windows, macOS or Linux\): $/)
})

test('the whole text survives the URL', () => {
  const context = { version: '0.4.4', host: 'browser', platform: 'linux', phone: false } as const
  const url = new URL(feedbackUrl(context))
  assert.equal(url.origin + url.pathname, NEW_ISSUE_URL)
  assert.equal(url.searchParams.get('body'), feedbackBody(context))
})
