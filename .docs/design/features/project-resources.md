# Project resources

## What it is

Safe access to Project-owned notes, the global Scratchpad, a bounded Project file tree, revision-checked text editing,
ignore patterns, host file-manager reveal, and leased filesystem watches.
Editable resources are pane tabs alongside terminals and previews.
The file tree and notes collection are utility-drawer tabs.

## Notes

- Scratchpad is the singleton global note.
- Scratchpad is the first Notes-rail tab in both Project and all-Projects scopes while `note_scratchpad_enabled` is true.
- Scratchpad has the fixed `global-note:scratchpad` resource identity and can move between the drawer and a workspace pane like a Project note.
- Scratchpad is stored at `<data_dir>/notes/items/scratchpad.md`, outside every Project and repository.
- The Scratchpad file is created lazily on first save, has the fixed title `Scratchpad`, and cannot be renamed or deleted.
- `note_scratchpad_enabled` is an install-wide, hot-reloadable visibility setting that defaults on.
  Disabling removes Scratchpad from the Notes rail, disables `notes.scratchpad`, and closes its workspace leaves without deleting `<data_dir>/notes/items/scratchpad.md`.
  Re-enabling restores the rail tab with the retained content.
  The Scratchpad tab and empty Notes-rail space open the same right-click visibility menu; Settings → Notes exposes the same toggle.
- `notes.scratchpad` opens Scratchpad directly while the setting is enabled.
- Notes are a flat Project-owned collection.
- Saving an existing note reads just that note. A missing note gets one legacy migration check.
  Reads and mutations run on workers. A mutation holds a lock for the storage root across revision validation, atomic replacement and readback, even if the request disconnects.
  Creation and deletion share that lock so concurrent deletes preserve the last note.
- The complete `.swe-mux/notes/` tree is local application state and is Git-ignored by the Project's generated `.swe-mux/.gitignore` plus the existing defensive `.swe-mux/notes/.gitignore` containing `*`.
  Project initialization creates the parent manifest immediately and lists `notes`, `attachments`, `seeds`, `preview-shots`, and `observations.json` while leaving portable siblings visible.
  An existing `.swe-mux/.gitignore` is user-owned and is never rewritten.
- A note has a stable ID, title, body, creation time, update time, and optional migration provenance.
- Project creation seeds the first ordinary note at `.swe-mux/notes/project.md` with the title `<Project name> notes` and a matching heading.
- Additional notes live at `.swe-mux/notes/items/<safe-note-id>.md`.
- The historical `project.md` path and Project-ID layout identity remain stable for existing Projects, but the note has no special behavior in the collection.
- Notes are created from the Notes drawer, not from terminals, sessions, or History.
- There is no session-note command, terminal note chip, per-session hierarchy, or session ownership check.
- `notes.open`, `notes.browseProject`, the Project context menu, and the Projects registry open the current Project's collection.
- `notes.browse` opens the all-Projects collection.
- The default `Ctrl+Alt+N` binding and two-finger swipe-up gesture open the current Project's notes.
- Stored `project.note` and `session.note` bindings and gestures migrate to `notes.open`.
- The Notes drawer lists explicit notes even when empty, supports Project/all-Projects scope, searches title/Project/excerpt, and provides create, rename, delete, open-in-drawer, and open-in-pane actions.
- **Deleting a note is recoverable, and it is refused only for a Project's last note.**
  A delete moves the file into `.swe-mux/notes/trash/`, colliding names taking a short
  suffix, rather than unlinking it.
  The whole `notes/` tree is already Git-ignored and Project-local, so the retained copy
  costs nothing and leaks nowhere; there is no TTL sweep and no in-app restore, because the
  point is that the bytes are still on disk when someone wants them.
  Recoverability is what makes an ordinary two-click delete safe enough to offer from a tab
  the reader is looking at.
  Retired files live outside `items/`, so they never reappear in a listing, in
  `project_note_count`, or in the tab rail.
- The one refusal is emptying a Project's collection: `project_note_count` must exceed one,
  and the daemon answers `409 note_protected` otherwise.
  The rule is deliberately about the collection rather than about the seeded
  `.swe-mux/notes/project.md`.
  Protecting that particular note instead would be invisible: it stays renameable and looks
  like every other tab, so the block would read as a bug rather than as a policy, and a
  Project could be left with one permanently stuck tab under a meaningless name.
  Stating the rule as *the last note* also lets the surface explain itself in the disabled
  control, and it survives renames and external edits.
  The browser and the actions menu disable delete and give the reason; they never rely on
  that check for correctness, since the daemon enforces it and a stale listing simply gets
  the 409.
- A note's actions reach it wherever it is drawn. The tab rail and the browser rows open the
  same menu — right-click, touch long-press, or the keyboard's context-menu key — carrying
  open-in-workspace-tab, rename, and delete, so managing a note never requires finding it in
  the browser first.
  The pending long-press is watched on `window` rather than on the pressed element, because
  `OverflowRail` takes pointer capture for its horizontal pan as soon as a touch lands on an
  overflowing strip: every later pointer event is then retargeted to the rail, an
  element-local move/up handler never runs, and the timer would open a menu partway through
  someone's scroll with nothing able to cancel it.
- Autosaved note and Markdown-file headers keep the title and a fixed-size save indicator on one row, without repeating the owning Project.
  Green means saved, blue means modified or saving, red means an error or unavailable resource, and a neutral light covers transient loading.
  Scratchpad alone retains a `Global` scope label beside its title.
- A focused note, Scratchpad, or editable Markdown file publishes a named Conversation text sink.
  Voice Send inserts the editable draft through Continuity's public caret-aware `insertText` operation, so ordinary note autosave and file-draft rules remain the only write path.
  Spoken `open Notes` republishes the selected drawer note as that sink without DOM focus, so the next Voice Send or Append lands there without opening the mobile keyboard.
  Any later manual surface focus overrides the spoken navigation claim.
