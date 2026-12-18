import { locale as uiLocale, t } from './localization/index.ts'
import { serverNow } from './serverClock.ts'

// A schedule's trigger, said the way a person would say it: "Weekdays 8:45 AM, 4:45 PM".
//
// A cron expression is a notation for the author and the daemon. Read in a list it is work,
// and on a phone it was most of the row, so the list says this instead and the expression
// stays in the editor, where it is being written.
//
// This reads the expression; it never computes a fire time. Which instants a schedule fires
// at has one implementation, in the daemon (`schedules.py`), and nothing here should be
// mistaken for a second. What this cannot say shortly and truly it does not attempt: the
// answer is then "Custom schedule", never a phrase that is nearly right.

const MONTHS = ['jan', 'feb', 'mar', 'apr', 'may', 'jun', 'jul', 'aug', 'sep', 'oct', 'nov', 'dec']
const WEEKDAYS = ['sun', 'mon', 'tue', 'wed', 'thu', 'fri', 'sat']

/** The most separate times or dates a phrase lists before it stops being short. */
const LIST_LIMIT = 4

type Field = {
  /** `*`: the field does not restrict anything. */
  any: boolean
  /** The N of a bare `*` step, which reads as "every N" rather than as its values. */
  step: number
  /** Every value it matches, ascending. */
  values: number[]
}

type Phrase = { text: string; every: boolean }

function parseField(text: string, low: number, high: number, names: string[] = []): Field | null {
  if (text === '*') return { any: true, step: 0, values: [] }
  const number = (part: string): number | null => {
    const named = names.indexOf(part)
    if (named >= 0) return named + (names === MONTHS ? 1 : 0)
    return /^\d+$/.test(part) ? Number(part) : null
  }
  const values = new Set<number>()
  let step = 0
  for (const part of text.split(',')) {
    const match = /^([^/]+)(?:\/(\d+))?$/.exec(part)
    if (!match) return null
    const every = match[2] === undefined ? 1 : Number(match[2])
    if (every < 1) return null
    const ends = match[1] === '*' ? [low, high] : match[1].split('-').map(number)
    if (ends.length > 2 || ends.some(end => end === null)) return null
    const first = ends[0] as number
    // `a/n` with no range is not in the daemon's grammar, so it is not read here either.
    if (ends.length === 1 && match[2] !== undefined) return null
    const last = ends.length === 2 ? ends[1] as number : first
    if (first < low || last > high || last < first) return null
    for (let value = first; value <= last; value += every) values.add(value)
    if (match[1] === '*' && every > 1) step = every
  }
  if (text.includes(',')) step = 0
  return { any: false, step, values: [...values].sort((left, right) => left - right) }
}

const capitalized = (text: string): string => text.charAt(0).toLocaleUpperCase(uiLocale.value) + text.slice(1)

const contiguous = (values: number[]): boolean =>
  values.every((value, index) => index === 0 || value === values[index - 1] + 1)

/** "9 AM", or "8:45 AM" when there are minutes to say. */
export function clockLabel(hour: number, minute: number): string {
  return new Date(2024, 0, 1, hour, minute).toLocaleTimeString(uiLocale.value, {
    hour: 'numeric', ...(minute ? { minute: '2-digit' as const } : {}),
  })
}

const weekdayName = (day: number, weekday: 'short' | 'long'): string =>
  // 2024-01-07 was a Sunday.
  new Date(2024, 0, 7 + day).toLocaleDateString(uiLocale.value, { weekday })

const monthName = (month: number): string =>
  new Date(2024, month - 1, 1).toLocaleDateString(uiLocale.value, { month: 'short' })

const ordinal = (day: number): string =>
  t("scheduleCadence.ordinal", { day: day, form: new Intl.PluralRules('en', { type: 'ordinal' }).select(day) })

/** Values as a list, or as "first-last" when three or more run together. Null when neither is short. */
function spanned(values: number[], name: (value: number) => string): string | null {
  if (values.length >= 3 && contiguous(values)) return `${name(values[0])}-${name(values[values.length - 1])}`
  return values.length <= LIST_LIMIT ? values.map(name).join(', ') : null
}

function timePhrase(minute: Field, hour: Field): Phrase | null {
  const minutes = minute.any ? Array.from({ length: 60 }, (_item, index) => index) : minute.values
  const past = (value: number) => `:${String(value).padStart(2, '0')}`
  // Every N minutes is only true when N divides the hour; `*/45` is :00 and :45.
  const cadence = minute.any ? 1 : minute.step && 60 % minute.step === 0 ? minute.step : 0
  const often = cadence
    ? t("scheduleCadence.everyMinutes", { count: cadence, one: cadence === 1 ? 'yes' : 'no' })
    : ''
  if (hour.any) {
    if (often) return { text: often, every: true }
    if (minutes.length === 1 && minutes[0] === 0) return { text: t("scheduleCadence.hourly"), every: true }
    if (minutes.length > LIST_LIMIT) return null
    return { text: t("scheduleCadence.hourlyAt", { minutes: minutes.map(past).join(', ') }), every: true }
  }
  if (hour.step && 24 % hour.step === 0 && minutes.length === 1) {
    return {
      text: minutes[0] === 0
        ? t("scheduleCadence.everyHours", { count: hour.step })
        : t("scheduleCadence.everyHoursAt", { count: hour.step, minute: past(minutes[0]) }),
      every: true,
    }
  }
  const hours = hour.values
  if (!often && hours.length * minutes.length <= LIST_LIMIT) {
    return {
      text: hours.flatMap(at => minutes.map(after => clockLabel(at, after))).join(', '),
      every: false,
    }
  }
  if (!contiguous(hours) || !(often || minutes.length === 1)) return null
  return {
    text: t("scheduleCadence.between", {
      often: often || t("scheduleCadence.hourly"),
      from: clockLabel(hours[0], minutes[0]),
      to: clockLabel(hours[hours.length - 1], minutes[minutes.length - 1]),
    }),
    every: true,
  }
}

