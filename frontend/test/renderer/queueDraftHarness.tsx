// The Queue tab's compose-and-edit surface, mounted over a stubbed daemon that actually
// stores what it is sent.
//
// The claims this exists to check are runtime ones no source-shape assertion can reach:
// that `+` writes nothing until something is typed, that what is typed reaches the daemon
// with no Save button pressed, that unmounting the pane mid-sentence still saves, and that
// the controls a staging decision needs stay on screen while the field is open.
//
// `fetch` is stubbed rather than the modules mocked, so the real `queueApi`, the real
// `queueDraftSaver` debounce, and the real component all run — including the create/PATCH
// split, which is exactly where a regression would hide.
import { render } from 'preact'
import { QueuePane } from '../../src/QueuePane'
import type { DeliveryReadiness, Session } from '../../src/types'
import '../../src/deviceMode'
import '../../src/style.css'

type Row = {
  id: string
  body: string
  revision: number
  state: string
  armed_at: number | null
  constraints: Record<string, unknown> | null
  position: number
  blocked_reasons?: string[] | null
  sender_kind?: string
  sender_label?: string | null
  chain_depth?: number
}

const params = new URLSearchParams(location.search)
//: What the target's readiness reads, and therefore what `send-next` answers. `blocked` is
//: the ordinary overridable case (an agent mid-turn); `protected` is the one no send may
//: override (an approval prompt on screen).
const ready = params.get('ready') || 'safe'
//: Holds every `send-next` open this long, so the in-flight state is observable at all.
const sendDelayMs = Number(params.get('sendDelay') || 0)

const rows: Row[] = []
//: Every write the harness took, in order, so a spec can assert on request *count* — the
//: difference between "autosave works" and "autosave PATCHes on every keystroke".
const writes: string[] = []
//: Every `send-next` the harness took, with the override flag it carried: the difference
//: between "one press sent it" and "one press asked, a second confirmed".
const sends: { body: string; confirm: boolean }[] = []
//: Every `send-all` the harness took, as the bodies it named in the order it named them.
const batches: { bodies: string[]; confirm: boolean }[] = []
let nextId = 1

//: A queue with one row in each state a reader meets, for the layout assertions and for
//: looking at the tab. Off by default: the compose specs need an empty queue.
if (params.get('seed') === 'demo') {
  const seed = (row: Partial<Row> & { body: string; state: string }) => {
    rows.push({
      id: `m${nextId++}`,
      revision: 1,
      armed_at: row.state === 'armed' ? 1 : null,
      constraints: null,
      position: rows.length + 1,
      ...row,
    })
  }
  seed({ body: 'Rerun the failing gate and tell me which step went red.', state: 'armed' })
  seed({ body: 'Then land the branch if it is green.', state: 'draft' })
  seed({
    body: '[mux] from planner\nThe schema migration is merged; rebase before you touch sqlite.py.',
    state: 'armed', sender_kind: 'agent', sender_label: 'planner', chain_depth: 2,
  })
  seed({
    body: 'Write the changelog entry.', state: 'draft',
    constraints: { not_before: Date.now() / 1000 + 900 },
  })
  seed({ body: 'Stop and summarise what you have so far.', state: 'armed', constraints: { delivery: 'now' } })
  seed({ body: 'Start with the failing test.', state: 'sent' })
}

const message = (row: Row) => ({
  id: row.id,
  target_session_id: 'session',
  target_agent_run_id: 'run-1',
  target_backend: 'claude',
  target_label: 'claude-1',
  project_id: 'p1',
  position: row.position,
  state: row.state,
  body: row.body,
  revision: row.revision,
  sender_kind: row.sender_kind ?? 'user',
  inbox: params.has('inbox') && row.sender_kind === 'agent',
  sender_id: null,
  sender_label: row.sender_label ?? null,
  origin_session_id: null,
  correlation_id: null,
  chain_depth: row.chain_depth ?? 0,
  origin: null,
  constraints: row.constraints,
  blocked_reasons: row.blocked_reasons ?? null,
  stranded_reason: null,
  cancel_kind: null,
  retargeted_from: null,
  created_at: 0,
  updated_at: 0,
  edited_at: null,
  armed_at: row.armed_at,
  sent_at: null,
  target_live: true,
})

