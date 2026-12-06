import { isComposingKey } from './inputComposition.ts'
import { rich, t } from './localization/index.ts'
import { touchInput } from './deviceMode'
import { useEffect, useRef, useState } from 'preact/hooks'
import { api } from './api'
import { captureUnavailableNote, type CaptureResult } from './previewCapture'
import { copyPreparedText } from './terminalClipboard'
import { isStaticPreview, previewLabel, type Preview } from './processFleet'
import { portConflictNotice } from './previewPortConflict'
import { rendererRecovery } from './rendererRecovery'
import {
  PREVIEW_LIVE_POLL_MS, PREVIEW_OPEN_PAGE_EVENT, PREVIEW_SANDBOX, newestAnnouncedAt, pendingAnnouncement,
  previewMountPath, previewPageChoices, previewPagePath, previewRoute, readPreviewLocation,
  revisionPaths, type PreviewLocation,
} from './previewLocation'

type Rect = { x: number; y: number; w: number; h: number }
type Clip = { x: number; y: number; width: number; height: number }

// Mirrors TerminalPane: coarse/small viewports get the manual copy overlay because
// clipboard writes across an async gap and over insecure (HTTP) contexts fail there.
const mobileClipboardFallback = () => touchInput()

export function PreviewPane({ preview, onClose }: { preview: Preview; onClose: () => void }) {
  const [refresh,setRefresh] = useState(0)
  const [viewport,setViewport] = useState(preview.viewport||'responsive')
  const [note,setNote] = useState('')
  const [busy,setBusy] = useState(false)
  const [selecting,setSelecting] = useState(false)
  const [rect,setRect] = useState<Rect|null>(null)
  const [prepared,setPrepared] = useState('')
  const [manual,setManual] = useState(false)
  const iframeRef = useRef<HTMLIFrameElement>(null)
  const overlayRef = useRef<HTMLDivElement>(null)
  const manualRef = useRef<HTMLTextAreaElement>(null)
  const dragStart = useRef<{x:number;y:number}|null>(null)
  const route = previewRoute(preview.id)
  const isStatic = isStaticPreview(preview)
  // A static preview's route root already serves its entry file. A loopback one's
  // root is the server's, so the pane opens at the page the user last followed a
  // link to - which is what stopped a printed `/page.html` opening as a listing.
  const entryPath = isStatic ? '' : (previewPagePath(preview.id, preview.entry || '') ?? '')
  // A new pane opens on the newest page named for the server - the page an agent's
  // reply announced, or a link the user opened since - so a Preview found by the
  // listener scan no longer opens at a root nobody asked for.
  const mountPath = isStatic ? '' : previewMountPath(preview.id, preview.pages, entryPath)
  // What the frame is mounted at, and what the page last reported it is showing.
  // They differ once the user navigates inside the preview; refresh and live reload
  // remount at the second so neither throws the reader back to the entry.
  const [srcPath,setSrcPath] = useState(mountPath)
  const shown = useRef<PreviewLocation>({ path: mountPath, resources: [] })
  const [shownPath,setShownPath] = useState(mountPath)
  // An announcement that arrives while the pane is showing something is offered,
  // never followed: the reader may be mid-way through another page.
  const [seenAnnouncedAt,setSeenAnnouncedAt] = useState(() => newestAnnouncedAt(preview.pages))
  const announcement = isStatic ? null : pendingAnnouncement(preview.id, preview.pages, seenAnnouncedAt, shownPath)
  const pageChoices = isStatic || !preview.pages?.length ? [] : previewPageChoices(preview.id, preview.pages, shownPath)
  const proxyUrl = route + srcPath
  const shownUrl = route + shownPath
  const fallbackWidth = viewport === 'mobile' ? 390 : viewport === 'tablet' ? 834 : 1280
  const label = previewLabel(preview)
  // Another process holding this port is the one fact that explains a preview
  // showing a page this session never served, so it is drawn above the frame.
  const conflict = isStatic ? null : portConflictNotice(preview.port_conflict)
  const [conflictOpen,setConflictOpen] = useState(false)
  // Static previews follow the served directory. Loopback ones follow by default
  // only when the server is a plain file server: a dev server with HMR reloads the
  // page itself, and a second reload from here would discard its state.
  const liveDefault = isStatic || !!preview.static_server
  const [live,setLiveState] = useState(liveDefault)
  // The default follows the server until the reader picks one: a registration can
  // learn it is a plain file server after the pane has mounted.
  const liveChosen = useRef(false)
  const setLive = (next: (value: boolean) => boolean) => { liveChosen.current = true; setLiveState(next) }
  useEffect(() => { if (!liveChosen.current) setLiveState(liveDefault) }, [liveDefault])
  const reloadShown = () => { setSrcPath(shown.current.path); setRefresh(value => value + 1) }
  const openPage = (path: string) => {
    shown.current = { path, resources: [] }
    setShownPath(path); setSrcPath(path); setRefresh(value => value + 1)
  }
  const openEntry = () => openPage(entryPath)
  // A link opened for a new page moves the pane there; a later identical click
  // arrives as the event, because an unchanged entry re-renders nothing.
  const openedEntry = useRef(entryPath)
  useEffect(() => {
    if (openedEntry.current === entryPath) return
    openedEntry.current = entryPath
    openEntry()
  }, [entryPath])
  useEffect(() => {
    const opened = (event: Event) => {
      if ((event as CustomEvent<{previewId?:string}>).detail?.previewId === preview.id) openEntry()
    }
    window.addEventListener(PREVIEW_OPEN_PAGE_EVENT, opened)
    return () => window.removeEventListener(PREVIEW_OPEN_PAGE_EVENT, opened)
  }, [preview.id, entryPath])
  useEffect(() => {
    const reported = (event: MessageEvent) => {
      if (!iframeRef.current || event.source !== iframeRef.current.contentWindow) return
      const location = readPreviewLocation(preview.id, event.data)
      if (!location) return
      shown.current = location
      setShownPath(location.path)
    }
    window.addEventListener('message', reported)
    return () => window.removeEventListener('message', reported)
  }, [preview.id])
  // After the desktop page crashed or hung, no Preview document is mounted until the
  // operator asks for this one (`rendererRecovery.ts`).
  const [paused,setPaused] = useState(() => rendererRecovery.previewPaused(preview.id))
  useEffect(() => {
    setPaused(rendererRecovery.previewPaused(preview.id))
    return rendererRecovery.subscribe(() => setPaused(rendererRecovery.previewPaused(preview.id)))
  }, [preview.id])

  const copyReference = async (text: string) => {
    if (await copyPreparedText(text, manualRef.current)) {
      setPrepared(''); setManual(false); setNote(t("PreviewPane.f146f23866"))
      return
    }
    setPrepared(text); setManual(mobileClipboardFallback()); setNote(t("PreviewPane.2b0016f07b"))
    requestAnimationFrame(() => { manualRef.current?.focus(); manualRef.current?.select() })
  }
  const retryCopy = async () => {
    if (!prepared) return
    if (await copyPreparedText(prepared, manualRef.current)) { setPrepared(''); setManual(false); setNote('Copied.'); return }
    setManual(true)
    requestAnimationFrame(() => { manualRef.current?.focus(); manualRef.current?.select() })
  }

  const capture = async (opts?: { clip: Clip; width: number; height: number }) => {
    const width = opts?.width ?? fallbackWidth
    setBusy(true); setNote(opts ? t("PreviewPane.822b92d564") : t("PreviewPane.b1c293dc57"))
    try {
      const result = await api<CaptureResult>('POST', `/api/previews/${encodeURIComponent(preview.id)}/capture`,
        { viewport, width, path: shown.current.path, ...(opts ? { height: opts.height, clip: opts.clip } : {}) })
      if (!result.available) { setNote(captureUnavailableNote(result)); return }
      if (result.error || !result.path) { setNote(result.error || t("PreviewPane.92547cf99b")); return }
      const scope = result.region ? t("PreviewPane.cf2346ae06") : 'current'
      await copyReference(t("PreviewPane.de47ae5023", { value1: scope, value2: isStatic?label:`${preview.host}:${preview.port}`, value3: width, value4: result.path }))
    } catch (err) { setNote(err instanceof Error ? err.message : String(err)) }
    finally { setBusy(false) }
  }

  // Region select. The iframe renders 1:1 (no CSS scale), so on-screen pixels map
  // straight to page coordinates. The sandbox blocks reading the preview's scroll,
  // so a region is captured from the top of the page — scroll the preview to the
  // top first if you're selecting something below the fold.
  // Coordinates are computed relative to the overlay's own box, so the drawn
  // rectangle always tracks the cursor no matter how the iframe is centered. The
  // clip is converted to iframe (page) pixels only at capture time.
  const startDrag = (e: PointerEvent) => {
    e.preventDefault(); e.stopPropagation()
    const ov = overlayRef.current?.getBoundingClientRect()
    if (!ov) return
    dragStart.current = { x: e.clientX - ov.left, y: e.clientY - ov.top }
    setRect({ x: dragStart.current.x, y: dragStart.current.y, w: 0, h: 0 })
    try { (e.currentTarget as HTMLElement).setPointerCapture(e.pointerId) } catch { /* ignore */ }
  }
  const moveDrag = (e: PointerEvent) => {
    if (!dragStart.current) return
    e.preventDefault(); e.stopPropagation()
    const ov = overlayRef.current?.getBoundingClientRect()
    if (!ov) return
    const cx = e.clientX - ov.left, cy = e.clientY - ov.top
    const sx = dragStart.current.x, sy = dragStart.current.y
    setRect({ x: Math.min(sx, cx), y: Math.min(sy, cy), w: Math.abs(cx - sx), h: Math.abs(cy - sy) })
  }
  const endDrag = (e: PointerEvent) => {
    e.preventDefault(); e.stopPropagation()
    const box = rect
    const ov = overlayRef.current?.getBoundingClientRect()
    const frame = iframeRef.current?.getBoundingClientRect()
    dragStart.current = null; setRect(null); setSelecting(false)
    if (!box || !ov || !frame || box.w < 4 || box.h < 4) { setNote(t("PreviewPane.f7e4ce827a")); return }
    // Overlay-relative display coords → iframe-relative page coords for the clip.
    const dx = frame.left - ov.left, dy = frame.top - ov.top
    void capture({
      clip: { x: Math.max(0, box.x - dx), y: Math.max(0, box.y - dy), width: box.w, height: box.h },
      width: Math.round(frame.width),
      height: Math.round(frame.height),
    })
  }
  const cancelSelect = () => { dragStart.current = null; setRect(null); setSelecting(false); setNote('') }

  useEffect(() => {
    if (!selecting) return
    const onKey = (e: KeyboardEvent) => {
      if (isComposingKey(e)) return
 if (e.key === 'Escape') { e.preventDefault(); cancelSelect() } }
    window.addEventListener('keydown', onKey, true)
    return () => window.removeEventListener('keydown', onKey, true)
  }, [selecting])

  // A static preview has no HMR and no server to push a reload, so the daemon's
  // own file watcher is the only thing that can tell it the document moved on.
  // Hold the lease only while `live` is on: an unwatched directory costs the
  // daemon nothing, and a page holding state is not worth blowing away on every
  // keystroke-save, which is why this is a toggle and not the behaviour.
  const watchRoot = preview.doc_root_relative ?? ''
  useEffect(() => {
    if (!isStatic || !live) return
    const leaseId = `preview-${preview.id}-${Math.random().toString(36).slice(2)}`
    const renew = () => void api('PUT', `/api/projects/${encodeURIComponent(preview.project_id)}/watch`,
      { watch_id: leaseId, paths: [watchRoot], worktree: preview.worktree || undefined }).catch(() => {})
    renew()
    const timer = window.setInterval(renew, 30000)
    return () => {
      clearInterval(timer)
      void api('DELETE', `/api/projects/${encodeURIComponent(preview.project_id)}/watch/${encodeURIComponent(leaseId)}`).catch(() => {})
    }
  }, [isStatic, live, preview.id, preview.project_id, preview.worktree, watchRoot])
  useEffect(() => {
    if (!isStatic || !live) return
    const changed = (event: Event) => {
      const detail = (event as CustomEvent<{projectId:string;paths:string[];worktree?:string}>).detail
      if (detail.projectId !== preview.project_id) return
      if ((detail.worktree || '') !== (preview.worktree || '')) return
      // The lease is on the served directory, but the watcher reports the whole
      // Project, so a change elsewhere in the repo must not reload this page.
      if (!detail.paths.some(path => watchRoot ? path === watchRoot || path.startsWith(`${watchRoot}/`) : true)) return
      reloadShown()
    }
    window.addEventListener('mux:project-files-changed', changed)
    return () => window.removeEventListener('mux:project-files-changed', changed)
  }, [isStatic, live, preview.project_id, preview.worktree, watchRoot])
  // A loopback server has no watcher mux can lease: the daemon does not know which
  // directory it serves. So a live pane asks the daemon, on a timer, for one
  // fingerprint over the page and the assets it loaded, and reloads when it moves.
  // The first answer for a set of paths is only a baseline - navigating changes
  // the set, and that is not an edit.
  useEffect(() => {
    if (isStatic || !live || paused) return
    let stopped = false
    let inFlight = false
    let baselineKey = ''
    let baseline = ''
    const check = async () => {
      if (stopped || inFlight || document.hidden) return
      const paths = revisionPaths(shown.current)
      const key = paths.join('\n')
      inFlight = true
      try {
        const result = await api<{revision:string;unreachable:number}>('POST',
          `/api/previews/${encodeURIComponent(preview.id)}/revision`, { paths })
        // A server mid-restart is not a change, and reloading into it blanks the page.
        if (stopped || result.unreachable) return
        if (key !== baselineKey) { baselineKey = key; baseline = result.revision; return }
        if (result.revision === baseline) return
        baseline = result.revision
        reloadShown()
      } catch {
        // The next tick asks again; a preview whose session ended stops being mounted.
      } finally { inFlight = false }
    }
    void check()
    const timer = window.setInterval(() => void check(), PREVIEW_LIVE_POLL_MS)
    return () => { stopped = true; clearInterval(timer) }
  }, [isStatic, live, paused, preview.id])

  return <section class={`preview-pane viewport-${viewport}${conflict?' has-port-conflict':''}`}>
    <header><div><span>{t("PreviewPane.1c6fe2a657")}</span><strong title={preview.url}>{label}</strong>{pageChoices.length > 0 && <select class="preview-pages" data-testid="preview-pages" aria-label={t("PreviewPane.c3082da7b5")} title={t("PreviewPane.c3082da7b5")} value={shownPath} onChange={event=>openPage(event.currentTarget.value)}>
      {pageChoices.map(page => <option key={page} value={page}>{`/${page}`}</option>)}
    </select>}<small>{preview.source}</small></div><nav><button onClick={()=>setViewport('mobile')}>{t("PreviewPane.d524c1a081")}</button><button onClick={()=>setViewport('tablet')}>{t("PreviewPane.5bed85bd69")}</button><button onClick={()=>setViewport('responsive')}>{t("PreviewPane.da4270e373")}</button><button onClick={reloadShown}>{t("PreviewPane.d6cc0a088c")}</button><button class={live?'active':''} aria-pressed={live} title={live ? (isStatic ? t("PreviewPane.3cd585265c") : t("PreviewPane.85a5717281")) : t("PreviewPane.3f716fbc09")} onClick={()=>setLive(value=>!value)}>{t("PreviewPane.247610f4de")}</button><button onClick={()=>void navigator.clipboard.writeText(new URL(shownUrl,location.href).toString())}>{t("PreviewPane.6f5a6034e7")}</button><button onClick={()=>window.open(shownUrl,'_blank','noopener,noreferrer')}>{t("PreviewPane.3c4623849a")}</button><button aria-label={t("PreviewPane.7d8ab36821")} onClick={onClose}>×</button></nav></header>
    {conflict && <div class={`preview-port-conflict ${conflict.severity}`} role="alert" data-testid="preview-port-conflict">
      <div class="preview-port-conflict-headline">
        <strong>{conflict.headline}</strong>
        <button type="button" aria-expanded={conflictOpen} onClick={()=>setConflictOpen(value=>!value)}>{conflictOpen ? t("PreviewPane.1f5bb9791a") : t("PreviewPane.41ffd8b76a")}</button>
      </div>
      {conflictOpen && <>
        <ul>{conflict.listeners.map(item => <li key={item.pid} class={item.answering?'answering':''}>
          <span class="preview-port-conflict-pid">{rich("PreviewPane.4a52d42108", { pid: item.pid })}</span>
          <code title={item.label}>{item.label}</code>
          <small>{item.detail}{item.answering ? t("PreviewPane.c98dabad70") : ''}</small>
          <button type="button" onClick={()=>void navigator.clipboard.writeText(String(item.pid))}>{t("PreviewPane.840f371664")}</button>
        </li>)}</ul>
        <small>{conflict.remedy}</small>
      </>}
    </div>}
    <div class="preview-frame">
      {paused ? <div class="preview-paused" role="status" data-testid="preview-paused">
            <strong>{t("PreviewPane.580511c353")}</strong>
            <span>{t("PreviewPane.39ce41bee0")}</span>
            <button type="button" onClick={()=>rendererRecovery.resume(preview.id)}>{t("PreviewPane.a66fb2d83b")}</button>
          </div> : <iframe ref={iframeRef} key={refresh} title={t("PreviewPane.9c5a75619b", { url: preview.url })} src={proxyUrl} sandbox={PREVIEW_SANDBOX} />}
      {selecting && <div ref={overlayRef} class="preview-select-overlay" onPointerDown={startDrag} onPointerMove={moveDrag} onPointerUp={endDrag}>
        {rect && <div class="preview-select-rect" style={`left:${rect.x}px;top:${rect.y}px;width:${rect.w}px;height:${rect.h}px;border:2px solid #00e5ff;background:rgba(0,229,255,.28);box-shadow:0 0 0 1px #000,0 0 8px #00e5ff`} />}
        <span class="preview-select-hint">{t("PreviewPane.edc8454bff")}</span>
      </div>}
      {announcement && !paused && <div class="preview-announced" role="status" data-testid="preview-announced">
        <span>{t("PreviewPane.0ac713a806", { page: `/${announcement.page}` })}</span>
        <button type="button" onClick={()=>{openPage(announcement.page);setSeenAnnouncedAt(announcement.at)}}>{t("PreviewPane.cf9b77061f")}</button>
        <button type="button" aria-label={t("PreviewPane.48845bff33")} onClick={()=>setSeenAnnouncedAt(announcement.at)}>×</button>
      </div>}
      {prepared && <div class="prepared-clipboard" role="status">
        <span>{t("PreviewPane.3ea1f836bb")}</span>
        <button onClick={()=>void retryCopy()}>{t("PreviewPane.e21f935f11")}</button>
        <button aria-label={t("PreviewPane.48845bff33")} onClick={()=>{setPrepared('');setManual(false)}}>×</button>
        <textarea ref={manualRef} class={manual?'manual':''} readOnly value={prepared} aria-label={t("PreviewPane.fd8a7d1fec")} onFocus={e=>e.currentTarget.select()} />
      </div>}
    </div>
    <footer class="preview-rail">
      <button class="rail-send" disabled={busy} onClick={()=>void capture()}>{t("PreviewPane.ca1bde183a")}</button>
      <button class={`rail-region ${selecting?'active':''}`} disabled={busy} onClick={()=>{ if(selecting){cancelSelect()}else{setSelecting(true);setNote(t("PreviewPane.1306b51f76"))} }}>{t("PreviewPane.96fb749caa")}</button>
      <small>{note || (isStatic ? t("PreviewPane.2ddabc7c2f", { value1: preview.doc_root_relative||t("PreviewPane.3a8b8cd881") }) : t("PreviewPane.5a8873731b"))}</small>
    </footer>
  </section>
}
