"""Whether ending a session may type the harness's exit keys, or must type nothing.

Ending a live agent used to ask its PTY owner for a "graceful" stop, which typed the
adapter's exit sequence into the PTY unconditionally (`/exit` plus Enter for Claude
and Codex), waited two seconds and force-killed. Those keys are input, and the CLI
reads them as input in whatever state it is in. With a permission dialog on screen the
Enter picks the dialog's highlighted option, so "end this session" approved a tool
call nobody approved: measured 2026-12-07, a pending `npm run dev` approval started the
dev server the instant its session was deleted, and the server outlived the session. A
draft in the composer gets `/exit` appended to it and submitted as a prompt, and a
startup trust dialog is answered the same way.

So the keys are typed only when the CLI is positively known to be at an empty
prompt, and that is exactly the question delivery readiness already answers for the
prompt queue: may a line and an Enter be typed into this composer and be read as a
prompt, with nothing else in the way (`delivery_readiness.py`). One oracle, so ending
a session and delivering a message cannot disagree about what the composer holds.
Anything short of a `safe` verdict is a **hard stop that types nothing**: the process
tree is terminated and the CLI never sees a keystroke. A hard stop costs a CLI its
own exit routine; a wrong graceful stop costs whatever the dialog on screen was
guarding, so every unknown resolves to hard.

The daemon decides, and the daemon types. When the verdict is `safe`, the keys go
through the session's one terminal writer carrying the verdict's write condition
(`delivery_condition`), the same as a queue delivery, so a keystroke that reached
the terminal after the verdict - including one the daemon has not been told about
yet because the terminal gateway holds the core - refuses the write instead of
having `/exit` appended to it. The PTY owner (the supervisor, or `PtyHost` in
process) is only ever asked for `graceful=False`, which it has always honoured, so
none of this needs a supervisor change.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

from .delivery_readiness import delivery_condition
from .harness import delivers_prompts_through_pty, is_agent_harness
from .terminal_core import WriteCondition, WriteRefused

log = logging.getLogger(__name__)

EndMode = Literal["graceful", "hard"]

#: How long an ordinary stop lets a CLI that was sent its exit keys tear itself
#: down before the tree is terminated. The two seconds `PtyHost.stop` always
#: allowed, now spent by the daemon that typed the keys. The agent-control end
#: allows `session_control_graceful_timeout_s` instead.
STOP_EXIT_WINDOW_SECONDS = 2.0

#: Screen classifications that contradict "at an empty prompt" outright, whatever
#: the lifecycle evidence says. A dialog that appeared before the hook reporting it
#: is the case this exists for: the screen classifier names an approval prompt as
#: `approval` before `awaiting` is committed (approval stabilization holds it for
#: seconds), and a picker or viewer as `uninformative`.
BLOCKING_SCREENS = frozenset(
    {"approval", "authentication", "working", "uninformative", "transport_ended"}
)

#: States in which a turn or a launch is in flight. Exit keys typed here are queued
#: as a message, steered into the running turn, or (during startup) answer a trust
#: dialog, depending on the harness.
_ACTIVE_STATES = {"working": "turn_in_progress", "starting": "agent_starting"}

ReadinessOracle = Callable[[Any], dict[str, Any]]


@dataclass(frozen=True, slots=True)
class EndDecision:
    """How one session is to be stopped, and the evidence that decided it."""

    mode: EndMode
    #: Stable machine reason: `at_empty_prompt` for graceful, otherwise the first
    #: thing that ruled it out (`awaiting_approval`, `turn_in_progress`,
    #: `composer_holds_draft`, `screen_approval`, `exit_keys_refused_input_revision`).
    reason: str
    state: str | None = None
    awaiting_reason: str | None = None
    #: The fresh screen classification, when readiness was consulted.
    screen: str | None = None
    #: The delivery-readiness verdict and its reasons, when it was consulted.
    delivery_state: str | None = None
    readiness_reasons: tuple[str, ...] = ()
    #: What the `safe` verdict relied on, re-checked atomically with the write of
    #: the exit keys. Set only on a graceful decision.
    condition: WriteCondition | None = field(default=None, compare=False, repr=False)

    @property
    def graceful(self) -> bool:
        return self.mode == "graceful"

    @classmethod
    def hard(cls, reason: str, **evidence: Any) -> EndDecision:
        return cls(mode="hard", reason=reason, **evidence)

    def downgraded(self, reason: str) -> EndDecision:
        """The same evidence, as the hard stop a failed exit-key write leaves."""
        return EndDecision(
            mode="hard",
            reason=reason,
            state=self.state,
            awaiting_reason=self.awaiting_reason,
            screen=self.screen,
            delivery_state=self.delivery_state,
            readiness_reasons=self.readiness_reasons,
        )

    def log_fields(self) -> dict[str, Any]:
        """The bounded, structured fields every stop log line carries."""
        return {
            "stop_mode": self.mode,
            "stop_mode_reason": self.reason,
            "state": self.state,
            "awaiting_reason": self.awaiting_reason,
            "screen": self.screen,
            "delivery_state": self.delivery_state,
            "readiness_reasons": ",".join(self.readiness_reasons) or None,
        }


def exit_keys(session: Any) -> str:
    """The harness's exit sequence, carried on the PTY (`adapter.graceful_exit_keys`)."""
    return str(getattr(session.pty, "graceful_exit", "") or "")