- A note already open in a pane is activated where it is.
- Opening a note never creates or rearranges a split.
- Moving a note is an explicit tab move or pane-edge split action.
- Each note file has a hidden TOML header containing `swe_mux_note`, `kind = "notes"`, `id`, `title`, `created_at`, and optional `origin_session_id`.
- The editor sees only the Markdown body.
- Reads normalize CRLF and peel stacked legacy headers; writes rebuild one LF header.
- Non-empty legacy `.swe-mux/notes/sessions/*.md` files migrate into the flat collection with their stable ID and `origin_session_id` provenance.
- A migrated title uses the best available historical owner label plus date, falling back to the first body line.
- Empty legacy note files are not promoted into collection entries.
- Migrated and empty legacy source files move into `.swe-mux/notes/legacy/` so migration is recoverable and idempotent.
- Persisted `sessions:<id>` layout resources resolve to the migrated generic `note:<id>` identity.
- Listing is derived from the filesystem, so notes remain reachable after sessions and History rows disappear.
- Successful Project note operations emit `note_changed {scope: "project", project_id, note_id, revision}`.
- Successful Scratchpad saves emit `note_changed {scope: "global", note_id: "scratchpad", revision}`.
- Clean editors live-follow a different revision; local pending, in-flight, failed, or conflicted work is never replaced.
- **A note has exactly one live editor per browser, and that is a correctness requirement.**
  `noteSaveQueue` holds one entry per `(scope, resource)` at module scope, so two mounted
  editors share it: each submits its whole document, newest wins, and the loser's text is dropped
  with nothing for the daemon to flag, because the revision each holds is correct. The second
  editor's load then calls `reset`, discarding whatever the first had pending. Two devices are
  safe by contrast — separate queues and revisions, so the second write 409s into the conflict
  banner — which is why only same-browser duplication has to be structurally prevented.