function weekdayPhrase(field: Field): string | null {
  // Seven is Sunday's other number, and a week reads from Monday.
  const days = [...new Set(field.values.map(day => day % 7))].sort((left, right) => (left + 6) % 7 - (right + 6) % 7)
  const key = days.join()
  if (days.length === 7) return t("scheduleCadence.daily")
  if (key === '1,2,3,4,5') return t("scheduleCadence.weekdays")
  if (key === '6,0') return t("scheduleCadence.weekends")
  if (days.length === 1) return t("scheduleCadence.weekday", { day: weekdayName(days[0], 'long') })
  const ranked = days.map(day => (day + 6) % 7)
  if (days.length >= 3 && contiguous(ranked)) {
    return `${weekdayName(days[0], 'short')}-${weekdayName(days[days.length - 1], 'short')}`
  }
  return days.map(day => weekdayName(day, 'short')).join(', ')
}

function datePhrase(field: Field, month: Field): string | null {
  const days = field.values
  const key = days.join()
  // Day-of-month steps restart each month, so `*/2` is the odd dates and not "every other
  // day": the 31st and the 1st both run. Its counterpart `2-30/2` is the even ones.
  const stepped = (first: number, last: number) =>
    Array.from({ length: Math.floor((last - first) / 2) + 1 }, (_item, index) => first + index * 2).join()
  if (key === stepped(1, 31)) return t("scheduleCadence.oddDates")
  if (key === stepped(2, 30)) return t("scheduleCadence.evenDates")
  if (month.values.length === 1 && days.length === 1) {
    return t("scheduleCadence.yearly", {
      date: new Date(2024, month.values[0] - 1, days[0]).toLocaleDateString(uiLocale.value, { month: 'short', day: 'numeric' }),
    })
  }
  const text = spanned(days, ordinal)
  return text === null ? null : t("scheduleCadence.monthly", { days: text })
}

/** One five-field cron expression as a short phrase, or '' when there is no short true one. */
export function cronPhrase(expression: string): string {
  const fields = expression.trim().toLowerCase().split(/\s+/)
  if (fields.length !== 5) return ''
  const minute = parseField(fields[0], 0, 59)
  const hour = parseField(fields[1], 0, 23)
  const date = parseField(fields[2], 1, 31)
  const month = parseField(fields[3], 1, 12, MONTHS)
  const weekday = parseField(fields[4], 0, 7, WEEKDAYS)
  if (!minute || !hour || !date || !month || !weekday) return ''
  const time = timePhrase(minute, hour)
  if (!time) return ''
  let days: string | null
  let yearly = false
  if (date.any && weekday.any) {
    if (month.any && time.every) return capitalized(time.text)
    days = t("scheduleCadence.daily")
  } else if (date.any) {
    days = weekdayPhrase(weekday)
  } else if (weekday.any) {
    days = datePhrase(date, month)
    yearly = !month.any && month.values.length === 1 && date.values.length === 1
  } else {
    // Cron runs on either when both are restricted, which is easy to misread as both.
    const dates = datePhrase(date, { any: true, step: 0, values: [] })
    const names = weekdayPhrase(weekday)
    days = dates && names ? t("scheduleCadence.either", { first: dates, second: names }) : null
  }
  if (days === null) return ''
  if (!month.any && !yearly) {
    const months = spanned(month.values, monthName)
    if (months === null) return ''
    days = t("scheduleCadence.inMonths", { days: days, months: months })
  }
  if (time.every) return t("scheduleCadence.daysEvery", { days: days, time: time.text })
  // "Weekdays 9 AM" needs no join; "the 3rd 9 AM" reads as one number running into another.
  return date.any && month.any
    ? t("scheduleCadence.daysAt", { days: days, time: time.text })
    : t("scheduleCadence.datesAt", { days: days, time: time.text })
}

/** The zone, named only when the reader's clock would not agree with it.
 *
 *  Every schedule here carries a zone and nearly all of them carry the reader's own, so
 *  printing it on each row said nothing. Compared by the offset on two dates half a year
 *  apart rather than by name: two zones may share a name's worth of difference and never
 *  disagree, or agree in December and not in July. */
export function zoneSuffix(
  timezone: string,
  viewer: string = Intl.DateTimeFormat().resolvedOptions().timeZone,
  now: number = serverNow(),
): string {
  if (!timezone || timezone === viewer) return ''
  const at = new Date(now * 1000)
  const wall = (zone: string, instant: Date) => instant.toLocaleString('en-US', { timeZone: zone })
  try {
    const later = new Date(at.getTime() + 182 * 86_400_000)
    if (wall(timezone, at) === wall(viewer, at) && wall(timezone, later) === wall(viewer, later)) return ''
    const name = new Intl.DateTimeFormat(uiLocale.value, { timeZone: timezone, timeZoneName: 'short' })
      .formatToParts(at).find(part => part.type === 'timeZoneName')?.value
    return ` ${name || timezone}`
  } catch {
    // A zone this browser does not know is still the daemon's answer, so it is shown as is.
    return ` ${timezone}`
  }
}