const READINGS: Record<string, DeliveryReadiness> = {
  safe: {
    state: 'safe',
    reason: 'all_required_evidence_positive',
    reasons: ['all_required_evidence_positive'],
    protected: [],
    interject_state: 'safe',
    observed_at: Date.now() / 1000,
    authorized: false,
  },
  blocked: {
    state: 'blocked',
    reason: 'root_agent_working',
    reasons: ['root_agent_working'],
    protected: [],
    interject_state: 'blocked',
    observed_at: Date.now() / 1000,
    authorized: false,
  },
  protected: {
    state: 'blocked',
    reason: 'approval_required',
    reasons: ['approval_required'],
    protected: ['awaiting_approval'],
    interject_state: 'blocked',
    observed_at: Date.now() / 1000,
    authorized: false,
  },
}

const readiness: DeliveryReadiness = READINGS[ready] ?? READINGS.safe

const PENDING = new Set(['draft', 'armed', 'blocked', 'delivering'])

const session = {
  id: 'session',
  name: 'claude-1',
  project_id: 'p1',
  backend: 'claude',
  state: 'idle',
  cwd: '.',
  agent_run_id: 'run-1',
  delivery_readiness: readiness,
} as Session

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })

window.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
  const url = String(input)
  const method = (init?.method || 'GET').toUpperCase()
  const payload = init?.body ? JSON.parse(String(init.body)) as Record<string, unknown> : {}

  if (url.includes('/api/queue/auto')) {
    return json({
      master_enabled: true, paused: false,
      quiet_hours: { start: '', end: '', active: false },
      stable_seconds: 3, max_consecutive: 3, session_ttl_minutes: 30, reply_window_minutes: 30,
      sessions: [], counters: {},
      promotion: {
        criteria: {}, met: false, auto_sends: 0, unsafe_reports: 0, proving_days: 0,
        required_sends: 0, required_days: 0, fixture_classes: [],
      },
      last_error: '',
    })
  }

  if (url.includes('/api/queue/send-next') && method === 'POST') {
    const row = rows.find(item => item.id === payload.message_id)
    if (!row) return json({ error: 'no such queue message', code: 'not_found' }, 404)
    //: The daemon quotes the revision back, which is what catches a send issued on a body
    //: the sender had already edited.
    if (payload.revision !== row.revision) {
      return json(
        { error: 'the message changed since you last saw it', code: 'revision_conflict', revision: row.revision },
        409,
      )
    }
    const confirm = payload.confirm === true
    sends.push({ body: row.body, confirm })
    if (sendDelayMs) await new Promise(resolve => setTimeout(resolve, sendDelayMs))
    //: The daemon's two refusals, reproduced with their codes. A protection is refused
    //: whatever the request carried; an ordinary not-safe verdict is refused only for a
    //: send that did not say it was a person's own override.
    if (ready === 'protected') {
      row.state = 'blocked'
      row.blocked_reasons = ['awaiting_approval']
      return json(
        {
          error: 'delivery is blocked by a protection that cannot be overridden',
          code: 'delivery_protected', reasons: ['awaiting_approval'], protected: true, state: 'blocked',
        },
        409,
      )
    }
    if (ready === 'blocked' && !confirm) {
      row.state = 'blocked'
      row.blocked_reasons = ['root_agent_working']
      return json(
        {
          error: 'delivery readiness is blocked; confirm to send anyway',
          code: 'delivery_not_safe', reasons: ['root_agent_working'], protected: false, state: 'blocked',
        },
        409,
      )
    }
    writes.push(`send:${row.body}`)
    row.state = 'sent'
    return json({ status: 'sent', confirmed: ready !== 'safe' })
  }

  if (url.includes('/api/queue/send-all') && method === 'POST') {
    const listed = payload.messages as { message_id: string; revision: number }[]
    const named = listed.map(entry => rows.find(row => row.id === entry.message_id))
    if (named.some((row, index) => !row || row.revision !== listed[index].revision)) {
      return json({ error: 'the message changed since you last saw it', code: 'revision_conflict' }, 409)
    }
    const batch = named as Row[]
    const leading = rows.filter(row => PENDING.has(row.state)).slice(0, batch.length)
    if (leading.some((row, index) => row !== batch[index])) {
      return json({ error: 'the queue was reordered', code: 'queue_order_changed' }, 409)
    }
    batches.push({ bodies: batch.map(row => row.body), confirm: payload.confirm === true })
    if (sendDelayMs) await new Promise(resolve => setTimeout(resolve, sendDelayMs))
    if (ready === 'protected') {
      batch[0].state = 'blocked'
      batch[0].blocked_reasons = ['awaiting_approval']
      return json(
        {
          error: 'delivery is blocked by a protection that cannot be overridden',
          code: 'delivery_protected', reasons: ['awaiting_approval'], protected: true, state: 'blocked',
        },
        409,
      )
    }
    for (const row of batch) row.state = 'sent'
    return json({ status: 'sent', confirmed: ready !== 'safe' })
  }

  if (url.includes('/api/queue/messages') && method === 'POST') {
    const body = String(payload.body ?? '')
    //: The daemon's own refusal, reproduced: an empty body is a 400, never a row.
    if (!body) return json({ error: 'body must contain 1–500000 characters', code: 'invalid_body' }, 400)
    writes.push(`create:${body}`)
    const row: Row = {
      id: `m${nextId++}`,
      body,
      revision: 1,
      state: payload.armed ? 'armed' : 'draft',
      armed_at: payload.armed ? 1 : null,
      constraints: (payload.constraints as Record<string, unknown> | undefined) ?? null,
      position: rows.length + 1,
    }
    rows.push(row)
    return json(message(row))
  }

  const patch = url.match(/\/api\/queue\/messages\/([^/?]+)$/)
  if (patch && method === 'PATCH') {
    const row = rows.find(item => item.id === patch[1])
    if (!row) return json({ error: 'no such queue message', code: 'not_found' }, 404)
    if (typeof payload.body === 'string') {
      if (payload.revision !== row.revision) {
        return json(
          { error: 'the message changed since you last saw it', code: 'revision_conflict', revision: row.revision },
          409,
        )
      }
      writes.push(`update:${payload.body}`)
      row.body = payload.body
      row.revision += 1
    }
    if (typeof payload.armed === 'boolean') {
      writes.push(`armed:${payload.armed}`)
      row.state = payload.armed ? 'armed' : 'draft'
      row.armed_at = payload.armed ? 1 : row.armed_at
    }
    if ('constraints' in payload) {
      writes.push(`constraints:${JSON.stringify(payload.constraints)}`)
      row.constraints = (payload.constraints as Record<string, unknown> | null) ?? null
    }
    return json(message(row))
  }

  if (patch && method === 'DELETE') {
    writes.push(`delete:${patch[1]}`)
    const index = rows.findIndex(item => item.id === patch[1])
    if (index >= 0) rows.splice(index, 1)
    return json({ deleted: true, message_id: patch[1], already_deleted: false })
  }

  if (url.includes('/api/queue/messages')) {
    return json({
      target: {
        session_id: 'session',
        live: true,
        agent_run_id: 'run-1',
        label: 'claude-1',
        state: 'idle',
        delivery_readiness: session.delivery_readiness,
      },
      messages: rows.map(message),
      pending: rows.filter(row => PENDING.has(row.state)).length,
    })
  }
  return json({})
}) as typeof fetch