- The selected Notes sub-tab is **device-local** and stored per Project under
  `mux.drawer.note.v1`, never in `project.layout`, which is shared.
  Closing the drawer retains that selection while ending the drawer's temporary editor ownership.
  Reopening Notes, switching utility tabs, switching sessions, switching Projects, and reloading all restore the selected note for that Project.
  Selection validation waits for a note collection loaded for the same Project; the persistently mounted desktop drawer must never test a new Project's remembered sub-tab against the previous Project's collection.
  A missing or stale selection resolves to the first note, or Scratchpad when the Project has none, and the replacement is only remembered (`NotesTab`'s `onRememberNote`): it never selects the Notes tab, because the hidden Notes body would otherwise take the drawer away from a tab another surface just opened.
  While the drawer is open, a matching pane leaf keeps its place but renders an "open in the panel" placeholder.
  Moving that selected note to a pane closes the drawer, so the pane becomes the only mounted editor without erasing the remembered Notes tab.
- Moving between hosts unmounts one editor and mounts the other, which is lossless because the
  save queue outlives both. The unmount flushes, and the arriving editor adopts any text the
  daemon has not acknowledged yet (`noteSaveQueue.pendingText`, which covers both debounced typing
  and the snapshot a running PUT is carrying) rather than the copy its own GET returned — that GET
  can be answered from the pre-flush file. That answer can also arrive *after* the flush's PUT has
  been acknowledged, leaving nothing pending to prefer it over; the queue therefore remembers the
  revisions its own saves replaced (`noteSaveQueue.hasSuperseded`) and a load that is handed one
  re-reads instead of adopting it. Revisions are content hashes and carry no order, so a revision
  this browser provably replaced is the only recognisable signature of a stale read. Adopting one
  would revert the editor and leave the queue holding a revision the daemon has moved past, so the
  next keystroke would overwrite the good text or conflict. Cursor and undo history do not survive a move; they do
  survive drawer tab switches, because the Notes body is kept mounted and hidden rather than
  unmounted (see `ui.md` — the other half of that is `insertTarget`, which refuses a detached
  editor and would otherwise route a Clipboard paste into a terminal).
- The collection is reached from a Project's sidebar context menu, the main menu, the
  `notes.open`/`notes.browse`/`notes.browseProject` commands, and the desktop launcher.
- The main Notes surface is a non-wrapping sub-tab rail followed by the selected editor.
  Scratchpad is the first tab when enabled, followed by every note in the active Project as non-closeable tabs in stable creation order.
  The active tab scrolls into view automatically.
  New notes become selected tabs immediately.
  Deleting the selected note chooses the next surviving tab, then the previous one, and uses Scratchpad only when it is enabled and no Project notes remain.
  That last fallback is now only reachable through an external deletion or a stale listing, since a Project's own last note cannot be deleted from the app.
  A separate searchable browser provides Project and all-Project discovery plus rename, delete, and open-in-workspace actions without turning the browser into the normal landing page.
- Scope follows how you arrived, the same rule the rest of the app's browsers use. Reaching the
  tab from the rail icon, the tab strip, or `drawer.notes` says nothing about scope, so it means
  *this Project* — the drawer sits beside that Project's workspace. Only the app menu's
  deliberately unscoped `notes.browse` widens it to every Project. Without that reset the flag
  would stick: one visit through the app menu would leave every later open showing all Projects.
  The reset lives in `showDrawerTab`, so every scope-less entry point inherits it, while the two
  scoped entry points go through `openNotesBrowser`, which is not on that path.
- The scoped listing follows the active Project rather than pinning the one it opened with, so
  switching Project with the tab open refetches instead of showing a stale Project's notes.
- Note identity is part of the revision-safe save key, so editing one note cannot overwrite another.
- Successful saves emit the note identity and storage revision. Other connected browsers
  live-follow by refetching and replacing an open note only while their resource queue is clean;
  pending, in-flight, failed, or conflicted local work is never replaced. Reconnect performs the
  same clean-state revision check so a browser returning from suspension catches up.
- A browser ignores its own echoed save event by comparing storage revisions. Simultaneous edits
  remain intentionally non-merged and use the existing optimistic revision conflict flow.
- **An editor commit is not automatically a save.**
  Three guards in `noteEditGuard.ts` decide, and only the third is a failsafe:
  a commit whose *canonical* form matches the last loaded or last saved document is a
  re-serialization rather than an edit and writes nothing;
  a commit that arrives after a reload with no local input since is the re-seeded engine's echo,
  so it neither dirties the note nor schedules a save;
  and saves that keep coming with no local input between them stop autosaving for that note,
  say so, and are reported.
  The canonical form erases only what markdown cannot render - line endings, a byte-order mark,
  Unicode composition, trailing blank lines, and the *width* of a trailing whitespace run - so a
  hard line break survives as content while a single stray trailing space does not.
  Local input means a *trusted* browser event on that editor (a keystroke, a pointer, a paste, a
  drop, an IME composition) or an app-mediated insert routed through it, never a programmatic
  edit, which is what makes the failsafe safe to key on: genuinely fast typing can never trip it,
  and typing always releases it.
  The revision CAS cannot do this job. Two views that each rebase onto the revision they were
  just handed both write legitimately, so every write is accepted and every write pokes the
  other - which is exactly what happened for three days in August 2026: about one save per
  second in long bursts, 1904 across the daemon logs, ending only when a view was closed.
- A note that stops autosaving says so where its state is already drawn: `Autosave paused` in
  the resource header, and a banner offering **Resume autosave** or **Reload from disk**.
  A paused note still live-follows remote revisions, because nothing local is being held and a
  view that has stopped writing should still show what the note now says.
- Both guarded episodes - a pause, and a run of suppressed echoes that guard 2 already made
  harmless - `POST /notes/save-loop-diagnostic`, which logs a bounded record at WARNING.
  An incident that leaves no trace is one nobody can attribute next time, and the first one was
  reconstructed from an access log days after it ended.
- One shared Continuity editor renders every editable Markdown surface (notes and Markdown files
  opened from the browser) on desktop and mobile, and all of them
  autosave through the same resource-scoped queue. Only the save target differs: notes PUT the
  note endpoint (`{markdown, revision}`); Markdown files PUT the file endpoint
  (`{path, text, revision}`). The queue's debounce, in-flight coalescing, 409 conflict banner,
  retry, and teardown beacon are identical for both.
  The queue waits for 500 ms of quiet and schedules a save by 1.5 s of continuous edits when no request is outstanding.
  Closing the resource still flushes pending edits immediately.
- Continuity 0.2.40 owns mobile touch and soft-keyboard arbitration.
  `pointerdown` does not focus its textarea; a resolved typing tap projects the caret and focuses
  synchronously, while scrolling and cancellation do not raise the keyboard.
  Long-press selection and selection-handle adjustment preserve an already-visible keyboard but
  leave a dismissed keyboard down.
  With a selected range and the keyboard down, the first tap inside that range raises the keyboard
  without collapsing the range or removing its action bar; a later tap may collapse it normally.
  swe-mux does not inspect the editor's shadow DOM or duplicate caret hit-testing for this behavior.
- Text held by an open IME composition has not reached the engine, so it has not reached the
  autosave queue either. Because Android keyboards hold one composition open across ordinary
  typing, that run is simply the word being typed: closing the drawer mid-sentence dropped it,
  and flushing on unmount could not help because the editor never handed it over. Unmount now
  calls the editor's `commitComposition()` before flushing, which folds the run in and emits its
  `continuity-change` synchronously, so the queue has the text before the flush sends it.
- Continuity 0.2.40 also commits an open composition inside `destroy()`, but this host cannot
  rely on that: the React adapter unbinds its listeners when the ref detaches, and `destroy()`
  runs a microtask after the DOM removal that follows, so the change it emits reaches nobody
  here. The explicit call lands while the listeners are still bound, because Preact runs a
  component's effect cleanups before unmounting that component's children. Hosts that bind
  directly to the element and never detach need nothing.
- Continuity 0.2.40 scopes every block-marker toggle to the lines it rewrites: bullet, numbered,
  and task toggles, blockquote wrapping, and heading demotion.
  Marking one line of a multi-line paragraph previously left the following line as CommonMark
  lazy-continuation text, which silently folded that untouched line into the new block, and the
  reverse toggle had the mirror defect of dropping a line into the block above it.
  A toggle now inserts a blank-line separator as part of the same edit wherever the rewrite would
  otherwise absorb a neighbour or newly join one.
  Separators are inserted and never auto-removed, because a blank line the writer typed is
  indistinguishable from one a toggle inserted, so toggling on and then off is byte-identical only
  where no separator was needed.
  The separator, the marker, and the selection share one undo group.
- The SDK also owns two further touch behaviors we cannot reach: Enter continues a list
  marker even while an IME composition is open (Android keyboards hold one across ordinary
  typing, and the editor's `beforeinput` router used to skip its line-break entries for
  anything composing, so a mid-line split lost its bullet), and the touch selection action bar
  stays on screen for a selection taller than the viewport. Both are shadow-root behavior with
  no host workaround: the action bar in particular exposes no part.
- The parts the editor exposes (`selection-handle`, `command-rail`, `command-rail-button`,
  `command-rail-settings`) are deliberately left unstyled by the host. They already draw from
  the same `--continuity-*` properties the app maps onto its palette, so the mapping themes
  them on its own and a `::part()` override only fights it. The selection handle is the
  cautionary case: the part is a transparent 44px touch target whose visible stem and knob are
  `::before`/`::after` fills of `--continuity-accent`, so giving the part a background paints a
  solid block across the hit area instead of the handle graphic.
- **The engine is never created inside a subtree that has no layout box, and once created it is
  never destroyed for being hidden again.** Continuity positions the copy control for every
  inline-code span off `span.offsetParent`, which is null for every node under `display:none`, so
  an editor whose first render lands hidden throws out of its asynchronous start: `ready` rejects,
  `continuity-ready` never fires, and the scroll and undo-history restore that hang off it never
  run. The rejection reached the app's global unhandled-rejection backstop, which showed the raw
  `Cannot read properties of null (reading 'offsetLeft')` as an error toast. Hiding a mounted
  editor is routine here - the drawer keeps its note host mounted-but-hidden across tab switches,
  mobile hides every unfocused pane, desktop zoom hides every pane but one - so
  `ProjectNoteEditor` renders a placeholder in the editor's own grid cell and swaps the element in
  when `layoutBox.whenLayoutBox` reports the slot has boxes. The gate is one-way, because only the
  first render needs a box and the mounted-but-hidden host depends on the element surviving.
  A start that fails for any other reason is reported as a note-editor failure rather than as a
  bare DOM message.
- The editor is remounted whenever a different document loads so a new engine cannot leak text
  between documents. Ordinary edits do not remount it, so cursor and undo history survive. A
  host replacement is an echo of pushed text and is never committed back.
- A tab switch *does* remount it — only the active child of a stack renders — which used to
  end undo history at the pane boundary: you could undo while editing a note, but not after
  leaving it and coming back. The history is now exported on the way out and re-imported on the
  way in, beside the scroll state that was already carried across the same unmount. It is
  bounded on both axes (newest groups per note, most-recently-left notes overall) because a
  history is much larger than a viewport offset. An import into text that changed underneath is
  refused by the editor and dropped here, since that history describes bytes the note no longer
  has — an agent rewrite or a conflict resolved from disk starts a fresh history rather than
  replaying edits against the wrong content.
- A Markdown file's change event carries no storage revision, so the browser cannot tell its own
  echoed write from an external one. It therefore does not auto-reload an open Markdown file on a
  file-change event; a genuine out-of-band edit surfaces as a 409 conflict banner on the next
  save, with the same reload/overwrite choices as a note conflict.
- A resource load or refresh that fails is transient state, never a dead tab: reads carry a
  request timeout (so a request that hangs while a dormant client wakes fails instead of waiting
  forever), failures retry on a backoff, and any resume signal retries at once. The banner offers
  an immediate retry while one is queued. A retry on a note that already holds content goes
  through the same clean-state live-follow check, so recovering a failed refresh can never
  discard unsaved local typing. Autosave PUTs carry the same timeout, so a save that hangs cannot
  leave the queue permanently in-flight (which would block every later save and every
  live-follow); it fails into the existing retry, which a resume also short-circuits.

### Editor preferences

- Settings → Notes configures the one shared editor, so every Markdown surface moves together:
  spellcheck, Markdown projection on/off (`plain` keeps undo, multi-cursor, list continuation,
  and autosave and only stops the rendering), what `Tab` does, typography, the touch command
  rail, and the editor's own keyboard shortcuts.
- The knobs are exactly what the editor exposes: element properties/attributes
  (`spellcheck`, `syntax`, `tab-behavior`, `shortcut-policy`, `command-rail`, `indent-guides`)
  and its `--continuity-*` custom properties. Nothing is emulated on top, so a setting either
  maps to the editor or is not offered.
- Indent guides are the one place we deliberately differ from the editor's own default. It
  ships them off so that upgrading it changes no embedder's appearance; notes here are mostly
  nested lists, so they are on unless the config says otherwise — and *only* an explicit
  `false` turns them off, so a daemon too old to know the key does not silently land on the
  editor's default instead of ours.
  Because they are on by default here, Continuity 0.2.40's one behavior change lands on every
  note: `indent-guides="on"` now draws a guide at the *first* indent level too, where earlier
  versions started at the second. Nothing configures that separately - it is the same knob
  drawing one more rule - so a note that looked right before looks right with an extra guide,
  and the only way back is turning guides off entirely.
- Colours are deliberately not among them. The theme already maps the app palette onto the
  editor's colour variables, and a second source for them would fight the theme.
- A blank/zero typography value means *keep the editor's default* rather than pinning today's
  value here, so upgrading the editor can still move its defaults.
- Preferences reach a live editor as element configuration, never as a remount: remounting
  would drop undo history and reseed from the last *loaded* text, discarding edits since. The
  editor pins measured typography from a ResizeObserver on its own box, which a font change
  does not move, so applying typography also nudges live editors into re-measuring rather than
  leaving caret geometry stale until the next reflow.
- Shortcuts are stored as an *overlay* on the editor's own table (chord → command, or released
  to the browser), never as a copy of the table, so a chord left alone still follows the editor
  across an upgrade. TOML has no null, so a released chord is stored as `""` and the browser
  maps it back to the `null` the editor wants. Two chords the editor binds but flags
  non-browser-safe (bullet and task toggles) are reclaimed by the shipped default.
