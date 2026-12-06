// The real Notes drawer, at a real drawer width, so the tab rail actually overflows.
//
// That overflow is the whole point: `OverflowRail` only claims the pointer for its
// horizontal pan when the strip is wider than its box, and claiming it retargets every
// later pointer event to the rail. A tab's own `pointermove`/`pointerup` handlers then
// never run, which is why the long-press that opens a tab's actions menu watches `window`
// instead. Nothing below the browser can reproduce that: pointer capture needs a real
// pointer, so the spec drives trusted touch through CDP.
//
// `?notes=one` renders a Project with a single note — the collection the daemon refuses to
// empty — so the menu's disabled delete can be measured as drawn rather than as intended.
//
// `?selected=none` starts with no remembered note, the state of a fresh browser or a Project
// never opened in Notes, and every callback is recorded in `window.__notesCalls` so a spec
// can tell the tab resolving its own selection apart from the tab asking to be opened.
// `?notes=none` renders a Project with no notes, whose fallback is Scratchpad.
import { render } from 'preact'
import { useState } from 'preact/hooks'
import { NotesTab, type ProjectNoteSummary } from '../../src/NotesTab'
import type { Project } from '../../src/types'
import '../../src/deviceMode'
import '../../src/style.css'

const NOW = 1_770_000_000
const params = new URLSearchParams(location.search)
const single = params.get('notes') === 'one'
const scratchpadStartsEnabled = params.get('scratchpad') !== 'off'

const note = (index: number): ProjectNoteSummary => ({
  note_id: `note-${index}`,
  project_id: 'p1',
  project_name: 'Project One',
  // Long enough that a handful of them cannot fit a phone-width drawer.
  title: `Working note number ${index}`,
  created_at: NOW - 1000 * (20 - index),
  updated_at: NOW - index,
  bytes: 512,
  revision: `rev-${index}`,
  excerpt: 'note body text',
  origin_session_id: null,
})

const ITEMS = params.get('notes') === 'none' ? [] : single ? [note(1)] : Array.from({ length: 8 }, (_, index) => note(index + 1))

// Assigned before the first render, because the collection loads from an effect.
window.fetch = (async (input: RequestInfo | URL) => {
  const path = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
  const body = path.includes('/api/notes')
    ? { items: ITEMS }
    : { error: `unstubbed request: ${path}` }
  return new Response(JSON.stringify(body), {
    status: path.includes('/api/notes') ? 200 : 500,
    headers: { 'Content-Type': 'application/json' },
  })
}) as typeof fetch

const project = { id: 'p1', name: 'Project One' } as unknown as Project
const startsUnselected = params.get('selected') === 'none'

type NotesCall = { kind: 'open-note' | 'open-scratchpad' | 'remember'; args: unknown[] }
const calls: NotesCall[] = []
;(window as unknown as { __notesCalls: NotesCall[] }).__notesCalls = calls

function Harness(){
  const [scratchpadEnabled,setScratchpadEnabled]=useState(scratchpadStartsEnabled)
  const [selected,setSelected]=useState<string|null>(startsUnselected ? null : `note:${ITEMS[0].note_id}`)
  ;(globalThis as unknown as {__scratchpadEnabled?:boolean}).__scratchpadEnabled=scratchpadEnabled
  return <>
  <div class="utility-drawer" style="width:320px;height:440px;display:flex;flex-direction:column">
    <NotesTab
      project={project}
      allProjects={false}
      onAllProjects={() => {}}
      onOpenNote={(...args) => { calls.push({ kind: 'open-note', args }) }}
      onOpenScratchpad={(...args) => { calls.push({ kind: 'open-scratchpad', args }) }}
      onRememberNote={(projectId, resourceId, title) => {
        calls.push({ kind: 'remember', args: [projectId, resourceId, title ?? null] })
        setSelected(resourceId)
      }}
      scratchpadEnabled={scratchpadEnabled}
      onScratchpadEnabled={async enabled=>setScratchpadEnabled(enabled)}
      onDone={() => {}}
      selectedResourceId={selected}
      editor={<div class="notes-state">editor</div>}
      onPopSelected={() => {}}
    />
  </div>
  </>
}

render(
  <Harness/>,
  document.querySelector('#root')!,
)
