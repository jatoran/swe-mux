import { isComposingKey } from './inputComposition.ts'
import { t } from './localization/index.ts'
import type { JSX } from 'preact'
import { useEffect, useRef } from 'preact/hooks'
import { AgentContextTab } from './AgentContextTab'
import { AgentConfigTab, AgentToolsTab } from './AgentEnvironmentTab'
import { ActionsTab } from './ActionsTab'
import { NotesTab } from './NotesTab'
import { QueuePane } from './QueuePane'
import { TranscriptTab } from './TranscriptTab'
import { ScanTimelineTab } from './ScanTimelineTab'
import { FindingsPane } from './FindingsPane'
import { LazyChangeMap } from './LazyChangeMap'
import { GitTab, type GitView } from './GitTab'
import { ProjectResource, type FileOpenIntent } from './ProjectResource'
import { DrawerFilesRail } from './DrawerFilesRail'
import type { DrawerFileState } from './drawerFiles'
import { NotificationsTab, type NotificationData } from './Notifications'
import { drawerTab, drawerTabBadge, type DrawerTabId } from './drawerTabs'
import {
  drawerTabs, setDrawerSplitRatio,
  type DrawerLayout, type DrawerNode, type DrawerProjectPresentation, type DrawerStack,
} from './drawerLayout'
import {
  availableDrawerSegments, drawerSectionTarget, hasDrawerSegments,
  hasSharedSegmentBody, resolveDrawerSegment, type DrawerSegmentContext,
} from './drawerSegments'
import { helpTopicForDrawer } from './helpTopics'
import { DrawerSegmentControl } from './DrawerSegmentControl'
import { revealSetting } from './settingReveal'
import { drawerTabVisible, visibleDrawerTabs } from './drawerVisibility'
import { ProcessesTab } from './ProcessesTab'
import { ScheduleTab } from './ScheduleTab'
import type { ScheduleDraft } from './schedules'
import type { Preview, ProjectScope } from './processFleet'
import { parseNoteResourceId } from './layout'
import type { NotePlacement } from './NotesTab'
import { DRAWER_TAB_ICONS } from './railIcons'
import { OverflowRail } from './RailScroller'
import type { SendToAgentRequest, SendToAgentResult, SendToAgentTarget } from './SendToAgentPicker'
import type { LaunchProfile, Project, ProjectBackend, Session } from './types'
import { hasHarnessTranscript, isAgentBackend } from './harnessRegistry'
import { sessionDisplayName } from './sessionNames'

// Host for the right-edge utility drawer. Two renderings, one component:
//
//  * mobile  — an overlay drawer with a scrim, mirroring the navigation sidebar it
//              is mutually exclusive with.
//  * desktop — an in-flow column of the workspace grid (the caller places it), so
//              the pane tree shrinks instead of being covered. Covering a terminal
//              you opened the drawer to work with is exactly backwards.
//
// The tab strip is inside the drawer on both. On desktop the icon rail outside it
// (rendered by App) is what the *closed* drawer looks like, mirroring the collapsed
// navigation sidebar on the left: it makes these surfaces discoverable without a menu or a
// chord, and it hands its column back to the drawer on open rather than repeating the tab
// strip beside it.
//
// Clicking an already-selected tab collapses the drawer. Escape, the mobile scrim, the
// mobile back stack, gestures, commands, and the tab context menu expose the same action
// without spending a permanent control in every pane heading.

const CONTENT_FIRST_TABS: readonly DrawerTabId[] = ['notes', 'files', 'actions', 'git', 'activity', 'agent']