- The rail's *arrangement* - which buttons, in what order - stays owned by the editor, which persists it per device from its own gear panel.
  One versioned browser-local migration makes Copy, Paste, Indent, Outdent, Bullet, Checklist, Move line up, and Move line down visible and first in that order while preserving the relative order of every remaining action.
  The migration then yields to user reordering.
  Settings only offers a reset, which immediately restores this baseline and is not part of the Save/Cancel draft.

### Finding text in a note

- Every Continuity-backed view carries a find bar with the same shape as the terminal's:
  query, previous/next, match case, an `n/total` readout, and Escape to leave.
- Locating matches is the app's job, not the editor's. The editor has no find, and the
  browser's cannot stand in for one: the projection realizes only the lines in the viewport, so
  an offscreen match is not in the DOM to be found. Matching runs over the engine snapshot and
  the resulting ranges are handed back for painting through the editor's host decoration API
  (two sets: every match, and the current one in a stronger tint).
- Matching is plain substring, never a regular expression: the query is typed over prose, so an
  unescaped `(` would either throw or quietly match something else. A query spanning a line
  break never matches, because editor ranges are line-scoped.
- Decorations are positions rather than anchors, so an edit underneath a live set would leave
  it marking the wrong bytes. The set is therefore recomputed on every commit while the bar is
  open, not only when the query changes.
- The current match is revealed through Continuity's projection-aware range navigation, so
  headings, wrapped rows, and the coarse-pointer scroll surface cannot leave it outside the
  visible viewport.
- Four ways in, matching the places a user is: the visible resource-header button shared by
  workspace-tab and drawer notes, `Ctrl+F` while the editor has focus, a `mux:find` button on the
  touch rail, and a `note.find` command for the palette, a gesture, or a chord of the user's own.
  `Ctrl+F` is deliberately *not* a global app binding — the ask is
  for the focused note, and a global chord would have to swallow the browser's own find
  everywhere else to get it. The command instead dispatches a cancelable event that the
  resource holding the focused editor claims; an unclaimed event is how "no note is focused"
  is detected, since which editor has focus is not app state.
- While the bar is open, `F3` advances to the next match and `Shift+F3` returns to the previous
  match from either the query field or the editor. The keys remain unclaimed when the bar is
  closed, so swe-mux does not replace browser find navigation outside its own note-find mode.
- Leaving the bar selects the match the user stopped on, so the next edit happens where they
  were looking rather than where the caret sat before the search.

### Jumping to a heading

- Every Continuity-backed view carries a heading outline: a bounded, scrolling list of the
  note's ATX headings that jumps the editor to the one picked.
- The heading list is derived from the engine snapshot's text, not from the editor's own block
  spans. The block `kind` strings are not part of the documented SDK surface, a span carries
  whole-document byte offsets while the reveal API wants line/byte positions and the plain
  presentation has no line index to convert with, and asking for a presentation materializes
  every line of the document to yield a handful of headings. The same reasoning keeps find
  matching on our side.
- Fenced code is tracked and skipped, because a notes file is full of prose about code and a
  `#` line inside a fence is a comment rather than a landmark. Setext headings are deliberately
  not recognized: the `---` form is ambiguous with a thematic break, and guessing wrong puts a
  phantom entry in the list.
