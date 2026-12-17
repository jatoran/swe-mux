import assert from 'node:assert/strict'
import test from 'node:test'
import {
  deleteQueueMessage,
  isPendingQueueState,
  mapQueueBatchError,
  mapQueueSendError,
  queueBatch,
  queueHead,
  scheduleStatus,
  sendableMessages,
  sendAllQueueMessages,
  senderLabel,
  type QueueMessage,
} from '../src/queueApi.ts'

test('delete uses the distinct queue DELETE contract', async () => {
  const realFetch = globalThis.fetch
  let request: { input: string; method: string | undefined; body: BodyInit | null | undefined } | null = null
  globalThis.fetch = (async (input: string | URL | Request, init?: RequestInit) => {
    request = { input: String(input), method: init?.method, body: init?.body }
    return new Response(
      JSON.stringify({ deleted: true, message_id: 'm1', already_deleted: false }),
      { status: 200, headers: { 'Content-Type': 'application/json' } },
    )
  }) as typeof fetch
  try {
    assert.deepEqual(await deleteQueueMessage('m1'), {
      deleted: true,
      message_id: 'm1',
      already_deleted: false,
    })
    assert.deepEqual(request, {
      input: '/api/queue/messages/m1',
      method: 'DELETE',
      body: undefined,
    })
  } finally {
    globalThis.fetch = realFetch
  }
})

const message = (id: string, position: number, state: QueueMessage['state']): QueueMessage => ({
  id,
  target_session_id: 's1',
  target_agent_run_id: 'run-1',
  target_backend: 'claude',
  target_label: 'claude s1',
  project_id: 'p1',
  position,
  state,
  body: `body ${id}`,
  revision: 1,
  sender_kind: 'user',
  sender_id: null,
  sender_label: null,
  origin_session_id: null,
  correlation_id: null,
  chain_depth: 0,
  origin: null,
  constraints: null,
  blocked_reasons: null,
  stranded_reason: null,
  cancel_kind: null,
  retargeted_from: null,
  created_at: 0,
  updated_at: 0,
  edited_at: null,
  armed_at: null,
  sent_at: null,
})

test('the queue head is the earliest pending item, ignoring terminal states', () => {
  const items = [
    message('sent', 0, 'sent'),
    message('cancelled', 1, 'cancelled'),
    message('head', 2, 'blocked'),
    message('later', 3, 'armed'),
  ]
  assert.equal(queueHead(items)?.id, 'head')
  assert.equal(queueHead(items.filter(item => item.state === 'sent')), null)
  assert.equal(queueHead([]), null)
})

test('pending states are exactly the ones that hold a head-of-line place', () => {
  for (const state of ['draft', 'armed', 'blocked', 'delivering'] as const) {
    assert.ok(isPendingQueueState(state), state)
  }
  for (const state of ['sent', 'failed', 'cancelled', 'stranded'] as const) {
    assert.ok(!isPendingQueueState(state), state)
  }
})

const apiError = (detail: Record<string, unknown>): Error => {
  const error = new Error(String(detail.error || 'failed')) as Error & { detail?: unknown }
  error.detail = detail
  return error
}

test('typed daemon refusals map to typed outcomes', () => {
  assert.deepEqual(
    mapQueueSendError(apiError({ code: 'head_of_line_blocked', blocking_message_id: 'm1' })),
    { status: 'queued_behind', blockingMessageId: 'm1' },
  )
  assert.deepEqual(
    mapQueueSendError(apiError({ code: 'delivery_not_safe', reasons: ['root_agent_working'] })),
    { status: 'blocked', reasons: ['root_agent_working'], protected: false },
  )
  assert.deepEqual(
    mapQueueSendError(apiError({ code: 'delivery_protected', reasons: ['approval_required'] })),
    { status: 'blocked', reasons: ['approval_required'], protected: true },
  )
  assert.equal(mapQueueSendError(apiError({ code: 'target_ended', error: 'gone' })).status, 'stranded')
  assert.deepEqual(
    mapQueueSendError(apiError({ code: 'revision_conflict', revision: 4 })),
    { status: 'revision_conflict', revision: 4 },
  )
})

test('the Phase 5 refusals are typed too', () => {
  assert.deepEqual(
    mapQueueSendError(apiError({ code: 'delivery_not_due', not_before: 1800 })),
    { status: 'not_due', notBefore: 1800 },
  )
  assert.equal(
    mapQueueSendError(apiError({ code: 'delivery_expired', error: 'expired' })).status,
    'expired',
  )
})

test('schedule status mirrors the daemon: due, scheduled, or expired', () => {
  const now = 1_000
  const plain = message('m', 0, 'armed')
  assert.equal(scheduleStatus(plain, now), 'due')
  assert.equal(scheduleStatus({ ...plain, constraints: { not_before: 2_000 } }, now), 'scheduled')
  assert.equal(scheduleStatus({ ...plain, constraints: { not_before: 500 } }, now), 'due')
  // Expiry wins over a schedule: an expired item is never "about to send".
  assert.equal(
    scheduleStatus({ ...plain, constraints: { not_before: 2_000, expires_at: 900 } }, now),
    'expired',
  )
})

