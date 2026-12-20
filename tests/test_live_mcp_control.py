"""Tier B: a real agent's session driven through the real /mcp wire.

The write and control tools are the ones the stub tests cannot fully prove: their
authority lives in the daemon, the endpoint authenticates a real minted token, and
interrupt/end actuate a real PTY. This tier stands up an isolated daemon on an
ephemeral port, spawns a real agent, recovers its bearer token from the live process
environment (via psutil, the way the manual method does), and drives `/mcp` end to
end. It is heavy and quota-consuming, so it is gated behind `live_mcp` +
`SWEMUX_RUN_LIVE_MCP_TESTS=1` and excluded from CI.

Coverage is derived: every agent harness with an MCP client is driven; pi is
excluded by its declared no-MCP-client capability, never skipped. The
`test_every_*` guards run in the default tier so a new harness or a new write tool
fails loudly until it is covered.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
from pathlib import Path

import psutil
import pytest

from swe_mux import app_keys as keys
from swe_mux.config import default_harness_args
from swe_mux.harness import HARNESSES, branch_strategy, live_control_harnesses
from swe_mux.mcp_contract import WRITE_TOOL_NAMES
from tests.support.live_daemon import IsolatedDaemon, isolated_daemon
from tests.support.settle import until

RUN_MCP = os.environ.get("SWEMUX_RUN_LIVE_MCP_TESTS") == "1"
#: A scratch folder the operator has already answered Claude's trust question for. Claude
#: takes no such answer on its command line, and saving one per temporary folder would fill
#: the operator's own settings with folders that no longer exist.
TRUSTED_ROOT = os.environ.get("SWEMUX_LIVE_TRUSTED_ROOT", "")
CONTROL_HARNESSES = list(live_control_harnesses())

BRANCHABLE_HARNESSES = [name for name in CONTROL_HARNESSES if branch_strategy(name)]

_THEN_STAY_BUSY = (
    ' Then, in the same turn, run this exact shell command in the foreground and wait for it: '
    'python -c "import time; time.sleep(90)"'
)
_IDLE_SEED = "Reply with the single word READY and then wait for further instructions."


# ---------------------------------------------------------------- coverage guards


def test_every_mcp_capable_agent_harness_is_covered_by_the_control_canary() -> None:
    """Every agent that can call an MCP tool is driven here, or states why not.

    The registry-derived guard for the wire tier. An agent harness is covered
    exactly when it ships an MCP client (``adapter_family != "pi"``, the same fact
    the frontend gates its per-harness MCP toggle on). pi is excluded by that
    declared capability rather than by a skip inside the test.
    """
    for name, harness in HARNESSES.items():
        expected = harness.adapter_family != "pi"
        assert (name in CONTROL_HARNESSES) == expected, name
    assert CONTROL_HARNESSES, "the control canary covers no harness at all"


def test_every_write_tool_is_covered_by_a_live_wire_test() -> None:
    """A new MCP write tool fails this guard until it is given wire coverage.

    ``run_action`` starts a human-approved task and is covered by the project-actions
    tests (it needs an approved task file, which the wire tier does not author); every
    other write tool is exercised through ``/mcp`` in this module. The partition is
    asserted exhaustively so adding a write tool without coverage fails here.
    """
    driven_on_the_wire = {
        "notify",
        # Driven in the notify canary: both share notify's target resolution and
        # sender attribution, so they need no agents of their own.
        "revoke_message",
        "request_spawn",
        # Driven by the continuation canary, on the branch that test has just made.
        "request_resume",
        "interrupt",
        "end_session",
        # Driven by the land canary from a session whose host process remains on
        # trunk, which is the Codex execution model this write exists for.
        "use_worktree",
        "request_land",
        # Driven in the land canary, from the same worktree and the same session: the
        # two share every bound and differ only in which step the pipeline stops at, so
        # a second agent spawn would prove nothing the first does not.
        "request_verify",
        # Driven by the schedule canary: one agent asks for a one-off far enough ahead
        # that nothing fires during the test, reads it back, and withdraws it.
        "request_schedule",
        "cancel_schedule",
    }
    # `update_schedule` shares the canary's transport and identity; its rules are
    # `test_agent_schedules.py`'s.
    # `set_session_group` only moves a sidebar row; `test_session_groups.py` drives it through
    # the dispatcher.
    # `run_schedule` fires through the scheduler's run-now path, which the schedule tests
    # already drive end to end; its authority rules are `test_run_schedule.py`'s.
    covered_elsewhere = {
        "run_action", "update_schedule", "set_session_group", "run_schedule",
        "agent_channel", "report_result",  # test_agent_inbox.py
    }
    assert set(WRITE_TOOL_NAMES) == driven_on_the_wire | covered_elsewhere
    assert not (driven_on_the_wire & covered_elsewhere)


# ------------------------------------------------------------------- live helpers


async def _spawn_agent(
    daemon: IsolatedDaemon,
    project_id: str,
    backend: str,
    name: str,
    seed: str,
    cwd: str | None = None,
) -> tuple[str, int, str]:
    """Spawn a real agent and return (session id, pid, recovered MCP token).

    ``cwd`` is the checkout the agent is spawned into. It proves the native
    linked-worktree path request_land still prefers for Claude-style sessions;
    the same canary also binds a worktree from a trunk-hosted session to prove
    the Codex path.
    """
    snapshot = await daemon.spawn(project_id, backend, seed, name, cwd=cwd)
    sid = str(snapshot["id"])
    pid = int(snapshot["pid"])
    token = ""
    for _ in range(20):
        try:
            token = daemon.token_for(pid)
            break
        except (psutil.NoSuchProcess, psutil.AccessDenied, KeyError):
            await asyncio.sleep(0.25)
    assert token, f"{backend} spawned no recoverable MCP token"
    return sid, pid, token


# --------------------------------------------------------------- live wire tests


@pytest.mark.live_agent
@pytest.mark.live_mcp
@pytest.mark.skipif(not RUN_MCP, reason="set SWEMUX_RUN_LIVE_MCP_TESTS=1")
@pytest.mark.parametrize("backend", CONTROL_HARNESSES)
async def test_wire_identity_and_env_isolation(backend: str, tmp_path: Path) -> None:
    """The endpoint authenticates the real token, and the child env is isolated.

    Proves the two load-bearing facts: `resolve_caller` maps the recovered bearer
    token to the caller's own session (`get_session(self)` returns its id), and the
    per-session env override held — the spawned agent's `MUX_HOOK_URL` names this
    isolated daemon's port, not the live fleet's, which is what makes the whole tier
    safe to run from a worktree.
    """
    async with isolated_daemon(tmp_path) as daemon:
        project_id = await daemon.register_project()
        sid, pid, token = await _spawn_agent(
            daemon, project_id, backend, "caller", _IDLE_SEED
        )

        env = daemon.child_env(pid)
        assert env.get("MUX_HOOK_URL") == f"http://127.0.0.1:{daemon.port}/api/hooks/{sid}"
        assert env.get("MUX_MCP_TOKEN") == token

        payload, is_error = await daemon.call_tool(token, "get_session", {"session_id": "self"})
        assert not is_error, payload
        assert payload["session_id"] == sid, payload


@pytest.mark.live_agent
@pytest.mark.live_mcp
@pytest.mark.skipif(not RUN_MCP, reason="set SWEMUX_RUN_LIVE_MCP_TESTS=1")
@pytest.mark.parametrize("backend", CONTROL_HARNESSES)
async def test_notify_reaches_a_sibling_queue(backend: str, tmp_path: Path) -> None:
    """A caller's notify lands in a sibling's queue as an attributed message.

    The same wire also covers the two surfaces that bracket it: the pre-send
    check that stages nothing, and the sender's own withdrawal of what it did
    stage. Both share notify's resolution and attribution, so driving them here
    costs no extra agents.
    """
    async with isolated_daemon(tmp_path) as daemon:
        project_id = await daemon.register_project()
        _caller_sid, _caller_pid, caller_token = await _spawn_agent(
            daemon, project_id, backend, "caller", _IDLE_SEED
        )
        target_sid, _target_pid, _target_token = await _spawn_agent(
            daemon, project_id, backend, "target", _IDLE_SEED
        )

        preview, is_error = await daemon.call_tool(
            caller_token,
            "notify",
            {"target": target_sid, "body": "handoff: please continue", "dry_run": True},
        )
        assert not is_error, preview
        assert preview["dry_run"] is True, preview
        assert preview["target_session_id"] == target_sid, preview
        assert "message_id" not in preview, preview
        assert isinstance(preview["target_delivery"]["auto_delivery"], bool), preview

        payload, is_error = await daemon.call_tool(
            caller_token,
            "notify",
            {"target": target_sid, "body": "handoff: please continue", "reason": "wire canary"},
        )
        assert not is_error, payload
        assert payload["target_session_id"] == target_sid, payload
        assert payload.get("message_id"), payload

        # Nothing has delivered it yet, so its sender can still take it back.
        revoked, is_error = await daemon.call_tool(
            caller_token,
            "revoke_message",
            {"message_id": payload["message_id"], "reason": "wire canary"},
        )
        assert not is_error, revoked
        assert revoked["status"] == "revoked", revoked
        assert revoked["queue_state"] == "cancelled", revoked


@pytest.mark.live_agent
@pytest.mark.live_mcp
@pytest.mark.skipif(not RUN_MCP, reason="set SWEMUX_RUN_LIVE_MCP_TESTS=1")
@pytest.mark.parametrize("backend", CONTROL_HARNESSES)
async def test_interrupt_is_readiness_gated_on_the_wire(backend: str, tmp_path: Path) -> None:
    """Interrupt through the wire either acts or is refused with its typed reason.

    Interrupt is fail-closed on readiness, so the deterministic assertion is that the
    granted call resolves to one of two real outcomes — an interrupt, or a typed
    `readiness_not_safe` refusal — never a crash and never a silent success. Both
    prove the gate is on the acting path.
    """
    async with isolated_daemon(tmp_path) as daemon:
        project_id = await daemon.register_project()
        _caller_sid, _caller_pid, caller_token = await _spawn_agent(
            daemon, project_id, backend, "caller", _IDLE_SEED
        )
        target_sid, _target_pid, _target_token = await _spawn_agent(
            daemon, project_id, backend, "target", _IDLE_SEED
        )

        payload, is_error = await daemon.call_tool(
            caller_token, "interrupt", {"target": target_sid, "reason": "wire canary"}
        )
        if is_error:
            assert payload.get("error") == "readiness_not_safe", payload
        else:
            assert payload["status"] == "interrupted", payload
            assert payload["grant"] == "granted", payload


@pytest.mark.live_agent
@pytest.mark.live_mcp
@pytest.mark.skipif(not RUN_MCP, reason="set SWEMUX_RUN_LIVE_MCP_TESTS=1")
@pytest.mark.parametrize("backend", CONTROL_HARNESSES)
async def test_end_session_ends_a_sibling_gracefully(backend: str, tmp_path: Path) -> None:
    """A granted end_session actuates a real graceful, agent-initiated end."""
    async with isolated_daemon(tmp_path) as daemon:
        project_id = await daemon.register_project()
        _caller_sid, _caller_pid, caller_token = await _spawn_agent(
            daemon, project_id, backend, "caller", _IDLE_SEED
        )
        target_sid, _target_pid, _target_token = await _spawn_agent(
            daemon, project_id, backend, "target", _IDLE_SEED
        )

        payload, is_error = await daemon.call_tool(
            caller_token, "end_session", {"target": target_sid, "reason": "wire canary"}
        )
        assert not is_error, payload
        assert payload["status"] == "ended", payload
        assert payload["grant"] == "granted", payload
        assert payload["end_reason"] == "agent_ended", payload

        # The record survives as ended/absent; it never stays live.
        for _ in range(20):
            snapshot = await daemon.session(target_sid)
            if snapshot is None or snapshot.get("state") in {"exited", "crashed"}:
                break
            await asyncio.sleep(0.25)
        else:
            pytest.fail(f"{backend} target never reached a terminal state")


@pytest.mark.live_agent
@pytest.mark.live_mcp
@pytest.mark.skipif(not RUN_MCP, reason="set SWEMUX_RUN_LIVE_MCP_TESTS=1")
@pytest.mark.parametrize("backend", CONTROL_HARNESSES)
async def test_request_spawn_granted_creates_then_ends(backend: str, tmp_path: Path) -> None:
    """A granted request_spawn creates a live session the caller can then end.

    The spawn -> monitor -> end lifecycle the granted-spawn feature exists for: the
    call returns a live session id (not a draft), get_session reads it, and
    end_session tears it down.
    """
    async with isolated_daemon(tmp_path) as daemon:
        project_id = await daemon.register_project()
        _caller_sid, _caller_pid, caller_token = await _spawn_agent(
            daemon, project_id, backend, "caller", _IDLE_SEED
        )

        payload, is_error = await daemon.call_tool(
            caller_token,
            "request_spawn",
            {"prompt": _IDLE_SEED, "backend": backend, "name": "spawned", "reason": "wire canary"},
        )
        assert not is_error, payload
        assert payload["status"] == "spawned", payload
        spawned_id = str(payload["session_id"])

        seen, _ = await daemon.call_tool(caller_token, "get_session", {"session_id": spawned_id})
        assert seen["session_id"] == spawned_id, seen

        ended, end_error = await daemon.call_tool(
            caller_token, "end_session", {"target": spawned_id, "reason": "wire canary cleanup"}
        )
        assert not end_error, ended
        assert ended["status"] == "ended", ended


def _trusting(backend: str, root: Path) -> dict[str, list[str]]:
    """Launch arguments that make ``root`` a trusted folder for this run alone.

    An agent in a new folder stops at its CLI's trust question and never reads its prompt.
    Codex and Antigravity take the answer as an argument, which writes nothing to the
    operator's own settings. Claude takes none, so it needs `TRUSTED_ROOT`.
    """
    key = os.path.normcase(str(root.resolve()))
    arguments = default_harness_args()
    if backend == "codex":
        answer = f'projects={{ {json.dumps(key)} = {{ trust_level = "trusted" }} }}'
        # The hooks it would ask about are the operator's own and the ones mux injects,
        # whose command names this checkout rather than the app's.
        arguments[backend] = ["-c", answer, "--dangerously-bypass-hook-trust"]
    if backend == "agy":
        answer = json.dumps({"trustedWorkspaces": [str(root.resolve())]})
        arguments[backend] = ["--settings", answer]
    return arguments


async def _said(daemon: IsolatedDaemon, token: str, sid: str, role: str) -> list[str]:
    page, is_error = await daemon.call_tool(
        token, "read_transcript", {"session_id": sid, "max_messages": 40}
    )
    return [] if is_error else [m["text"] for m in page["messages"] if m["role"] == role]


async def _until_said(
    daemon: IsolatedDaemon, token: str, sid: str, role: str, words: str, *, seconds: float
) -> list[str]:
    """Wait for ``role`` to say ``words``, and return everything it has said."""
    heard: list[str] = []
    deadline = asyncio.get_running_loop().time() + seconds
    while asyncio.get_running_loop().time() < deadline:
        heard = await _said(daemon, token, sid, role)
        if any(words in text for text in heard):
            return heard
        # Under the per-session tool-call rate, for a wait that runs its full length.
        await asyncio.sleep(1.0)
    snapshot = await daemon.session(sid)
    pytest.fail(f"{role} of {sid} never said {words!r}; state={snapshot and snapshot['state']}, "
                f"heard={heard}")


@pytest.mark.live_agent
@pytest.mark.live_mcp
@pytest.mark.skipif(not RUN_MCP, reason="set SWEMUX_RUN_LIVE_MCP_TESTS=1")
@pytest.mark.parametrize("backend", BRANCHABLE_HARNESSES)
async def test_an_agent_branches_itself_and_the_branch_is_resumed(
    backend: str, tmp_path: Path
) -> None:
    """The copy remembers what only the original was told, and can be reopened later.

    What no fake can answer: that the CLI opens the copy of a conversation whose turn is
    still running, runs the prompt it was started on, and recalls the context. An agent
    asking for its own branch is always mid-turn, so the caller is left inside a command.
    Antigravity can only be branched before the prompt it is working on, and is therefore
    branched after its first turn instead.
    """
    root = tmp_path / "repo"
    if backend == "claude":
        if not TRUSTED_ROOT:
            pytest.skip("set SWEMUX_LIVE_TRUSTED_ROOT to a scratch folder Claude trusts")
        root = Path(TRUSTED_ROOT)
    trusted = _trusting(backend, root)
    # Off by default, and while it is off a resumed prompt waits in the queue for a person.
    async with isolated_daemon(
        tmp_path, root=root, harness_args=trusted, auto_delivery_enabled=True
    ) as daemon:
        project_id = await daemon.register_project()
        caller_sid, _pid, token = await _spawn_agent(
            daemon, project_id, backend, "caller",
            "The code word is PERSIMMON. Reply with the single word READY."
            + ("" if backend == "agy" else _THEN_STAY_BUSY),
        )
        await _until_said(daemon, token, caller_sid, "assistant", "READY", seconds=60)
        if backend != "agy":
            # Long enough for the command to have been asked for, and far from its end.
            await asyncio.sleep(4)
            caller = await daemon.session(caller_sid)
            assert caller is not None and caller["state"] in {"working", "awaiting"}, caller
        sent, is_error = await daemon.call_tool(
            token,
            "request_spawn",
            {"prompt": "Reply with only the code word you were told earlier, in lower case.",
             "branch_from": "self", "name": "branch", "reason": "wire canary"},
        )
        assert not is_error, sent
        assert sent["status"] == "spawned", sent
        assert sent["continues"]["kind"] == "branch", sent
        branch_sid = str(sent["session_id"])
        assert branch_sid != caller_sid
        await _until_said(daemon, token, branch_sid, "assistant", "persimmon", seconds=120)
        # The original was never spoken to.
        assert not any(
            "lower case" in text for text in await _said(daemon, token, caller_sid, "user")
        )

        seen, _ = await daemon.call_tool(token, "get_session", {"session_id": branch_sid})
        run_id = str(seen["agent_run_id"])
        ended, is_error = await daemon.call_tool(token, "end_session", {"target": branch_sid})
        assert not is_error, ended
        resumed, is_error = await daemon.call_tool(
            token, "request_resume", {"target": run_id, "prompt": "Reply with the word RESUMED."}
        )
        assert not is_error, resumed
        assert resumed["status"] == "spawned" and "message" not in resumed, resumed
        resumed_sid = str(resumed["session_id"])
        heard = await _until_said(
            daemon, token, resumed_sid, "assistant", "RESUMED", seconds=90
        )
        # The conversation it reopened is the branch's own, with everything in it.
        assert any("persimmon" in text for text in heard), heard
        # And what it was asked arrived whole: a paste into a CLI that is still starting
        # arrives damaged.
        asked = (await _said(daemon, token, resumed_sid, "user"))[-1]
        assert "[swe-mux] Agent session" in asked and "\n\nReply with" in asked, asked


@pytest.mark.live_agent
@pytest.mark.live_mcp
@pytest.mark.skipif(not RUN_MCP, reason="set SWEMUX_RUN_LIVE_MCP_TESTS=1")
@pytest.mark.parametrize("backend", BRANCHABLE_HARNESSES)
async def test_an_agent_schedules_its_own_return_and_comes_back_to_the_whole_prompt(
    backend: str, tmp_path: Path
) -> None:
    """Schedule yourself, end, and be reopened: the prompt arrives with its beginning.

    The fire is pressed by hand rather than waited for, which changes when it happens and
    nothing about how. What the CLI received is read back as well as what it answered: a
    model answers well enough from a message that lost its first words.
    """
    root = tmp_path / "repo"
    if backend == "claude":
        if not TRUSTED_ROOT:
            pytest.skip("set SWEMUX_LIVE_TRUSTED_ROOT to a scratch folder Claude trusts")
        root = Path(TRUSTED_ROOT)
    async with isolated_daemon(
        tmp_path, root=root, harness_args=_trusting(backend, root), auto_delivery_enabled=True
    ) as daemon:
        project_id = await daemon.register_project()
        sid, _pid, token = await _spawn_agent(
            daemon, project_id, backend, "sleeper",
            "The code word is PERSIMMON. Reply with the single word READY.",
        )
        _watcher_sid, _watcher_pid, watcher = await _spawn_agent(
            daemon, project_id, backend, "watcher", _IDLE_SEED
        )
        await _until_said(daemon, token, sid, "assistant", "READY", seconds=60)
        made, is_error = await daemon.call_tool(
            token,
            "request_schedule",
            {"action": "resume", "target": "self", "in_minutes": 600,
             "prompt": "Reply with the code word in lower case, then the word RETURNED."},
        )
        assert not is_error and made["status"] == "scheduled", made
        ended, is_error = await daemon.call_tool(watcher, "end_session", {"target": sid})
        assert not is_error, ended

        response = await daemon.client.post(f"/api/schedules/{made['schedule_id']}/run")
        fired = (await response.json())["run"]
        assert response.status == 200, fired
        assert fired["outcome"] == "spawned" and not fired["queued_messages"], fired
        back = str(fired["session_id"])
        heard = await _until_said(daemon, watcher, back, "assistant", "RETURNED", seconds=90)
        assert any("persimmon" in text for text in heard), heard
        asked = (await _said(daemon, watcher, back, "user"))[-1]
        assert asked.startswith("[swe-mux] Scheduled message:"), asked
        assert "\n\nReply with the code word" in asked, asked
        pane = await daemon.session(back)
        # Nobody typed it, however long the CLI took to load.
        assert pane is not None and pane["last_human_prompt_at"] is None, pane


@pytest.mark.live_agent
@pytest.mark.live_mcp
@pytest.mark.skipif(not RUN_MCP, reason="set SWEMUX_RUN_LIVE_MCP_TESTS=1")
@pytest.mark.parametrize("backend", BRANCHABLE_HARNESSES)
async def test_a_message_sent_to_a_reopening_agent_arrives_whole(
    backend: str, tmp_path: Path
) -> None:
    """Held while its CLI is starting, then delivered whole and known to have been.

    The conversation is reopened with no prompt, as the Resume button does. The hold is read
    at the moment a paste would be damaged, since an idle host is past it before a queued
    message gets its turn. Arrival is read off the daemon's own comparison, so a CLI that
    reports its prompt in a form the comparison cannot match fails here too.
    """
    root = tmp_path / "repo"
    if backend == "claude":
        if not TRUSTED_ROOT:
            pytest.skip("set SWEMUX_LIVE_TRUSTED_ROOT to a scratch folder Claude trusts")
        root = Path(TRUSTED_ROOT)
    async with isolated_daemon(
        tmp_path,
        root=root,
        harness_args=_trusting(backend, root),
        auto_delivery_enabled=True,
        # So the message goes the moment readiness allows it, with no pause on top.
        auto_delivery_stable_seconds=0.0,
    ) as daemon:
        project_id = await daemon.register_project()
        sid, _pid, token = await _spawn_agent(
            daemon, project_id, backend, "target",
            "The code word is PERSIMMON. Reply with the single word READY.",
        )
        _caller_sid, _caller_pid, caller = await _spawn_agent(
            daemon, project_id, backend, "caller", _IDLE_SEED
        )
        await _until_said(daemon, token, sid, "assistant", "READY", seconds=60)
        ended, is_error = await daemon.call_tool(caller, "end_session", {"target": sid})
        assert not is_error, ended

        # The session object itself, because the moment in question is over before a resume
        # answers: an ordinary send right as the CLI takes its terminal over.
        live = daemon.app[keys.SESSIONS].sessions
        before = set(live)
        resuming = asyncio.create_task(
            daemon.client.post(f"/api/history/{sid}/resume", json={"project_id": project_id})
        )
        while not (fresh := [item for item in live if item not in before]):
            assert not resuming.done(), await (await resuming).text()
            await asyncio.sleep(0.02)
        back = fresh[0]
        startup = live[back].cli_startup
        assert startup is not None
        await until(lambda: startup.paste_mode_at is not None, seconds=45)
        verdict = daemon.app[keys.PROMPT_QUEUE].readiness.evaluate(live[back], adopt=False)
        assert "agent_still_starting" in verdict["reasons"], verdict["reasons"]

        response = await resuming
        assert response.status in {200, 201}, await response.text()
        sent, is_error = await daemon.call_tool(
            caller,
            "notify",
            {"target": back, "body": "This is the first line of three.\n\n"
             "- and this is the second, which is a list item\n"
             "Reply with the code word in lower case, then the word RECEIVED."},
        )
        assert not is_error, sent
        heard = await _until_said(daemon, caller, back, "assistant", "RECEIVED", seconds=90)
        assert any("persimmon" in text for text in heard), heard
        asked = (await _said(daemon, caller, back, "user"))[-1]
        assert "first line of three.\n\n- and this" in asked.replace("\r\n", "\n"), asked

        status: dict[str, object] = {}
        for _ in range(20):
            status, _ = await daemon.call_tool(
                caller, "message_status", {"message_id": sent["message_id"]}
            )
            if status.get("arrival"):
                break
            await asyncio.sleep(0.5)
        assert status["arrival"] == "intact", (status, asked)


@pytest.mark.live_agent
@pytest.mark.live_mcp
@pytest.mark.skipif(not RUN_MCP, reason="set SWEMUX_RUN_LIVE_MCP_TESTS=1")
@pytest.mark.parametrize("backend", CONTROL_HARNESSES)
async def test_request_schedule_is_attributed_listed_and_withdrawn(
    backend: str, tmp_path: Path
) -> None:
    """A real agent's token writes a schedule it can read back and withdraw.

    Proves the wire facts the service tests cannot: the author recorded is the
    session the bearer token belongs to, `list_schedules(mine)` finds it through that
    same identity, and `cancel_schedule` is accepted from the author. The fire time is
    hours away, so nothing starts during the test; whether the scratch Project arms it
    or files it for approval depends on its opt-in, and both are legitimate answers.
    """
    async with isolated_daemon(tmp_path) as daemon:
        project_id = await daemon.register_project()
        caller_sid, _caller_pid, caller_token = await _spawn_agent(
            daemon, project_id, backend, "caller", _IDLE_SEED
        )

        preview, preview_error = await daemon.call_tool(
            caller_token,
            "request_schedule",
            {"prompt": "Check the build.", "cron": "0 9 * * *", "dry_run": True},
        )
        assert not preview_error, preview
        assert preview["status"] == "dry_run", preview

        made, is_error = await daemon.call_tool(
            caller_token,
            "request_schedule",
            {"prompt": "Check the build.", "in_minutes": 600, "reason": "wire canary"},
        )
        assert not is_error, made
        assert made["status"] in {"scheduled", "awaiting_approval"}, made
        assert made["author"]["session_id"] == caller_sid, made
        schedule_id = str(made["schedule_id"])

        listed, list_error = await daemon.call_tool(caller_token, "list_schedules", {"mine": True})
        assert not list_error, listed
        assert [item["schedule_id"] for item in listed["schedules"]] == [schedule_id], listed

        cancelled, cancel_error = await daemon.call_tool(
            caller_token, "cancel_schedule", {"schedule_id": schedule_id, "reason": "cleanup"}
        )
        assert not cancel_error, cancelled
        assert cancelled["status"] == "cancelled", cancelled


@pytest.mark.live_agent
@pytest.mark.live_mcp
@pytest.mark.skipif(not RUN_MCP, reason="set SWEMUX_RUN_LIVE_MCP_TESTS=1")
@pytest.mark.parametrize("backend", CONTROL_HARNESSES)
async def test_request_land_enqueues_the_callers_own_worktree(
    backend: str, tmp_path: Path
) -> None:
    """A granted request_land enqueues the checkout the caller is actually in.

    The dangerous tools remain targetless under both execution models. An agent
    spawned into a worktree lands its live checkout (Claude); a session whose
    host process stays on trunk first binds one exact linked worktree, then lands
    that run-bound selection (Codex).
    """
    async with isolated_daemon(tmp_path) as daemon:
        await asyncio.to_thread(
            subprocess.run,
            ["git", "commit", "-q", "--allow-empty", "-m", "initial"],
            cwd=daemon.root,
            check=True,
        )
        worktree = tmp_path / "wt-alpha"
        await asyncio.to_thread(
            subprocess.run,
            ["git", "worktree", "add", "-b", "worktree-alpha", str(worktree)],
            cwd=daemon.root,
            check=True,
        )
        # A branch that is level with the trunk has nothing to land, and the service
        # says so rather than queueing a no-op — so the canary has to give the
        # worktree a commit of its own before it can prove anything about scoping.
        await asyncio.to_thread(
            subprocess.run,
            ["git", "commit", "-q", "--allow-empty", "-m", "work on the branch"],
            cwd=worktree,
            check=True,
        )
        codex_worktree = tmp_path / "wt-codex"
        await asyncio.to_thread(
            subprocess.run,
            ["git", "worktree", "add", "-b", "worktree-codex", str(codex_worktree)],
            cwd=daemon.root,
            check=True,
        )
        await asyncio.to_thread(
            subprocess.run,
            ["git", "commit", "-q", "--allow-empty", "-m", "codex branch work"],
            cwd=codex_worktree,
            check=True,
        )
        project_id = await daemon.register_project()
        _sid, pid, token = await _spawn_agent(
            daemon, project_id, backend, "brancher", _IDLE_SEED, cwd=str(worktree)
        )
        assert pid

        # The verify-only kind first, because one branch holds one request at a time:
        # both tools reach the same service over the same wire and the only difference
        # is which step the pipeline stops at.
        checked, check_error = await daemon.call_tool(
            token, "request_verify", {"reason": "wire canary"}
        )
        assert not check_error, checked
        assert checked["state"] == "queued", checked
        assert checked["kind"] == "verify", checked
        assert checked["branch"] == "worktree-alpha", checked
        cancelled = await daemon.client.delete(f"/api/land/{checked['id']}")
        assert cancelled.status == 200, await cancelled.text()

        # A trunk-hosted session gets an actionable context refusal rather than
        # asking the queue to land master into itself.
        _trunk_sid, _trunk_pid, trunk_token = await _spawn_agent(
            daemon, project_id, backend, "in-trunk", _IDLE_SEED
        )
        context, context_error = await daemon.call_tool(trunk_token, "worktree_context", {})
        assert not context_error, context
        assert context["source"] == "primary_cwd", context
        assert context["code"] == "worktree_context_required", context
        refused, refused_error = await daemon.call_tool(
            trunk_token, "request_land", {"reason": "wire canary"}
        )
        assert refused_error, refused
        assert refused.get("error") == "worktree_context_required", refused
        assert "use_worktree" in str(refused.get("message") or ""), refused

        selected, selection_error = await daemon.call_tool(
            trunk_token, "use_worktree", {"worktree_root": str(codex_worktree)}
        )
        assert not selection_error, selected
        assert selected["source"] == "bound", selected
        assert selected["branch"] == "worktree-codex", selected

        codex_land, codex_land_error = await daemon.call_tool(
            trunk_token, "request_land", {"reason": "bound wire canary"}
        )
        assert not codex_land_error, codex_land
        assert codex_land["state"] == "queued", codex_land
        assert codex_land["branch"] == "worktree-codex", codex_land