- Depth counts distinct heading levels rather than hash marks, so a note whose shallowest
  heading is `##` does not render every row indented and a jump from `#` to `###` costs one
  step. Notes are written loosely enough that the raw hash count is a poor guide.
- A pick scrolls and does nothing else: no caret move, no editor focus. Both were edits in
  disguise. Moving the caret silently relocates where the next keystroke lands and where an
  unrelated find-next resumes from, in a note the reader may only have been reading. Focusing
  the editor is worse on touch, where it raises the Android keyboard over the very passage the
  tap asked to see, and where the caret is not an interaction surface at all.
- A pick puts the heading at the top of the viewport, one source row down so the sticky heading
  trail does not cover it, and the section's own content fills the screen below it.
- The editor's `revealRange` is not how heading jumps get there because revealing a range also
  makes it the primary selection.
  Continuity 0.2.40 accurately reveals find results against projected geometry on desktop and
  coarse pointers, but a heading jump must remain viewport-only and retain one source row for
  the heading trail.
- No exported geometry converts pixels to lines outside the editor, so the jump is a feedback
  loop rather than a calculation (`noteScroll.ts`): scroll, ask `visibleLineRange()` which source
  lines that actually put on screen, correct, repeat.
  Each round takes its step size from what the previous one bought, so it needs no pixel model of
  the document and is indifferent to which surface scrolls; ordinary notes land in two or three
  rounds, and it stops early when the target lands, when the scroller clamps (the last screenful
  of a note cannot be brought to the top), or when there is nothing measurable (a `display:none`
  tab), rather than scrolling blind.
  It runs once more on the next animation frame, because lines realize at their true height as
  they enter the viewport and can move the target after it was measured.
- The list opens focused on the heading the **viewport** sits under, so it answers "where am I"
  as well as "where can I go". The reading position, not the caret: with jumps no longer moving
  the caret, the caret is wherever the last edit left it, and on a phone it never moves at all.
  This is the same visible-line window the heading trail reads.
- A pick hands keyboard focus back to the control that opened the panel, because the panel
  unmounts on click and a keyboard user needs somewhere to stand. A button raises no soft
  keyboard, which is the point of not focusing the note.
- The resource-header button, the `mux:outline` touch-rail button, and the `note.outline` command share one claim protocol.
  A single-finger pull down on the Notes document rail, a Project note's save-status header, or the editor's touch command rail opens the same outline.
  The gesture names the Project-note editor it started over, so touching chrome does not need to move focus or make the note the insertion target.
  Scratchpad and editable Markdown files retain their buttons and commands but do not claim the Notes-workspace pull-down gesture.
- Unlike find, the outline paints no decorations, so there is nothing to keep in step with an
  edit; the list is re-derived when the panel opens and refreshed on commits while it is open.

### The heading trail

- A muted breadcrumb of the enclosing heading chain hovers over the note's first row and
  follows the reader down, so the current section is visible without opening the outline.
  Its background is fully opaque and its overlay shares the editor's grid row, keeping it flush with the editor edge across full and compact Project-note headers.
  While Continuity's touch selection toolbar is visible, the editor host temporarily takes the higher stacking layer so Copy, Cut, Paste, and Select all cannot be covered by the breadcrumb.
  Each crumb jumps to its heading.
- The reading position comes from the editor's visible source-line window, which is the one
  fact the host cannot derive: line geometry is not exported (headings render larger, wrapped
  rows use a measured hanging indent), the scroll surface lives in the shadow root and differs
  between fine and coarse pointers, and `scroll` does not cross a shadow boundary. Continuity
  0.2.20 reports the window; the chain, the styling, and the jump are ours.
- Only crumbs that have actually scrolled off the top are shown. Filtering the chain rather
  than hiding it whole is deliberate: when the current heading sits exactly at the top edge,
  hiding everything would blink the trail out for that single line of scrolling.
- Siblings replace rather than append, because two headings of the same level are alternatives
  and not a nesting. Trail depth uses levels as written rather than the outline's depth ladder,
  which would let a `###` claim to sit inside an unrelated `##`.
- The strip passes pointer events through to the text underneath, so hovering over the first
  row costs the note no height and blocks neither scrolling nor selection; only the crumbs
  themselves take a tap.
- A crumb jump is the same viewport-only jump an outline pick performs: it scrolls, and moves
  neither the caret nor focus. The trail is tapped while reading, and on touch taking focus
  would raise the keyboard over the note.

### Sending a selection to an agent

- Every Continuity-backed view (Project-owned note, Markdown file) offers **send to
  agent**: the highlighted text, or the whole document when nothing is highlighted, becomes the
  first message of a new Claude/Codex session or is delivered to a live one through the prompt
  queue. Plain-text file editors offer it too (always the whole document — they own no
  selection engine), and the Files tree context menu offers "Send to an agent session" with
  the same fetch/size/binary gating as its copy action.
- The action has two hosts. A `→ agent` button in the pane header serves desktop (Continuity's
  own rail is touch-only), and the same action is registered on that rail as `mux:send-to-agent`
  for touch, where a tap keeps the keyboard and the selection in place. Both read the selection
  from the engine snapshot, not from DOM focus, so taking focus to click cannot lose it.
- The dialog captures the message when it opens, so editing the document underneath cannot
  change what is about to be sent. The message is shown in full and stays editable: this is a
  user-initiated send, and the text on screen is the text that leaves. A selection enters the
  message box without an origin preamble; the source remains visible in the dialog heading but
  is not sent. Whole-document sends retain one origin line naming the document.
- A Project-owned-note selection offers **Remove the selected text from the note**, on by
  default. Removal happens only after the handoff is accepted: immediate delivery, durable queue
  staging (including **Add to queue**), composer fill, or successful new-session seeding. Cancel,
  error, and blocked/refused delivery leave the note untouched. Whole-document and file sends do
  not offer the toggle. A truncated selection cannot offer it because deleting text that was not
  included in the payload would lose data. A mounted editor applies the captured Continuity
  selection as one undoable edit; a mobile drawer editor that has already detached commits the
  same engine-produced snapshot through the resource save queue that survives its unmount.