type Props = {
  layout: DrawerLayout
  presentation: DrawerProjectPresentation
  /** Momentary rail-opened tab. Actions taken there close the drawer on either device. */
  transientTab?: DrawerTabId
  /** Select a tab. A direct click on the pane's already-selected tab asks the
   *  caller to collapse the entire drawer; focus and keyboard navigation do not. */
  onTab: (tab: DrawerTabId, collapseIfSelected?: boolean) => void
  /** Select a segment of a tab. Persisted per Project beside the tab selection itself. */
  onSegment: (tab: DrawerTabId, segment: string) => void
  /** Open help on one topic. Headered panes offer it inline; every tab with a topic also
   *  exposes it through the tab context menu owned by App. */
  onHelp: (topic: string) => void
  /** One-shot request to scroll a *section* into view and flash it, from a palette entry,
   *  a voice phrase, or an Action button that names one. Sections are co-visible regions
   *  rather than modes, so arriving at one is a scroll, not a selection. */
  sectionReveal?: { tab: DrawerTabId; section: string; token: number }
  onLayout: (layout: DrawerLayout) => void
  onClose: () => void
  mobile: boolean
  tabDisplay: 'icon' | 'title'
  /** Focused session, for the session-scoped tabs. */
  session: Session | null
  project?: Project
  backend?: ProjectBackend
  notifications: NotificationData
  /** Re-read the inbox after a dismiss/restore, which writes read state server-side. */
  onNotificationsChanged: () => void
  unread: number
  onInsert: (text: string) => 'terminal' | 'editor' | 'none'
  /** Prompt inserts are terminals-only: a template dropped into the note or file the
   *  user last touched edits that document instead of filling a composer. */
  onInsertPrompt: (text: string) => 'terminal' | 'editor' | 'none'
  /** Prompt targets: every session (filtered to this Project's live agents there) and
   *  the same delivery path the send-to-agent dialog uses. */
  sessions: Session[]
  onSendPrompt: (target: SendToAgentTarget, text: string) => Promise<SendToAgentResult>
  onOpenSession: (sessionId: string) => void
  /** Open one conversation in the History overlay, for a session that has ended. */
  onOpenHistoryEntry: (historyId: string) => void
  onOpenSettings: (section: string) => void
  onManagePrompts: () => void
  /** Files: open a Project-relative path as a pane tab. Used by every surface *other* than the
   *  Files tab itself, which opens into its own rail (`onOpenDrawerFile`). */
  onOpenFile: (path: string) => void
  /** Files: this Project's open file tabs and which of them is showing. Device-local, because
   *  the drawer holding a file also claims it from its pane, and the layout is shared across
   *  devices (`drawerFiles.ts`). */
  drawerFiles: DrawerFileState
  /** Files: paths with edits that are not on disk, so the rail can mark them and guard their
   *  close. Recomputed from the module-level draft cache on `mux:file-draft-changed`. */
  unsavedFiles: ReadonlySet<string>
  /** Files: show a file in this panel, opening a tab for it if it has none. */
  onOpenDrawerFile: (path: string) => void
  onCloseDrawerFile: (path: string) => void
  onCloseOtherDrawerFiles: (path: string) => void
  /** Files: stop showing a file and draw the index (Explorer or Recent) again, without
   *  closing anything. */
  onShowFilesIndex: () => void
  /** Files: hand a file back to a workspace pane and close its drawer tab. One live editor per
   *  file per browser, exactly as for a note. */
  onPopDrawerFileToPane: (path: string) => void
  /** Serves an HTML document in the active Project as a Preview leaf. `worktree` is the
   *  exact checkout it came from; the drawer's own file surfaces are all Project-root
   *  scoped, so it is the Git tab's worktree rows that will supply one. */
  onPreviewFile: (path: string, worktree?: string) => void
  /** Git: open a file from an exact repository worktree as a durable pane tab. */
  onOpenWorktreeFile: (worktree: string, path: string) => void
  onProjectUpdated: (project: Project) => void
  /** Files: open the send-to-agent dialog with a tree file's contents. */
  onSendToAgent?: (request: SendToAgentRequest) => void
  /** Files: desktop-only drag of a file row onto a pane. Omitted on mobile, where
   *  the drawer is an overlay and there is no visible pane to drop onto. */
  onFileDragStart?: (path: string, event: JSX.TargetedPointerEvent<HTMLElement>) => void
  /** Notes: the listing's Project/all-Projects scope, owned by the caller so the
   *  `notes.browse` and `notes.browseProject` commands can each pick one. */
  notesAllProjects: boolean
  onNotesAllProjects: (value: boolean) => void
  onOpenNote: (projectId: string, noteId: string, title: string, place: NotePlacement) => void
  onOpenScratchpad: (place: NotePlacement) => void
  /** Record a Project's drawer note without opening or selecting anything (`NotesTab`). */
  onRememberNote: (projectId: string, resourceId: string, title?: string) => void
  scratchpadEnabled: boolean
  onScratchpadEnabled: (enabled: boolean) => Promise<void>
  /** Processes: its Project scope, owned by the caller so it survives a tab switch and a
   *  Project change. The tab subscribes to the shared full-snapshot feed itself — trees and
   *  evidence are not in the reduced sample the sidebar rail polls. */
  projects: Project[]
  processScope: ProjectScope
  onProcessScope: (scope: ProjectScope) => void
  /** Schedule: its own Project/all-Projects scope, owned by the caller like the
   *  Processes one so it survives a tab switch and a Project change. */
  scheduleScope: ProjectScope
  onScheduleScope: (scope: ProjectScope | null) => void
  /** Schedule: a resume seeded from a History row or a pane, opened straight into the
   *  editor. Owned by the caller because the seed is created where the conversation is
   *  (History, the session menu), not in the drawer. */
  scheduleSeed: ScheduleDraft | null
  onScheduleSeedConsumed: () => void
  /** Schedule: the launch profiles the editor offers, where a model flag lives. */
  profiles: LaunchProfile[]
  /** A loopback server the Processes tab registered as a preview tab beside its session. */
  onPreviewAttached: (preview: Preview, project: Project) => void
  /** Escape hatch to the modal inspector, prefiltered to the tab's current scope. */
  onOpenInspector: (projectId: string | null) => void
  /** Scan timeline's Project permission, context, and auto-arm all live there. */
  onOpenProjectSettings: (projectId: string) => void
  /** Insight → Findings footer: open the full Automation dashboard. */
  onOpenAutomationDashboard: () => void
  /** Notes: the note selected for this Project's persistent sub-tab rail. A note has
   *  one live editor per browser (see `drawerNotes.ts`), so this is also what tells the
   *  matching pane leaf to stand down. */
  drawerNoteId: string | null
  /** One-shot voice-navigation request to make the selected note the insertion target. */
  noteTargetClaimToken?: number
  onNoteTargetClaimed: (token: number) => void
  /** Give it back and put it in a pane, focused. */
  onPopDrawerNoteToTab: (resourceId: string) => void
  onTabDragStart: (event: JSX.TargetedPointerEvent<HTMLElement>, id: DrawerTabId) => void
  /** Mobile only: hold-then-drag reorder of the flattened projection rail. Runs alongside
   *  the projection's long-press menu — a still hold opens the menu, a drag reorders. */
  onProjectionTabReorder?: (event: JSX.TargetedPointerEvent<HTMLElement>, id: DrawerTabId) => void
  /** Tabs the user has put away. Global and device-local, like the arrangement itself. */
  hiddenTabs: readonly DrawerTabId[]
  /** Open the drawer-tab display / visibility menu. The tab it was opened from, when it
   *  was opened from one, is what the menu's `Hide …` row acts on. */
  onTabDisplayMenu: (x: number, y: number, tab?: DrawerTabId) => void
  /** True while a tab is being dragged, so the strip can suppress its own click. */
  draggingTab: DrawerTabId | null
  /** Template handed off by an Action rail button that needs its fields filled. */
  promptPreselect?: { key: string }
  /** Queue: deliberate-open counter used to focus the composer. */
  queueOpenToken?: number
  /** Queue: pop the focused target's queue out into a workspace tab. */
  onQueueOpenAsTab: (sessionId: string) => void
  /** Change Map: pop the focused session's map out into a workspace tab. A graph
   *  wants width, and the drawer column is the narrowest surface in the app. */
  onChangeMapOpenAsTab: (sessionId: string) => void
  /** Queue: open the fleet-wide review overlay, the watch-here/act-there counterpart to
   *  this session-scoped tab. */
  onOpenFleetQueue: () => void
  /** Queue: pending items across every target. Fleet-wide rather than per-session on
   *  purpose — it answers "is anything waiting anywhere", which is the question you have
   *  while looking at some other session, and it labels the way to go find out. */
  queuePending: number
  /** Queue: pending items for the focused session alone - the count the tab's rail badge
   *  draws, because that is the queue the tab opens onto. Zero, or no focused session,
   *  draws no badge (`drawerTabBadge`). */
  queueDepth: number
  /** Schedule: the active Project's active schedules - armed, waiting on a decision, or
   *  stopped on a failure - for the tab's rail badge. Zero draws no badge. */
  scheduleCount: number
  /** `tts_enabled`. The Transcript tab draws its per-message read-aloud markers only
   *  while it is on: a per-item surface repeated once per reply carries no gate of its
   *  own, and the one gate for the master switch lives in the voice panel's `tts` tab
   *  (`design/features/setting-links.md`). */
  readAloud?: boolean
  announcement: string
  /** Desktop only: pointer-drag handle for the column width. Typed as the plain
   *  DOM event so this module needs no `JSX` import for it (which would shadow the
   *  global namespace the intrinsic elements below resolve through). */
  onResize?: (event: PointerEvent) => void
  width: number
  minimumWidth: number
  maximumWidth: number
  defaultWidth: number
  onWidth: (width: number) => void
}