test('sender labels name non-human authors and stay silent for your own messages', () => {
  const plain = message('m', 0, 'armed')
  assert.equal(senderLabel(plain), '')
  assert.equal(
    senderLabel({ ...plain, sender_kind: 'agent', sender_label: 'claude-worker' }),
    'from claude-worker',
  )
  assert.equal(senderLabel({ ...plain, sender_kind: 'remote_user' }), 'from you (remote)')
  assert.equal(senderLabel({ ...plain, sender_kind: 'queue_draft' }), 'from an observer')
})

test('messages from a schedule name the schedule, whoever wrote them', () => {
  const plain = message('m', 0, 'armed')
  const scheduled = { ...plain, sender_label: 'Schedule · Resume since-flag', origin: { kind: 'schedule' } }
  // A person's Then say is their own message, sent when they said.
  assert.equal(senderLabel({ ...scheduled, sender_kind: 'user' }), 'Schedule · Resume since-flag')
  assert.equal(senderLabel({ ...scheduled, sender_kind: 'rule' }), 'Schedule · Resume since-flag')
  // Anything else keeps its own wording.
  assert.equal(senderLabel({ ...plain, sender_kind: 'rule' }), 'from an observer')
  assert.equal(senderLabel({ ...scheduled, sender_kind: 'agent', sender_label: 'claude-worker' }), 'from claude-worker')
})

test('an unknown failure degrades to a plain error outcome, never a throw', () => {
  const outcome = mapQueueSendError(new Error('network down'))
  assert.equal(outcome.status, 'error')
  assert.ok('error' in outcome && outcome.error.includes('network down'))
})

test('send all covers everything waiting, in queue order, and nothing already going', () => {
  const items = [
    message('later', 4, 'draft'),
    message('sent', 0, 'sent'),
    message('head', 2, 'blocked'),
    message('going', 1, 'delivering'),
    message('next', 3, 'armed'),
    message('lost', 5, 'stranded'),
  ]
  assert.deepEqual(sendableMessages(items).map(item => item.id), ['head', 'next', 'later'])
  assert.deepEqual(items.map(item => item.id)[0], 'later', 'the list it was given is left alone')
})

test('send all quotes the revision the open editor was last saved at', () => {
  const items = [message('a', 0, 'armed'), message('b', 1, 'draft')]
  assert.deepEqual(queueBatch(items, null), [{ id: 'a', revision: 1 }, { id: 'b', revision: 1 }])
  // An autosave advanced it past what the last fetch reported.
  assert.deepEqual(
    queueBatch(items, { messageId: 'b', revision: 4 }),
    [{ id: 'a', revision: 1 }, { id: 'b', revision: 4 }],
  )
  // A draft created by that same save is in no fetch yet, and is the newest of them.
  assert.deepEqual(
    queueBatch(items, { messageId: 'new', revision: 1 }).map(item => item.id),
    ['a', 'b', 'new'],
  )
  // A blank draft was never created, so there is nothing of it to send.
  assert.equal(queueBatch(items, { messageId: '', revision: 0 }).length, 2)
  // And a message open in the editor that has since been sent is not sent again.
  assert.deepEqual(
    queueBatch([...items, message('c', 2, 'sent')], { messageId: 'c', revision: 2 }).map(item => item.id),
    ['a', 'b'],
  )
})

test('send all is one request naming every message and its revision', async () => {
  const realFetch = globalThis.fetch
  const requests: { url: string; body: unknown }[] = []
  globalThis.fetch = (async (input: string | URL | Request, init?: RequestInit) => {
    requests.push({ url: String(input), body: JSON.parse(String(init?.body)) })
    return new Response(JSON.stringify({ status: 'sent', confirmed: true }), {
      status: 200, headers: { 'Content-Type': 'application/json' },
    })
  }) as typeof fetch
  try {
    const outcome = await sendAllQueueMessages(
      [{ id: 'a', revision: 1 }, { id: 'b', revision: 4 }],
      { confirm: true, idempotencyKey: 'press' },
    )
    assert.deepEqual(outcome, { status: 'sent', confirmed: true })
  } finally {
    globalThis.fetch = realFetch
  }
  assert.deepEqual(requests, [{
    url: '/api/queue/send-all',
    body: {
      messages: [{ message_id: 'a', revision: 1 }, { message_id: 'b', revision: 4 }],
      confirm: true,
      idempotency_key: 'press',
    },
  }])
})

test('every way the queue can have moved on is one answer for send all', () => {
  for (const code of [
    'queue_order_changed', 'head_of_line_blocked', 'revision_conflict', 'invalid_state', 'not_found',
  ]) assert.deepEqual(mapQueueBatchError(apiError({ code })), { status: 'queue_changed' }, code)
  assert.deepEqual(
    mapQueueBatchError(apiError({ code: 'command_in_batch', command: '/compact' })),
    { status: 'command', command: '/compact' },
  )
  // Everything that is about the target reads exactly as it does for one message.
  assert.deepEqual(
    mapQueueBatchError(apiError({ code: 'delivery_protected', reasons: ['approval_required'] })),
    { status: 'blocked', reasons: ['approval_required'], protected: true },
  )
  assert.equal(mapQueueBatchError(apiError({ code: 'batch_too_large', error: 'too long' })).status, 'error')
})