- Targets are the live Claude/Codex sessions of a chosen Project (any Project, defaulting to the
  document's own), plus "new Claude session" and "new Codex session". Shell sessions are never
  offered: an agent composer holds a paste inert until submitted, while a shell would run it.
  Ended, crashed, and still-spawning sessions are excluded, and switching Project drops a target
  that does not exist there rather than silently retargeting.
- A new session is seeded through `seed_text` on the spawn request and opens beside the pane
  the text came from — that avoids writing into a TUI that is not ready for input yet. The
  daemon inlines a short body into the agent CLI's argv (a leading `-` offset by one space so
  the CLI cannot read it as a flag) and stages a body over the argv bound into
  `.swe-mux/seeds/` with a short reader prompt, so there is no client-side length ceiling.
- Sending to a live session is a **prompt queue** operation (`features/prompt-queue.md`): the
  dialog stages the message armed and asks the queue to deliver it now, and also offers "Add
  to queue" to stage without delivering. An occupied queue holds the message in strict order
  instead of racing the composer; a not-safe target is refused by the daemon with typed
  reasons and the button becomes the explicit "Send anyway" confirmation (never available for
  approval/Q&A or a replaced target). With "Press Enter after inserting" off, the text only
  fills the composer over `POST /api/sessions/{id}/input` (bracketed paste, no submit) — a
  fill, not a delivery, so it does not enter the queue.

### Known nested-Project gap

Note read/write/initialize currently re-resolves the registered root through the Git-aware
`resolve_project` helper. If a configured Project is a subfolder of a larger Git worktree, that
helper can select the enclosing worktree's `.swe-mux/notes/` instead of the explicit Project's
directory. This is an implementation defect, not an ownership exception: note operations must
ultimately use the already validated Project identity/root directly. Regression coverage should
include a registered Project nested below another Git root.

## Files and ignores

- The file browser is the utility drawer's **Files** tab, scoped to the active Project. It is
  lazily expanded from the canonical Project root. Traversal and symlink escapes are rejected;
  one directory response is capped at 2,000 entries. Its header carries the Project root, which
  is the only thing naming which tree this is once it stopped being a labelled pane tab.
- That header also carries the tab's one link to **ignore patterns** (operator decision
  2026-08-22), which is where the reader who has just noticed `node_modules` in this tree is
  standing. It is a `SettingLink` to Settings → Projects → Global project ignores
  (`setting-links.md`), not an editor: a link is what a *value* gets, because a control can
  honestly offer "turn this on" and never "type a glob list". The global list rather than the
  Project's, because that is the one that hides a folder everywhere, and the panel it lands on
  names the per-Project half that composes with it.
- The tab has **two subtabs**: `File Explorer` (the tree) and `Recent`. See `ui.md` for why these
  are registered segments rather than the pressed icon they replaced.
- **Opening a file opens it in this tab**, as a chip in a second rail below those subtabs, and not
  as a workspace pane tab. The tab is a host as well as an index, the way Notes is.
  The rail's state is device-local and per Project (`drawerFiles.ts`, `mux.drawer.files.v1`); it is
  deliberately not layout state, because `project.layout` is shared across devices and opening a
  file on a phone must not rearrange the desktop's panes.
  Only the *showing* chip is mounted, so only it can be the second editor on a file - the same
  one-live-editor-per-browser rule notes follow, for the same shared save queue
  (`fileSaveTarget` in `noteSaveQueue.ts`). A pane leaf whose file the drawer is showing renders
  the "open in the panel" placeholder.
  The pane placement stays one gesture away: `⇥` beside the rail, `Open in a pane` on the chip's
  menu and on the tree row menu, mod-click on a row, and the row drag that already worked.
  The open set caps at eight, evicts by least-recent selection, and never evicts a file with
  unsaved edits; closing one that has unsaved edits asks once. See `ui.md` for the full argument.
- A debounced search box at the top of the Files tab filters recursively by file name, file
  content, or both (a scope toggle). A non-empty query replaces the lazy tree with a flat,
  path-ordered result list (content matches show the first matching line); clearing it restores
  the tree. Results and the tree share the same open, context-menu, and drag behavior.
  Each query clears the previous query's rows immediately and names the pending query while the filesystem walk runs.
  A superseded request is aborted and its response cannot replace the current query's results.
- **The search walk is breadth-first, and that is correctness rather than taste.** It is bounded
  at 20,000 files so a huge tree cannot stall the daemon, and a depth-first walk spends that
  whole budget on whichever subtree sorts first - a dot-directory, always - and can return
  before ever reaching `src/`. Measured on this repository 2026-08-24, before the fix: a search
  for `recent_files` returned 26 results, every one of them a duplicate inside
  `.claude/worktrees/`, and the file the reader was looking for was never visited. That is not
  a degraded search but a silent wrong answer, because a truncated list of the wrong matches
  renders exactly like a complete list of the right ones. Breadth-first spends the budget on
  the shallowest files first, which is both the order a person expects and the order in which a
  Project's own code beats its vendored, generated, and duplicated trees.
- A truncated search says **which** bound bit, because the two give opposite advice. Hitting the
  *result* limit means there is more of what you asked for and a narrower query finds it.
  Hitting the *file* limit means the walk gave up early, so a narrower query re-runs the same
  walk and gives up in the same place; the notice names the folder it stopped in and points at
  the ignore list instead. "Refine to narrow" against a file budget sends the reader retyping
  and nothing changes, which is how the defect above stayed invisible.
- The **Recent** subtab replaces the tree with the files Git says were touched here, at most
  twenty of them. It was a pressed clock icon beside the search-scope button until 2026-08-22;
  a search query still outranks whichever subtab is selected behind it, because searching is an
  explicit act.
  Working-tree changes lead, in the order `git status` prints them, then paths from the most
  recent commits, newest first.
  A working-tree row has no timestamp and needs none - an uncommitted edit is by definition
  more recent than any commit - so it states *what* changed (`new`, `modified`, `conflicted`)
  while a committed row states how long ago.
  A path in both sources is listed once, from the working tree, because that is where its newest
  state is.
  Rows are the search-result rows, so open, drag, and context-menu behaviour is identical.
- Recent is Git-backed rather than a filesystem sweep, deliberately.
  An mtime walk is dominated by `node_modules` and `.venv`, whose mtimes move on every install
  and whose hundreds of thousands of entries are what makes the walk expensive.
  Git already knows the answer and both calls are bounded: one status, and one log capped at
  sixty commits.
- The Project's ignore patterns apply on top of Git's own, so Recent never lists a file the tree
  beside it hides; paths that no longer exist on disk are dropped, because a deleted file is a
  fact about history rather than something the explorer can open.
  "Not a Git repository" and "nothing changed recently" render as different sentences: the first
  is a fact about the Project and the second about the work, and one standing in for the other
  would be a lie the reader cannot see through.
