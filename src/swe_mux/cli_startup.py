"""Whether the CLI just started in a pane can take pasted text yet.

A CLI draws its composer some seconds after its process starts, and text that reaches the
terminal before then is damaged rather than held. Measured 2026-12-18 on an idle host:

- **Codex 0.178.0** keeps the words and loses every line break. All 19 pastes sent before it
  switched bracketed paste on, or up to 0.9 s after, arrived that way; from 1.0 s on they
  arrived whole.
- **Antigravity** loses whatever arrives before the switch altogether.

One live Codex message also lost its first 35 characters at that moment, which no probe
reproduced; `prompt_arrival.py` is the check that does not need the cause.

The switch itself is the signal. Claude, Codex, Antigravity, Pi, OMP and OpenCode all emit
``ESC[?2004h`` as they take the terminal over, three to six seconds in on an idle host and
about twenty on a busy one, which is why a delay counted from the spawn is always either
too long or too short. Nothing else on the daemon's side can see the moment: a reopened
conversation reads as settled from its saved transcript whatever its new process is doing.

Only a pane this daemon started has one of these. An adopted session did its starting long
ago, and the switch may have scrolled out of what was kept of its output, so asking one
for it would hold its messages for good.
"""

from __future__ import annotations

from dataclasses import dataclass, field

#: How long after the switch a paste may land. The measured boundary is one second on an
#: idle host; a busy one stretched the whole startup about sevenfold, so this covers the
#: same stretch here.
PASTE_MODE_SETTLE_SECONDS = 8.0

#: When to stop waiting for a switch that has not come. Every CLI measured announces it,
#: so this is for one that stops doing so: a message delivered as it always was is better
#: than a queue that never moves.
PASTE_MODE_DEADLINE_SECONDS = 120.0


@dataclass(slots=True)
class CliStartup:
    """One pane's startup, from its spawn to the moment it may be pasted into.

    Times are monotonic, the clock the readiness tracker judges with.
    """

    started_at: float
    paste_mode_at: float | None = None
    _over: bool = field(default=False, repr=False)
    _screen_checked: bool = field(default=False, repr=False)

    def note(self, enabled: bool | None, now: float) -> bool:
        """Take the paste mode as the output now has it. True when it just came on.

        A switch back off during startup is a CLI handing over to its next screen (an
        onboarding or trust dialog), so the count starts again. Once startup is over this
        stops listening: a later switch is the CLI's own business.
        """
        if self.ready(now):
            return False
        if enabled and self.paste_mode_at is None:
            self.paste_mode_at = now
            return True
        if enabled is False:
            self.paste_mode_at = None
        return False

    def ready(self, now: float) -> bool:
        if not self._over:
            settled = (
                self.paste_mode_at is not None
                and now - self.paste_mode_at >= PASTE_MODE_SETTLE_SECONDS
            )
            self._over = settled or now - self.started_at >= PASTE_MODE_DEADLINE_SECONDS
        return self._over

    def screen_check_due(self, now: float) -> bool:
        """True exactly once: the moment the CLI's screen can be judged against its descriptor.

        That is once startup is over *and* the CLI took the terminal over, because a CLI
        selects its screen as it does so (Claude's fullscreen renderer switches to the
        alternate screen in the same first few kilobytes that turn paste mode on). A
        startup that ended on the deadline with no switch says nothing about the screen,
        so it is consumed without being due. Only a pane this daemon started has one of
        these, which is also what makes the reading complete: the daemon parsed every byte
        since the spawn, where an adopted session's switch may have left the retained ring.
        """
        if self._screen_checked or not self.ready(now):
            return False
        self._screen_checked = True
        return self.paste_mode_at is not None
