import assert from 'node:assert/strict'
import test from 'node:test'
import {
  SCHEDULE_LISTING_LIMIT, rememberScheduleListing, rememberedScheduleListing, resetScheduleListings,
  scheduleListingPath, type ScheduleListing,
} from '../src/scheduleListing.ts'

const listing = (total: number): ScheduleListing => ({
  schedules: [], counts: { total, active: 0 }, status: { enabled: true, total, armed: 0 },
})

test('the folded section is asked for only when it is open', () => {
  assert.equal(scheduleListingPath('p 1', false), '/api/schedules?project_id=p+1&state=active')
  assert.equal(scheduleListingPath('p1', true), '/api/schedules?project_id=p1')
  assert.equal(scheduleListingPath('', false), '/api/schedules?state=active')
  assert.equal(scheduleListingPath('', true), '/api/schedules')
})

test('each scope remembers its own last answer', () => {
  resetScheduleListings()
  rememberScheduleListing('p1', listing(1))
  rememberScheduleListing('', listing(9))
  assert.equal(rememberedScheduleListing('p1')?.counts.total, 1)
  assert.equal(rememberedScheduleListing('')?.counts.total, 9)
  assert.equal(rememberedScheduleListing('p2'), null)
})

test('the scope written longest ago is the one dropped', () => {
  resetScheduleListings()
  for (let index = 0; index < SCHEDULE_LISTING_LIMIT; index += 1) rememberScheduleListing(`p${index}`, listing(index))
  rememberScheduleListing('p0', listing(100))
  rememberScheduleListing('extra', listing(200))
  assert.equal(rememberedScheduleListing('p0')?.counts.total, 100)
  assert.equal(rememberedScheduleListing('p1'), null)
})