- Clicking a file opens it as a tab in the focused pane and, on mobile, closes the drawer that
  was covering it. A file row can also be dragged out of the tree or results and dropped onto any
  pane as a tab or a new edge split, reusing the ordinary workspace-tab drop targets — desktop
  only, because the drawer is an in-flow column there and an overlay on mobile, where there is no
  visible pane to drop onto.
- The Project-folder chooser (Add project) has an equivalent debounced name filter over the
  listed folders; contents/both do not apply to a folder chooser.
- UTF-8 files up to 2 MiB open in revision-checked editor tabs. Markdown files
  (`.md`/`.markdown`/`.mdx`) open in the shared Continuity editor and autosave like notes;
  every other text file uses a plain textarea with an explicit Save button and baseline diff.
  CSV and TSV use the same file tab but default to a bounded, virtualized table preview with a
  raw-text toggle; raw mode remains the only editable representation.
- PNG, JPEG, GIF, and WebP files open read-only in the same ordinary file tabs. The server reads
  at most 16 MiB, verifies that the decoded format matches the allowlisted extension, and refuses
  images above 16,384 pixels on either axis, 25 million pixels per frame, 200 frames, or 100
  million total decoded pixels. The revision-pinned content route serves only images that pass
  those checks, with an exact allowlisted MIME type, `nosniff`, `no-store`, and a sandbox CSP.
  SVG, PDF, archives, video, audio, and other browser-active or unsupported formats remain
  discoverable and open in a tab that explains why no preview is available.
- File inspection checks the regular-file type and declared size before a bounded read, then runs
  blocking filesystem and image work off the server event loop. Refused oversized files do not
  require hashing the full body to produce a revision.
- **A worktree placed inside the Project it branches from is hidden from the browser, in two
  layers.** It is a sibling checkout, not Project content: it holds a second copy of every
  tracked file, so listing it means every search answers with fourteen of everything and the
  file budget above is spent before the walk leaves it.
  The first layer is four shipped ignore patterns (`.claude/worktrees`, `.codex/worktrees`,
  `.agents/worktrees`, `.worktrees`) covering where the agent providers put them. They are
  path-shaped rather than bare names on purpose: `.claude` also holds `settings.json`,
  `agents/`, and `skills/`, which are content a person browses.
  The second layer asks Git (`git worktree list --porcelain`, cached ~30s) and prunes any
  worktree registered *inside* the Project root, because `git worktree add ./scratch` is legal
  and no static pattern will ever name it.
  Both layers are kept, and neither subsumes the other: the dynamic half is the only thing that
  finds an unconventional location, and the static half is the only thing that still hides an
  **abandoned** checkout after Git stops listing it - which is the state a directory nobody uses
  any more ends up in, and the one where hiding it matters most. Nine such directories were on
  disk in this repository when the pair was written.
  The Git call fails open: not a repository, Git missing, or Git slow all answer "no nested
  worktrees" rather than raising, because a file browser must not go offline over a Git that
  was never needed to browse files.
- `.trash` is hidden by default for the same reason and was added in the same release. It is the
  same complaint arriving by a second route: the convention that moves a directory there instead
  of deleting it is exactly what fills it with abandoned checkouts, so a browser that hides
  `.claude/worktrees` and then lists `.trash/orphaned-worktrees/` has hidden the tidy half of the
  problem. Deleted content is also the least defensible thing for a file browser to surface by
  default, and one line in Settings puts it back.
- Global `project_ignore_patterns` and Project-local `ignore_patterns` compose. They filter the
  browser and watcher only, never Git. Settings preserves line breaks while editing and trims
  blank entries only on explicit Save.
  A pattern added to the shipped defaults reaches an **existing** install only through a schema
  migration, because the whole list is persisted per install and a new default is otherwise
  visible to brand-new installs alone - indistinguishable, on every machine that has been
  running swe-mux, from never having shipped it. The worktree patterns arrived that way at
  schema 32; the migration only ever appends, and stops at the 256-pattern ceiling `_validate`
  enforces rather than writing a config that then refuses to load.
  The two halves live one click apart and each names the other: the global list is
  Settings → Projects → Global project ignores, and the per-Project list is Manage projects →
  Repository options → Additional ignore patterns. They are one composed value edited in two
  places, so neither surface may describe itself as the ignore list.
- A file/folder context menu can reveal it in the host file manager, copy either path form,
  copy a file's contents, add its basename to global ignores, or add its Project-relative path
  to Project ignores. Windows reveal selects a file and asks Explorer to foreground its window.
  The tree and search results offer the full action set. An opened file's workspace-tab menu
  repeats reveal plus both path forms, so a file never has to be re-found in the browser.
- An `.html`, `.htm`, or `.xhtml` row additionally offers **Preview in a pane**, and an open
  file tab of that kind carries the same action as a `preview` button in its header. Both
  serve the document's own folder as a static Preview leaf, so its relative assets resolve;
  neither starts a process or a port (`features/processes-and-previews.md`). The suffix, not
  the file's readability, is the test: a page too large for the 2 MiB text editor still
  renders, and withdrawing the action exactly there would be backwards.
- Right-click or guarded touch long-press opens the Files actions; there is no permanent create
  button. **New file** and **New folder** target the clicked directory, the containing directory
  of a clicked file, or the Project root when invoked on empty tree/results space. A naming dialog
  shows that destination. Creation accepts one leaf only, rejects Windows-invalid/reserved names
  and `.git`/`.swe-mux`, requires an existing contained parent, and uses exclusive filesystem
  creation: an existing file, directory, or symlink returns `409 resource_exists` and is never
  changed. A new file opens in its normal pane tab; a new folder clears search, refreshes its
  parent, and expands. Items hidden by ignore rules are still created, with a persistent notice.
- Both path forms are offered because both are the right answer somewhere: the absolute path is
  what pastes into a shell, the Project-relative one is what agents and commit messages use. The
  absolute form is rebuilt against the Project root's own separator, so a Windows root yields a
  backslash path even though the API carries paths as posix.
- Copying contents is bounded at **5,000 lines or 200,000 characters, whichever bites first**,
  cutting at a line boundary and appending a notice naming exactly how much was left behind.
  The bound is not about clipboard capacity (megabytes are fine) but about the destination:
  these copies are usually pasted into an agent prompt, where every line is paid for. The
  notice is load-bearing for the same reason — without it an agent reads a truncated file as
  the whole file. Binary files and anything above the server's 2 MiB read limit are refused
  with a reason rather than copied empty.
