"""Which model a schedule's next session starts with when the schedule names none.

A schedule may leave its model blank, and most of those have never run, so neither the
row nor its history can say what it will use. The launch path can: it applies the
Project's own default for that harness (`default_agent_models`), then whatever the
harness's configured arguments and the CLI's own settings say. This reads the same
three places in the same order, for a list to show.

It is a reading and never an instruction. The launch resolves the model itself, so a
wrong answer here would be a wrong label and nothing more.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

from .agent_environment import configured_model
from .project_files import project_default_agent_model

#: How long one reading of the config files stands. The Schedule tab re-reads every
#: thirty seconds and on every schedule event, and these files change by hand.
CONFIGURED_TTL_SECONDS = 15.0


@dataclass(frozen=True, slots=True)
class DefaultModel:
    """A model and which layer supplied it. Both are empty when nothing names one."""

    model: str = ""
    source: str = ""


def real_model(value: object) -> str:
    """A recorded model id, or "" for a placeholder such as ``<synthetic>``."""
    text = value.strip() if isinstance(value, str) else ""
    return "" if text.startswith("<") else text


class ScheduleDefaultModels:
    """The default model per ``(Project root, harness)``, briefly cached."""

    def __init__(self, config: Any, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._config = config
        self._clock = clock
        self._cache: dict[tuple[str, str], tuple[float, DefaultModel]] = {}

    async def resolve(
        self, pairs: Iterable[tuple[str, str]]
    ) -> dict[tuple[str, str], DefaultModel]:
        """Every pair's default, reading the files of the stale ones in one thread."""
        now = self._clock()
        wanted = set(pairs)
        stale = [
            pair
            for pair in wanted
            if pair not in self._cache or now - self._cache[pair][0] >= CONFIGURED_TTL_SECONDS
        ]
        if stale:
            found = await asyncio.to_thread(lambda: {pair: self._read(*pair) for pair in stale})
            for pair, default in found.items():
                self._cache[pair] = (now, default)
        return {pair: self._cache[pair][1] for pair in wanted}

    def _read(self, root: str, backend: str) -> DefaultModel:
        if model := project_default_agent_model(root, backend):
            return DefaultModel(model, "project")
        args = (getattr(self._config, "harness_args", None) or {}).get(backend) or []
        if model := configured_model(backend, root, [str(item) for item in args]):
            return DefaultModel(model, "harness")
        return DefaultModel()
