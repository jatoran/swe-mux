# swe-mux

[English](README.md) | [简体中文](README.zh-CN.md)

**A terminal multiplexer for all your agent sessions, highly optimized for mobile use.**

swe-mux runs Claude Code and Codex side by side on your own machine, with Antigravity CLI, pi, oh-my-pi, opencode or any shell next to them, and your phone opens the same terminals over your own Tailscale network.
I usually have several Claude Code and Codex sessions going across different projects, and I built swe-mux because I found the phone experience and the project notes lacking in the tools I had tried (herdr, cmux and Orca).
It is open source (Apache-2.0), with no account, no swe-mux server in between and no telemetry.

[![Claude Code fixes a bug, asks the Codex session beside it to check the diff, and reads its answer; then the same two terminals on a phone](https://raw.githubusercontent.com/jatoran/swe-mux/master/.github/readme/claude-code-and-codex.webp)](https://swemux.dev/#workbench)

*Real sessions, sped up where marked: Claude Code fixes a bug and asks Codex to check it, then both on a phone.*

```sh
uv tool install swe-mux   # or: pipx install swe-mux
swe-mux                   # Windows: opens the desktop app and tray
swemux start              # Linux and macOS: then open http://127.0.0.1:8765
```

It needs at least one agent CLI you already use, and it runs on Windows (desktop app), Linux and macOS (in the browser).
The [interactive demo](https://swemux.dev/demo/) needs nothing installed: it is the real interface with simulated agents.
[The setup guide](https://swemux.dev/docs/install/) covers the phone and Tailscale.

If you try it, I would greatly appreciate hearing how it went, even one line about where you got stuck: [open an issue](https://github.com/jatoran/swe-mux/issues/new) for anything, a question or an idea included.

## Why not just use Remote Control?

Claude Code and Codex can both be driven from a phone now.
If you only use one of them, start with its own version, since there is nothing extra to run.
swe-mux is for running several agents from different companies in one place, in their real terminals.

| | Claude Code Remote Control | Codex in the ChatGPT app | swe-mux |
|---|---|---|---|
| Which agents | Claude Code | Codex | Claude Code, Codex, Antigravity CLI, pi, oh-my-pi and opencode together, and any shell |
| On the phone | The conversation, in the Claude app or a browser; commands that need the terminal, such as `/plugin` and `/resume`, stay at the desk | Chats, approvals, diffs and terminal output, in the ChatGPT app | The same live terminal as on the desktop, with diffs, files, notes and your dev server beside it |
| How the phone gets there | Through the Anthropic API | Through OpenAI's relay | Over your own Tailscale network |
| The computer | Any machine running Claude Code | A Mac or Windows PC running the ChatGPT desktop app | Windows, Linux or macOS |
| The account | A Claude subscription; API keys are not supported | The same ChatGPT account on both | Whatever each CLI is already logged in with |

Theirs, read on 2026-12-16: [Remote Control](https://code.claude.com/docs/en/remote-control) and [remote connections](https://learn.chatgpt.com/docs/remote-connections).

tmux with an SSH app over the same Tailscale network works too, and plenty of people run it.
What swe-mux adds is a touch layout for the phone, the same editing keys in every agent, a status for each session, and notes, diffs and previews next to the terminal.
[The compare page](https://swemux.dev/compare/) covers Orca, herdr and tmux, including the rows where swe-mux loses.

## What it is for

- **Run different agents side by side.** Split the window between Claude Code, Codex and anything else that runs in a terminal. A sidebar lists every project and its sessions, with which ones are working, finished or waiting on you. Sessions can message each other, so Claude Code can ask a Codex session to check its diff and get the answer back. A message waits in the other session's queue until you send it, or goes in by itself once you turn on automatic delivery.
- **Open the same terminals on your phone.** The phone runs the same workspace as the desktop, not a companion app: the live terminal with a row of extra keys for the ones a phone keyboard lacks, approvals, git diffs, files, project notes, a queue for your next prompt, and push notifications. It installs from the browser as a web app, with no app store.
- **Use the same controls in every agent.** Shift+Enter inserts a new line and Ctrl+Backspace deletes a word in every recognized agent's prompt, clicking places the cursor, and paste and text selection work the same way, so moving from Codex to Claude Code to pi changes nothing about how you drive it. Workspace keymaps come in swe-mux, tmux, VS Code, Vim and Emacs presets.

On the phone: answer a waiting agent, then open the app it is building (50 seconds, recorded from the demo).

https://github.com/user-attachments/assets/87d1c12c-8cfc-4632-a3bf-8d8c11f364a5

## What else it does

All of it is optional, and you can leave any of it alone.

- **Start, resume and branch sessions.** Type `claude` or `codex` in any pane and it becomes a tracked session in place. Resume any recognized agent's conversation, branch a Claude or Antigravity conversation from the message you pick, and restart an agent onto the same conversation.
- **Run your projects by voice.** A wake word and a command phrase send what you dictated, interrupt an agent, read its last reply aloud, or start a new agent in a project. Those commands never wait on a model call. Anything else goes to an assistant that can tell you what needs you, and it asks before anything consequential. Speech-to-text runs on your own machine; the assistant uses a model endpoint you configure.
- **Keep notes per project.** Each project has its own notes in a Markdown editor that renders as you type, on the desktop and the phone, and a selection can go to an agent as a prompt.
- **Know where your quota went, and switch accounts.** Each saved Claude and Codex account shows its 5-hour and weekly windows, split into what swe-mux sessions used and what was used elsewhere. Antigravity's quota shows beside them once `agy` is signed in. Switching the system-wide login between accounts you own is one click.
- **Open your dev server on your phone.** A server on the host's `127.0.0.1` opens in a Preview pane on the desktop or the phone, with hot reload, and no extra port is exposed.
- **See what each agent loaded and did.** The Agent tab lists the tools, skills, MCP servers, plugins and hooks a Claude Code or Codex session can see. Read CLAUDE.md, AGENTS.md and Claude's memory in one place, and search every agent's past conversations at once.
- **Find what agents leave running.** Every process and listening port is attributed to the session that started it, and what outlives its session is flagged. Nothing is killed automatically.
- **Queue, schedule and land.** Queue a prompt behind a running turn, let an agent schedule its own follow-up, and land a finished branch only after the checks you approved pass.
- **Keep working through restarts and updates.** A separate supervisor holds every terminal, and typing keeps working while swe-mux restarts.

## What runs where

Your agent CLIs run in real terminals on your machine, under the logins and subscriptions you already have.
Projects, history and settings stay there, with no swe-mux account, server or usage telemetry.
The agents still talk to their own providers, and optional integrations and a daily update check use the network.

Sessions survive a swe-mux restart or update, because a separate supervisor holds the terminals.
They do not survive a reboot or a power loss; what comes back then is a readable record you can resume from.
The interface comes in English and Simplified Chinese, in the same install (**Settings → General → Language**).

## Install

<!-- TODO(release): the installer exists as of v0.1.2 and is NOT code signed. When a signing
     certificate is in hand, say here which Windows builds and architectures it is signed for and
     drop the SmartScreen sentence below. The site does not need that edit:
     https://swemux.dev/#download is drawn from the release manifest. This file is the copy that
     stays manual, so it is the one to remember. -->

swe-mux is on PyPI. The wheel is pure Python and carries the built frontend, so this needs no Node and no checkout.

```
# Recommended. Isolated environment, every command on your PATH globally.
uv tool install swe-mux
swe-mux  # Windows: open the desktop app and tray

# The same isolated, on-PATH install, without uv.
pipx install swe-mux
swe-mux  # Windows: open the desktop app and tray
```

On Windows that is everything: run `swe-mux` and you get the native window and a tray icon, with no console and nothing else to install.
The setup guide offers Start Menu, desktop, and sign-in shortcuts and detects those already configured.
Setup, the UI tour, and optional first steps remain available in Getting started above Usage in the sidebar.

Elsewhere - or if you would rather just use the browser - `swemux start` puts the daemon in the background and returns once it is serving <http://127.0.0.1:8765>; closing the terminal does not stop it, and `swemuxd --shutdown` does.
`swemuxd` still runs it in the foreground when you want the log in front of you.
`swemux doctor` is a read-only health report covering the daemon, the supervisor, the frontend build, detected agent CLIs, the tailnet listener, and background loops.

A **Windows installer** is published from v0.1.2 onward, alongside a portable archive, on the [releases page](https://github.com/jatoran/swe-mux/releases).
It is **not code signed**, so SmartScreen warns on first run; the PyPI install avoids that prompt entirely.
`winget install swe-mux.swe-mux` runs the same installer.

A Python install cannot create a shortcut by itself; setup offers Start Menu, desktop and sign-in shortcuts, and `swemux install-shortcut --startup` creates them directly.

Running from a checkout, upgrades, PATH troubleshooting and uninstall: [`.docs/development/OPERATOR_LIFECYCLE.md`](.docs/development/OPERATOR_LIFECYCLE.md).

### Requirements

- Python 3.12+, and uv or pipx to install with.
- At least one agent CLI, already installed and logged in. swe-mux does not install, manage, or proxy them.
- Optionally Tailscale, to reach the daemon from a phone.
- Node 22.6+ **only** to build the frontend from source; the published wheel carries it.

On-device speech is optional and acquired on an explicit press rather than shipped: the libraries and their models are downloaded once, verified against pinned hashes, and nothing is fetched until you ask.
**Speech-to-text decodes on your own machine in both shipped configurations** - faster-whisper, or Windows Speech Recognition. There is no cloud speech path and no browser fallback; without an engine, transcription returns a typed error rather than sending audio anywhere.
Text-to-speech is the same, except the explicitly experimental Edge TTS provider, which does leave the machine and requires an acknowledgement first.

## First run

Setup walks through **Experience → Agents → Projects → Keymap**.
Recent project folders appear in the background after selecting agents; filter and select any of them, or add a folder manually.
**Start working** launches the chosen shell or agent, with optional permissions, models, voice, desktop, phone, and the UI tour available in Getting started.

Create a Project and point it at an existing folder.
`Ctrl+Shift+Enter` opens a terminal at its root, `Ctrl+Shift+P` (or `F1`) opens the command palette; nothing is spawned until you ask.

Then type `claude`, `codex`, or another CLI normally.
swe-mux puts its own launchers first on that terminal's PATH, so the usual command promotes the terminal you are standing in to an agent session in place: same pane, same scrollback, now carrying a transcript, a status, a queue, and a context meter.

The **Run** menu starts an agent, a shell, a worktree session, or an imported task. Imported tasks - VS Code tasks, `package.json` scripts, `.swe-mux/actions.toml` - stay inert until their exact current bytes are trusted. ([project actions](.docs/design/features/project-actions.md))

## Platform support

CI builds, validates and install-smokes the wheel on Windows, Linux and macOS every push, and starts a real daemon on Windows, Linux and macOS from the source checkout to prove it serves a shell and exits cleanly.
No CI job starts a daemon from a **published artifact**, which is exactly where the proof stops.

- **Windows 10/11 is the proving platform.** The full gate runs there, including real ConPTY integration and the Playwright renderer suite, and it is the only platform the desktop app ships on.
- **Linux runs headless plus a browser**, on a required CI leg. A native Linux desktop app and installer are planned; the current UI runs in a browser.
- **macOS runs the daemon and browser client**, with required CI checks including the source-daemon tier.

What each claim rests on: [`.docs/development/CROSS_PLATFORM_FINDINGS.md`](.docs/development/CROSS_PLATFORM_FINDINGS.md).

## Remote access

The daemon listens on localhost and on the machine's detected Tailscale IPv4 address; `swemuxd --local-only` keeps it local.
**Tailscale policy is the access boundary.**
swe-mux has no login of its own, so any device your tailnet lets reach this machine gets its terminals; treat it like SSH.
If other people share your tailnet, start with `swemuxd --local-only`, or limit who can reach the machine in your Tailscale policy first.

Browsers restrict the clipboard and microphone over plain HTTP, so for those put Tailscale Serve in front: `tailscale serve --bg http://127.0.0.1:8765`.
`0.0.0.0`, direct LAN binding, Funnel, port forwarding and public ingress are unsupported. ([detail](.docs/design/features/remote-access.md))

## Configuration and data

Configuration is `config.toml` inside the data directory: `~/.mux` on Windows, `$XDG_DATA_HOME/swe-mux` (else `~/.local/share/swe-mux`) on Linux, `~/Library/Application Support/swe-mux` on macOS.
An existing `~/.mux` always wins, and `MUX_DATA_DIR` overrides all of it.

## Provider accounts

Settings → Accounts saves Claude and Codex logins, tracks each account's subscription window, and switches the system-wide login in one click. Only authentication is copied.

This is a convenience for **one person switching between accounts they personally own and pay for**, replacing the logout/login cycle the provider CLIs otherwise require.
It is not account pooling and not a way around a usage limit: accounts are never shared between people, credentials stay local and go nowhere but the provider's own endpoints, sessions are never load-balanced, and switching is always explicit. ([scope and terms](.docs/design/features/provider-accounts.md))

## Documentation

Published docs: <https://swemux.dev/docs/>.
The maintained design contract starts at [`.docs/design/00_OVERVIEW.md`](.docs/design/00_OVERVIEW.md), and [`.docs/CLAUDE.md`](.docs/CLAUDE.md) routes each subsystem to the document that owns it.

## Questions, ideas and bugs

[Issues](https://github.com/jatoran/swe-mux/issues) are for all three, and nothing is too small: a step that confused you is as useful as a crash.
`swemux doctor` prints a read-only health report that helps with setup problems.

## Contributing

Contributions are welcome.
Describe the problem rather than the fix.
[`CONTRIBUTING.md`](CONTRIBUTING.md) covers what a change has to satisfy; [`CLAUDE.md`](CLAUDE.md) covers the working rules; [`SECURITY.md`](SECURITY.md) is where a vulnerability report goes.

## License

swe-mux is licensed under the [Apache License 2.0](LICENSE).
See [`NOTICE`](NOTICE) for attribution and [`TRADEMARK.md`](TRADEMARK.md) for what the license's trademark reservation does and does not allow.

Contributions arrive under a [DCO sign-off](CONTRIBUTING.md) - `git commit -s` - and not a CLA.
A CLA would let the project relicense your contribution later; a DCO does not, and that is the intended trade.

Third-party software redistributed with swe-mux is listed in [`THIRD-PARTY-NOTICES.md`](THIRD-PARTY-NOTICES.md), generated from the lockfiles by `packaging/license_audit.py` so it cannot drift.
swe-mux ships no GPL or AGPL code; it ships `pystray` under the LGPL as replaceable source inside the bundle.

### Not affiliated with the agent vendors

swe-mux launches and observes coding-agent CLIs published by other vendors, including Anthropic's Claude Code and OpenAI's Codex CLI.
It is **not affiliated with, endorsed by, sponsored by, or certified by** Anthropic, OpenAI, or any other such vendor, and it uses their names only to identify which tool a feature works with.
You run those CLIs under your own account and your own agreement with each vendor, and the same is true of the optional OpenRouter and Hugging Face integrations.

The optional Edge TTS integration is different: the upstream client uses Microsoft Edge's consumer Read Aloud endpoint with no API key and no documented third-party service contract, so selecting it requires an explicit disclosure acknowledgement.
That client is LGPL, runs only in an isolated managed or operator-supplied Python, and is absent from the frozen bundle - but that software boundary does not resolve Microsoft's service terms.