const root = document.querySelector<HTMLElement>('#root')!
document.body.style.margin = '0'
//: The drawer's documented minimum. Everything here has to fit in it.
document.body.style.width = `${Number(params.get('width') || 300)}px`
//: And its *height* is bounded, which is not decoration either: the pane is
//: `height:100%` inside a flex column, so an auto-height host gives the list no room to
//: distribute and nothing that depends on the list being taller than its rows - the
//: centred empty state, the scroll on a long queue - can be observed at all.
document.body.style.height = '100vh'
root.style.height = '100vh'
document.documentElement.style.setProperty('--ui-scale', '1')

const draw = () => render(<QueuePane sessionId="session" sessions={[session]} />, root)
draw()

Object.assign(window as unknown as Record<string, unknown>, {
  __writes: () => writes.slice(),
  __sends: () => sends.map(send => ({ ...send })),
  __batches: () => batches.map(batch => ({ ...batch })),
  __rows: () => rows.map(row => ({ ...row })),
  //: Another device editing a message this pane has already drawn.
  __editElsewhere: (id: string, body: string) => {
    const row = rows.find(item => item.id === id)
    if (row) { row.body = body; row.revision += 1 }
  },
  //: Stands in for the drawer being swiped shut: the pane is unmounted with the field
  //: still holding characters the debounce has not fired for.
  __unmount: () => render(null, root),
  __remount: () => draw(),
})
