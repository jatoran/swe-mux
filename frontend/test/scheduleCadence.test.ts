import assert from 'node:assert/strict'
import test from 'node:test'
import { cronPhrase, zoneSuffix } from '../src/scheduleCadence.ts'
import { CRON_PRESETS } from '../src/schedules.ts'

/** Newer ICU data puts a narrow no-break space before AM and PM. */
const phrase = (cron: string): string => cronPhrase(cron).replace(/[\u00a0\u202f]/g, ' ')

test('a cron expression reads as a short phrase', () => {
  const cases: Record<string, string> = {
    '0 10 * * *': 'Daily 10 AM',
    '45 8,16 * * 1-5': 'Weekdays 8:45 AM, 4:45 PM',
    '0 7,16 * * mon-fri': 'Weekdays 7 AM, 4 PM',
    '0 0 * * 6,7': 'Weekends 12 AM',
    '0 9 * * sun': 'Sundays 9 AM',
    '7 10 * * 1-6': 'Mon-Sat 10:07 AM',
    '50 17 * * 1,4': 'Mon, Thu 5:50 PM',
    '0 9 3 * *': 'Monthly on the 3rd at 9 AM',
    '0 13 1,15 * *': 'Monthly on the 1st, 15th at 1 PM',
    '0 9 1 1 *': 'Yearly on Jan 1 at 9 AM',
    '0 9 * jan-mar mon': 'Mondays in Jan-Mar at 9 AM',
    '*/30 * * * *': 'Every 30 min',
    '0 * * * *': 'Hourly',
    '5 * * * *': 'Hourly at :05',
    '0 */6 * * *': 'Every 6 h',
    '*/15 9-17 * * 1-5': 'Weekdays, every 15 min, 9 AM-5:45 PM',
  }
  for (const [cron, expected] of Object.entries(cases)) assert.equal(phrase(cron), expected, cron)
})

test('a step that restarts each month or hour is said as what it does', () => {
  // `*/2` in day-of-month is the odd dates: the 31st and the 1st both run, so "every other
  // day" would be wrong once a month. `2-30/2` is the pair people write beside it.
  assert.equal(phrase('0 9 */2 * *'), 'Odd dates at 9 AM')
  assert.equal(phrase('30 12 2-30/2 * *'), 'Even dates at 12:30 PM')
  assert.equal(phrase('*/45 * * * *'), 'Hourly at :00, :45')
})

test('both day fields restricted means either, and is said that way', () => {
  assert.equal(phrase('30 4 1 * mon-fri'), 'Monthly on the 1st, or Weekdays at 4:30 AM')
})

test('what has no short true phrase is left to the caller', () => {
  for (const cron of ['1-59/2 3 * * *', '0 1,3,5,7,9 * * *', '0 9 1,3,9,12,20 * *', 'nonsense', '', '0 9 * *', '61 9 * * *', '0 5/2 * * *'])
    assert.equal(cronPhrase(cron), '', cron)
})

test('every preset the editor offers has a phrase', () => {
  for (const preset of CRON_PRESETS) assert.notEqual(cronPhrase(preset.cron), '', preset.cron)
})

test('a zone is named only when the reader would read the time wrongly without it', () => {
  const winter = Date.UTC(2026, 11, 18) / 1000
  assert.equal(zoneSuffix('', 'America/Chicago', winter), '')
  assert.equal(zoneSuffix('America/Chicago', 'America/Chicago', winter), '')
  // Two names for one clock.
  assert.equal(zoneSuffix('US/Central', 'America/Chicago', winter), '')
  assert.equal(zoneSuffix('America/New_York', 'America/Chicago', winter), ' EST')
  // Phoenix and Denver agree in December and not in July.
  assert.notEqual(zoneSuffix('America/Phoenix', 'America/Denver', winter), '')
  assert.equal(zoneSuffix('Nowhere/Real', 'America/Chicago', winter), ' Nowhere/Real')
})