export function UtilityDrawer(props: Props) {
  const { layout, presentation, onTab, onClose, mobile, session, project } = props
  const tabLongPressRef = useRef<{
    pointerId: number
    timer: number
    cleanup: () => void
  } | null>(null)
  const suppressTabClickUntilRef = useRef(0)

  const cancelTabLongPress = (pointerId?: number) => {
    const state = tabLongPressRef.current
    if (!state || (pointerId !== undefined && state.pointerId !== pointerId)) return
    window.clearTimeout(state.timer)
    state.cleanup()
    tabLongPressRef.current = null
  }

  useEffect(() => () => cancelTabLongPress(), [])

  const beginTabLongPress = (event: JSX.TargetedPointerEvent<HTMLElement>, id: DrawerTabId) => {
    if (!mobile || event.pointerType !== 'touch' || !event.isPrimary) return
    cancelTabLongPress()
    const { pointerId, clientX: x, clientY: y } = event
    const move = (moveEvent: PointerEvent) => {
      if (moveEvent.pointerId !== pointerId) return
      if (Math.hypot(moveEvent.clientX - x, moveEvent.clientY - y) > 8) cancelTabLongPress(pointerId)
    }
    const finish = (finishEvent: PointerEvent) => cancelTabLongPress(finishEvent.pointerId)
    const cleanup = () => {
      window.removeEventListener('pointermove', move)
      window.removeEventListener('pointerup', finish)
      window.removeEventListener('pointercancel', finish)
    }
    window.addEventListener('pointermove', move)
    window.addEventListener('pointerup', finish)
    window.addEventListener('pointercancel', finish)
    const state = { pointerId, cleanup, timer: 0 }
    state.timer = window.setTimeout(() => {
      if (tabLongPressRef.current !== state) return
      suppressTabClickUntilRef.current = performance.now() + 700
      navigator.vibrate?.(20)
      props.onTabDisplayMenu(x, y, id)
    }, 550)
    tabLongPressRef.current = state
  }
  const focusedTab = presentation.focused_tab
  const stackOrder = drawerTabs(layout)
  const mobileStack: DrawerStack = { type: 'stack', id: 'mobile-projection', tabs: stackOrder }
  // Structural availability and the user's hidden set, resolved together in
  // `drawerVisibility.ts` so the launcher rail outside this component answers the same
  // question the same way. A hidden tab reached by name is peeked, not unhidden.
  const visibility = {
    hidden: props.hiddenTabs,
    hasTranscript: hasHarnessTranscript(session?.backend),
    peek: props.transientTab ?? null,
  }
  const tabAvailable = (id: DrawerTabId) => drawerTabVisible(id, visibility)
  // Acting closes the drawer on mobile (it covers the surface just acted on) and
  // leaves it open on desktop, where the column sits beside that surface and a
  // second insert (or a second file) is the common next action.
  const onDone = () => { if (mobile || props.transientTab) onClose() }

  const noteIdentity = props.drawerNoteId ? parseNoteResourceId(props.drawerNoteId) : null
  // `file` is a legal parse but never a drawer note: files are the Files tab's business, and
  // the claim is only ever written from the Notes index.
  const drawerNote = props.drawerNoteId && project && noteIdentity && noteIdentity.kind !== 'file' && noteIdentity.kind !== 'worktree-file'
    ? { resourceId: props.drawerNoteId, identity: noteIdentity }
    : null
  // Where the last Clipboard insert landed. `ClipboardTab` reports its own outcome to
  // `onInsert` and then calls `onDone` with nothing, so the two are joined here rather than by
  // widening that contract for one caller.
  const lastInsert = useRef<'terminal' | 'editor' | 'none'>('none')
  const insertText = (text: string) => {
    const target = props.onInsert(text)
    lastInsert.current = target
    return target
  }
  /**
   * On mobile, inserting normally closes the drawer: it covers the terminal the text was for.
   * When the text went into the note *this panel is hosting*, closing would hide the very
   * result that was asked for, so the panel stays and returns to the note. Desktop is
   * unchanged — the column sits beside the workspace, and a second insert is the common next
   * action, so nothing should move.
   */
  const onInsertDone = () => {
    if (!mobile) return
    if (drawerNote && lastInsert.current === 'editor') { onTab('notes'); return }
    onDone()
  }

  /**
   * The one body kept mounted across tab switches, and the only one that needs to be.
   *
   * Two things break if this unmounts. Cursor position and undo history die on every switch,
   * which makes the panel unusable for writing. Worse, `insertTarget` refuses a detached
   * editor handle (`isConnected`), so switching to Clipboard to paste *into this note* would
   * route the paste to a terminal instead — silently, and into an agent's prompt. That is the
   * exact failure the "Notes is an index, not an editor" rule used to avoid by not hosting an
   * editor at all; keeping it mounted is what makes hosting one safe.
   *
   * `hidden` rather than conditional rendering for the same reason, and the CSS backs it up
   * (`.drawer-note-host[hidden]` must stay `display:none` even though the class sets a flex
   * layout, since a class rule would otherwise beat the UA default).
   */
  const renderNoteHost = (visible: boolean) => <div class="drawer-note-host" hidden={!visible}>
      <NotesTab
        project={project}
        allProjects={props.notesAllProjects}
        onAllProjects={props.onNotesAllProjects}
        onOpenNote={props.onOpenNote}
        onOpenScratchpad={props.onOpenScratchpad}
        onRememberNote={props.onRememberNote}
        scratchpadEnabled={props.scratchpadEnabled}
        onScratchpadEnabled={props.onScratchpadEnabled}
        onDone={onDone}
        selectedResourceId={props.drawerNoteId}
        onPopSelected={() => {
          if (!drawerNote) return
          props.onPopDrawerNoteToTab(drawerNote.resourceId)
          onClose()
        }}
        editor={drawerNote && project
          ? <ProjectResource
            key={`drawer-note:${project.id}:${drawerNote.resourceId}`}
            project={project}
            resource={drawerNote.identity}
            onOpenFile={path => { props.onOpenFile(path); onDone() }}
            onSendToAgent={props.onSendToAgent}
            onPreviewFile={path => props.onPreviewFile(path)}
            claimInsertTargetToken={props.noteTargetClaimToken}
            onInsertTargetClaimed={props.onNoteTargetClaimed}
          />
          : null}
      />
    </div>

  const activeDrawerFile = props.drawerFiles.active

  /**
   * The Files tab's body, kept mounted for the reasons the Notes host is kept mounted.
   *
   * A file opened here is edited, and a markdown one is edited in Continuity through the same
   * autosave queue a note uses. So the two failures `renderNoteHost` documents apply verbatim:
   * unmounting on a tab switch throws away cursor and undo history, and `insertTarget` refuses
   * a detached editor handle, which would silently route a paste meant for this file into a
   * terminal - into an agent's prompt. Keeping it mounted is what makes hosting an editor here
   * safe, and it is why the browser's search query, scroll position, and expanded folders also
   * survive a visit to Actions and back.
   *
   * The browser and the showing file are two bodies rather than one switched body, so opening a
   * file does not tear down the tree you found it in. Only the *showing* file is mounted: the
   * other rail chips are entries and nothing more, which is what keeps a set of open files from
   * becoming a set of live editors racing for one save queue.
   */
  // One body per tab *and segment*. A flat dispatch rather than the nested ternary this
  // grew out of: several branches deep, every added surface used to reindent the ones below
  // it. `segment` is null for a tab with no segments, and otherwise already resolved to
  // something available for the focused session (`resolveDrawerSegment`).
  const renderBody = (tab: DrawerTabId, segment: string | null) => {
    switch (tab) {
      case 'actions':
        return <ActionsTab
          session={session}
          project={project}
          backend={props.backend}
          onDone={onDone}
          onInsert={props.onInsertPrompt}
          onManage={props.onManagePrompts}
          preselect={props.promptPreselect}
          sessions={props.sessions}
          onSend={props.onSendPrompt}
          // Clipboard is a section here rather than the tab it used to be. It keeps its own
          // insert path — `insertText` records where the text landed so `onInsertDone` can
          // keep the panel open when it went into the note this drawer is hosting — because
          // that is a different question from a prompt template's insert.
          onClipboardInsert={insertText}
          onClipboardDone={onInsertDone}
          onOpenSettings={props.onOpenSettings}
          reveal={props.sectionReveal?.tab === 'actions' ? props.sectionReveal : undefined}
        />
      case 'queue':
        // Follows the focused session, like every other session-scoped tab.
        return <QueuePane
          sessionId={session?.id || ''}
          sessions={props.sessions}
          onSelectSession={sessionId => { props.onOpenSession(sessionId); onDone() }}
          onOpenAsTab={sessionId => { props.onQueueOpenAsTab(sessionId); onDone() }}
          onOpenFleetQueue={() => { props.onOpenFleetQueue(); onDone() }}
          fleetPending={props.queuePending}
          openRequestToken={props.queueOpenToken}
        />
      case 'transcript':
        // No `onDone`. Every other session-scoped tab closes the mobile drawer once
        // it has acted, because it acted on the terminal underneath; this one is
        // read there, and closing it after each copy would end the reading.
        return <TranscriptTab session={session} readAloud={props.readAloud} />
      case 'activity':
        // Three readings of one run. None takes `onDone`: like Transcript, these are read
        // beside the terminal rather than acted on, and popping the drawer shut after each
        // click would end the reading they exist for.
        if (segment === 'timeline') {
          return <ScanTimelineTab session={session} onOpenProjectSettings={props.onOpenProjectSettings} />
        }
        if (segment === 'changes') {
          return <LazyChangeMap
            session={session}
            project={project}
            // The pop-out survived the merge, and matters more now: a force-directed graph
            // wants more width than a 380px column, and this is the way out of it.
            onPopOut={session ? () => props.onChangeMapOpenAsTab(session.id) : undefined}
            // `onOpenFile` closes the drawer on mobile on purpose: opening a file *is*
            // acting on something other than the terminal underneath, so the drawer gets
            // out of the way and shows the pane it just opened.
            onOpenFile={(path, worktree) => {
              if (worktree) props.onOpenWorktreeFile(worktree, path)
              else props.onOpenFile(path)
              onDone()
            }}
          />
        }
        return <FindingsPane session={session} project={project} onOpenAutomationDashboard={props.onOpenAutomationDashboard} />
      case 'agent':
        // Config and Tools read a live harness inventory; Instructions reads files on disk.
        // That is why `drawerSegments.ts` gates the first two on an agent session and not
        // the third — a shell session focused here still reaches its Project's instruction
        // files, which is what the separate Context tab used to be for.
        if (segment === 'config') return <AgentConfigTab session={session} />
        if (segment === 'tools') return <AgentToolsTab session={session} />
        return <AgentContextTab project={project} session={session} />
      case 'files':
        // Rendered outside this switch, like Notes and for the same reason: the tab hosts
        // editors now, and an editor that unmounts on a tab switch loses its cursor and its
        // claim on the insertion target. See `renderFilesHost`.
        return null
      case 'notes':
        // The persistent Notes workspace is rendered outside this switch so its editor,
        // cursor, and undo history survive visits to other utility tabs.
        return null
      case 'git':
        return <GitTab view={(segment || 'map') as GitView} onView={view => props.onSegment('git', view)} project={project} sessions={props.sessions} onOpenFile={props.onOpenFile} onOpenWorktreeFile={props.onOpenWorktreeFile} onSendToAgent={props.onSendToAgent} onProjectUpdated={props.onProjectUpdated} onOpenSession={sessionId=>{props.onOpenSession(sessionId);onDone()}} onOpenHistory={props.onOpenHistoryEntry} />
      case 'processes':
        return <ProcessesTab
          sessions={props.sessions}
          projects={props.projects}
          projectId={project?.id || ''}
          focusedSessionId={session?.id || null}
          scope={props.processScope}
          onScope={props.onProcessScope}
          onSelectSession={props.onOpenSession}
          onAttached={props.onPreviewAttached}
          onOpenInspector={props.onOpenInspector}
          onDone={onDone}
        />
      case 'schedule':
        return <ScheduleTab
          project={project}
          projects={props.projects}
          profiles={props.profiles}
          scope={props.scheduleScope}
          onScope={props.onScheduleScope}
          seed={props.scheduleSeed}
          onSeedConsumed={props.onScheduleSeedConsumed}
          onOpenSession={props.onOpenSession}
          // A blocked schedule's way out is a `SettingLink`, which routes itself and closes
          // this drawer on mobile like every other settings navigation.
          // `onDone` on purpose: revealing the session a schedule started is acting on
          // something other than the terminal underneath, so on mobile the drawer gets out
          // of the way.
          onDone={onDone}
        />
      case 'notifications':
        return <NotificationsTab data={props.notifications} onOpenSession={props.onOpenSession} onChanged={props.onNotificationsChanged} project={project} />
    }
  }
  // What a segment's `available` predicate is answered against. Booleans rather than the
  // session itself, so `drawerSegments.ts` stays JSX-free and unit-testable.
  const segmentContext: DrawerSegmentContext = {
    hasTranscript: visibility.hasTranscript,
    isAgentSession: isAgentBackend(session?.backend),
  }
  const segmentFor = (tab: DrawerTabId): string | null =>
    resolveDrawerSegment(tab, presentation.selected_segments[tab], segmentContext)

  /**
   * Which segment bodies have ever been on screen, per pane.
   *
   * A `keepMounted` segment is mounted lazily and then never unmounted: mounting all of
   * them up front would run Change Map's layout worker for a reader who never opened it,
   * and unmounting on every switch would re-run the force simulation on every return —
   * which is the cost the standalone tab did not have and the merge must not introduce.
   *
   * A ref rather than state because it only ever grows and never needs to *cause* a
   * render: a segment enters the set in the same pass that first renders it.
   */
  const mountedSegments = useRef(new Set<string>())

  /**
   * Whether the Files tab has ever been on screen in this drawer.
   *
   * Same idea as `mountedSegments` and for the same cost: the host below is kept mounted, so
   * without this the file browser would fetch a directory listing - and, on the Recent reading,
   * a Git status and log - every time the drawer opened on some other tab, for a surface nobody
   * had asked for. A ref rather than state because it only ever grows and never needs to
   * *cause* a render: the tab enters the set in the same pass that first shows it.
   */
  const filesVisited = useRef(false)

  /**
   * The Files tab's body, kept mounted for the reasons the Notes host is kept mounted.
   *
   * A file opened here is edited, and a markdown one is edited in Continuity through the same
   * autosave queue a note uses. So the two failures `renderNoteHost` documents apply verbatim:
   * unmounting on a tab switch throws away cursor and undo history, and `insertTarget` refuses
   * a detached editor handle, which would silently route a paste meant for this file into a
   * terminal - into an agent's prompt. Keeping it mounted is what makes hosting an editor here
   * safe, and it is why the browser's search query, scroll position, and expanded folders also
   * survive a visit to Actions and back.
   *
   * The browser and the showing file are two bodies rather than one switched body, so opening a
   * file does not tear down the tree you found it in. Only the *showing* file is mounted: the
   * other rail chips are entries and nothing more, which is what keeps a set of open files from
   * becoming a set of live editors racing for one save queue.
   */
  const renderFilesHost = (visible: boolean) => {
    if (visible) filesVisited.current = true
    const openFileHere = (path: string, intent?: FileOpenIntent) => {
      if (intent === 'pane') { props.onPopDrawerFileToPane(path); return }
      props.onOpenDrawerFile(path)
    }
    return <div class="drawer-files-host" hidden={!visible}>
      {project ? <>
          <div class="drawer-files-browser" hidden={!!activeDrawerFile}>
            {filesVisited.current && <ProjectResource
              key={`drawer-files:${project.id}`}
              project={project}
              resource={{ kind: 'files', id: project.id }}
              filesView={segmentFor('files') === 'recent' ? 'recent' : 'explorer'}
              // No `onDone`. Opening a file used to close the drawer and cover the terminal
              // with a new pane tab; it now lands in the rail above and the panel stays exactly
              // where it was. `pane` is the explicit ask, and that one still gets out of the way.
              onOpenFile={openFileHere}
              onFileDragStart={props.onFileDragStart}
              onSendToAgent={props.onSendToAgent}
              onPreviewFile={path => { props.onPreviewFile(path); onDone() }}
            />}
          </div>
          {activeDrawerFile && <ProjectResource
            key={`drawer-file:${project.id}:${activeDrawerFile}`}
            project={project}
            resource={{ kind: 'file', id: activeDrawerFile }}
            onOpenFile={openFileHere}
            onSendToAgent={props.onSendToAgent}
            onPreviewFile={path => { props.onPreviewFile(path); onDone() }}
          />}
        </> : <p class="drawer-empty">{t("UtilityDrawer.ca0b5326d2")}</p>}
    </div>
  }

  /**
   * Arriving at a *section*.
   *
   * Sections are co-visible, so a palette entry or voice phrase that names one cannot
   * "select" it — it has to scroll to it and say so. `settingReveal.ts` already does
   * exactly that job for Settings, including the two things a bare `scrollIntoView` gets
   * wrong here: the target is routinely not in the DOM yet (Actions expands the section in
   * response to the same token), and a target inside a subtree with no layout box cannot be
   * scrolled to. So this reuses it rather than growing a second mechanism; only the
   * namespace differs (`drawerSectionTarget`).
   */
  const drawerRoot = useRef<HTMLElement>(null)
  const revealToken = props.sectionReveal?.token
  useEffect(() => {
    const request = props.sectionReveal
    const container = drawerRoot.current
    if (!request || !container) return
    return revealSetting(container, drawerSectionTarget(request.tab, request.section))
  }, [revealToken])

  /**
   * One pane body, with its segments.
   *
   * The active segment always renders. An inactive one renders only if it is
   * `keepMounted` *and* has been visited, and then behind `hidden` rather than a class, so
   * a stylesheet rule can never accidentally reveal a stale body (the same rule the Notes
   * host follows for the same reason).
   */
  const renderSegmentedBody = (stackId: string, tab: DrawerTabId, active: string | null) => {
    if (!hasDrawerSegments(tab)) return renderBody(tab, null)
    // One body for every segment, switching on the active one, for a tab whose segments
    // are readings of a single component rather than separate panes
    // (`hasSharedSegmentBody`). No `hidden` wrapper and no mounted-set bookkeeping: there
    // is only ever one body, and it is the one on screen.
    if (hasSharedSegmentBody(tab)) return renderBody(tab, active)
    const segments = availableDrawerSegments(tab, segmentContext)
    return segments.map(segment => {
      const on = segment.id === active
      const key = `${stackId}:${tab}:${segment.id}`
      if (on) mountedSegments.current.add(key)
      else if (!segment.keepMounted || !mountedSegments.current.has(key)) return null
      return <div key={segment.id} class={`drawer-segment-body drawer-segment-${segment.id}`} hidden={!on}>
        {renderBody(tab, segment.id)}
      </div>
    })
  }

  const scopeContext = (tab: DrawerTabId) => {
    const scope = drawerTab(tab).scope
    // The display name, not the raw one: this heading names the same session the sidebar
    // and the tab strip name, and a drawer that still said `claude-0e7d93` after a title
    // arrived read as a different session than the pane it describes.
    if (scope === 'session') return session ? t('drawer.sessionContext', { name: sessionDisplayName(session) }) : t("UtilityDrawer.e49ed53065")
    // The Project's bare name, with no `Project:` in front of it (operator decision
    // 2026-08-22). The word cost eight characters of the heading row on every
    // Project-scoped tab, and on a phone that is what pushed Git's three subtabs into
    // ellipses. It also said nothing: the sidebar, the toolbar title, and this tab's own
    // scope dot already establish that a Project is what is being named here, and the
    // session line beside it is the only other thing this slot can say - so the two are
    // told apart by the one prefix that is still doing work.
    if (scope === 'project') return project ? project.name : t("UtilityDrawer.621f16cd4f")
    return 'Application-wide'
  }

  const tabDomId = (stackId: string, tab: DrawerTabId) => `drawer-tab-${stackId}-${tab}`
  const panelDomId = (stackId: string) => `drawer-panel-${stackId}`

  const renderTabMark = (id: DrawerTabId) => {
    const item = drawerTab(id)
    if (props.tabDisplay === 'title') return <span class="drawer-tab-title">{item.label}</span>
    const Icon = DRAWER_TAB_ICONS[id]
    return <Icon />
  }

  const focusTabButton = (stackId: string, tab: DrawerTabId) => {
    queueMicrotask(() => document.getElementById(tabDomId(stackId, tab))?.focus())
  }

  const renderRail = (stack: DrawerStack, selected: DrawerTabId, projection = false) => <OverflowRail
    className="drawer-tabs"
    wrapperClassName={`drawer-tabs-rail drawer-pane-rail ${props.tabDisplay === 'title' ? 'title-mode' : 'icon-mode'}`}
    activeKey={selected}
    focusKey={focusedTab === selected ? selected : undefined}
    touchDrag={projection}
    touchDragGain={2.5}
    stripProps={{
      'data-drawer-stack-id':stack.id,
      role:'tablist',
      'aria-label':projection ? t("UtilityDrawer.93415cbe26") : t("UtilityDrawer.75f0a7ea9f", { value1: stack.id }),
    }}
  >
    {visibleDrawerTabs(stack.tabs, visibility).map((id, index, visibleTabs) => {
      const item = drawerTab(id)
      // The badge's count rides the accessible name and the tooltip rather than the
      // `<i>` itself: `aria-label` on the button already replaces its content, so a
      // count left only in the pill is a count a screen reader never hears.
      const badge = drawerTabBadge(id, { unread: props.unread, queueDepth: props.queueDepth, schedules: props.scheduleCount })
      return <button data-tab-id={id}
        id={tabDomId(stack.id, id)}
        key={id}
        role="tab"
        // The guided tour anchors its Notes step on whichever Notes control is currently
        // rendered. The launcher rail owns that anchor while the drawer is closed and this
        // strip owns it while the drawer is open, so exactly one element ever carries it —
        // a click-gated step has no Next button and an absent anchor strands the tour.
        data-tutorial={id === 'notes' ? 'project-notes' : undefined}
        data-reorder-id={id}
        data-drawer-tab-id={id}
        data-scope={item.scope}
        aria-controls={panelDomId(stack.id)}
        aria-selected={id === selected}
        aria-label={t("UtilityDrawer.86c3723a47", { label: item.label, value2: (item.scope === 'session') ? 'yes' : 'no', value3: badge ? `, ${badge.label}` : '' })}
        tabIndex={id === selected ? 0 : -1}
        class={`${id === selected ? 'active' : ''} ${props.draggingTab === id ? 'dragging' : ''}`}
        title={t("UtilityDrawer.93749f2c4d", { title: item.title, value2: (item.scope === 'session') ? 'yes' : 'no', value3: badge ? ` - ${badge.label}` : '', value4: (id === selected && !props.transientTab) ? 'yes' : 'no', value5: (projection) ? 'yes' : 'no' })}
        onPointerDown={projection
          ? event => { beginTabLongPress(event, id); props.onProjectionTabReorder?.(event, id) }
          : event => props.onTabDragStart(event, id)}
        onContextMenu={event => {
          event.preventDefault()
          event.stopPropagation()
          props.onTabDisplayMenu(event.clientX, event.clientY, id)
        }}
        onClick={() => {
          if (performance.now() < suppressTabClickUntilRef.current) return
          onTab(id, id === selected)
        }}
        onKeyDown={event => {
      if (isComposingKey(event)) return

          if (event.key !== 'ArrowLeft' && event.key !== 'ArrowRight') return
          event.preventDefault()
          const offset = event.key === 'ArrowLeft' ? -1 : 1
          const next = visibleTabs[(index + offset + visibleTabs.length) % visibleTabs.length]
          onTab(next)
          focusTabButton(stack.id, next)
        }}
      >
        {renderTabMark(id)}
        {badge && <i class={`drawer-badge ${id}-badge`} aria-hidden="true">{badge.text}</i>}
      </button>
    })}
  </OverflowRail>

  const renderStack = (stack: DrawerStack, selectedOverride?: DrawerTabId) => {
    const visibleTabs=visibleDrawerTabs(stack.tabs, visibility)
    const requested = selectedOverride || presentation.selected_tabs[stack.id] || visibleTabs[0]
    const selected = visibleTabs.includes(requested) ? requested : visibleTabs[0]
    const active = drawerTab(selected)
    const segment = segmentFor(selected)
    const heading = active.heading
    const contentFirst = CONTENT_FIRST_TABS.includes(selected)
    const notesHere = stack.tabs.includes('notes')
    const filesHere = stack.tabs.includes('files')
    // While a file is showing, the Files tab's second rail owns the selection and the segment
    // control stands down rather than highlighting an index the body is not drawing.
    const filesShowing = selected === 'files' && !!activeDrawerFile
    return <section
      key={stack.id}
      class={`drawer-pane ${focusedTab === selected ? 'focused' : ''}`}
      data-drawer-stack-id={stack.id}
      onFocusCapture={() => { if (focusedTab !== selected) onTab(selected) }}
    >
      {renderRail(stack, selected, selectedOverride !== undefined)}
      <div
        id={panelDomId(stack.id)}
        role="tabpanel"
        aria-labelledby={tabDomId(stack.id, selected)}
        class={`drawer-body drawer-body-${selected}`}
        style={{ '--drawer-panel-title-width': `${Math.min(22, heading.length + 2.5)}ch` } as JSX.CSSProperties}
      >
        {!contentFirst && <div class="drawer-pane-heading">
          <h2 class="drawer-panel-title" title={active.title}>{heading}</h2>
          <span class="drawer-scope-context">{scopeContext(selected)}</span>
          {/* Drawn from the topic registry rather than per tab, so a surface with no
              topic gets no control instead of an empty modal, and a topic added later
              needs no edit here. */}
          {(() => {
            const topic = helpTopicForDrawer(selected, segment)
            return topic ? <button
              class="drawer-help"
              aria-label={t("UtilityDrawer.51cb75c505", { title: topic.title })}
              title={t("UtilityDrawer.51cb75c505", { title: topic.title })}
              onClick={() => props.onHelp(topic.id)}
            >?</button> : null
          })()}
        </div>}
        <DrawerSegmentControl
          tab={selected}
          active={segment}
          context={segmentContext}
          selected={!filesShowing}
          onSelect={id => {
            // Picking an index while a file is showing means "back to the index", not just a
            // change of which one. Selecting it without returning would leave the reader
            // clicking a rail that visibly does nothing.
            if (selected === 'files' && activeDrawerFile) props.onShowFilesIndex()
            props.onSegment(selected, id)
          }}
        />
        {selected === 'files' && project && <DrawerFilesRail
          projectRoot={project.root}
          files={props.drawerFiles.open}
          active={activeDrawerFile}
          unsaved={props.unsavedFiles}
          onSelect={props.onOpenDrawerFile}
          onClose={props.onCloseDrawerFile}
          onCloseOthers={props.onCloseOtherDrawerFiles}
          onOpenInPane={props.onPopDrawerFileToPane}
        />}
        {notesHere && renderNoteHost(selected === 'notes')}
        {filesHere && renderFilesHost(selected === 'files')}
        {selected !== 'notes' && selected !== 'files' && renderSegmentedBody(stack.id, selected, segment)}
      </div>
    </section>
  }

  const resizeSplit = (event: JSX.TargetedPointerEvent<HTMLDivElement>, node: Extract<DrawerNode, { type: 'split' }>) => {
    if (event.button !== 0) return
    event.preventDefault()
    const separator = event.currentTarget
    const splitElement = separator.parentElement
    if (!splitElement) return
    separator.setPointerCapture(event.pointerId)
    let ratio = node.ratio
    const apply = (next: number) => {
      ratio = Math.max(0.1, Math.min(0.9, next))
      const first = splitElement.children[0] as HTMLElement
      const second = splitElement.children[2] as HTMLElement
      first.style.flex = `${ratio} 1 0`
      second.style.flex = `${1 - ratio} 1 0`
      separator.setAttribute('aria-valuenow', String(Math.round(ratio * 100)))
    }
    const move = (moveEvent: PointerEvent) => {
      const rect = splitElement.getBoundingClientRect()
      apply(node.direction === 'horizontal'
        ? (moveEvent.clientX - rect.left) / Math.max(1, rect.width)
        : (moveEvent.clientY - rect.top) / Math.max(1, rect.height))
    }
    const cleanup = () => {
      separator.removeEventListener('pointermove', move)
      separator.removeEventListener('pointerup', finish)
      separator.removeEventListener('pointercancel', cancel)
      separator.removeEventListener('lostpointercapture', cancel)
      window.removeEventListener('blur', cancel)
      window.removeEventListener('keydown', key, true)
    }
    const finish = () => {
      cleanup()
      props.onLayout(setDrawerSplitRatio(layout, node.id, ratio))
    }
    const cancel = () => {
      cleanup()
      apply(node.ratio)
    }
    const key = (keyboard: KeyboardEvent) => {
      if (isComposingKey(keyboard)) return

      if (keyboard.key !== 'Escape') return
      keyboard.preventDefault()
      cancel()
    }
    separator.addEventListener('pointermove', move)
    separator.addEventListener('pointerup', finish)
    separator.addEventListener('pointercancel', cancel)
    separator.addEventListener('lostpointercapture', cancel)
    window.addEventListener('blur', cancel)
    window.addEventListener('keydown', key, true)
  }

  /**
   * The drawer with nothing left to draw.
   *
   * `canHideDrawerTab` stops the user hiding the last tab, so reaching this needs the
   * *structural* filter to take the remainder — hide everything but Transcript, then
   * focus a shell session. Rare, but a drawer with no tab strip has no context menu to
   * right-click, so it carries its own way back rather than sending the reader to
   * Settings to guess what happened.
   */
  const renderEmptyDrawer = () => <section class="drawer-pane">
    <div class="drawer-body">
      <div class="drawer-pane-heading">
        <h2 class="drawer-panel-title" data-heading-message="UtilityDrawer.c28cdd9864">{t("UtilityDrawer.c28cdd9864")}</h2>
      </div>
      <p class="drawer-empty">{t("UtilityDrawer.c4dc63e447")}</p>
      <p class="drawer-empty">
        <button onClick={event => {
          const rect = event.currentTarget.getBoundingClientRect()
          props.onTabDisplayMenu(rect.left, rect.bottom)
        }}>{t("UtilityDrawer.315c7c3481")}</button>
      </p>
    </div>
  </section>

  // A pane whose every tab is hidden (or structurally absent) is dropped and its space
  // handed back to its sibling, rather than drawn as an empty box under whichever
  // heading the selection happened to fall back to. The layout keeps the split either
  // way, so showing the tab again restores the arrangement exactly.
  const renderNode = (node: DrawerNode): JSX.Element | null => {
    if (node.type === 'stack') return node.tabs.some(tabAvailable) ? renderStack(node) : null
    const first = renderNode(node.first)
    const second = renderNode(node.second)
    if (!first) return second
    if (!second) return first
    const updateRatio = (ratio: number) => props.onLayout(setDrawerSplitRatio(layout, node.id, ratio))
    return <div key={node.id} class={`drawer-split ${node.direction}`} data-drawer-split-id={node.id}>
      <div class="drawer-split-branch drawer-split-first" style={{ flex: `${node.ratio} 1 0` }}>{first}</div>
      <div
        class="drawer-splitter"
        role="separator"
        aria-label={t("UtilityDrawer.2086a2bfe5")}
        aria-orientation={node.direction === 'horizontal' ? 'vertical' : 'horizontal'}
        aria-valuemin={10}
        aria-valuemax={90}
        aria-valuenow={Math.round(node.ratio * 100)}
        tabIndex={0}
        onPointerDown={event => resizeSplit(event, node)}
        onDblClick={() => updateRatio(0.5)}
        onKeyDown={event => {
      if (isComposingKey(event)) return

          const decrease = node.direction === 'horizontal' ? 'ArrowLeft' : 'ArrowUp'
          const increase = node.direction === 'horizontal' ? 'ArrowRight' : 'ArrowDown'
          let ratio: number | null = null
          if (event.key === decrease) ratio = node.ratio - 0.05
          if (event.key === increase) ratio = node.ratio + 0.05
          if (event.key === 'Home') ratio = 0.1
          if (event.key === 'End') ratio = 0.9
          if (ratio === null) return
          event.preventDefault()
          updateRatio(ratio)
        }}
      />
      <div class="drawer-split-branch drawer-split-second" style={{ flex: `${1 - node.ratio} 1 0` }}>{second}</div>
    </div>
  }

  return <>
    {mobile && <button class="utility-drawer-scrim" aria-label={t("UtilityDrawer.a600b900f8")} onClick={onClose} />}
    {!mobile && <div
      class="drawer-resizer"
      role="separator"
      aria-orientation="vertical"
      aria-label={t("UtilityDrawer.c9fe271c08")}
      aria-valuemin={props.minimumWidth}
      aria-valuemax={props.maximumWidth}
      aria-valuenow={Math.round(props.width)}
      tabIndex={0}
      title={t("UtilityDrawer.8bbd6340f9")}
      onPointerDown={props.onResize}
      onDblClick={() => props.onWidth(props.defaultWidth)}
      onKeyDown={event => {
      if (isComposingKey(event)) return

        let width: number | null = null
        if (event.key === 'ArrowLeft') width = props.width + 10
        if (event.key === 'ArrowRight') width = props.width - 10
        if (event.key === 'Home') width = props.minimumWidth
        if (event.key === 'End') width = props.maximumWidth
        if (width === null) return
        event.preventDefault()
        props.onWidth(width)
      }}
    />}
    <aside
      ref={drawerRoot}
      class={`utility-drawer ${mobile ? 'overlay' : 'docked'}`}
      role={mobile ? 'dialog' : 'complementary'}
      aria-modal={mobile || undefined}
      aria-label={t("UtilityDrawer.5c6ef8b9b3")}
      onKeyDown={event => {
      if (isComposingKey(event)) return

        if (event.key === 'Escape' && !event.defaultPrevented) { event.stopPropagation(); onClose() }
      }}
    >
      <div class="drawer-tree">
        {(mobile ? mobileStack.tabs : drawerTabs(layout)).some(tabAvailable) ? (mobile ? renderStack(mobileStack, focusedTab) : renderNode(layout.root)) : renderEmptyDrawer()}
      </div>
      <span class="sr-only" aria-live="polite">{props.announcement}</span>
    </aside>
  </>
}
