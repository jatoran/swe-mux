"""A harness's own state, reported in-band on its terminal (OSC 7501).

Antigravity CLI writes `ESC ] 7501 ; state=<s>[:kind=<k>]:app=<a>[:msg=<base64>] BEL`
on every transition of its own run state once `AGY_CLI_OSC7501=on` is set (mux
cannot answer the support query a terminal is otherwise asked, so the adapter sets
it). Measured 2026-11-20 against agy 1.5.13 over a real ConPTY:

- `state=idle` at startup and after every turn, `state=working` when a turn or a
  tool starts;
- a turn that finishes reports `state=done` (carrying the final message) and then
  `state=idle`, and is the only kind of turn that reaches `done`;
- `state=blocked:kind=permission` the moment a tool-permission dialog is painted,
  its `msg` decoding to the dialog's own line (`Approve Bash: echo probe-123`), and
  `state=working` the moment it is allowed;
- a turn the operator stops - Esc while it generates, or Esc on a permission
  dialog - goes straight from `working` or `blocked:permission` to `idle`, with no
  `done`. agy fires no `Stop` hook for it, and a refused call leaves no transcript
  record at all (its step index is simply skipped), so this edge is the only
  evidence such a turn ever ended;
- `state=blocked:kind=auth` ("Sign in required") flashes for under a second at
  startup while the CLI checks its credentials, then `idle`.

The permission edges are the other reason this module exists. agy raises no hook
for a permission dialog - its only decision-capable hook is `PreToolUse`, which mux
must never install - so without this signal an agy pane waiting on its operator
would read as working for as long as it waited.

The signal is the CLI's own structured statement rather than a reading of its
screen, so it is applied with hook authority (`observation.apply_hook_observation`)
rather than as a PTY inference. Only a harness that declares the protocol
(`HarnessDescriptor.terminal_status_protocol`) is read this way, and only from the
live output stream: a replay of old bytes reconstructs the reading without
replaying the transitions it describes.
"""

from __future__ import annotations

import base64
import binascii
from dataclasses import dataclass
from typing import Any

#: The longest dialog line kept as approval detail.
MESSAGE_MAX_CHARS = 400


@dataclass(frozen=True, slots=True)
class TerminalStatus:
    """One parsed OSC 7501 report."""

    state: str
    kind: str | None = None
    app: str | None = None
    message: str | None = None

    @property
    def summary(self) -> str:
        """The report without its message: what a screen rule and a cache key read.

        The message is dropped because `done` carries the agent's whole final reply,
        which is neither a state nor bounded.
        """
        parts = [f"state={self.state}"]
        if self.kind:
            parts.append(f"kind={self.kind}")
        if self.app:
            parts.append(f"app={self.app}")
        return ":".join(parts)

    @property
    def blocks_on_permission(self) -> bool:
        return self.state == "blocked" and self.kind == "permission"


def _decode_message(raw: str) -> str | None:
    try:
        text = base64.b64decode(raw, validate=True).decode("utf-8", "replace")
    except (binascii.Error, ValueError):
        return None
    text = " ".join(text.split())
    return text[:MESSAGE_MAX_CHARS] or None


def parse_terminal_status(value: str) -> TerminalStatus | None:
    """Parse the body of one OSC 7501 sequence, or None when it is not a report.

    Fields are `key=value` joined by `:`; base64 never contains `:`, so the split is
    exact. A body with no `state` field is not a report (the CLI's support query is
    `7501;?`).
    """
    fields: dict[str, str] = {}
    for part in value.split(":"):
        key, separator, item = part.partition("=")
        if separator and key and key not in fields:
            fields[key] = item
    state = fields.get("state", "").strip().lower()
    if not state or not state.isascii() or not state.replace("_", "").isalnum():
        return None
    raw_message = fields.get("msg")
    return TerminalStatus(
        state=state,
        kind=(fields.get("kind") or "").strip().lower() or None,
        app=(fields.get("app") or "").strip() or None,
        message=_decode_message(raw_message) if raw_message else None,
    )


def hook_events_for_transition(
    previous: TerminalStatus | None, current: TerminalStatus
) -> list[tuple[str, dict[str, Any]]]:
    """The hook events one live transition stands for, in order; empty for most.

    Only the edges nothing else reports are translated. `working` and `done`
    restate turn boundaries the lifecycle hooks and the transcript already report
    exactly, and a second report of the same boundary from a weaker clock is how a
    pane flickers.

    - Entering `blocked:permission` is `approval_needed`, carrying the dialog line.
    - Leaving it for anything is `approval_resolved`. Whether the operator allowed
      or refused the call is not in the signal, so it is not claimed.
    - Reaching `idle` straight from `working` or `blocked:permission` is a turn the
      operator stopped, closed as interrupted (`task_complete`, whose outcome closes
      the turn even though no `Stop` will follow). Reaching it from `done` is the
      ordinary end the `Stop` hook reports.

    Any other `blocked` kind is deliberately not translated: the only one measured
    is the start-up sign-in check, which clears by itself, and a dialog that does
    stay up is still read from the screen rule (`status.osc7501.blocked`), where the
    start-up dialog watchdog judges it by how long it lasts.
    """
    translated: list[tuple[str, dict[str, Any]]] = []
    was_permission = previous is not None and previous.blocks_on_permission
    if current.blocks_on_permission:
        if not was_permission:
            detail = current.message or "approval"
            translated.append(
                (
                    "approval_needed",
                    {"tool_name": detail, "message": detail, "terminal_status": current.summary},
                )
            )
        return translated
    if was_permission:
        translated.append(("approval_resolved", {"terminal_status": current.summary}))
    stopped_from = previous is not None and (previous.state == "working" or was_permission)
    if current.state == "idle" and stopped_from:
        translated.append(
            (
                "task_complete",
                {
                    "outcome": "interrupted",
                    "will_continue": False,
                    "terminal_status": current.summary,
                },
            )
        )
    return translated
