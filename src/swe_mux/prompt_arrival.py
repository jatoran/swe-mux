"""Whether a delivered prompt reached the CLI as it was sent.

The queue knows what it pasted and whether a turn opened. Neither says what the CLI
*received*, and a model answers well enough from a message that lost its beginning that
nobody notices (2026-12-18: 35 characters and every line break gone, and the right answer).
Every CLI but OpenCode, whose plugin sends no prompt text, reports the prompt it was given
through its submit hook or its transcript. `observation._remember_user_prompt` is where all
of them arrive, so the two are compared there.

The comparison names damage only on positive evidence. A CLI may wrap a paste, show it as
a placeholder, expand a command, or be given somebody else's prompt first, and none of
those is a damaged message, so anything that cannot be matched to what was sent is left
unsaid rather than flagged.

Nothing is sent again. The turn has already started on what arrived, and a second copy
could have the agent do the work twice.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

INTACT = "intact"
LINE_BREAKS_LOST = "line_breaks_lost"
START_LOST = "start_lost"
END_LOST = "end_lost"
MIDDLE_LOST = "middle_lost"

#: How much of an end has to match to say the rest of the same message went missing.
_PROBE_CHARS = 24

#: How long after a submit the CLI's own report of it may take. A hook follows within
#: milliseconds; a transcript is read when the CLI writes it.
REPORT_WINDOW_SECONDS = 60.0

#: A leading command is expanded or consumed by the CLI, so what it reports is not the text.
_COMMAND = re.compile(r"\s*[/!$]\w")


def _lines(text: str) -> str:
    """The text with only its words and where its lines break."""
    lines = (" ".join(line.split()) for line in re.split(r"\r\n|\r|\n", text))
    return "\n".join(line for line in lines if line)


def _squashed(text: str) -> str:
    return "".join(text.split())


def compare(sent: str, received: str) -> str | None:
    """What happened to ``sent`` on its way to ``received``, or None when they cannot be matched."""
    if _COMMAND.match(sent):
        return None
    want, got = _lines(sent), _lines(received)
    if not want or not got:
        return None
    if want in got:
        return INTACT
    words, heard = _squashed(sent), _squashed(received)
    if words in heard:
        return LINE_BREAKS_LOST
    if len(words) < 2 * _PROBE_CHARS or len(heard) >= len(words):
        return None
    head, tail = words[:_PROBE_CHARS] in heard, words[-_PROBE_CHARS:] in heard
    if head and tail:
        return MIDDLE_LOST
    if tail:
        return START_LOST
    return END_LOST if head else None


@dataclass(slots=True)
class SentPrompt:
    """A prompt the queue just submitted, waiting for the CLI to say what it received."""

    text: str
    expires_at: float
    report: Callable[[str], None]


def note_received(session: Any, text: str, now: float) -> None:
    """Match one root prompt the CLI reported against the one the queue is waiting on.

    A prompt that does not match leaves the wait standing: a person's own may be reported
    first.
    """
    waiting: SentPrompt | None = getattr(session, "sent_prompt", None)
    if waiting is None:
        return
    if now >= waiting.expires_at:
        session.sent_prompt = None
        return
    verdict = compare(waiting.text, text)
    if verdict is not None:
        session.sent_prompt = None
        waiting.report(verdict)