- A refused clipboard write (non-secure context, mobile activation loss) parks the payload in a
  recovery panel in the Files view instead of dropping it, so a blocked copy costs one tap.
- `Tab` inserts a literal tab in the plain-textarea file editor. Continuity Markdown surfaces
  handle their own indentation and list behavior.

## Worktree file tabs

- A Map file in the canonical Project worktree keeps the existing `file:<encoded-path>` identity.
- A Map file in another registered worktree uses `worktree-file:<encoded-root>:<encoded-path>`.
- The root and path are encoded independently so delimiters, drive letters, Unicode, and separators round-trip without ambiguity.
- A worktree-file identity expands only file read, image content, revision-checked write, reveal, copy, and leased-watch operations.
- Every expanded operation validates the requested absolute root against the exact current `git worktree list --porcelain` roots for the Project repository.
- A worktree subdirectory, unrelated checkout, removed worktree, traversal path, or symlink escape is rejected rather than falling back to the canonical Project root.
- Equal relative paths in sibling worktrees have distinct resource keys, save queues, cache entries, watch leases, and `project_files_changed.worktree` identities.
- Worktree tabs reuse bounded inspection, image allowlists, Markdown autosave, revision conflicts, and context-menu copy behavior.
- Project notes, Project config, ignore configuration, browsing, Project Actions, and session ownership remain anchored to the canonical Project root.
- A removed worktree leaves its persisted tab in a recoverable unavailable state; it never reads the same relative path from another checkout.
- Commit Log paths are historical locators.
- `Open current file` from Log targets the canonical Project worktree and does not claim to open the historical blob.

## Terminal attachments

- An open Claude or Codex terminal accepts files from OS drag/drop, a copied-file paste, or the
  action rail's **Attach** picker. One browser action may carry up to 10 files. Shell sessions and
  ended agent sessions do not expose the action.
- The daemon copies each file into
  `<workspace>/.swe-mux/attachments/<safe-session-id>/<uuid>-<safe-name>` and creates a local
  `attachments/.gitignore` that ignores the directory contents. `<workspace>` is the registered
  Project root when the session cwd is inside it; a session deliberately launched at an external,
  Git-validated worktree root uses that worktree instead. Runtime and later agent-run cwd
  telemetry are never used for storage selection.
- General files are opaque transport. CSV, TSV, Excel workbooks, PDFs, and source files are all
  accepted, but swe-mux does not parse or convert them. The terminal draft receives the absolute
  path and the agent decides which reader or tool to use. The insertion never presses Enter.
- PNG, JPEG, WebP, and GIF are content-sniffed and keep the native Claude/Codex image-paste path.
  An empty browser MIME type is accepted when the bytes identify the format; misleading image MIME/extension data is refused.
  Attachment insertion waits for the PTY replay to finish and refuses a session still in `starting`, so a file cannot be uploaded and then lost during CLI startup or reconnect.
  xterm's local bracketed-paste flag is not a readiness signal because it can be stale after reconnect.
  If that mirror is false for a native image, the browser emits one explicit bracketed-paste payload around the image reference instead of refusing an otherwise ready session.
- Attachment insertion is always unicast, even when the source pane has terminal broadcast on.
  Files are capped at 25 MiB each; native images retain the tighter 10 MiB cap. A session may own
  at most 32 attachments and 100 MiB total. Files persist across daemon restarts and session
  removal until the user removes them from the workspace; there is no silent TTL cleanup.

## Watch efficiency

- Only open tree directories and parents of open file tabs renew short watcher leases.
- Watches are non-recursive and changes are coalesced. Expanded descendants obtain their own
  leases; closed, collapsed, expired, and ignored directories consume no watcher.
- Watch events invalidate visible resource state. They do not bypass revision checks or turn
  filesystem changes into Git behavior.
- A watch reports the *entries* of its directory, and never that directory's own node.
  `watchfiles` documents only "the path of the file that changed" and normalizes nothing across
  backends, so the granularity is whatever the host reports: inotify and `ReadDirectoryChangesW`
  report the entry, while macOS FSEvents reports at directory granularity and also fires for the
  directory whose mtime the write bumped. `watched_entry_path` drops that companion so every host
  emits one shape. An entry that merely happens to *be* a directory is kept - a new subfolder is
  how the tree learns the folder exists, and it is reported at exactly that path everywhere.

## View lifetime

Project-owned notes, the global Scratchpad, and file editors are ordinary `note`-kind layout leaves with typed resource
IDs. They can share a pane, move between panes, or create a pane-edge split. Closing a
resource tab closes only the viewport: it never deletes the underlying file. Moving a file editor
preserves its unsaved draft.

The file browser is not a leaf. Its expanded-folder set was never layout state anyway — it
persists per Project in the shared `fileTree` settings domain, so it survives the move to the
drawer, a reload, and a different device. A `files:` leaf persisted by an older client is pruned
on read (`workspace-layout.md`).

## Key files

- `src/swe_mux/project_files.py`
- `src/swe_mux/project_watcher.py`
- `src/swe_mux/file_manager.py`
- `frontend/src/ProjectResource.tsx`
- `frontend/src/DelimitedTextViewer.tsx`
- `frontend/src/ImageViewer.tsx`
- `frontend/src/delimitedText.ts`
- `frontend/src/projectResourceCreate.ts`
- `frontend/src/ProjectNoteEditor.tsx`
- `frontend/src/NotesTab.tsx` (the notes collection; hosted by `UtilityDrawer.tsx`, which also hosts
  the drawer's note editor)
- `frontend/src/drawerNotes.ts` (which note the drawer holds, and why one host at a time)
- `frontend/src/layout.ts` (`openAnchorId`, `openTab`)
- `frontend/src/editorText.ts`
- `frontend/src/noteSaveQueue.ts`
- `frontend/src/noteSelection.ts` (selection slicing, message composition, delivery payloads)
- `frontend/src/agentTargets.ts` (which sessions may receive a send)
- `frontend/src/SendToAgentPicker.tsx`

## Relates to

- `projects.md`: registry ownership and portable Project configuration.
- `workspace-layout.md`: placement, movement, and close behavior.
- `history.md`: reopening a terminal-owned note from agent history.
