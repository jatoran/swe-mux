# Changelog

All notable changes to swe-mux are recorded here.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project
follows [Semantic Versioning](https://semver.org/spec/v2.0.0.html).
While the major version is `0`, a minor bump may carry a breaking change; the entry says so
explicitly when it does.

Entries describe what changed for someone running swe-mux, not how it was built.
Internal refactors, test changes, and documentation edits are omitted unless they change
observable behaviour, a supported platform, or a distributed artifact.

The release procedure that maintains this file is [`RELEASING.md`](RELEASING.md).

## [Unreleased]

## [0.5.1] - 2026-12-24

### Fixed

- **The Update button works if you chose a keyboard preset.**
  With a preset such as swemux, vim or tmux selected, the updater downloaded the new version and then stopped before installing it, in every release since 0.2.4.
  Updating to this version works from any of them, because the updater that runs comes with the version being installed.
  `swemux start`, `swemux compact-db` and `swemux install-shortcut` failed the same way when run from the Windows installer's copy, and work again.
- **An update that stops early says so.**
  If the updater ended before it could report a result, swe-mux could show the result of the previous update instead.

## [0.5.0] - 2026-12-24

### Added

- **An inbox for messages between agents.**
  The Queue tab now has two lists: My prompts, which holds what you wrote, and Agent inbox, which holds messages from other agents and the results of watches.
  Something waiting in one no longer holds up the other.
  With auto-delivery on, a Claude or Codex agent that is working can receive these messages during its turn, without touching what you are typing.
  An idle agent is woken only while its input is empty, and several messages reach it together.
- **Agents can wait for a whole group of workers at once.**
  An agent that starts several sessions can ask for one summary when all of them, any of them or a set number have finished, instead of one notice each.
  A worker can report that it completed, failed or is blocked, and a blocked or crashed one is reported early.
- **Agents can share a channel in a Project.**
  Sessions that join a named channel can post to it, mention each other and catch up on what they missed.
- **Ask an agent how much you have used.**
  Agents can now answer how many sessions ran on a model, how many tokens they used and how long they worked, for any period, across every Project.
  Figures come from each session's own transcript, mean the same thing for every harness, and count subagents.
  The answer says when some sessions have not been read yet, and what ran outside swe-mux is only counted when you ask.
  Past sessions are read in the background after the update, newest first, which can take a while on a long history.
- **Schedule groups.**
  A schedule can name a group.
  Each time it starts a session, the session is filed under that heading in the sidebar, and the Schedule tab lists schedules in foldable sections by group, with the ungrouped ones split into Recurring and One-off.
  Which sections are folded is remembered on each device.
- **Agents can run a schedule on demand.**
  The new `run_schedule` tool does what Run now in the Schedule tab does: it starts the schedule once, right away, with its own instructions and model, and leaves its regular time alone.
  The schedule's overlap rule and daily cap still apply, and a run they stop is reported as skipped with the reason.
  An agent may run the schedules it may change, and the run is recorded in the schedule's history with the agent's name.
- **Session groups.**
  Sessions in a Project can now be gathered under a named heading in the sidebar that folds to one line.
  Folded, it still shows how many sessions are running, whether one of them needs you, and whether there is something you have not read.
  Drag a session onto a group or out of it, or use Session group in its menu; drag a heading to reorder groups, and right-click it, or hold it on a phone, to rename it or break it up.
  When an agent has two sessions it started still running, they are grouped under its name by themselves, and the agent stays outside the group.
  An agent can also name a group and move itself or the sessions it started, but never one you placed yourself.
  Grouping changes only the sidebar, not your tabs, and "Group the sessions an agent starts" in Settings → Prompt queue turns the automatic part off.
- **Send a whole queue at once.**
  With two or more messages waiting, the Queue tab has a Send all button.
  It joins them in order, with a line between each, and sends them as one message, so the agent reads everything before it starts.
  A message that is a command, such as `/compact`, has to be sent on its own, and Send all says so instead of sending it.
- **Agents can change and stop each other's schedules.**
  Only the session that wrote a schedule could cancel it, and no agent could edit one, so every correction came back to you.
  An agent can now edit, pause, re-arm or cancel any schedule an agent wrote, through a new `update_schedule` tool and `cancel_schedule`.
  It follows the setting that already lets agents schedule directly, which is on by default; a Project set to approve each agent schedule still does, and schedules you wrote stay yours.
- **Agents can branch and resume conversations.**
  Ask an agent to branch itself and it opens a new session with a copy of its conversation, even in the middle of its work, and gives the copy its own instructions.
  It can branch another session the same way, or a past one, and it can reopen a past conversation and ask it something.
  The original is only read; the branch is told that it is a branch, and both work in the same folder.
  It follows the setting that already lets agents start sessions, so a Project that approves each one still does.
  Branching works in Claude, Codex and Antigravity.
- **Branch a Codex conversation from any finished turn.**
  Codex could only be branched from where it stood, and only while it was idle.
  You now pick the message to branch from, as with Claude, and can branch while the agent is working or after the session has ended.
  Codex copies whole turns, so a branch can start after a finished reply or before one of your messages, but not partway through a turn.
  A schedule can start from a fixed message in a Codex conversation too.
  Needs Codex 0.146 or newer; an older one still branches the way it did.
- **Branch an Antigravity conversation.**
  Branch now works in Antigravity sessions and, as with Claude, you pick the message to branch from; the new session opens beside the old one with the conversation so far.
  The original is left alone, so you can branch while its agent is still working.
  Antigravity copies whole turns, so a branch can start after a finished reply or before one of your messages, but not partway through a turn.
  A schedule can start from a fixed message in an Antigravity conversation too.
  Needs Antigravity CLI 1.5.29 or newer.
- **Schedules show the model they will run with.**
  A schedule that names no model shows the default that applies, and opening it says where that came from.

### Changed

- **Project and group headings are easier to tell apart in the sidebar.**
  Each Project starts with a folder icon and a larger name.
- **A session with many servers takes up less of the sidebar.**
  More than three servers under one session fold into a single row, and a server you have open stays visible.
  Servers started by a test run, such as Playwright's, are no longer listed; Processes still shows them and names the test runner.
- **Ended sessions take up one row per Project.**
  Sessions that have ended, crashed or been stood down are now gathered under an `Ended (3)` row below the live ones; its arrow opens the list, and a red mark means one of them crashed.
  Right-click the row, or hold it on a phone, to remove them all, in that Project or in every Project at once.
  Remove all now includes stood-down sessions, which it used to leave behind.
- **Next and previous session skip ended ones.**
  Spoken session numbers count the live sessions first.
- **Schedule rows are easier to read.**
  Each says when it runs in words, such as “Weekdays 8:45 AM, 4:45 PM”, instead of the cron expression, and a long name wraps to a second line.
- **Agents are told that a model alias follows new releases.**
  The tools that start or schedule a session now say that a name like `opus` runs the newest release each time, while a full model id stays on that release until somebody changes it.
  Before, agents wrote the full id into their schedules, which then kept running an old model after a new one shipped.
  `list_models` lists the aliases too.

### Fixed

- **Claude Code's scrollback is no longer garbled.**
  Recent Claude Code versions stopped using their full-screen display inside swe-mux, even when set to, and older output could then come back as one word per line or mixed with spinner frames.
  swe-mux now starts Claude Code full screen.
  This applies to sessions started after the update; to opt out, set `CLAUDE_CODE_NO_FLICKER` yourself in a launch profile.
- **swe-mux no longer freezes while the disk is slow.**
  Scanning processes, saving notes, reading account limits and checking Git could each hold up every terminal, once for almost a minute.
  They now run outside the part that carries your sessions, which shows the last known state until a new reading arrives.
- **Agent activity during a restart is less likely to be missed.**
  Reports an agent sends while swe-mux is restarting are now kept or retried until it is back.
- **A watch on another session survives a restart.**
  Reloading or updating swe-mux silently dropped every watch an agent had open, so it was never told that the other session had finished.
- **`npm` and other `.cmd` tools no longer stop working in sessions after repeated redeploys.**
  Each redeploy or daemon restart run from inside a session gave new sessions a longer PATH, because the same folders were added again every time.
  After enough of them PATH passed 8191 characters, and Windows' command prompt then ignores it entirely, so `node`, `npm` and every `.cmd` tool stopped resolving in those sessions.
  New sessions now get each folder once, and the daemon removes duplicate folders from its own PATH when it starts.
  Sessions that were already open keep their PATH until they are restarted.
- **`fable` works as a Claude Code model name.**
  Choosing it for a session or a schedule was refused, although Claude Code accepts it beside `opus`, `sonnet` and `haiku`.
- **Token totals are right for past and running sessions.**
  A Claude session showed the tokens of its last request instead of everything it had used, an imported Claude conversation counted some replies several times, and a resumed Codex conversation lost what it had used before.
  Totals now cover the whole conversation, and past ones are corrected from their transcripts.
- **Sessions report their model and token use again.**
  Recent Claude Code versions write new kinds of record into their transcripts, and swe-mux took them for a format it did not understand and stopped reporting the session's model and token use, often for the whole session.
  A fresh Codex session could also miss its model, because Codex names it once at the start of a turn, in the second before swe-mux had confirmed the transcript was the session's own.
  Both now report from the first reply, and a session that already ended without them is filled in from its transcript.
- **Older Codex conversations open, page and resume again.**
  Codex compresses a conversation about a week after its last message, and swe-mux could not read the compressed file, so most Codex sessions older than a week would not open in History, could not be resumed or branched, and their transcript stopped where swe-mux had last read it.
  They now read exactly as before they were compressed, and resuming one works.
- **Codex conversations resumed more than once are no longer cut short.**
  When a resumed Codex conversation continues in a new file, swe-mux lost the thread from the third file on, and every start of swe-mux re-indexed such a conversation from its first file alone: the transcript would not open, and History and search kept only the start of the conversation.
  The whole conversation now reads, and its search index catches up.
- **Claude Code no longer shows as ready right after you send a message with an image.**
  Sending a pasted image, or a message that arrives with an agent's message or a reminder attached, could mark the session ready a second later and keep it that way until the agent's next tool call, up to a couple of minutes, including while it compacted.
  It now stays working until the turn ends.
- **Codex no longer shows as ready while it is still working.**
  Any Codex turn longer than a minute could flip to ready whenever Codex paused to think or write a long change, and messages waiting in the queue could be sent into the middle of the turn.
  swe-mux now goes by Codex's own record of when a turn starts and ends.
  For every agent, when swe-mux can only guess from the screen that a turn is over, it no longer sends waiting messages or announces that the agent has finished.
- **A Resume later message is no longer cut off.**
  The message was pasted into the reopened session, and one that landed while the agent was still starting could lose its first words or its line breaks.
  Claude, Codex and Antigravity now start on the message.
  It still waits in the Queue tab while auto-delivery is off or paused, and during quiet hours.
- **A message queued for an agent that is still starting waits until it is ready.**
  Text sent too early reached the agent damaged, most often in a session that had just been reopened.
  The Queue tab now says the agent is still starting, and the message goes a few seconds after it is ready.
  If a message does arrive damaged, the Queue tab says what went missing.
- **Clicking or tapping in a Codex message moves the cursor there again.**
  Newer Codex versions draw their input box differently, and swe-mux no longer recognised it.
  Copy input works in Codex again for the same reason, and a queued message is no longer held back because swe-mux could not see that the box was empty.
- **A tap on a Codex menu no longer sends it arrow keys.**
  swe-mux could take an open menu such as `/permissions` for a message being written.
- **Clicking or tapping in a Claude message moves the cursor there.**
  When Claude Code is not full screen it does not take clicks, so a tap in the message did nothing, most noticeably on a phone.
  swe-mux now moves the cursor there itself, as it does for Codex and Antigravity, including in shell mode (`!`).
  A tap on a Claude dialog or menu, such as a permission prompt, still does nothing, and a full-screen Claude still places the cursor itself.
- **A Claude limit you reset yourself can be marked as a manual reset.**
  Only Codex offered it. When two providers reset at once, each now has its own answer.
- **Closing a session takes you back to the one you were on before it.**
  Focus often landed on the first tab instead, because the list refreshing while the session shut down put that tab in front.
  It now always returns to the previous session while its tab is open, also in another split, after a page reload, and through a whole run of closes.
- **The Schedule tab opens quickly in a Project with many schedules.**
  A Project with about 200 schedules took around ten seconds to list them.
  They are now read together, paused and finished ones are read when you open their section, and reopening the tab shows the last list straight away.
- **An agent CLI's version is read from its own version line.**
  A warning printed ahead of the version could carry a number of its own, and doctor and the agent inventory then showed that number: Codex, warning about a missing folder named `testpypi-0.4.5`, was reported as Codex 0.4.5.
- **PyPI lists macOS.**
  macOS has run the full test suite as a required check for some time, and the package page now says it runs there.

## [0.4.5] - 2026-12-16

### Added

- **Send feedback.**
  The app menu, the command palette, Settings → General, Getting started and the end of setup open a new GitHub issue with the swe-mux version and the kind of device filled in.
  swe-mux sends nothing itself: you read, edit and submit it on GitHub.

### Changed

- **The last setup page fits on one screen.**
  The way forward stays at the foot of every setup page, the shortcut presets are short again, and the keys a preset takes over fold behind one line for the one you chose.
  Setup opens on its question rather than on Continue later, and the language row lines up with the rest.
- **Getting started leads to your phone.**
  After Start working it shows how far you are instead of "Setup paused", with Connect your phone as the first suggestion.

### Fixed

- **A Codex or Claude Code installed with npm is found.**
  Setup said "Install needed" for a CLI that had never run and whose command is `codex.cmd` or `claude.cmd`, although a session could start it, and `swemux doctor` found it "at None".
  Doctor now also says so when a CLI was used here once and its command is gone.
- **Ctrl+clicking a link in Claude Code opens it once.**
  swe-mux opened the link and Claude Code, which had been sent the same click, opened it again.
  From a phone or another computer the second copy opened on the machine running swe-mux.

## [0.4.4] - 2026-12-08

### Changed

- **A Resume later message now sends itself.**
  The message you write under "Then say" goes to the conversation when it reopens, wherever that conversation has auto-delivery, as the editor always said; before, it waited in the Queue for you to press Send even with auto-delivery on.
  Without auto-delivery it waits in the Queue, ready to send.
  The Queue now names the schedule a message came from instead of calling it an observer.

### Fixed

- **Closing a session no longer answers whatever is on its screen.**
  Ending a session typed the agent's exit command and Enter into it, whatever it was showing: a session waiting on "Do you want to proceed?" approved the command as it closed, so a dev server you never approved started and kept running, a half-typed message was sent with `/exit` stuck to the end, and a question was answered with its first option.
  swe-mux now types the exit command only when the agent is sitting at an empty prompt, and otherwise stops the session without typing anything.
  The same holds when an agent ends a session with `end_session`, and an agent ending itself now gets to finish its last turn first.
- **A dev server an agent started in the background shows up again.**
  Claude Code's background shells, like Codex's, now leave a server they start with no live parent, so it had no sidebar row, no route and no Preview.
  swe-mux now recognises a loopback server by the session it was started from, and keeps showing it after that session ends.
- **swe-mux no longer passes one session's identity to the programs it starts.**
  An app updated or redeployed from inside a session kept that session's id and hook secret and handed them to everything it launched outside a session.
- **The Agent tab no longer reports Claude Code's synced skills as unreadable, and lists them.**
  Every Claude session showed "1 skill entries could not be read" wherever Claude Code syncs skills from your claude.ai account, because the folder it keeps them in was taken for a broken skill.
  Those skills now appear under Skills and commands, as `/anthropic-skills:<name>`, for the account Claude Code is signed in as and no other.
- **Send to agent from a commit review works again.**
  The agent picker opened behind the review, so nothing seemed to happen and every click landed on the review; it now opens on top.
  In any Send to agent picker, the session you choose is now scrolled fully into view instead of being left half hidden at the edge of the list.
- **A review comment reaches the agent with the line it is about.**
  The excerpt sent with a comment on a changed line stopped at the first removed line, so the agent got the lines above your comment and not the line itself; it now gets the line, the lines it replaced and two lines either side.
- **Recent in the Files tab lists the file you just edited first.**
  An edited file that Git had not yet seen staged was dropped from the top of the list and shown by its last commit instead, often weeks old; it now leads the list as modified.
- **`swemux --help` no longer names `mux` and `muxd`.**
  Its first line called them the same commands as `swemux` and `swemuxd`, but swe-mux has not installed those names since August, so the help pointed at commands that do not exist.

## [0.4.3] - 2026-12-06

### Added

- **Antigravity CLI (`agy`) is now a fully supported agent.**
  Start it from the Run menu, or type `agy` in a shell pane, and the pane shows whether it is working, waiting on a permission prompt, or done, with its tokens, model and context use, its transcript in the Transcript tab, its tool calls in Activity, and its past conversations in History.
  A turn you stop with Esc or Ctrl+C, and a permission prompt you cancel, end the turn straight away instead of leaving the pane working.
  The mux tools and the swe-mux skill reach it through a directory swe-mux owns for each pane, so nothing is written into your checkout or your Antigravity settings, and swe-mux never answers its permission prompts.
  Antigravity reports no cost, so none is shown.
- **Antigravity's quota now shows beside Claude's and Codex's.**
  Once `agy` is signed in, the sidebar gets a Gemini row with its 5-hour and weekly windows, and the account popover, Settings → Accounts and Usage & activity → Quota also show its plan and the other limits Antigravity reports, such as the Claude and GPT models it serves.
  swe-mux reads the login Antigravity already keeps and never changes it, so there is nothing to sign in to, save or switch here, and the readings are kept in history with the same reset detection as the other providers.
  Antigravity renews its stored login each time it runs; if you have not used `agy` for long enough that the login expires, the last readings are kept until each window resets, and they turn live again the next time you use it.

- **Agents can now schedule runs themselves, through three new mux MCP tools.**
  `request_schedule` sets up a one-off or recurring run in any Project, starting a new session or resuming a conversation (including the agent's own, so "continue this tomorrow morning" works), `list_schedules` shows them, and `cancel_schedule` withdraws one.
  An agent's schedule may be anything yours may be: any trigger, with or without an end date, and the agent chooses whether a run is skipped while the session the previous one started is still open.
  Every agent schedule names the session that wrote it and is checked against its Project's authority again every time it fires, and an hourly limit on requests per session stops an agent stuck in a loop.
  A new per-Project authority, **Agent schedules** (`schedule_grant`), decides whether agents' schedules arm directly, which is the default, or wait for your approval in the Fleet Queue.
  It only takes effect where the Project has scheduled runs switched on; otherwise every agent schedule waits for your approval.
- **A scheduled resume can now be delivered into a conversation that is already open**, instead of being skipped, and any schedule can be given an end date.
- **A saved account can now be set inactive.**
  Settings → Accounts has a **set inactive** button on every saved account except the live login.
  An inactive account keeps its saved login and all of its history, is no longer polled for quota, and is folded out of the account switcher, the Settings list and the quota views into an inactive group, where **restore** brings it back.
  Switching to an inactive account, or signing in to it outside swe-mux, restores it by itself.
- **The Fable weekly limit now shows how much of it swe-mux used.**
  Usage & activity → Quota splits the Fable limit into swe-mux, not swe-mux and used elsewhere, the same way as the 5-hour and weekly windows, on the account card and in the attribution list.
  It counts only requests that named a Fable model, so work on other models is not booked against it, and the last eight days of stored history are filled in the first time the new version starts.
- **Push alerts can now be limited to the sessions and Projects you choose.**
  Right-click a session or a Project (long-press on a phone) and press **Push alerts** to switch them on or off for just that one; the row shows whether pushes are on and whether that comes from the session, its Project, or the default.
  A session's own choice wins over its Project's.
  A new setting under Settings → Alerts, **Which sessions send push alerts**, picks the default: every session, as before, or only the sessions and Projects you turn on.
  The choice applies on every device, and it only narrows which sessions qualify: a push still needs a subscribed device with alerts and push switched on, and you are told when you switch one on and nothing would receive it.
- **The Schedule tab now shows how many schedules the Project has active.**
  A small count on the tab's button says how many of the current Project's schedules are armed, waiting on your decision, or stopped on a failed run, so you can tell whether a Project runs anything on its own without opening the tab.
  Paused and finished schedules are not counted, and a Project with none shows no count.

### Changed

- **Send now in the Queue tab sends on the first press.**
  It used to ask first when the agent was not ready for a message: the first press showed why, the button became **Send anyway**, and the second press sent it.
  One press now sends, including into an agent that is mid-turn and ahead of a message's own schedule.
  The button turns amber when the agent is not ready, and its tooltip says why.
  A message still cannot be sent into an approval prompt, a question the agent asked you, or a session that has ended; the button is dashed when that applies, and pressing it says why nothing was sent.
  The send-to-agent dialog is unchanged.
- **The Queue tab no longer moves the list when it has something to say.**
  A refused or failed send used to appear as a line above the list, pushing every message down, including the one you had just pressed.
  It now appears over the bottom of the tab and goes away after a few seconds, or when you dismiss it.
  The line saying whether the agent can take a message is now always one line: hover the **ⓘ** at its end, or press it, to see what would clear the block.
- **Queued messages are easier to scan.**
  Each row's edit, copy, more and delete buttons are drawn without boxes until you point at them, an armed message has a coloured left edge, and **Send now** says **Sending…** while a message is being delivered.

- **Scheduled runs no longer stop at three open sessions.**
  The install-wide limit on scheduled sessions counted every session a schedule had started that was still open, finished ones included, so three idle panes anywhere made every other schedule skip its run.
  The limit and its setting are removed.
  Each schedule still skips a run while the session its own previous run started is open, unless you set it to start another.
- **The Schedule tab is reorganised.**
  Schedules are listed under Needs you, Armed, and a folded Paused and finished, and each row is a switch, a name and a countdown, with its actions, details and history shown when you open it.
  A row says when the session its last run started is still open, All projects groups rows by Project, and the editor keeps its less common options under More options.
  Deleting a schedule now asks first, because it removes the run history too.
- **Messages between agents now reach a working session mid-turn by default.**
  A `notify` that does not say when to deliver is written into the target's running turn as soon as that is safe, so the target hears it before it finishes rather than after; the agent CLI takes it at its next turn boundary, so the turn is not stopped.
  An idle target gets it at its prompt as before.
  Where a Project or session has mid-turn delivery switched off, the message waits for the prompt instead and the sender is told why, and a sender can still ask to wait with `delivery: "when_idle"`.
  `delivery` is no longer required, and asking for mid-turn delivery no longer needs a reason.
  The new **Agent messages whose sender names no delivery mode** setting (Settings → Prompt queue, under Mid-turn delivery) changes the default back to waiting.
- **Recently used now follows activity in a Project's sessions, whatever caused it.**
  A Project moves up when one of its sessions starts, wakes for a new turn, resumes after an approval, or receives a message from another session, as well as when you use it yourself.
  That covers scheduled runs, loops and background tasks waking an agent, and any other session started through mux.
  A message still waiting for your approval does not count until it is delivered, and plain shells count when they start rather than per command.
- **A new Project now appears at the top of Recently used**, instead of below every Project that had any recorded use.
  So does a removed Project you add back.
- **Picking a result in the sidebar search now closes the search.**
  Clicking a Project or session in the filtered list brings the whole sidebar back, as pressing Enter already did.
- **Project rows on desktop now always show their options (`⋮`) and Run (`▶`) buttons.**
  Run used to appear only on hover, and `⋮` was hidden on desktop entirely.
- **Usage & activity now reopens where you last left it.**
  Opening it from the sidebar, the account switcher's **view usage**, Settings or the palette returns to the tab you were last on, and to the view you last used inside Agent usage, Quota and Activity, on that device and across reloads.
  A link or command that names a specific tab still opens that tab.
- **Removing a saved account now keeps its quota history.**
  Removal used to delete the account's quota readings, reset history and usage attribution along with its login; conversation history, sessions and transcripts were never touched.
  It now forgets only the saved login, the history stays in the quota views under the account's name, and signing back in to the same account picks its history up again.
  Deleting the history too is a separate, explicit request (`?purge_telemetry=1` on the removal request).
  A second saved copy of an account that is already saved still takes its repeated readings with it.

### Fixed

- **An opencode session started with a prompt now runs it.**
  A session started with its first prompt already given (from a schedule, the configurator, the assistant or an agent's spawn request) closed straight away, because opencode took the prompt for the folder to start in.
  The prompt is now passed the way opencode reads one.

- **Resume later and a prompt template's fields now stay open in the side panel.**
  In a browser that had never opened Notes for the Project, choosing Resume later, or picking a prompt template with fields from Prompts, opened the side panel on the right tab and then switched it to the Scratchpad a moment later, so the schedule draft or the fields to fill were hidden.
  The panel now stays where it was sent.
- **Clicking a `localhost` link to a dev server now previews the server, even when it listens only on IPv6.**
  Vite on Windows, among others, serves `localhost` on `::1` alone, and the preview always looked on `127.0.0.1`, so the link opened a blank page.
  The preview now opens on whichever loopback address the server actually answers on.
- **A new install with pip gets working code navigation again.**
  Version 2.0 of the grammar package swe-mux reads code with changed its interface, and a fresh install picked it up, so the code graph behind the agents' code tools could not read any file and previews fell back to a rougher way of rewriting pages.
  swe-mux now asks for a version it works with.
- **All projects in the Schedule tab now stays selected.**
  Choosing it snapped straight back to the current Project, so schedules in other Projects could not be listed together.
- **Long-pressing on a phone can no longer press a menu row by itself.**
  A menu opens under your finger, so lifting that finger could immediately run whichever row it had landed on, most often Rename on a Project low on the screen.
  This applies to every menu opened by a long press.
- **The address bar now follows a selection made while an overlay was open.**
  Choosing a Project or session from the sidebar search, the palette or another overlay selected it, but closing the overlay put the previous Project back in the URL, so a reload or a copied link opened the wrong view.
- **An agent that says `false` to a yes/no option of a mux tool now gets false.**
  `swemux agent call` sends `key=value` as text, and the tools read any non-empty text as yes.
  So `notify ... dry_run=false` only rehearsed the message instead of sending it, `request_spawn ... watch=false` armed a watch the agent had declined, and `request_land ... report_success=false` reported anyway; the same held for every other yes/no option of the mux tools, including `request_schedule`'s `catch_up`.
  Each one now takes only true or false and refuses anything else before acting.
- **`request_spawn` now tells agents that watching the new session is off unless they ask**, and to leave it off for work they will not follow up, so a spawned session no longer brings back a notice nobody wanted.

## [0.4.2] - 2026-11-06

### Fixed

- **Branching a conversation on desktop now opens the new tab.**
  The sidebar and address bar moved to the new session while the pane kept showing the tab you started from, because the window had already added the new tab in the background by the time the branch finished.
- **Recently used now counts sessions an agent starts through mux.**
  When an agent starts a session in a Project, that Project moves up the sidebar straight away on every connected device.
  This covers `request_spawn`, an approved spawn request from the Fleet Queue, a Project Action an agent or the assistant runs, and a session the assistant starts.
  Scheduled runs and background automation still do not count.

## [0.4.1] - 2026-11-05

### Added

- The website demo now supports English and Simplified Chinese, including walkthroughs, sample conversations and desktop/phone controls.
  Language switching preserves sessions and keymaps.
  The website links directly to the Chinese README and demo.

### Fixed

- Chinese input-method candidate keys no longer trigger application shortcuts, dismiss dialogs or get recorded as shortcut bindings.
  Starting composition cancels an unfinished shortcut sequence.
- Command names, keymap descriptions and keyboard conflict warnings now follow the selected UI language.
- Chinese text and emoji in the simulated demo terminal use their correct cell widths and preserve character boundaries during editing.

## [0.4.0] - 2026-11-05

### Added

- **English and Simplified Chinese in one app.**
  Choose English or 简体中文 during setup or in Settings → General → Language.
  Before a choice is saved, swe-mux follows a supported browser language, falling back to English.
  The saved choice applies to desktop and phone without restarting sessions or discarding drafts.
  Controls, help, accessibility labels, status labels, backend errors, native dialogs, and notifications are translated.
  Terminal output, agent replies, user content, command syntax, and voice-command phrases keep their original language.
- **A Simplified Chinese README**, linked from the English README with installation and setup instructions for the same downloads.

### Fixed

- Native tray labels follow language changes even when successive config writes have the same filesystem timestamp.
- A Windows background-process exit during priority adjustment no longer produces a false containment warning.
- **Agent usage collection no longer freezes the computer.**
  The scheduled refresh re-read every agent transcript you have ever written on every run, on all CPU cores at normal priority, which on a large history could stall the whole machine for seconds every few hours.
  A refresh now reads only the days since the last one and merges them into the cached history; the whole history is read only the first time or when you choose **Rebuild history** (Usage → Agent usage → Source and collection details).
  Every ccusage run now executes as background work the OS enforces: idle CPU priority, at most a quarter of the machine's CPU, very-low disk and memory priority, and on Windows a job that ends any leftover process.
  A scheduled refresh waits while the machine is busy (up to an hour), a refresh request returns at once and the view follows it, and changing the refresh interval or switch in Settings takes effect within a minute.
  How much a short window saves depends on ccusage itself: versions before 20.0.26 still read every Claude Code transcript, and swe-mux now says so with the update command.

## [0.3.0] - 2026-10-29

### Added

- **Restart agent: a fresh process on the same conversation, in the same pane.**
  The session menu, the command palette (`session.restartAgent`) and the leader tree (leader, `s`, `Shift+R`) end the agent CLI and resume its conversation in place, so a CLI update or a changed MCP configuration reaches a session without losing it.
  It refuses while a turn is running, an approval is pending, input is unsent or messages are queued, and says which; a second press forces it after listing what would be lost.
- **A newer PTY supervisor, offered rather than imposed.**
  This release's supervisor fills a gap in a terminal's output instead of skipping it, reconnects to swe-mux by itself after a dropped connection, and no longer waits on a client that stopped reading.
  Replacing the supervisor ends every live session, so an in-app update leaves the running one alone unless you tick the update dialog's box or pass `swemux update --install <version> --with-supervisor-update`, and `swemux doctor` warns while the running one is older.
  The supervisor protocol is unchanged, so keeping the old supervisor is supported.
- **A preview says when another process is listening on its port.**
  On Windows a Python server can start on a port another process already holds without any error, and then never receive a request, so its preview showed the other process's page instead.
  The preview now names every process on the port and which one actually answered, and Processes marks the shared listener.

### Changed

- **Typing keeps working while swe-mux is busy, restarting, or updating.**
  Terminals now run through a terminal gateway, a separate swe-mux process that writes your keystrokes to the terminal itself, so a busy or restarting swe-mux no longer freezes them; "Reload daemon (keep sessions)" no longer interrupts typing at all, and an update or redeploy reconnects each terminal to the new gateway on its own.
  It is on by default and listens on the swe-mux port plus one (Settings → Processes).
  For a phone, Tailscale Serve gains a `/gateway` path beside swe-mux's own when mobile access is set up, and on Windows the firewall check now covers both ports - a rule that admits only the swe-mux port will ask to be repaired.
  Turning it off in Settings → Processes serves terminals from swe-mux itself, as before, which is also what happens whenever the gateway cannot run.
- **Quota history opens on the weekly window over the last 7 days, and says when each percentage was true.**
  The chart's time axis is labelled with days, and a readout under it lists every account's percent used at the moment you point at, tap, or step to with the arrow keys, with the reading's own time and the window's next reset.
  Daily points are labelled as UTC days, a line no longer bridges a stretch with no readings, and the readings list is a table of time, account, and percent used per window.
- **Quota history shows where each rise came from.**
  A lane under the chart marks, for every account, which rises came from swe-mux sessions, which the account's swe-mux sessions do not explain, and which happened while this computer was not using the account at all (another device, claude.ai, or another login); each account's rise over the range is summed by source beneath it.
  Each interval is attributed once from the requests swe-mux sessions billed to that account, so opening or refreshing the chart reads stored results.
  Quota → Attribution lists the same rises, and replaces an estimate that credited any session of a provider to whichever of its accounts moved.
- **Each account says how much of its current window was used here and elsewhere.**
  On Quota → Current the weekly and 5-hour bars fill with what the window has used since it began, split into swe-mux sessions, not swe-mux, used elsewhere, and untracked, with when the window began; the empty rest is what is left.
  Every charted account under the History chart gets the same split.
  The account switcher moves each account's live-session count to its name line, so the quota columns keep the row's full width.
- **Heavy background work runs in a second process.**
  A worker process owned by swe-mux now samples processes, walks for conversations and keeps the telemetry ledgers, so that work no longer competes with your terminals for the daemon's time.
  It restarts by itself if it fails; Settings → Processes → **Run bulk work in a worker process** turns it off, and the same work then runs inside swe-mux as before.
  A start no longer re-reads every conversation (on the development machine, 1,481 summarized per start, now 133), the code graph re-parses only files that changed instead of the whole tree, and each checkout's Git state is read when it changes instead of every five seconds.
  Settings → Processes also gains **GIL switch interval** (1-20 ms, default 5), for measuring a fleet unlike the one the default was chosen on.
- **The Transcript tab opens on the newest messages** and loads older pages as you scroll up, asking only for what changed since its last reading; a tool call's input loads when you open it.
- **History opens a conversation on the row you clicked**, with Resume usable at once, and pages its messages instead of parsing the whole transcript first.
- The sidebar's resource row reads live sessions, system CPU and RAM; the process count is in the popover it opens.
- Alerts says under its interrupt counter that permission prompts never spend the daily budget.
- The PyPI package declares keywords matching the repository's topics.

### Fixed

- **A Claude Code session no longer shows as working after it compacts itself while idle.**
  Claude Code now compacts a quiet conversation on its own before its prompt cache expires, and swe-mux read the summary that compaction writes as a new prompt, so the session blinked as working until you opened its tab.
  The summary no longer starts or splits a turn, which also stops a compaction in the middle of a turn from restarting that turn's timer.
  When a working session's screen shows no sign of the agent's prompt, swe-mux now asks the agent to redraw it, which is what opening the tab used to do.
- **Removing many worktrees at once no longer freezes swe-mux or gets it restarted.**
  Each removal used to start its own background deletion of every removed checkout in the repository, so removing a few dozen in a row ran that many deletions of the same files at once, and they took every thread swe-mux uses for background work.
  Everything else waiting on those threads stalled, including the signal the desktop app uses to tell a busy swe-mux from a hung one, so it restarted a swe-mux that was only busy.
  One background deleter now handles every removal in turn, the desktop app's liveness checks no longer wait behind other work, and the Git watcher sorts a deletion storm a folder at a time instead of a file at a time, which took it from minutes of work to about a second.
  When background work does back up, `daemon.log` now says so (`executor_saturated`) and names what is holding it.
- **A removed worktree holding a file named like a Windows device is now deleted.**
  A file such as `nul.json` or `con.txt`, which Git Bash and WSL create without complaint, could not be deleted through ordinary Windows paths, so the removed checkout around it stayed on disk and swe-mux retried it at every start.
  Removed checkouts are now deleted in a form Windows does not reinterpret, which also reaches paths longer than 260 characters.
- **A queued message is no longer refused because you typed into the session and deleted it.**
  The queue used to block any delivery once anything had been typed since the agent's last turn, so typing a line and erasing it held every message as "you typed in this terminal" until the next turn ended.
  It now reads the composer off the screen of any pane showing the session: an empty composer lets the message through, and text still sitting there blocks it with "there is unsent text in this agent's composer", including text typed while the agent was working.
  The sidebar's unsent-input mark is corrected from the same reading, so a word delete, a slash menu, or an erased draft no longer leaves it standing, and text recalled with `↑` now raises it.
  **Copy input** on an empty composer no longer copies the agent's placeholder hint (`Try "…"` on Claude Code, "Ask Codex to do anything" on Codex).
- **Reading a repository's diff no longer locks it.** The Git panel's line counts ran `git diff`, which takes `.git/index.lock` to refresh the index even when told not to take optional locks. In a large repository that read could hit its 4-second limit while holding the lock, and the lock it left behind blocked every commit there until someone deleted it by hand. Every read swe-mux makes now leaves the index alone.
- **A one-point dip in a quota reading is no longer counted as a reset.** Codex sometimes reads a point or two lower inside the same window and climbs back, and each dip was booked as a fresh climb from zero, so a 57% to 56% dip added 56 points of usage to that account's attribution. Stored attribution is recomputed once at the next start.
- **Quota → Attribution loads again.** Its request carried two query strings and was refused on every load.
- **The desktop app replaces a killed daemon as soon as it exits.**
  It used to re-issue the kill at every check and charge each one to its restart budget, so a hung daemon that took four minutes to die was replaced six minutes after that.
  A tray **Restart daemon** that fails now says so instead of doing nothing.
- **The Git panel stops re-running line counts it cannot finish.**
  A checkout with thousands of changed files started two diffs on every read that were killed at the 4-second limit; the failure is now remembered and retried after ten minutes, and that checkout's ignore rules no longer vanish when its ignored-file listing passes 16 MiB.
- **swe-mux no longer freezes for about four seconds the first time anything asks for voice status after a start**, while it looked for installed speech models.
- **Codex telemetry events keep their real time.** Codex sends an empty event time, and every such event was being filed at 1970.

## [0.2.9] - 2026-09-25

### Added

- **Phones can have their own session top bar layout.**
  Settings → Session top bars has a Desktop/Mobile switch; a phone uses the desktop layout until you edit its own, and **Use desktop layout** goes back to following it.
- **Server previews can follow edits.**
  A preview of a development server gets a `live` toggle that reloads the page when it, or anything it loaded, changes on the server.
  It is on by default for plain file servers (`python -m http.server`, `http-server`, `serve`, `php -S`) and off for dev servers that reload themselves, which a second reload would reset.
- **The terminal's font family is a setting.**
  Settings → Appearance → Terminal font takes a family list such as `JetBrainsMono Nerd Font`, which is what makes prompt-theme and agent-CLI icons render as glyphs rather than boxes.
  Whatever you enter is placed ahead of the default stack rather than replacing it, so a typo or a font the viewing device lacks falls back to the terminal you had.
  The field says whether each name is installed on the device you are typing on, since the setting is shared by every device and fonts are not.
  Saving re-fits every open terminal in place; nothing is restarted.

### Changed

- **The Project menu opens the Run menu.**
  Right-clicking a Project in the sidebar (or tapping its `⋮`, or the Project name in the mobile top bar) now starts with a `Run` row that expands into the same Run menu the `▶` buttons open: harnesses and launch profiles, worktree sessions, plugin panes and the Project's tasks.
  With a mouse it opens on hover, beside the row, with the Project menu still open underneath; on touch, tapping it opens the Run menu.
- **Name your Claude and Codex accounts.**
  Settings → Accounts gives each saved account a name field; whatever you type there is what the account switcher, Settings, the usage views and the session rows show instead of its email.
  Clear the field to go back to the email, and an account without a name follows its login if you sign it in again with a different address.
  Session rows' "Provider account" field now names the Claude or Codex account a session was started under, and only calls attention to it when one provider has more than one account in use.
- **Settings search finds settings, not every keyboard shortcut.**
  The shortcut table and the note editor's chord list no longer fill the results; when a search matches shortcuts, one row at the end says how many and opens the Keyboard shortcuts page with its own filter already holding the search.
  Searches also understand common other names: "dark mode" finds Theme, "hotkeys" finds Keyboard shortcuts, "zoom" finds the interface scale, "tailscale" finds the tailnet listener, among 193 aliases for 65 settings.
- **The sidebar footer's Settings cog is gone.**
  Settings opens from `menu → Settings`, the `settings.open` command, or any setting link; the cog duplicated the menu row beside it.

- The note editor's font controls under Settings → Notes are now titled "Note editor typography" and say they apply to notes only.
  They were the only "Font family" field in Settings, and a terminal font typed there did nothing, before and after a restart.

### Fixed

- On a phone, Settings search results span the panel instead of the narrow search box, so labels and where they live are readable.
- **A preview opens at the page the agent printed, not the server's directory listing.**
  A preview was known only by host and port, so once swe-mux had noticed a server, clicking a link to `http://127.0.0.1:8766/page.html` dropped the path and opened `/`; clicked before that, the path became the preview's base and broke its absolute asset paths.
  The page is now kept separately and followed by the pane, and refresh, copy, external open and capture use the page on screen instead of returning to the root.
  A preview saved with a path in its base is converted on the first start.
- **The desktop app no longer freezes on a preview of swe-mux's own address.**
  Registering swe-mux itself as a preview made the preview's link rewriting loop forever inside the app's own renderer.
  swe-mux's ports are now refused as preview destinations (a copied `/preview/…` link still opens its preview), the rewriting is bounded, sandboxed previews render in their own process, and a hung or crashed window is reloaded with every preview paused until you ask for it (tray: "Reload window (previews paused)").
- **A long-running daemon on a busy fleet no longer slows down with uptime.**
  Process evidence is written only when it changes, off the event loop, and the plugin event dispatcher no longer rebuilds its duplicate filter on every event.
- **Branching a Claude conversation "after" its last reply resumes at that reply.**
  The branch copied Claude's own resume checkpoint, which is written lazily and named a point mid-turn, so the new pane opened inside a tool call without the reply it was cut after.
- **Codex conversations are tracked through replacement, branching and resume.**
  Starting a new thread in a Codex pane rebinds the pane to it only when the running CLI is proven to be that pane's own; Branch uses `codex fork` and binds the fork's own conversation rather than the parent's; Resume reopens the original rollout under its visible name; and forked or rolled-back Codex histories read correctly in the Transcript tab and search.
  Copying the last reply always fetches it fresh and refuses an answer from a conversation the pane has since left.
- **A refused land no longer stands over work that landed by hand.**
  The Git map kept showing a refusal whose branch had been rewritten and landed outside the queue, because the commit it named was later pruned; it now clears once the branch's current tip is on the trunk, or once the commit and the branch are both gone.
- **A large fleet no longer makes the daemon read as hung when several agents start at once.**
  Every session waiting for its CLI's first transcript record used to walk that project's transcript directory on the event loop twice a second, and every switch-watch tick resolved every live session's working directory the same way; seven fresh Claude sessions in an 836-file directory pushed request latency past the desktop app's health probe for 45 seconds, and the app terminated a daemon that was serving traffic.
  The walk now runs in a worker thread and one listing serves every session in that directory for a second; path resolution is cached.
  `/api/diagnostics/background` reports the scan cache (`transcript_scans`), and a walk slower than a second is a WARNING in `daemon.log` naming the directory.
- **A daemon whose local listener died is repaired instead of abandoned.**
  On Windows, one connection reset during a blocked event loop made asyncio close the loopback listening socket for good: the daemon stayed alive and answered on its Tailscale address while nothing on the machine could reach it, for as long as the desktop app's restart budget was spent.
  A guard now checks every listener every two seconds and rebinds one whose socket closed, with an ERROR in `daemon.log`, a line in `lifecycle.log`, and counters under `listener_guard` on `/api/diagnostics/background`.
- **A restart no longer opens the database against the daemon it is replacing.**
  The successor's store phase used to run on the event loop and, on a restart started from the tray, without waiting for the previous daemon to finish writing; measured at 62 seconds of a blocked loop behind a 54-session predecessor, during which health could not answer and the listener above was lost.
  Every start now has a `predecessor-drain` phase that waits, off the loop and reported like every other phase, for the previous daemon to exit (up to 60 seconds), and the stores open in a worker thread with each slow open named in `daemon.log`.
- **The desktop app no longer kills a slow daemon as if it were hung.**
  Its recovery monitor now reads the daemon's heartbeat: a daemon whose event loop is still turning gets three minutes of missed probes before it is replaced, the probe itself waits five seconds rather than one, a replacement that stays healthy for two minutes restores the restart budget, and a daemon that starts while another live one still holds the recovery record no longer takes it over (which is what turned one slow start into three failed replacements and an exhausted budget).

## [0.2.8] - 2026-09-09

### Added

- **Each session row and top bar can show what the agent's own status line shows.**
  The reasoning effort in force, the permission mode, and the provider's 5-hour and weekly limits are new row fields, alongside the CLI's own context window size and cost figure where it reports one.
  Codex reports these through the rollout it already writes.
  Claude reports them only through its status line, so swe-mux tees it: when you already have a `statusLine` configured, the per-session settings run your command unchanged and forward the same snapshot to the daemon afterwards.
  Where you have none, nothing is configured, because any custom status line changes Claude's footer and that choice stays yours.
  A field a harness never reports draws nothing, and the sidebar's cost no longer reads `$0.00` for a session whose harness reported no cost.
  Codex context pressure now uses the CLI's own formula, so the row reads what the footer reads.
- **The working directory has three spellings.**
  Settings → Appearance → Session rows → Token style chooses the folder name (the default), the path inside the Project root, or the full path; a placed top-bar `cwd` item may choose its own.
  A placed top-bar `context` item likewise carries its own rendering - percentage, gauge, or both - instead of inheriting the sidebar's indicator arc and drawing nothing.
- **The Queue tab is badged with the focused session's pending count**: draft, armed, blocked and delivering messages, on the drawer's tab strips and the collapsed desktop launcher, capped at 99+ and carried into the button's accessible name.
  It is an accent tint rather than an amber pill, because a message you staged yourself is not an alert.
- **The empty workspace stage has a Run button** that opens the Run menu, on desktop and on the phone alike, so the four ways to begin it names are reachable without a right-click.
- **Device mode.**
  Settings → Appearance → Device mode chooses Auto, Mobile or Desktop for this browser only, and applies at once.
  Auto now keeps a touch-first device on mobile controls and the mobile layout when its screen is wide: an unfolded phone or a tablet in landscape no longer flips to desktop splits, hover-only chrome and a docked sidebar because its width crossed a breakpoint.
  A laptop with a touchscreen stays on desktop.
- **The desktop app recovers a daemon that has died or hung.**
  The tray process watches the daemon it started and relaunches a confirmed crash after four seconds of failed probes.
  A daemon that was ready and has answered nothing for 45 seconds is replaced only after the desktop has verified that every live session is held by the PTY supervisor and none was spawned in the daemon's own process, so terminals pause during the swap and resume afterwards rather than being lost.
  A daemon that is still starting is never counted as failed, an intentional quit or a redeploy suppresses recovery, and after three replacements in ten minutes it stops trying and leaves the tray's "Restart daemon (keep sessions)" as the manual control.
  Every transition is written to the lifecycle log.
- **The desktop command rail can be hover-only.**
  Settings → Actions → Action rail → "Only show the desktop rail on hover" (`rail_hover_desktop`, off by default) takes the rail out of the pane: the terminal keeps the rows the rail used to occupy, and the rail slides up over the bottom of the terminal while the mouse is there.
  Revealing it never resizes the terminal.
  It stays up while one of its panels is open - the complete-row popover, a drop-up, a pad's dial, arranging - and while a chip has keyboard focus, and it does not appear under a drag or over the jump-to-latest chip.
  Desktop only: a phone's rail is its keyboard, and a touch tablet has nothing to hover with.
- **Right-clicking the desktop rail opens its own menu**: open this row's complete list of actions, configure the rail in Settings, or toggle hover-only without opening Settings.

### Changed

- **Stall diagnostics no longer risk crashing the daemon they are diagnosing.**
  The previous sampler let `faulthandler` walk every thread's frames from a C thread while they changed, and on 2026-09-07 that took the daemon down mid-stall.
  A Python sampler now reads owned frame references every 250 ms, writes bounded stacks to a rotating `loop-stalls.log` after three seconds without progress, and states its own limit: a native call holding the GIL can prevent sampling, and the diagnostics endpoint reports `capture_mode` so an absent stack is never read as an absent cause.
- **The "daemon is not responding" banner says what to do.**
  It now reads "Reconnecting. If this persists, use the desktop tray to restart the daemon", because a missed probe cannot tell a stall from a crash and the page cannot promise that sessions survive one.
- **The account switcher's stranded-session notice is one line, not a paragraph.**
  Each Codex login that a switch left live sessions on is a collapsed "N live sessions still on X" that expands on a click; it can be dismissed for now, or silenced with "never show this again", which persists per device profile and is undone under Settings → Accounts.
- **Agent Context's memory rows scroll in their own box.**
  Sixty learned memory files used to make the Memories disclosure the whole Instructions tab and push the preview a screen below the row just picked; each provider's rows are now capped and scroll inside their own box, with the heading and "showing N of M" line kept outside it.
- **The source tarball no longer carries operator-private drafts.**
  Every sdist from 0.1.0 to 0.2.7 packed the whole checkout, including launch drafts and an outreach tracker under `.docs/marketing/`, because every artifact check read only the wheel.
  Those files have moved out of the public tree, the sdist declares them excluded, and the release gate reads the built tarball against that declaration before publishing.
  The wheel and the desktop bundle were never affected.

### Fixed

- **Console windows no longer flash on Windows while Claude refreshes its status line.**
  The status-line tee runs your own status command from the frozen app's hook helper, which has no console of its own, so every refresh - including the ones during a tool call - opened a visible window for the shell it started.
- **The top-bar settings preview draws a placed context metric.**
  The preview session used a made-up backend that no harness capability matched, so the bar previewed empty while the real one drew fine.
- **The session title can be removed from the pane top bar.**
  Settings → Appearance → Session top bars refused to remove it and put it back on every load; every item is now removable, the title is offered again under the row's add controls, and the pane's fault marker stays visible at the head of the bar when the title is gone.
- **Switching the command rail off or on in Settings reaches an open pane immediately**, rather than on the next unrelated change to that session.

## [0.2.7] - 2026-09-06

### Changed

- **Usage and Fleet activity are one dialog, Usage & activity, and Resources is now System.**
  What an agent consumed and what it did were split across two dialogs that were opened for the same question, so Overview, Agent usage, Quota, Activity and Automation now sit together, and Processes, Network and Storage stay behind System, which is host inspection rather than agent behaviour.
  Every existing command id still resolves, so saved keybindings and voice navigation are unaffected: `usage.open` opens Overview, `usage.quota` opens Quota, `fleetActivity.open` opens Activity, and `resources.open` opens System.
  The three kinds of spend are still never summed - a transcript estimate is not a subscription bill, metered automation cost is not a token estimate, and a quota percentage is not money - and the observed-agent subset stays labelled and collapsed inside Automation rather than presented as a second agent total.
- **Both dialogs work at phone width.**
  Mobile gets a full-screen layout with a section selector and visible secondary tabs instead of a desktop dialog squeezed sideways; the date range stays on screen and the remaining filters move into a disclosure that says how many are active.
  Large counts read as compact `K`/`M`/`B` with one decimal, and the exact number is one tap, hover or keypress away.
  A section you are not looking at is unmounted and issues no background reads, so opening the dialog no longer fetches every endpoint to show one of them.
- **A run in Activity carries the name you gave it.**
  Historical runs were listed by identifier while the session they came from had a title, and the join is by exact run id rather than a session fallback, so a rolled-over session can no longer lend its name to an earlier run.
- **Trends, models and quota history are readable rather than dense.**
  Trends have a fixed height and place points by date, with a period selector as the keyboard and touch alternative to hitting a chart point; models are ranked across the selected period with the selected model's own history beside the breakdown; quota Attribution states that it is showing a bounded sample of the latest 500 movements rather than everything.
- **swemux.dev's feature videos are yours to control.**
  Every capture on the site plays, pauses and seeks, and the site now serves partial content, so dragging the scrubber fetches the part you asked for instead of the whole file.
  The captures were retaken without the tutorial cards, pointer effects and callouts that had crept into them, and the audio samples are gone.
  Nothing about the update check changed: it remains a once-a-day request for `version.json` with no identifier attached.
- **The public roadmap distinguishes what shipped from what is planned.**
  Native Linux and macOS desktop apps and their installers, and broader plugin capabilities, are listed as planned rather than implied to exist.

## [0.2.6] - 2026-09-06

### Added

- **A factory reset, in Settings → Maintenance.**
  It returns the install to its first-run state: configuration, Projects, history, the database, notes, prompts, plugins, stored credentials and logs stop describing this machine, and the next start comes up on onboarding with nothing carried over.
  Nothing is deleted - every entry is moved into `.trash/factory-reset-<timestamp>/` inside the data directory, so the old install stays recoverable until you remove it yourself.
  Your repositories are never touched: a Project's committed `.swe-mux/` folder and any worktree checkout are reported rather than removed, because a worktree may hold the only copy of uncommitted work.
  Running it ends every live session and restarts the daemon, which is the only moment the data directory has no open handles into it, so it asks for consent first and says so.

### Changed

- **Settings' Diagnostics tab is now Maintenance**, because it holds both halves of the same errand: understanding an install, and stopping having it.
  Everything that was on the tab is still on it, and a link or a saved deep link to the old id still resolves.
- **First run is four short pages: Experience → Agents → Projects → Keymap.**
  Recent project folders are discovered in the background while you choose agents, and are added only when you ask for them; **Start working** then opens the shell or agent you picked.
  Permissions, model access, voice, desktop integration, phone access and the UI tour are optional follow-ups rather than steps to get through, and **Getting started** in the sidebar resumes whatever is unfinished.
  Back and Continue later preserve your non-secret choices.
- **Create project asks for a name, a folder and - if you have Groups - a group, and nothing else.**
  It states that global defaults are selected, and leaves automations, agent authority, backend and launch profiles to Project settings and Automation Policy after the Project exists.
  The practical difference is that a new Project now *follows* your install-wide defaults as you change your mind about them, instead of copying whatever was in effect the minute it was created.
  Globally enabled setup commands still run after registration, in their configured order, and the form names them; a failure is reported and never undoes the Project.
  Existing Projects and restored Project records keep the explicit decisions they already carry.
- **Verification sits directly under the key fields in Settings → Model provider**, where the thing being verified is.
- **The mobile Draft composer gives its height back to the draft.**
  The title bar that repeated the session name is gone, the footer is about two thirds of its old height, and Insert is joined by **Copy** - a draft written on a phone is often written to be taken somewhere else, and there was no way to get it out except through the terminal.
  Typing past the composer's height no longer jumps the view to the top on every keystroke, the text no longer reflows sideways as it grows, and flinging a long draft no longer scrolls the session behind it.
- **The install instructions name the commands a current install actually ships.**
  The published pages and the Windows installer still told new users to run `mux` and `muxd`, which have not existed since 0.1.x - the commands are `swemux` and `swemuxd`.
  The same sweep corrects three claims that had gone stale: an ordinary install has needed no `[desktop]` extra since 0.1.5, there is no one-time shortcut prompt, and the two chords worth learning are `Ctrl+Shift+Enter` and `Ctrl+Shift+P`, not the `Ctrl+Alt` pair the README named, which no shipped preset can bind.
- **swemux.dev now counts requests for the update manifest, and the privacy page says so.**
  Nothing your install sends has changed: it is the same once-a-day `GET` of `version.json`, with no query string, no header, no cookie and no identifier, and `update_check_enabled` still turns it off entirely - which also removes you from the count, because the request is then never made.
  What is new is at the other end. The site adds 1 to a daily total when that file is asked for, and the counter stores two values and no others: the constant text `version-check`, and the HTTP status of the response.
  No address, no user agent, no country, no referer, and nothing derived from any of them - not "kept briefly", but never written, so there is no record of you to lose or to be asked for later.
  It is the only path on the site that is counted; pages you read are not.
  The reason it exists is that a project with no telemetry otherwise has no way to tell whether anyone still runs it a month after installing, and the reason it is this small is that guessing is a better trade than identifying anybody.
  The whole thing is nine lines in `worker/index.js`, the [privacy page](https://swemux.dev/privacy/) describes it in the same terms, and a test fails the build if that data point ever grows a field taken from the request.

### Fixed

- **Pressing Continue during setup before agent detection had finished disabled every CLI it then found.**
  An unresolved detection was recorded as a deliberate choice to enable nothing, so a fast first run could leave you with every installed harness switched off while `claude` was still being suggested as the default.
  An unfinished detection now records nothing and erases nothing, and a deliberate "none of these" survives leaving setup and coming back to it.

## [0.2.5] - 2026-09-05

### Changed

- **The Git drawer's landing strip is called Auto-merge, and explains itself on a repository that has not set it up.**
  It used to show three status cells reading "Not configured · Idle · Queue clear" on every repository with no verification command - two cells of nothing beside the one that mattered, in a vocabulary you had to already know.
  It now collapses to one line, `AUTO-MERGE · not set up for this repository`, and expanding it says what the feature does in plain terms: swe-mux merges the trunk into your branch, runs this repository's checks there, and merges the branch onto the trunk only if they pass - and if they fail, nothing moves.
  Setting it up is one button, **Copy setup prompt**, which puts a prompt for an agent on the clipboard instead of filling the pane with the text of it; the full text is still one disclosure away, and the prompt still ends by telling that agent it cannot approve what it wrote.
  The prompt sets up *this* repository, which is what it always did - the disclosure that said "setting this up in another repository" named the wrong one.
  The verification editor no longer unfolds itself over a repository that has no command yet, because a form is not an explanation.
- **"Landing" is now "auto-merge" everywhere it is read.**
  The strip, the button on a worktree row, the bulk action, the Automation policy row, the Project authority rows and the Harnesses setup switch all say auto-merge; the word names what happens to the branch rather than this project's own jargon for it.
  Nothing an agent, config file or keybinding names has changed: `mux.request_land`, `/api/land`, `land_queue_enabled`, `land_grant`, `land_verify_grant` and the palette command ids are all exactly as they were.
- **Settings → Diagnostics leads with the version you are running.**
  The section previously called "Software updates" is now **swe-mux version**, sits at the top of the tab, and states the running version outright rather than leaving you to infer it from "This is the latest release" - which says nothing while the update check is off, and reads the same on a copy that cannot reach the update manifest.
  The switch, Check now and Install are unchanged and still there.

## [0.2.4] - 2026-09-05

### Added

- **One-press updates for the desktop app, on any install.**
  The update banner and Settings → Diagnostics → Software updates now carry an Install button.
  It opens a dialog that says what the update will do before you confirm - how this copy is installed, how much of the app is rewritten, and whether your live sessions survive - and then downloads the release, verifies its hash against the published manifest, and replaces the app in place around your sessions.
  This works for a copy installed with the Windows installer and for a portable unpack, not only for a source checkout: the swap now ships inside the release (`swemux update-apply`), so no checkout and no `uv` are needed.
  A copy installed with the installer has its Add/Remove Programs entry brought up to the new version afterwards.
  The first upgrade from 0.2.3 or earlier is still the installer, because those releases do not carry the updater; every upgrade after it is a press.
- **A release that replaces the PTY supervisor asks first, and says what it costs.**
  Replacing the supervisor ends every live terminal session, so such a release is never installed behind your back: the dialog says so before anything is downloaded (naming how many sessions are running), the install is refused until you press "End every session and install", and the CLI needs `--accept-supervisor-update`.
  Declining keeps everything running until you choose a quieter moment; the downloaded release is kept, so accepting later costs no second download.
- `swemux update --plan <version>` prints what installing that version would do without downloading it.

### Changed

- The release archive now carries the PTY supervisor and console client bundles beside the app bundle, so an in-app update refreshes the console client too and can replace the supervisor when you consent to it.
  Older archives still install.
- A release also publishes its `bundle.json` beside the archive, which is what lets the dialog answer the supervisor question before the download.
- The installer clears the in-app updater's rollback and staging directories when it upgrades or uninstalls, so a fresh install never rolls back into an older release.
- The progress chip during an update says "Installing update" rather than "Rebuilding app", and after a consented supervisor replacement the restart overlay says the sessions ended rather than that they are held.

## [0.2.3] - 2026-09-05

### Added

- **A resumable setup experience, shared across browser, desktop, and phone.**
  Setup now covers the experience tier, model provider, harnesses, existing accounts, project folders, and desktop integration before offering the UI tour.
  Continue later preserves progress in Getting started, a collapsible sidebar section above Usage that also holds optional first steps, documentation, and the live demo.
  Individual steps can be dismissed and restored, and Help can bring back the whole section.
- **Guided model configuration before enabling Automations.**
  Choose OpenRouter or a compatible local or hosted endpoint, store any required key, review cheap, standard, timeline, and assistant models, and set spending limits inside setup.
  Endpoint and model-role checks must succeed before activation; local servers can use one model without an API key.
  Deferring this step explicitly continues with Deterministic and leaves model setup available for later.
- **Project suggestions from native harness history and capture of existing logins.**
  Select recently active project folders from a checklist, with duplicate paths and worktrees grouped and unavailable folders identified, or browse for a folder manually.
  Choose the default harness for new sessions and save an already-signed-in supported account for usage and quota tracking without signing in again.
- **A choice to reuse retained settings or start with fresh global preferences.**
  Fresh setup backs up preferences before resetting them and preserves Projects, repository files, history, accounts, credentials, and connection addresses.
  Help and `swemux setup --restart` reopen this choice; `swemuxd --new-user-profile NAME` provides separate data and a separate local port for first-use testing.

### Changed

- **Experience tiers now set the global automation defaults Projects inherit, as well as the master switches.**
  Automations includes the Deterministic defaults, while explicit Project choices and unrelated global customizations remain respected.
  Setup and Settings show the defaults and their changes before applying them.
- **Desktop and phone integration are guided setup steps.**
  Desktop setup checks actual Start Menu, desktop, and sign-in registrations and offers the missing choices without a competing native prompt.
  The phone guide includes private access, HTTPS setup, connection refresh, and a QR code.
  Worktrees move to optional advanced exploration, while adding a Project and launching a first session are first steps.
- Installation instructions and the startup banner now explain how to launch the browser or desktop interface, add shortcuts, and return to setup.

### Fixed

- Initial configuration failures retry instead of silently hiding setup until another setting changes.
- First-step cards no longer appear twice or occupy the empty workspace behind setup.
- The UI tour follows setup, preserves its current step when deferred, and shares progress across clients instead of unexpectedly restarting in the desktop WebView.
- Model-dependent project options and grant controls require completed provider and model setup, and refresh in place after successful verification.


## [0.2.2] - 2026-09-05

### Added

- **A canonical activity ledger, and the fleet's own telemetry feeding it.**
  Tool calls, turns, runs, model requests, compactions, skill activations, and test outcomes are reduced into one provenance-preserving ledger under `<data_dir>/telemetry/` - monthly segments, content-free evidence (hashes, sizes, locators, never tool output), field-level source precedence with every contributing observation linked, exact closed-day rollups, and additive versioned migrations so a data directory written by an older build is upgraded on open rather than failing on the first write.
  Legacy telemetry and native transcripts are imported non-destructively and kept; nothing is deleted.
  `canonical_telemetry_native_otel_enabled` (Settings → Usage) hands each new Claude Code and Codex session an OTLP exporter pointed at the daemon over authenticated loopback; the contracts were measured against Claude Code 2.1.259 and Codex CLI 0.153.0, identity attributes are dropped and content attributes hashed before anything is stored, and every provider event name is counted per harness version so a renamed attribute shows as drift instead of silence.
  Resources → Fleet activity reads the ledger: exact totals over the selected window, cohort, backend, and layer; a tool-call audit down to its evidence; a collection-health readout with per-backend field coverage and parser signatures; deterministic inefficiency candidates with their denominators; and JSONL/CSV exports (`GET /api/telemetry/v2/export/{kind}`) that carry evidence identifiers and source locators.
  Schemas 3 and 4 (2026-09-03) finished the roadmap: every call carries its evidence quality and the approval wait it paired from request to resolution; a run's start says whether it was declared or estimated; closed hours are rolled up beside closed days so a 24-hour window is exact; skills, verifications, and compactions have daily rollups; Claude, Codex, OMP, Pi, and OpenCode native stores are reconciled straight into the ledger every five minutes and per run on demand (`POST /api/telemetry/v2/reconcile`); Codex's own metrics (`codex.tool.call` and its siblings) are exported to the daemon and compared per run against the ledger's count; a `codex.sandbox_outcome` verdict is a denied call whose cause stays named; and every displayed total names its range, cohort, denominator, and coverage.
  The view gained Project, model, family, outcome, and evidence-quality controls, an aggregate → calls → run → turn → evidence drill-down, skill and verification tabs, cohort comparison that refuses to compare cohorts differing on a dimension the split does not name, review buttons whose verdict is the only feedback a finding collects, and a legacy tab with a shadow comparison against the old `tool_events` table (`canonical_telemetry_legacy_dashboard_enabled`, on until an operator turns it off).
  Measured on 2026-09-03 at ten million calls, which is what forced schema 4: the quality readout is rolled up like the tool and workload figures, a page's exact count is summed from rollups, the repeated-call finding reads per-run counts the write path keeps, and a dimension filter is kept on the time index; every dashboard view answers from rollups under the 200 ms gate and every detail page under 500 ms, ingestion adds no measurable event-loop lag at two thousand observations a second, and a 24-hour live window audits call by call against the providers' own records (`tools/telemetry_audit_window.py`).

- **A stalled daemon now says where it was stuck, and the fleet no longer outranks it.**
  When the event loop stops for three seconds or more, every thread's stack is dumped to `<data_dir>/loop-stalls.log` from a thread that needs no GIL, and the stall is explained once in `daemon.log`, kept in `mux.db`, and shown under `stall_watchdog` on `/api/diagnostics/background` - including whether a canary thread was starved too, which separates synchronous work on the loop from a native call holding the GIL.
  Session process trees run below normal priority and the daemon runs above it (`session_process_priority`, `daemon_process_priority`), so a wave of concurrent builds slows the builds rather than the person at the keyboard.
- **Reading a Project's config file no longer blocks the daemon.**
  Every Projects poll read each Project's `.swe-mux/config.toml` on the event loop; the stall watchdog caught that read blocking for 6.6 s on a disk saturated by concurrent builds, and it now runs in a thread.
- **Daemon subprocesses are spawned off the event loop, and the health endpoint no longer stats the served frontend on every poll.**
  asyncio starts a child synchronously on the loop that asks, and the stall watchdog caught that call holding the daemon for 23.5 s while a build saturated the disk; every helper the daemon runs - git queries and mutations, Tailscale, the firewall check, hook commands - now runs on a spawn loop on another thread, with callbacks, request context, and cancellation preserved, and commands a person is waiting on take a lane of their own so a poller's stuck spawn cannot hold them.
  A git query whose output exceeds the daemon's cap is refused rather than shown clipped.
  The served frontend's identity is answered from the last reading for a few seconds instead of a stat per request.
- **The UI says when the daemon is not answering.**
  A slim banner appears after two missed health probes, counts the seconds, and clears on the first answer, so a stalled daemon reads as stalled rather than as a crashed app.

### Fixed

- **An upstream rate limit no longer reads as a broken schema, and is retried.**
  OpenRouter answers an upstream refusal with HTTP 200 and a body carrying only an error, so the call failed as "structured response must be an object" and - because 200 is in no retry set - was never retried, leaving a ledger row with zero tokens and no provider.
  The embedded status is now adopted whenever it names a real one, and the call takes the same bounded equal-jitter backoff any honest 429 would have; a body that answered and merely annotated the answer with an error is still an answer, and an unrecognisable code is handed to the caller's own ladder rather than guessed at.
  Measured over two days before the fix: 30 of 79 session-title calls lost this way, and one session that never got a title at all.
  The same frame on the streaming path used to leave the assistant answering a rate limit with silence; it is now raised, and retried only while nothing has been spoken.

## [0.2.1] - 2026-09-01

### Added

- **swemux.dev now carries an interactive demo of the real app.**
  The landing page runs the unmodified frontend against an in-page fake daemon, on a desktop frame and a phone frame that mirror one fleet, with a guided walkthrough and seven further scenarios - the prompt queue, orchestration, previews, landing a branch, the command palette, keymap presets, and the assistant - that label the parts of the screen they are talking about.
  Nothing in it listens, speaks, or reaches a real daemon.
- **Automations now have an install-wide default that new and existing Projects inherit.**
  The Automation → Policy matrix's Global cell gained a `default` checkbox beside the existing "off everywhere" lock, with a line under it saying how many Projects that default actually reaches ("12 inherit · 3 custom") before you click it.
  A Project that never wrote an automation down follows the default and keeps following it as you change your mind; a Project that wrote one still wins.
  The per-Project control gained a third position, `Follow global`, so a Project can go back to inheriting instead of being pinned to whatever it was set to once.
  `scan_timeline_auto_enable` - whether a new conversation arms the timeline by itself - inherits the same way.

- **The plugin marketplace now has one validated public catalog and a real website.**
  `/plugins/` and the in-app browser share exact-commit manifests discovered from the `swe-mux-plugin` GitHub topic, with explicit official/community labeling, release tags, permissions, platforms, runtimes, licenses, and install commands.
  The catalog executes no plugin source, excludes invalid repositories, refreshes through the site deploy workflow, and falls back to the unreviewed live GitHub topic inside the app if swemux.dev is unavailable.
- **Managed plugins retain their release channel.**
  Install and update now store the requested channel or ref, the selected tag or branch, and the resolved commit separately.
  `--ref latest` follows the newest GitHub release on each explicit update, while a literal tag remains pinned.

### Changed

- **Add project inherits your automation defaults instead of asking you to choose again.**
  The three starting-set checkboxes are now one summary line - what the new Project will run, and that it came from the install - which expands to a per-automation panel for changing individual rows for that Project only.
  Only a row that actually disagrees with what is inherited is written into the Project, so a form you never expand writes nothing and the Project keeps following your defaults.
  Where the install has no opinion at all the free analysis set is still pre-ticked, so a fresh install's first Project is not empty; once you have set a default either way, the form stops second-guessing it.
  The model-backed and agent-autonomy sets stay explicit checkboxes: one can bill and the other hands agents real authority.
- **"Adaptive session title" is now "Re-title on scope change".**
  It re-titles a session when its scope changes, and it is not what names a session in the first place - that is the Session titler, an install-wide switch on the Automation dashboard that runs whatever a Project opted into.
  Both were described as "session titles", which made declining the model-backed automations look like declining session titles.
- **The Files tab now opens files into itself, as tabs, instead of into a workspace pane.**
  A second rail below `File Explorer | Recent` holds what you have open; a plain click on a tree row, a search hit, or a Recent row lands there, and the side panel stays open over the session you were reading.
  A file moves into a pane on request - `⇥` beside the rail, `Open in a pane` on its tab or on its row in the tree, ctrl/cmd-click on a row, or the row drag that already worked - and it lives in exactly one of the two places at a time.
  This also fixes a real cross-device fault: opening a file used to insert a tab into the Project layout, which is shared, so browsing files on a phone permanently rearranged the desktop's panes.
  Open files are remembered per Project on the device, capped at eight, evicted by least-recent use, never evicted while they hold unsaved edits, and marked and guarded when they do.
- **Plugins is now a first-class app-menu destination.**
  The row opens plugin management directly, while Project-scoped plugin tools remain in each Project's Run menu.
- **Plugin marketplace selection now fills an immutable release tag, and manual installation exposes an optional ref field.**
  Expanded plugin details show the selected channel and resolved revision, while acquisition, approval, and enablement remain separate.
- **The account switcher's quota rows are narrower.**
  Each account's `5h`, weekly, and Fable figures sit closer together, divided by a hairline instead of a bullet in a wide gap, with a small breath between a percentage and its reset time, which there was none of before.
  Percentages still line up across stacked accounts.
- **The default desktop command rail leads with what a terminal has no key for.**
  Approve-once sat fourth, spending a visible slot on a control that is inert except while a turn is asking; the front of the row is now attach, both clipboard directions, the code fence, the resume command, Branch, clipboard history, and the skills picker.
  Copy-input renders its label rather than an icon that shared a silhouette with Copy reply.
  Your own rail configuration is untouched.

### Fixed

- **`swemux plugin validate` is now genuinely local and works in CI without a running daemon.**
  It calls the same canonical parser used by the daemon and still executes no plugin code.
- **A linked plugin whose manifest identity changed can still be uninstalled.**
  Uninstall no longer reloads a broken or renamed manifest merely to disable and unregister its existing record.
- **The desktop app is no longer reported as one of its own sessions' orphaned processes.**
  Rebuilding and relaunching the app from inside a swe-mux session left the desktop window attributed to that session; when the session ended, the live UI appeared in the process fleet as a suspected orphan with Terminate offered on it.
  swe-mux now recognizes its own shell, daemon and PTY supervisor by identity rather than by descent, and the terminate actions refuse a process that is swe-mux itself regardless of what the fleet believes owns it.
- **The "swe-mux runtime" row now reports swe-mux's whole footprint.**
  It counted only the daemon and its descendants, so the desktop window, its embedded browser, and the supervisor were reported as nothing at all.
- **Switching Claude accounts no longer tells you that your running sessions kept the old login.**
  The account switcher put the same sentence under every non-selected account's session count: "Switching is not retroactive - a session keeps the login it started with until it is restarted."
  That is true of Codex, whose CLI reads its login once at startup, and false of Claude Code, which re-reads its credential file when the file changes and sends its next request as the new account.
  The daemon now declares per provider whether a switch reaches sessions already running, and the notice says which: a muted "started under X, spending the selected account now" for Claude Code, whose only stale surface is its own `/status` line, and the amber "keeps spending X until restarted" for Codex.
  The Settings disclosure says the same, and the `selected` audit entry records which of the two the live sessions got.

## [0.2.0] - 2026-08-31

### Added

- **`swemux agent` - the mux fleet tools over a second transport.** Inside any swe-mux
  pane, `swemux agent tools` lists exactly the tools that session may call and
  `swemux agent call <tool> key=value ...` calls one (`key:=value` for JSON-typed values,
  `--input` for a whole JSON object). It authenticates as the calling session with the
  credentials every pane already carries and speaks to the same endpoint the MCP client
  uses, so it inherits every authority check, budget, and provenance record - and it is a
  pure passthrough, so new tools appear in it with no CLI change. A new per-harness
  "Agent CLI" toggle sits beside the MCP one under Settings → Harnesses → Fleet access;
  with both capabilities off, that harness's sessions hold no fleet surface at all and the
  daemon refuses their tokens. Every agent pane now carries `MUX_SURFACES` naming what it
  holds, and the shipped skill teaches whichever surface is present. In exchange, the
  session-acting operator commands (`swemux send`, `kill`, `spawn`) now refuse requests
  from an agent session's pane and name the agent surface instead.
- **`await_session` - wait for another session inside one tool call.** The synchronous
  sibling of `watch_session`: it blocks until the target leaves working and holds a settled
  state, ends, or a bounded timeout elapses - and the timeout is a normal result carrying
  the current state, so a caller re-calls to keep waiting without ever outliving its own
  tool-call timeout. Nothing is staged or delivered; the answer is the call's return value.
- **`request_spawn` can now watch, place, and model its spawn in one call.** `watch:true`
  arms the settle watch you would otherwise arm separately (deferred through human approval
  on the draft path), `pane:"split_horizontal"|"split_vertical"` asks the first browser
  viewing the Project to open the new session in a split beside it, and an omitted `model`
  now genuinely takes the target Project's new `default_agent_models` table (Projects →
  Repository options, or `.swe-mux/config.toml`) before falling back to the CLI's own
  sticky default.
- **Monitoring agents now hear their answers without a human pumping the queue.** An open
  settle watch holds the watcher's auto-delivery grant open for the watch's own lifetime
  (previously any watch longer than the idle window lapsed the grant, and the notice
  arrived with nothing to deliver it), and any authenticated mux tool call now counts as
  the "somebody is reading this" evidence that resets the consecutive-send cap - so an
  orchestrator that reacts to notices by acting, rather than by writing replies, no longer
  goes silently deaf after three deliveries.
- **First-run setup asks the questions that used to wait for Settings.** The tier page now
  carries a live-previewed theme picker and a Customize fold-out with two new axes: an
  **agent autonomy** level (Supervised / Assisted / Autonomous - whether queued messages
  deliver themselves, and under how wide a set of caps) and one checkbox per switch the
  chosen tier sets, applied atomically with the tier through the same daemon-owned policy
  route (`POST /api/experience-tier` now takes `autonomy` and `overrides`;
  `GET /api/experience-tiers` serves the tables the panel draws). The agents page gains an
  install-wide **fleet access** choice - MCP + CLI, MCP only, CLI + skill, or none -
  answered once instead of per harness. And setup now ends on a **first steps** page: the
  same three-quest card the empty workspace shows, so finishing setup hands off into the
  guided voice, worktree, and phone setups rather than closing on a blank stage.
- **The command rail can be switched off per device class.** Settings → Appearance →
  Action rail: `rail_enabled_desktop` / `rail_enabled_mobile`, both on by default,
  hot-applied, and offered during first-run Customize. Turning one off hides the whole
  rail there (on mobile that includes the pinned Send button) while the configured layout
  is kept and comes back untouched.

- **The first launch of the Windows desktop shell offers to add itself to the Start Menu and
  to start when you sign in.** A wheel cannot create a shortcut and nothing runs after
  `pip`/`uv`, so `swemux install-shortcut` was a command nobody knew to run. Asked once per
  install whichever way you answer, never for the installer's own build, and never when a
  Start Menu entry already exists. It writes no desktop icon; that stays a choice in
  Settings.
- **`swemux start` runs the daemon in the background and returns once it is serving.** For
  the browser-only case, for Linux and macOS where there is no desktop app, and for
  iterating from a checkout: closing the terminal does not stop it, `swemuxd --shutdown`
  does, and a daemon that is already serving is reported and left alone. It is the only
  command that starts a daemon, and only when typed - `swemux ls` against a stopped daemon
  still says so.
- **A daemon started where you can see it opens the UI in your browser.** Gated on a
  terminal actually watching the process, which is what keeps it out of every start that
  should not do this: the tray's own daemon child, `swemux start`'s detached child, a
  restart successor, and a login task are all non-TTY and unaffected. `--no-browser` on
  either command, or `SWE_MUX_NO_BROWSER` for a caller that cannot pass a flag.

### Changed

- **The side panel leads with Notes and Files, and the default rails differ per device.**
  On a fresh install (or a device that never rearranged its tabs) the utility drawer's
  default order is now Notes, Files, then the session block - the two surfaces that are
  useful before a single session exists come first. The deterministic tier's default also
  puts the Activity tab away, since everything that feeds it is model-backed and off in
  that tier; choosing Automations brings it back. The Action rail's shipped layout is now
  a desktop row of mouse-verbs (copy surfaces, paste, approve, Markdown helpers, the
  pickers) and two mobile rows that keep the terminal keys, modifiers, and pads - lifted
  from a long-lived daily-driver configuration instead of one identical row on both.
  Existing arrangements and rail layouts are untouched; defaults only ever apply where
  nothing was stored.

- **`notify` now requires the `delivery` argument** (`"when_idle"` or `"now"`, and `"now"`
  requires a reason). With a silent default, senders never weighed whether the target
  should hear them before or after finishing its current turn; now the choice is made at
  every call. The message size cap also rose from 4,000 to 8,000 characters - a real task
  brief with acceptance criteria did not fit, and what got trimmed was the constraints.

- **On Windows, `swe-mux` now works on a plain `uv tool install swe-mux` or
  `pip install swe-mux`, with no terminal, no extra and no download.** `pystray` and
  `pywebview` moved out of the `desktop` extra and into ordinary dependencies, marked
  Windows-only. Previously every install got the `swe-mux` launcher - it is a GUI entry
  point, so it opens no console - while an install without the extra got a launcher whose
  only behaviour was to fail on a missing import, into a message box, with both suggested
  remedies leading back through a terminal. Over 2.4 MB of pure-Python packages. The
  `swe-mux[desktop]` spelling still resolves and now adds nothing, so existing scripts keep
  working.
- **The `mux` and `muxd` aliases are gone. The commands are `swemux`, `swemuxd` and
  `swe-mux`** - one per program, which is the floor. `mux` is shared with at least one
  unrelated tool in the same category, and on a machine with both, PATH order silently
  decides which one a typed `mux` runs. Shipping a launcher under that name is what creates
  the collision rather than what survives it; not occupying it leaves nothing to shadow.
  If a `swemux` ever is unreachable, `swemux doctor` and the daemon's own startup hint say
  so by name rather than leaving you to guess.
- **The Windows installer now ticks "Start swe-mux when I sign in" by default.** A
  multiplexer that has to be launched before it can watch anything is answering the wrong
  question at sign-in. It starts hidden in the tray and the tray menu turns it off in one
  click. The desktop-icon box stays unticked.
- **`swemux install-shortcut`'s run-at-login entry can finally be created from the UI.**
  Settings → General → Desktop integration lets you choose which of the three shortcuts to
  write - Start Menu, Desktop, Start with Windows - where before it always reported all
  three, could remove all three, and could only ever create two. The only way to turn on
  run-at-login was the tray menu, which a phone or any remote client cannot reach.
- **"Start with Windows" in the tray menu now reads both mechanisms it can be turned on
  with.** A run-at-login entry created by `swemux install-shortcut --startup` or by Settings
  is a `shell:startup` shortcut, and the menu item only consulted the registry - so it
  showed "off" beside a swe-mux that demonstrably did start at sign-in, and turning it "on"
  left two entries racing to launch the same app. Either one now counts as on, and turning
  it off clears both.
- **`swemuxd` now prints where the UI is and how to stop it**, instead of a bare
  `======== Running on ... ========` line that happened to carry the URL. Nothing runs after
  `uv tool install` prints its executable list, so a daemon's first line is the only place
  those facts can be given. It also names the thing Ctrl-C does not do: Ctrl-C detaches and
  leaves supervised sessions running, and `swemuxd --shutdown` is what stops everything.
- The Settings → Desktop integration group no longer offers to download the desktop shell,
  because there is nothing left to download. It reports whether this environment can run the
  tray and, when it cannot, the reinstall command for how this copy was installed.

### Fixed

- **Turning the per-harness Agent CLI toggle off is now reported as restart-scoped**, like
  its MCP and instrumentation neighbours. It was documented and rendered as needing a
  restart while the daemon classified it as hot-applied, so the response claimed an apply
  that never reached already-built adapters.

Everything in the following group came from one testing session on a clean Windows 11 machine
that is not the development host, which is the first time swe-mux had been run on one. They
share a cause: a property of the development host was written down as a fact about Windows.

- **Claude Code sessions report their lifecycle again on machines without Git Bash.** The
  hook command named the interpreter in the MSYS form (`/c/Users/...`), which only Git Bash
  can run. Where Claude Code dispatches hooks through PowerShell instead, all eleven events
  failed with `CommandNotFoundException` and took status detection, history, the prompt queue
  and approvals with them - while the session kept running and looking healthy. The path is
  now written `C:/Users/...`, the one spelling PowerShell, Bash and cmd all execute, and it
  reaches the shell unquoted (a space is removed via the 8.3 short name, because at command
  position PowerShell reads a quoted string as a string rather than a program).
- **`swemux doctor` now fails when an agent session has never reported a hook.** The failure
  above was silent and total, and was found by a human reading the CLI's stderr. It reports
  only sessions this daemon spawned, so a daemon restart does not flag every healthy session.
- **A prerequisite that is installed but not on PATH is no longer reported as missing.**
  Detection equated "on PATH" with "installed", so a machine with Git installed and Tailscale
  installed *and connected to a tailnet* was told to `winget install` both. Tailscale's
  Windows installer never adds its directory to PATH, so that was every GUI install of it -
  and it silently disabled Tailscale Serve, `tailscale cert` and the direct TLS listener with
  it. There are now three states rather than two, the off-PATH remedy names PATH instead of
  an install, and detection looks in the default install locations.
- **Settings → Diagnostics has a Re-scan button and a per-tool path override.** Re-scan
  re-reads PATH from Windows before looking again, because a daemon inherits its environment
  once at startup and would otherwise keep reporting a tool installed five minutes ago as
  absent, with nothing saying why.
- **Install instructions are per-platform.** A Linux user missing Git was told to run
  `winget` and sent to a `/download/win` page.
- **`uv` is on the prerequisite checklist**, since managed integrations are installed with it.
- **The Edge TTS integration installs without uv when there is a real Python to use.** uv is
  still preferred and still tried first, because `uv venv --python 3.12` can provide the
  interpreter as well as the environment - which is the only thing that works on a machine
  with no Python, or in the frozen desktop app where `sys.executable` is the bundle rather
  than a Python. A source install with neither uv nor that problem now falls back to
  `python -m venv` and pip, installing the same pinned version from the same index. Where
  neither is possible the refusal names both remedies instead of only naming uv, and a
  Debian machine missing `python3-venv` is told that specifically.
- **A Windows 11 machine without WSL stops spawning `wsl.exe` every 30 seconds.** Windows 11
  ships that binary whether or not the subsystem is installed, so availability was a
  guaranteed false positive; the stub then blocked, because the daemon runs windowless, and
  was tree-killed at an 8s timeout on every status poll, forever. Availability is now a
  registry check and no WSL command inherits the daemon's stdin.
- **Voice setup works on Python 3.13 and 3.14.** `uv tool install` picks the newest CPython
  on the machine, and the pinned voice closure had no wheel spaCy could load on 3.14, so
  local voice dead-ended at "no wheel this interpreter can load for: spacy". The pins now
  cover 3.12 through 3.14, CI checks the closure against each of them rather than only the
  3.12 it pins, and the refusal names the interpreter and the supported range instead of
  reading as a broken package.
- **Downloads verify TLS against the OS certificate store.** The Kokoro pronunciation model
  failed with `unable to get local issuer certificate` against github.com on a machine whose
  browser reached the same URL: Windows fetches most roots on demand and Python's reading of
  the store only sees the ones already fetched.
- **The Edge TTS install no longer throws away 80 seconds of work to report a timeout.** It
  checks it can reach PyPI before building anything, and separates "cannot connect" from
  "cannot verify". Its verification step - which imports the package and makes no network
  request at all - had a 20s budget that a first-ever import on a cold, scanned filesystem
  could not meet; it is now 120s and says what it was actually doing.

## [0.1.5] - 2026-08-30

### Added

- **swe-mux now ships an agent skill, embedded in every install.** `swemux --skill` prints
  the copy matching the running release, and `swemux install-skill` writes it into the skill
  directories agent CLIs actually read - two writes inside a checkout cover every registered
  harness, with no third-party tool and no registry. The skill teaches an agent the
  in-session environment check and where the current contract lives (the mux MCP tools, or
  `swemux --help`); it deliberately enumerates no commands, so it cannot go stale between
  releases. Installing into the per-user skill roots, which reach every agent you run
  anywhere, prints the exact paths first and proceeds only under `--yes`; `--remove` takes
  back only files the installer can recognize as its own.
- **A PyPI install can now gain the tray, the native window, and shortcuts without
  reinstalling.** Settings → General → Desktop integration installs or removes the Start
  Menu and Desktop shortcuts, and acquires the desktop shell's dependencies on one press -
  about 2.4 MB, verified against pinned hashes on the same path that fetches the speech
  libraries, never anything without an explicit press. One of those dependencies publishes
  no wheel at all, so the acquirer gained a pinned-sdist case with a strict rule: the
  archive is extracted, never built - nothing from it is ever executed, and an sdist that
  would need a build step is refused. The tray starts inside the desktop app, so after
  acquiring you launch (or restart) `swe-mux` once; every surface says so. On platforms
  with no desktop app the whole group is simply absent.
- **First run now asks how much swe-mux should do.** Three experience tiers, phrased as
  three genuine products: pure terminal (real terminals, nothing watching - no hooks, no
  status detection, no fleet plumbing), deterministic (transcripts, live status, managed
  harnesses, the agent fleet surface; model-free), and automations (adds the scan timeline
  and the model-backed observers, under your budgets). A tier is a batch of defaults,
  never a lock: everything it turns off stays one switch away, the choice is re-applyable
  and reversible from Settings → General, and existing installs are never stamped with a
  choice they did not make.
- **The empty workspace now offers three first steps instead of nothing.** A quest log on
  the empty stage points at the three setups that cannot finish in one screen: voice
  (opens the guided setup), isolated worktrees, and connecting a phone. It is capped at
  three by design - it will never become a todo list - the voice entry completes itself
  when voice is set up, and dismissing an entry is permanent, on every device.
- **Voice setup is now a guided walk.** Settings → Voice gains "Guided setup" (also in the
  command palette and by voice: "set up voice"): pick the engine, watch the one-press
  download's three progress lines, test the microphone where a permission prompt is
  visible and explained, and hear one spoken sentence at the end. Every step drives the
  same controls Settings already has, so nothing new can drift.
- **The side panel's default density follows the chosen tier.** A pure-terminal install
  opens with five panel tabs (Actions, Files, Notes, Git, Alerts) instead of ten; the
  agent-layer tabs stay one right-click away, exactly as before. Only a device that has
  never touched the panel visibility menu follows the tier default - any choice you have
  made, including showing everything, is never overwritten.
- **Agents can be handed the skill automatically, per harness.** A new "Fleet access"
  control in Settings → Harnesses phrases the choice as capability - may agents in this
  harness's sessions see the fleet, and how do they learn they can - with MCP tools, the
  skill file, both, or neither. The two routes are deliberately not symmetric and the
  control says so: for Claude the skill travels as a session-scoped plugin from the mux
  data directory and nothing is written into your Projects, while for codex, pi, omp, and
  opencode it is written into the Project's `.agents/skills/` at session start, because
  those CLIs read skills from nowhere else. Automatic delivery is off by default -
  swe-mux does not write into your checkout unasked - and turning it off later stops the
  writes without deleting anything.

### Changed

- **A session row now reports the whole time that session has worked**, not just the length of
  its current turn - the sum of every completed turn the record was willing to report, so a
  measurement it refused as "the last turn" is not quietly admitted into the total either.
  Context is also coloured on a finer ramp: the old one's first step arrived at 70%, by which
  point the decision it exists to inform - carry on in this thread or start a fresh one - has
  already been made for you.
- **The account switcher's quota figures line up.** Each provider's rows now sit under one set
  of headed columns rather than being printed as a sentence per account, so several accounts can
  actually be compared against each other. The Git drawer's refresh also shows that it is
  reading rather than appearing to have finished.

### Fixed

- **A transcript's Copy and Select controls no longer sit on top of the timestamp they were
  meant to clear.** They were drawn at rest on every reply, sized against a gutter that predated
  the read-aloud markers. They now appear when asked for: on hover or keyboard focus with a
  pointer, and one at a time by tapping with a finger, which has no hover.

- **The daemon starts tens of seconds faster when its database has grown large.**
  Every start used to re-verify the whole of `mux.db` before serving anything - a full-file
  read whose cost is the size of the file, measured at 60-84 seconds of every cold start
  against a 3.36 GB database, more than the entire rest of the startup sequence. The full
  verification now runs only when it can tell you something new: after the previous daemon
  died uncleanly (a crash or an external kill - the one signal that says the file's history
  is suspect), or when the last passing check is more than 24 hours old. Every other start
  runs a milliseconds header-and-schema probe instead, which still catches the
  gross-corruption class that used to stop the daemon coming up at all, and still quarantines
  a bad file before anything opens it. The trade, stated plainly: a corrupted page deep
  inside a cleanly-managed file can now go unnoticed for up to a day rather than until the
  next restart. Each start logs which check it ran and why, and deleting
  `mux.db.last-verified.json` beside the database forces a full check on the next start.

## [0.1.4] - 2026-08-30

### Added

- **The Windows installer now installs `swemux` and `mux`, and puts them on your PATH.**
  0.1.3 added those names for people installing from PyPI and said plainly that the installer
  shipped no command-line program; it does now. The installer writes a third directory beside
  the app and the PTY supervisor, holding the two launchers and nothing else, and adds that
  one directory to your user PATH - no elevation prompt, because the whole install is
  per-user. Open a new terminal afterwards: Windows tells Explorer about the change, and a
  console that is already open never hears about it. It is a tickbox on the setup wizard, on
  by default, so a machine whose PATH you curate by hand can decline it; declining installs
  the commands anyway, and `swemux doctor` says where they are. Installing a newer version
  over the top leaves PATH exactly as it found it - one entry, never two - and uninstalling
  removes that entry and nothing near it, with a `%USERPROFILE%\bin` coming back as a
  variable rather than as whatever it meant at the time. `swemuxd`/`muxd` are deliberately
  not part of this: the application already is the daemon and starts one when you launch it.

### Changed

- **Notes and Markdown files draw one more indent guide.**
  The editor they share moved to Continuity 0.2.40, which draws a guide at the first indent
  level as well as the deeper ones. Indent guides are on by default in swe-mux, so this shows
  up on every nested list without anything to turn on; Settings → Text editor still turns
  guides off entirely if you would rather not have them. Nothing else about the editor changed.

### Fixed

- **`swemux doctor` no longer reports three critical faults on a healthy install.**
  Run from the new command-line client, the checks that ask whether the daemon can start were
  asking it of the wrong program - the client deliberately contains no daemon, no browser UI
  and no terminal backend, all of which live in the application beside it. Those rows now say
  so and point at where the daemon actually is.
- **Opening the Agent tab no longer stalls when a recorded directory is on a filesystem that
  is not reachable.**
  Claude's `~/.claude.json` keeps an entry for every directory it has ever run in, and finding
  the one for your session used to ask the filesystem about each of them in turn.
  A recorded directory can name anywhere you have ever worked - a drive that is no longer
  attached, a share on a machine that is off, a WSL distribution that is stopped - and Windows
  does not answer for those quickly, it retries.
  On one machine with 183 recorded directories, one of them a stopped WSL distribution, a
  single request took 367 seconds.
  Path comparison now settles the ordinary case from the directory names alone, and any
  question it does put to the filesystem is given a deadline and its failure remembered, so an
  unreachable location costs a moment once instead of a minute per entry.
  Sessions starting up were on the same path and were delayed the same way.

## [0.1.3] - 2026-08-29

### Added

- **swe-mux now installs as `swemux` and `swemuxd`.**
  The old `mux` and `muxd` are unchanged aliases of the same two programs, so nothing you have
  already written needs updating.
  The new names exist because `mux` is shared with an unrelated tool, and on a machine carrying
  both, whichever installed last is the one your shell finds.
  This applies to installs from PyPI; the Windows installer ships no command-line program yet,
  and an operator who wants one alongside it can `uv tool install swe-mux`.
- **A frontend fix can now reach an installed app without replacing it.**
  `mux ui-overlay` packages the built frontend as a hash-verified overlay the daemon
  prefers over its bundled copy, at about 11 MiB against the ~370 MiB a full application
  update rewrites.
  The overlay is pinned twice - to the release and to a hash of the daemon's own route
  table - and an overlay that does not match the running backend is refused rather than
  served, because a frontend that disagrees with its daemon about which endpoints exist
  fails arbitrarily rather than legibly.
  Reverting to the bundled copy is one action.
- **Signing in to a provider account now starts from the account switcher.**
  It could previously switch between saved accounts but not add one, so an install with
  nothing saved showed "No saved accounts" beside a `manage...` button - the one screen a
  new install always reaches, and the one with no way forward on it.
  A sign-in also outlives the request that began it.
- **An agent can name the model for a session it asks to spawn.**
  Three of the five harnesses had declared model selection unmeasured; running their CLIs
  found all three accept a model flag, so this was being refused on a majority of harnesses
  because nobody had read `--help`.
  What the session actually started with is checked afterwards rather than assumed.
- **Agent authority can be set once for every Project.**
  Fifteen Projects previously meant fifteen editors to say one thing, with no way at all to
  say it about a Project whose own file already held a value.
  An install-wide default now reaches unset fields and an install-wide ceiling caps every
  Project, and may only narrow.
- **Agent instruction files can be linked into a session's context and unlinked again.**

### Changed

- **The desktop application is about 111 MiB instead of about 400 MiB.**
  The on-device speech closure - spaCy, CTranslate2, onnxruntime, misaki and their
  dependencies, roughly 277 MiB - is no longer shipped.
  Both speech features are off by default, so every install was previously downloading it,
  and letting the operating system scan it, for a capability it had not been asked to
  provide.
  It is now acquired on an explicit press, from pinned URLs verified against pinned
  SHA-256s, in one action that reports each part separately.
  A user who never enables voice saves about 289 MiB of download and disk; a user who does
  downloads about 193 MiB rather than 400 MiB.
- **An update now writes only the files that changed.**
  Measured across two real consecutive builds, 97.9% of files and 92.3% of bytes were
  already present and are reused in place rather than rewritten - which matters twice,
  because a file that is not rewritten also keeps the verdict the operating system's
  scanner already gave it.
  A whole-archive checksum is still verified before anything is staged, and an update that
  cannot reuse enough falls back to replacing the application outright.
- **A Project can trust its own agents' edits to the verification gate.**
  A branch that edited `.worktree-verify` refused its own land every time, and approving it
  was a per-digest act a human had to perform first - a routine edit here, so it stalled
  work on a review nobody was really performing.
  A gate edited by any other author still refuses and presents its bytes.

### Fixed

- **Voice could refuse to start on a page that had been open a long time, and say the daemon was
  at fault.**
  The voice status was fetched once when the page loaded, and a page that lost that one request
  never asked again - so every later attempt was refused with "daemon transcription is
  unavailable", a claim about a daemon it had never successfully reached and did not re-ask
  before refusing.
  The desktop application is what paid for this, because its page is opened once and kept for
  days across daemon restarts and updates, while a browser tab gets reloaded and quietly repairs
  itself.
  The status is now re-read whenever the event stream reconnects and again by the attempt itself
  before it refuses, and the reason is written where you can read it instead of appearing as a
  bare `error`.
- **The desktop application now decides its own microphone permission.**
  It previously inherited whatever the installed WebView2 runtime happened to do with a request
  nobody answered, for whatever address the embedded browser had been pointed at, and remembered
  that answer in its profile.
  The microphone is now granted to swe-mux's own address, denied to any other, and nothing is
  persisted.
- **A land stopped by a verification block now restarts when the block is cleared.**
  A refusal was terminal, so approving the gate's bytes fixed the *next* land and left the
  one that caused the block dead, to be asked for again by hand - or by an agent that had
  already been told its request was over.
- **An operator's own Land now shows the explanation the queue wrote for it.**
  The queue composed a bounded message naming what stopped it, in which checkout, against
  which trunk, and what to do next, and then dropped it whenever the requester was a person
  rather than an agent.

## [0.1.2] - 2026-08-28

0.1.1 published to PyPI but produced no desktop artifact and no GitHub Release, so an
installed copy was still told 0.1.0 was the newest version.
This release carries everything 0.1.1 did, and the artifacts it could not build.

### Added

- The **Windows installer** and the portable desktop archive, which 0.1.1 intended to publish
  and did not.
  See the 0.1.1 notes below for what they are.
- The website's download section, filled from the release manifest rather than by hand, so it
  names the artifacts a release actually carries.

### Fixed

- **The Windows installer did not build.**
  Inno Setup resolves a relative source path against the installer script's own directory
  rather than against the working directory it is compiled from, so the build looked for the
  application bundle inside `packaging/installer/` and found nothing.
  Every earlier step of the release had succeeded, which is why 0.1.1 reached PyPI without it.
- The site now ships real screenshots, taken in a synthetic installation with invented
  projects and no personal data, rather than generated placeholders.

## [0.1.1] - 2026-08-28

A repair release.
`swe-mux[voice-local]` could not be installed from PyPI at all in 0.1.0, and a configuration
file carried between two hosts left the daemon unable to launch an agent.

This release also adds the first Windows installer, so swe-mux can be installed without Python.

### Added

- **A Windows installer** (`swe-mux-0.1.1-windows-x64-setup.exe`), attached to this release.
  It installs the application and its PTY supervisor, creates a Start Menu entry, and offers a
  desktop shortcut and a run-at-login task.
  It is **not code signed**, so Windows SmartScreen warns on first run; signing is planned.
  The portable archive is published alongside it for anyone who would rather not run an
  installer.
- `mux install-shortcut`, which creates Start Menu and desktop shortcuts for an install that
  came from `uv tool`, `pipx`, or `pip`.
  No Python packaging mechanism can create a shortcut at install time, so this is the
  equivalent for those installs.
- `mux doctor` now reports how swe-mux was installed, which directory its commands are in, and
  whether that directory is on `PATH`.
- `python -m swe_mux --where` answers the same question with nothing but an interpreter, for
  the case where the commands are not reachable by name.
- `muxd` prints a one-time hint at startup when its own commands are not on `PATH`, naming the
  directory and the command that fixes it.
- A Help surface: a modal reachable from the command palette and by voice, from which the
  guided tour can be reopened.
- Support for `.tar.gz` desktop bundles, which the updater already expected on macOS and Linux.

### Fixed

- **`pip install "swe-mux[voice-local]"` failed for everyone.**
  The published wheel required `en-core-web-sm`, which is on no package index, so both pip and
  uv refused the extra outright.
  The model is now acquired at first use and verified against a pinned hash, and the extra
  installs.
- **A `config.toml` written on one host and loaded on another kept values the new host cannot
  use.**
  A file written on Windows and loaded on Linux launched `claude.exe` and `codex.exe`, so the
  Run menu could not start an agent while typing `claude` in a shell worked.
  In the other direction a POSIX `worktree_root` made the daemon refuse to load its own
  configuration.
  Ten settings are now re-derived when their stored value is shaped for a different host.
  A deliberate override the host can run, such as `claude.cmd` on Windows, is left alone.
- **A refused executable reported the wrong reason.**
  Under WSL the Windows agent CLIs are reachable through interop, and swe-mux refuses them
  because such a session writes its transcript where no Linux path points and joins no Linux
  process group.
  That refusal reported "no such file or directory" rather than naming the binary it found and
  why it was rejected.
- Provider login and harness launch failures now reach `daemon.log`, with the configured value
  and the resolution that failed.
- The recovery that retries a configured `codex.exe` as `codex` ran only on Windows, where an
  `.exe` suffix is at least plausible, and not on POSIX, where it is certainly wrong.
- `cryptography` and `py-vapid` are imported when the daemon starts and were not declared as
  dependencies; they arrived only by way of another package's requirements.
- The desktop application opened a console window behind its native window.
  It is now a GUI entry point, and startup failures are reported in a dialog and written to
  `desktop-shell.log` rather than to a console that no longer exists.

### Changed

- The default theme is now Tokyo Night, and the default sidebar session row shows more at a
  glance.
  An existing installation keeps whatever it already had; neither default is applied to a
  configuration that has been written before.
- The wheel no longer ships precompressed copies of the frontend bundle, which were duplicating
  content the wheel already compresses.
  They are regenerated once on first start, which takes under a second and makes the download
  about a third smaller.

## [0.1.0] - 2026-08-28

First public release.

swe-mux is a local daemon that owns long-lived pseudoterminals for coding-agent CLIs and
shells, and presents them in a browser.
Everything runs on the operator's own machine; the trust boundary is stated in
[`SECURITY.md`](SECURITY.md).

Windows is the proving platform and the only one with a frozen desktop application.
Linux runs the daemon and the test suite from source.
macOS is implemented and typechecked but has never been executed.

### Added

#### Session ownership and terminals

- `muxd`, an aiohttp daemon that owns every pseudoterminal, so closing or reloading the browser
  never stops a session.
- A separate PTY supervisor process that holds the terminals, so live sessions survive a daemon
  restart, a backend reload, and a rebuild of the desktop application.
- ConPTY on Windows and the stdlib `pty` module on POSIX behind one platform seam, with
  Win32 Job Object process ownership and its POSIX process-group equivalent.
- Crash recovery for sessions the supervisor could not keep alive: a durable session registry,
  terminal checkpoints, and cold sessions that stay readable after their process ends.
- Multi-device attach for one session, with exactly one connection permitted to write to the
  PTY and one arbitrated terminal size shared across devices.
- Terminal-aware bracketed paste, copy/paste, find, clipboard capture, and a bounded
  clipboard-history ring that refuses secret-shaped copies.

#### Projects and workspace

- Explicit Projects that bind sessions, layouts, notes, history, and file browsing to a
  canonical folder, plus optional Groups for sidebar organization.
- A mixed-view workspace of panes, tabs, splits, and drag/drop, with desktop split geometry as
  durable Project state and a single-pane projection for mobile.
- Project-owned notes, a file browser with editors, ignore rules, and leased non-recursive
  watches.
- A reusable prompt library whose templates are inert text: selecting one inserts, and never
  submits.
- Trusted task discovery and a per-Project Run menu over VS Code tasks, root package scripts,
  and `.swe-mux/actions.toml`; every task file stays inert until its exact current contents are
  reviewed and approved, and any edit revokes that approval.
- Process and preview registration for Project-local listeners, with HTTP, WebSocket, and HMR
  traffic bridged through the daemon's own URL, and static document previews served from the
  checkout under a sandbox CSP.

#### Agent sessions

- A harness registry with capability descriptors and adapter families, covering Claude Code,
  Codex CLI, and plain shells.
- Automatic promotion of a nested agent started inside an ordinary terminal, through mux-local
  `claude.cmd` and `codex.cmd` shims that preserve the normal CLI invocation.
- Session status detection with a durable transition ledger, a state watchdog, awaiting
  sub-reasons, and a golden detection corpus.
- A fail-closed delivery-readiness contract (`safe` / `blocked(reason)` / `unknown`) that never
  authorizes automatic terminal input on `unknown`, and never reads child-agent completion as
  root-agent readiness.
- Control-plane approvals driven by the harness's structured permission request rather than the
  terminal screen, with a floor that no configuration can reach past.
- Managed provider accounts: save, relabel, reauthenticate, switch, and remove Claude and Codex
  logins, with subscription-window polling. Only authentication is copied, and switching is
  always an explicit act.
- A read-only History browser that reconciles native Claude and Codex transcript directories at
  startup without moving or deleting the originals, and reads a Claude transcript as the
  branching DAG it is.
- Launch profiles for shells and agents, and a WSL agent bridge with an explicit reachability
  probe.

#### Fleet control plane

- Tier 0 deterministic fact capture with source pointers and fingerprints, scoped by a run
  boundary that survives an in-CLI conversation replacement.
- Model-free detectors for loops and stalls, declared-versus-verified claims, documentation
  debt, and provenance.
- A tree-sitter code-structure graph backing blast-radius, navigation, context, and test-gap
  reads.
- An opt-in scan timeline with per-run grants, budgets, source rehydration, and dead-end
  extraction.
- Attention ranking with an interrupt budget, four in-app delivery channels, breakpoint
  detection, and an absence digest.
- Automation observers that can capture and report but cannot type, approve, spawn, execute
  scripts, or mutate a Project, governed by a per-Project enablement dependency graph and an
  install-wide ceiling.
- An automation dashboard with policy, usage, and activity tabs as the single editor that may
  turn an automation off in either scope.
- A prompt queue with head-of-line ordering, stranding, and seed staging for new sessions;
  gated auto-delivery with a stability window, quiet hours, an emergency pause, and a
  consecutive-send cap.
- Agent-to-agent messages and a fleet queue, where a non-human sender's write ends at a human
  unless the receiver granted it or itself solicited it.
- Scheduled runs (cron, interval, one-off) that go through the ordinary spawn, resume, and queue
  paths and grow no second authority.
- A land queue that serializes branch landing: reconcile, then a verification gate whose exact
  bytes a human approved, then a fast-forward-only merge, returning conflicts and failures to
  the branch's own agent.

#### Agent-facing MCP surface

- A per-session MCP server exposing reads over the fleet: sibling sessions and their status,
  paged transcripts, archived conversation search, Project notes, Agent Context sources, scan
  timeline and search, provenance, verified status, prior resolutions, and dead ends.
- Bounded writes only: staging a message into another session's prompt queue, drafting a spawn
  request for human approval, arming a session-settle watch, and interrupting or ending a
  session behind a per-Project grant.

#### Git

- Git status, comparison, diff review, first-time repository initialization, a commit graph, and
  a provenance ledger that separates who authored a change from who landed it.
- Worktree creation and removal, including a background purge that never appears in
  `git worktree list` and never raises a checkout's dirty count.

#### Voice and assistant

- Read aloud, from a summarized or verbatim slice of the last turn, through the OS voice engine,
  a local Kokoro model, or an explicitly acknowledged external Edge TTS provider that is never
  bundled.
- Hands-free conversation: browser capture through an AudioWorklet, Silero VAD, a frame-counted
  endpoint gate, and faster-whisper transcription with configurable wake words and commands.
- The Mux assistant, where the model proposes names, deterministic code resolves and executes
  through existing paths, and the confirmation floor for a consequential action is not
  configurable.

#### Remote access and desktop

- A loopback listener plus an optional direct Tailscale listener carrying the same UI and API,
  with automatic Tailscale Serve on HTTPS 443 so a phone browser gets the secure context its
  microphone requires.
- Web push notifications with per-device preferences, and device presence that decides which
  device the operator is at once for the whole application.
- A Windows desktop shell: a WebView2 window, a system tray supervisor, login startup, and a
  frozen `onedir` bundle that can rebuild and redeploy itself while preserving live sessions.
- A progressive web app manifest and service worker for phone installation.
- A daily release check against a static `version.json`, which is the only request swe-mux
  makes on its own behalf: it carries nothing identifying the install, it downloads nothing,
  and `update_check_enabled` turns it off entirely.
- An updater for the frozen desktop app (`mux update --install <version>`,
  `POST /api/update/install`) that downloads a release only on an explicit act naming a
  version, verifies its SHA-256 against the published manifest before staging anything, and
  reuses the redeploy's staged swap so live sessions survive. It refuses, rather than
  installs, a release that would require a new PTY supervisor - that upgrade ends every live
  session and is an announced, deliberate act.

#### Operations

- `mux`, an HTTP CLI with stable human and JSON output, and `mux doctor` for local
  configuration, integration, ownership, tailnet, provider, telemetry, automation, and queue
  problems.
- A copyable diagnostics bundle (sanitized config, remote state, firewall status, network
  counters, status-health aggregate, log tails) that contains no terminal bytes and no message
  content.
- Durable operational telemetry for process ownership, quota samples and reset detection,
  compaction, and tool evidence, all recorded as observations with confidence rather than as
  authoritative facts.
- Usage analytics that never sum agent spend, metered automation spend, and provider quota into
  one figure, and spending budgets denominated in tokens or dollars with an honest floor when
  cost is unmeasurable.
- Traffic accounting, response compression, static precompression, and conditional Git reads.

#### Licensing and governance

- Apache-2.0 with `NOTICE` and `TRADEMARK.md`, declared in package metadata as a PEP 639
  license expression and carried into the wheel.
- Contributions under a DCO sign-off rather than a CLA.
- A generated `THIRD-PARTY-NOTICES.md` and a two-half license gate: a metadata check over the
  resolved dependency closure that runs in the test suite, and a payload check over the built
  desktop bundle. No GPL or AGPL code ships; the two LGPL libraries ship as replaceable source.

[Unreleased]: https://github.com/jatoran/swe-mux/compare/v0.5.1...HEAD
[0.5.1]: https://github.com/jatoran/swe-mux/releases/tag/v0.5.1
[0.5.0]: https://github.com/jatoran/swe-mux/releases/tag/v0.5.0
[0.4.5]: https://github.com/jatoran/swe-mux/releases/tag/v0.4.5
[0.4.4]: https://github.com/jatoran/swe-mux/releases/tag/v0.4.4
[0.4.3]: https://github.com/jatoran/swe-mux/releases/tag/v0.4.3
[0.4.2]: https://github.com/jatoran/swe-mux/releases/tag/v0.4.2
[0.4.1]: https://github.com/jatoran/swe-mux/releases/tag/v0.4.1
[0.4.0]: https://github.com/jatoran/swe-mux/releases/tag/v0.4.0
[0.3.0]: https://github.com/jatoran/swe-mux/releases/tag/v0.3.0
[0.2.9]: https://github.com/jatoran/swe-mux/releases/tag/v0.2.9
[0.2.8]: https://github.com/jatoran/swe-mux/releases/tag/v0.2.8
[0.2.7]: https://github.com/jatoran/swe-mux/releases/tag/v0.2.7
[0.2.6]: https://github.com/jatoran/swe-mux/releases/tag/v0.2.6
[0.2.5]: https://github.com/jatoran/swe-mux/releases/tag/v0.2.5
[0.2.4]: https://github.com/jatoran/swe-mux/releases/tag/v0.2.4
[0.2.3]: https://github.com/jatoran/swe-mux/releases/tag/v0.2.3
[0.2.2]: https://github.com/jatoran/swe-mux/releases/tag/v0.2.2
[0.2.1]: https://github.com/jatoran/swe-mux/releases/tag/v0.2.1
[0.2.0]: https://github.com/jatoran/swe-mux/releases/tag/v0.2.0
[0.1.5]: https://github.com/jatoran/swe-mux/releases/tag/v0.1.5
[0.1.4]: https://github.com/jatoran/swe-mux/releases/tag/v0.1.4
[0.1.3]: https://github.com/jatoran/swe-mux/releases/tag/v0.1.3
[0.1.2]: https://github.com/jatoran/swe-mux/releases/tag/v0.1.2
[0.1.1]: https://github.com/jatoran/swe-mux/releases/tag/v0.1.1
[0.1.0]: https://github.com/jatoran/swe-mux/releases/tag/v0.1.0
