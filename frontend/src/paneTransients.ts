import { useCallback, useEffect, useRef, useState } from 'preact/hooks'
import type { RefObject } from 'preact'

// Two presentation behaviours a drawer pane needs that run on a browser timer: a notice
// that leaves by itself, and a detail that stays open while a pointer travels to it.
//
// They live here rather than in the pane that draws them for a reason beyond tidiness.
// The Queue pane may not hold a timer at all: when a queued message is delivered is a
// constraint on the item, kept and honoured by the daemon, because a browser timer dies
// with the tab (`tests/test_frontend_phase5_contract.py` holds the pane to that by
// refusing any timer in its source). Nothing in this module can send, schedule or write
// anything - it only decides how long something already on screen stays there - so the
// pane keeps that guarantee whole instead of carving an exception into it.

/** One event a pane has to say, drawn over it rather than in its flow. */
export type Notice = {
  /** Distinguishes two notices with the same words, so the second restarts the clock. */
  id: number
  text: string
  tone: 'error' | 'info'
}

/** How long a notice stays before leaving by itself. Long enough to read two lines; a
 *  pointer resting on it holds it, and the next act replaces it. */
export const NOTICE_MS = 8000

export type NoticeControls = {
  notice: Notice | null
  /** Say one thing; an empty text clears what is there. Errors unless told otherwise. */
  say: (text: string, tone?: Notice['tone']) => void
  dismiss: () => void
  /** True while a pointer rests on the notice, which stops the clock. */
  hold: (held: boolean) => void
}

/**
 * A notice that leaves by itself.
 *
 * It reports an event - a refused send, a failed write - and nothing in the layout waits
 * for it, which is the whole point: drawn in the flow, the same text moves everything
 * under it when it appears and again when it goes. The standing facts an event refers to
 * belong on the surface itself, where they outlast it.
 */
export function useNotice(lifetimeMs = NOTICE_MS): NoticeControls {
  const [notice, setNotice] = useState<Notice | null>(null)
  const [held, setHeld] = useState(false)
  const sequence = useRef(0)

  const say = useCallback((text: string, tone: Notice['tone'] = 'error') => {
    // A replacement is a new element under the pointer, and the one it replaced never
    // reported the pointer leaving; a hold carried over would keep the new one forever.
    setHeld(false)
    setNotice(text ? { id: ++sequence.current, text, tone } : null)
  }, [])
  const dismiss = useCallback(() => {
    setHeld(false)
    setNotice(null)
  }, [])

  useEffect(() => {
    if (!notice || held) return
    const timer = window.setTimeout(
      () => setNotice(current => (current?.id === notice.id ? null : current)),
      lifetimeMs,
    )
    return () => window.clearTimeout(timer)
  }, [notice, held, lifetimeMs])

  return { notice, say, dismiss, hold: setHeld }
}

/** '' closed, `hover` while a mouse rests on the mark or the keyboard has reached it,
 *  `pinned` after a press - which is what a touch screen has instead of a hover, and what
 *  keeps the detail open to read. */
export type DetailState = '' | 'hover' | 'pinned'

export type HoverDetailControls<T extends HTMLElement> = {
  state: DetailState
  /** The element holding both the mark and the detail it opens. */
  hostRef: RefObject<T>
  /** A mouse arriving at or leaving the host, or focus reaching or leaving the mark. */
  hover: (inside: boolean) => void
  /** A press on the mark. */
  toggle: () => void
  close: () => void
}

/** How long a hover-opened detail outlives the pointer leaving its host. */
const HOVER_LEAVE_MS = 160

/**
 * A detail opened from a mark: on hover, on focus, and pinned by a press.
 *
 * Leaving is delayed a beat so the pointer can travel from the mark into the detail it
 * opened without the detail closing under it. A pinned detail ignores hovering and closes
 * on a press anywhere outside its host, which is the only way out a touch screen has
 * besides pressing the mark again. `available` going false closes it, so a detail is never
 * found already open the next time its mark appears; so does `resetKey` changing, for a
 * surface that is handed a different subject without being remounted.
 */
export function useHoverDetail<T extends HTMLElement>(
  available: boolean,
  resetKey: unknown = '',
): HoverDetailControls<T> {
  const [state, setState] = useState<DetailState>('')
  const hostRef = useRef<T>(null)
  const leaveTimer = useRef<number | undefined>(undefined)

  const hover = useCallback((inside: boolean) => {
    window.clearTimeout(leaveTimer.current)
    if (inside) {
      setState(current => current || 'hover')
      return
    }
    leaveTimer.current = window.setTimeout(
      () => setState(current => (current === 'hover' ? '' : current)),
      HOVER_LEAVE_MS,
    )
  }, [])
  const toggle = useCallback(() => setState(current => (current === 'pinned' ? '' : 'pinned')), [])
  const close = useCallback(() => setState(''), [])

  useEffect(() => () => window.clearTimeout(leaveTimer.current), [])
  useEffect(() => { if (!available) setState('') }, [available])
  useEffect(() => { setState('') }, [resetKey])
  useEffect(() => {
    if (state !== 'pinned') return
    const onPress = (event: PointerEvent) => {
      const host = hostRef.current
      if (host && event.target instanceof Node && host.contains(event.target)) return
      setState('')
    }
    document.addEventListener('pointerdown', onPress, true)
    return () => document.removeEventListener('pointerdown', onPress, true)
  }, [state])

  return { state, hostRef, hover, toggle, close }
}