def decide_end_mode(session: Any, *, readiness: ReadinessOracle | None) -> EndDecision:
    """Graceful only when the CLI is known to sit at an empty prompt; hard otherwise.

    Cheap explicit vetoes come first so the logged reason names the actual hazard
    rather than a generic "not safe", then the readiness verdict is the positive
    requirement. ``readiness`` is the delivery-readiness evaluation (the composition
    root binds `DeliveryReadinessTracker.evaluate`); without one nothing can prove an
    empty prompt, so the answer is hard.
    """
    record = session.record
    state = str(getattr(record, "state", "") or "")
    awaiting = getattr(record, "awaiting_reason", None)
    evidence: dict[str, Any] = {"state": state or None, "awaiting_reason": awaiting}
    if state in {"exited", "crashed"}:
        return EndDecision.hard("session_ended", **evidence)
    if not exit_keys(session):
        return EndDecision.hard("no_exit_sequence", **evidence)
    if state == "awaiting":
        # Every awaiting reason, not only approvals: a question's highlighted option,
        # an elicitation, a rate-limit menu and an authentication prompt all take the
        # Enter as an answer.
        return EndDecision.hard(f"awaiting_{awaiting or 'input'}", **evidence)
    if state in _ACTIVE_STATES:
        return EndDecision.hard(_ACTIVE_STATES[state], **evidence)
    backend = getattr(record, "backend", None)
    if not is_agent_harness(backend) or not delivers_prompts_through_pty(backend):
        # A shell has no prompt evidence at all: `exit` typed while a script waits
        # at `Read-Host` or a `[Y/n]` answers it, and typed into an editor edits.
        return EndDecision.hard("no_prompt_evidence", **evidence)
    if getattr(record, "runtime_boundary", "local") != "local":
        return EndDecision.hard("terminal_boundary_not_local", **evidence)
    if readiness is None:
        return EndDecision.hard("readiness_unavailable", **evidence)
    try:
        verdict = readiness(session)
    except Exception:
        log.warning(
            "session_end_readiness_failed",
            extra={"session_id": getattr(record, "id", None), "backend": backend},
            exc_info=True,
        )
        return EndDecision.hard("readiness_failed", **evidence)
    verdict_evidence = verdict.get("evidence")
    screen_value = (
        verdict_evidence.get("pty_state") if isinstance(verdict_evidence, Mapping) else None
    )
    screen = str(screen_value) if screen_value is not None else None
    delivery_state = str(verdict.get("delivery_state") or "unknown")
    reasons = tuple(str(reason) for reason in verdict.get("reasons") or ())
    evidence.update(screen=screen, delivery_state=delivery_state, readiness_reasons=reasons)
    if screen in BLOCKING_SCREENS:
        return EndDecision.hard(f"screen_{screen}", **evidence)
    if delivery_state != "safe":
        return EndDecision.hard(reasons[0] if reasons else "not_at_empty_prompt", **evidence)
    return EndDecision(
        mode="graceful",
        reason="at_empty_prompt",
        condition=delivery_condition(verdict),
        **evidence,
    )


async def type_exit_keys(session: Any, decision: EndDecision) -> EndDecision:
    """Type the exit keys a graceful ``decision`` allows, through the terminal writer.

    Returns ``decision`` when the keys were written, and a hard decision naming why
    when they were not: the write condition no longer held (input reached the
    composer after the verdict), or the terminal could not be written at all. A
    stop never fails over its courtesy keystroke; it just becomes a hard one.
    """
    keys = exit_keys(session)
    if not decision.graceful or not keys:
        return decision
    try:
        await session.terminal.write_when(keys, condition=decision.condition, accounted=True)
    except WriteRefused as refused:
        return decision.downgraded(f"exit_keys_refused_{refused.reason}")
    except Exception:
        log.warning(
            "session_end_exit_keys_unwritable",
            extra={"session_id": getattr(session.record, "id", None)},
            exc_info=True,
        )
        return decision.downgraded("exit_keys_unwritable")
    return decision
