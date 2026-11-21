"""Translate an Antigravity CLI hook into the event the mux ingress reads.

agy runs each `hooks.json` command through `cmd /c`, with the payload as JSON on
stdin, the working directory set to the workspace holding that `hooks.json`, and the
environment inherited from the CLI. Measured 2026-11-20 against agy 1.5.13, every
payload carries `conversationId`, `transcriptPath`
(`brain/<id>/.system_generated/logs/transcript_full.jsonl`), `artifactDirectoryPath`,
`workspacePaths`, `modelName`, `lastUserInput`, `hookEventName`, and `cwd`, and adds:

- `SessionStart`: posted as `SessionStart`. Fires with the first prompt, not at
  launch, and again after `/new` with the new conversation's id.
- `PreInvocation` (`invocationNum`, `initialNumSteps`): once per model call;
  posted as `UserPromptSubmit` for `invocationNum == 0`, dropped otherwise.
- `PostToolUse` (`toolCall{id,name,args}`, `stepIdx`, `error`): posted as
  `PostToolUse`, or `PostToolUseFailure` when `error` is set.
- `Stop` (`terminationReason`, `executionNum`, `fullyIdle`, `continuationActive`,
  `error`): posted as `Stop`.

The payload's `cwd` is the hook's own directory - mux's per-session workspace, not
the agent's - so it is dropped rather than translated: the ingress compares a hook's
`cwd` against the session's, and this one would refuse every rollover as
`cwd_mismatch`. The agent's workspaces are kept, minus mux's own, as
`workspace_paths`.

Stdlib only, because the hook command imports it on every event and runs in a fresh
interpreter each time.
"""

from __future__ import annotations

import os
from typing import Any

#: The prefix a hook command names its event with: `agy.<CLI event name>`.
EVENT_PREFIX = "agy."

#: agy events mux installs a command for (`adapters/agy.py`). `PreToolUse` is absent
#: on purpose: agy reads a decision off that hook's stdout and denies the tool call
#: on the `{}` every other hook prints.
INSTALLED_EVENTS = ("SessionStart", "PreInvocation", "PostToolUse", "Stop")

#: What every agy hook prints. agy parses hook stdout as JSON; an empty object is
#: "no opinion" for every event mux installs.
HOOK_REPLY = "{}"


def _same_path(left: str, right: str) -> bool:
    return os.path.normcase(os.path.abspath(left)) == os.path.normcase(os.path.abspath(right))


def normalize(
    native_event: str, payload: dict[str, Any], hook_dir: str | None = None
) -> tuple[str, dict[str, Any]] | None:
    """``(event, payload)`` for the ingress, or None when the event is not posted.

    ``hook_dir`` is the hook process's working directory, which agy sets to the
    workspace holding the `hooks.json` - mux's per-session one.
    """
    normalized: dict[str, Any] = {
        "session_id": str(payload.get("conversationId") or ""),
        "transcript_path": str(payload.get("transcriptPath") or ""),
        "agy_event": native_event,
    }
    model = payload.get("modelName")
    if isinstance(model, str) and model:
        normalized["model"] = model
    workspaces = payload.get("workspacePaths")
    if isinstance(workspaces, list):
        normalized["workspace_paths"] = [
            item
            for item in workspaces
            if isinstance(item, str) and not (hook_dir and _same_path(item, hook_dir))
        ]
    if native_event == "SessionStart":
        return "SessionStart", normalized
    if native_event == "PreInvocation":
        if payload.get("invocationNum") not in (0, None):
            return None
        normalized["prompt"] = str(payload.get("lastUserInput") or "")
        return "UserPromptSubmit", normalized
    if native_event == "PostToolUse":
        call = payload.get("toolCall")
        call = call if isinstance(call, dict) else {}
        normalized["tool_name"] = str(call.get("name") or "tool")
        args = call.get("args")
        normalized["tool_input"] = args if isinstance(args, dict) else {}
        if call.get("id"):
            normalized["tool_use_id"] = str(call["id"])
        error = str(payload.get("error") or "")
        if error:
            normalized["error"] = error
            return "PostToolUseFailure", normalized
        return "PostToolUse", normalized
    if native_event == "Stop":
        for source, target in (
            ("terminationReason", "termination_reason"),
            ("fullyIdle", "fully_idle"),
            ("continuationActive", "continuation_active"),
            ("error", "error"),
        ):
            if source in payload:
                normalized[target] = payload[source]
        return "Stop", normalized
    return None
