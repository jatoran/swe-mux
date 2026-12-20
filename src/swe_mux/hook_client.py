from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request

from .ui_messages import ui_message

# Events whose loss leaves a session misrepresented until something else happens
# to correct it; when the POST cannot be delivered they are spooled to disk for
# the daemon to replay. Tool-use events are self-correcting and not persisted.
#
# Blocking events are here for the same reason terminal ones are: a permission
# dialog raised during a session-preserving daemon restart (a routine operation)
# has no second source. The transcript tail reads "open" (an in-flight tool) and
# the PTY reads "approval", so neither watchdog path can fire and the session
# sits displayed as "working" until the 900s no-evidence fleet alarm — with the
# user's attention on a prompt nothing is showing them.
_DURABLE_EVENTS = {
    "SessionStart",
    "Stop",
    "SessionEnd",
    "turn_ended",
    "agent-turn-complete",
    "task_complete",
    "PermissionRequest",
    "Notification",
    "approval_needed",
    "exec_approval_request",
    "apply_patch_approval_request",
    "request_user_input",
}
_TIMEOUTS = (2.0, 3.0, 5.0)
_ATTEMPTS = len(_TIMEOUTS)
_STARTUP_EXTRA_ATTEMPTS = 2
_MIN_RETRY_WINDOW = 0.5

# Events whose response the harness reads back as a decision. For these the POST
# is not only a report — the agent is parked on it — so the first attempt runs on
# a tight single-shot budget and its body is parsed. Everything about this path
# fails open: no response, a slow one, a malformed one, or a daemon that is not
# running all leave stdout empty, and an empty stdout means "ask", which is the
# behaviour with no hook installed at all.
_DECISION_EVENTS = {"PermissionRequest"}
_DECISION_TIMEOUT = 3.0

# The Claude status-line tee. The CLI runs this command with a JSON snapshot on
# stdin on every assistant message and shows whatever it prints, so the shim
# must (1) run the user's own status-line command with that same stdin and print
# its output unchanged, and (2) post the snapshot to the daemon - in that order,
# because the terminal must never wait on the daemon. Single attempt, short
# budget, no spool: the next message brings a fresher snapshot, so a missed one
# is not worth retrying and is never worth replaying later.
#
# `Status` is not a hook event. It lives here because the identity file, the
# ingress route, and the executable are the hooks' already, and a second shim
# would be a second copy of every trap those solved.
_STATUS_EVENT = "Status"
_STATUS_POST_TIMEOUT = 2.0
# The user's command is a status script and should take milliseconds; Claude
# also cancels the whole tee when a newer update arrives, so this is a stall
# bound rather than a budget the script is expected to use.
_STATUS_DELEGATE_TIMEOUT = 10.0
# What the tee will forward from the delegate. Status lines are a few rows.
_STATUS_OUTPUT_BYTES = 64 * 1024


def _request(url: str, secret: str, body: bytes) -> urllib.request.Request:
    return urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={"Content-Type": "application/json", "X-Mux-Hook-Secret": secret},
    )


def _post_for_decision(url: str, secret: str, body: bytes) -> tuple[bool, object | None]:
    """One fast attempt, returning ``(delivered, hookSpecificOutput or None)``.

    Deliberately not retried. A retry loop here is time the agent spends parked
    on a permission prompt that mux might have answered instantly, and the report
    half of the event is covered by the ordinary retry path below when this
    misses. Bounded response read because the body is daemon-authored but the
    parse still runs in the user's turn.
    """
    try:
        with urllib.request.urlopen(_request(url, secret, body), timeout=_DECISION_TIMEOUT) as fp:
            raw = fp.read(64 * 1024)
    except OSError as error:
        sys.stderr.write(f"swe-mux hook decision POST failed: {error}\n")
        return False, None
    try:
        parsed = json.loads(raw.decode("utf-8", errors="replace") or "{}")
    except ValueError:
        return True, None
    if not isinstance(parsed, dict):
        return True, None
    decision = parsed.get("hookSpecificOutput")
    return True, decision if isinstance(decision, dict) else None


def _print_inbox(url: str, secret: str, raw: bytes) -> None:
    """Only relay contextual output. This path cannot allow a permission."""
    try:
        result = json.loads(raw)
    except ValueError:
        return
    inbox = result.get("inbox") if isinstance(result, dict) else None
    if not isinstance(inbox, dict) or not isinstance(inbox.get("receipt"), str):
        return
    output = inbox.get("output")
    if not isinstance(output, dict):
        return
    detail = output.get("hookSpecificOutput")
    if isinstance(detail, dict) and isinstance(detail.get("additionalContext"), str):
        reply: dict[str, object] = {
            "hookSpecificOutput": {
                "hookEventName": detail.get("hookEventName"),
                "additionalContext": detail["additionalContext"],
            }
        }
    elif output.get("decision") == "block" and isinstance(output.get("reason"), str):
        reply = {"decision": "block", "reason": output["reason"]}
    else:
        return
    sys.stdout.write(json.dumps({**reply, "systemMessage": output.get("systemMessage", "")}))
    sys.stdout.flush()
    ack = json.dumps({"event": "InboxAck", "receipt": inbox["receipt"]}).encode()
    _post_once(url, secret, ack, 1.0)


def _post(url: str, secret: str, body: bytes, can_spool: bool = False) -> bool | None:
    """Deliver ``body``: True when delivered, False when not, None when refused.

    A 4xx is the daemon's final answer about this exact body - too large, a session
    that has ended, a secret that is wrong - so it is not resent: the 2026-10-16 fleet
    resent each of 1,688 oversized bodies twice more, into the same refusal. A
    refused event is not spooled either, because replaying it would be refused too.
    """
    request = _request(url, secret, body)
    last_error: OSError | None = None
    # A starting daemon advertises a three-second retry interval. Keep the
    # existing total budget even when some attempts spend it waiting for boot.
    deadline = time.monotonic() + sum(_TIMEOUTS) + 0.6
    attempts = 0
    for attempt in range(_ATTEMPTS + _STARTUP_EXTRA_ATTEMPTS):
        delay = 0.2 * (attempt + 1)
        starting = False
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        attempts += 1
        try:
            # Old helpers and spooled events must never consume an inbox.
            # A retry reports telemetry only, since an earlier response may be lost.
            request.add_header("X-Mux-Inbox", "1" if attempt == 0 else "0")
            timeout = _TIMEOUTS[min(attempt, _ATTEMPTS - 1)]
            response = urllib.request.urlopen(request, timeout=min(timeout, remaining))
            try:
                reply = response.read(64 * 1024)
            finally:
                response.close()
        except urllib.error.HTTPError as error:
            error.close()
            if 400 <= error.code < 500:
                sys.stderr.write(f"swe-mux hook POST refused: HTTP {error.code}\n")
                return None
            if error.code == 503:
                # Spool before a short-lived SessionEnd or approval hook can
                # be killed by its caller. Transient tool events cannot replay.
                if can_spool:
                    return False
                retry = error.headers.get("Retry-After", "") if error.headers else ""
                if retry.isascii() and retry.isdecimal() and len(retry) <= 5:
                    starting = True
                    delay = max(delay, min(3, int(retry)))
            last_error = error
        except OSError as error:
            last_error = error
            if can_spool:
                return False
        else:
            if b'"inbox"' in reply:
                _print_inbox(url, secret, reply)
            return True
        # During a swap the first two attempts can hit a closed listener.
        # A subsequent startup response means the successor is now reachable.
        # Use the remaining budget only while it explicitly asks for a retry.
        limit = _ATTEMPTS + (_STARTUP_EXTRA_ATTEMPTS if starting else 0)
        wait_budget = deadline - time.monotonic() - _MIN_RETRY_WINDOW
        if attempts >= limit or wait_budget <= 0:
            break
        time.sleep(min(delay, wait_budget))
    sys.stderr.write(f"swe-mux hook POST failed after {attempts} attempts: {last_error}\n")
    return False


# The hook credentials this process must use, named by `--identity <path>` in the
# command the harness settings file carries. It exists because the environment is
# not a trustworthy channel for them.
#
# Measured 2026-08-10: Claude Code 2.1.227 parks a pane's conversation into a
# background job hosted by a shared, long-lived `claude daemon run` process. That
# daemon is spawned once per machine by whichever CLI happened to need it first,
# and every background agent it later starts inherits *that* process's
# environment — including `MUX_HOOK_URL`/`MUX_HOOK_SECRET` belonging to a pane
# that has since exited. One such daemon posted 744 hook events to
# `/api/hooks/<retired session>` and got 744 HTTP 404s while the pane the work
# actually belonged to received exactly one hook in its lifetime.
#
# `--settings` is propagated per request and always names the requesting pane's
# file, so the settings file is the one channel that stays correct across that
# hand-off. The identity file therefore wins over the environment; the
# environment remains the fallback for harnesses with no per-session settings
# file of their own.
_IDENTITY_FLAG = "--identity"


def _identity(path: str) -> dict[str, str]:
    try:
        with open(path, "rb") as handle:
            data = json.loads(handle.read().decode("utf-8", errors="replace"))
    except (OSError, ValueError) as error:
        sys.stderr.write(f"swe-mux hook identity {path} unreadable: {error}\n")
        return {}
    if not isinstance(data, dict):
        return {}
    return {key: value for key, value in data.items() if isinstance(value, str) and value}


def _parse_argv(argv: list[str]) -> tuple[str, dict[str, str], str]:
    """Split ``<event> [--identity PATH] [inline payload]``.

    The inline payload is the legacy fallback for a harness that passes the hook
    body as an argument instead of on stdin, so the flag has to be consumed
    before the first remaining positional is read as that body.
    """
    event = argv[1] if len(argv) > 1 else "hook"
    identity: dict[str, str] = {}
    positional: list[str] = []
    rest = argv[2:]
    index = 0
    while index < len(rest):
        if rest[index] == _IDENTITY_FLAG and index + 1 < len(rest):
            identity = _identity(rest[index + 1])
            index += 2
            continue
        positional.append(rest[index])
        index += 1
    return event, identity, positional[0] if positional else ""


def _spool(spool: str | None, event: str, payload: object) -> None:
    if not spool:
        return
    # The wall-clock stamp is what lets the daemon tell a genuinely-missed
    # terminal event from a stale one: a Stop spooled during turn N must not be
    # replayed into turn N+1, and a spool left behind by a demoted shell must not
    # replay into the next promotion.
    record = json.dumps({"event": event, "payload": payload, "spooled_at": time.time()})
    try:
        with open(spool, "ab") as handle:
            handle.write(record.encode() + b"\n")
    except OSError as error:
        sys.stderr.write(f"swe-mux hook spool write failed for {event}: {error}\n")


def _post_once(url: str, secret: str, body: bytes, timeout: float) -> bool:
    """One attempt, no retry: for a report a fresher one will soon replace."""
    try:
        urllib.request.urlopen(_request(url, secret, body), timeout=timeout).close()
        return True
    except OSError as error:
        sys.stderr.write(f"swe-mux status POST failed: {error}\n")
        return False


def _status_shell(command: str) -> list[str]:
    """How Claude Code itself would run this command line on this host.

    Claude dispatches a status-line command through a shell: on Windows that is
    Git Bash when one is available (`CLAUDE_CODE_GIT_BASH_PATH` names it) and
    PowerShell otherwise, and `/bin/sh` everywhere else. The delegate is the
    user's own command string, written for whichever of those they have, so it
    has to reach the same shell to mean the same thing.
    """
    if os.name != "nt":
        return ["/bin/sh", "-c", command]
    bash = os.environ.get("CLAUDE_CODE_GIT_BASH_PATH") or shutil.which("bash")
    if bash:
        return [bash, "-c", command]
    return ["powershell", "-NoProfile", "-NonInteractive", "-Command", command]


def _run_delegate(command: str, stdin: bytes) -> tuple[bytes, dict[str, object]]:
    """Run the user's status-line command on the CLI's snapshot.

    Returns its stdout (bounded) and a report the daemon logs: a delegate that
    fails leaves the pane's status row empty, which is invisible in the pane
    and must not be invisible everywhere.
    """
    started = time.monotonic()
    report: dict[str, object] = {"ok": False, "exit_code": None, "error": None, "elapsed_ms": 0}
    try:
        completed = subprocess.run(  # noqa: S603 - the user's own configured command
            _status_shell(command),
            input=stdin,
            capture_output=True,
            timeout=_STATUS_DELEGATE_TIMEOUT,
            check=False,
            # The frozen GUI hook helper has no console to pass to its shell.
            # Redirecting stdio alone still creates a visible window per refresh.
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired:
        report["error"] = f"timed out after {_STATUS_DELEGATE_TIMEOUT:g}s"
    except OSError as error:
        report["error"] = str(error)
    else:
        report["exit_code"] = completed.returncode
        report["ok"] = completed.returncode == 0
        if completed.stderr:
            sys.stderr.buffer.write(completed.stderr[:_STATUS_OUTPUT_BYTES])
            sys.stderr.flush()
        if completed.returncode != 0:
            tail = completed.stderr.decode("utf-8", errors="replace").strip()[-300:]
            report["error"] = f"exit {completed.returncode}" + (f": {tail}" if tail else "")
        report["elapsed_ms"] = int((time.monotonic() - started) * 1000)
        return completed.stdout[:_STATUS_OUTPUT_BYTES], report
    report["elapsed_ms"] = int((time.monotonic() - started) * 1000)
    return b"", report


def _status_line(identity: dict[str, str], url: str | None, secret: str | None) -> None:
    """The tee: the user's status line first and unchanged, then the report."""
    raw = _read_payload_bytes()
    command = identity.get("status_line_command")
    if command:
        output, report = _run_delegate(command, raw)
        sys.stdout.buffer.write(output)
        sys.stdout.flush()
    else:
        # Nothing to delegate to. The settings only carry the tee when a command
        # was resolved at spawn, so this is an identity file edited or replaced
        # since; the pane shows an empty row and the daemon is told why.
        report = {
            "ok": False,
            "exit_code": None,
            "error": ui_message("hook_client.0da7e816bd"),
            "elapsed_ms": 0,
        }
    if not url or not secret:
        return
    try:
        payload = json.loads(raw.decode("utf-8", errors="replace") or "{}")
    except ValueError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    payload["delegate"] = report
    _post_once(
        url,
        secret,
        json.dumps({"event": _STATUS_EVENT, "payload": payload}).encode(),
        _STATUS_POST_TIMEOUT,
    )


def _read_payload_bytes() -> bytes:
    buffer = getattr(sys.stdin, "buffer", None)
    if buffer is not None:
        raw: bytes = buffer.read()
        return raw
    return str(sys.stdin.read()).encode("utf-8", errors="replace") if sys.stdin is not None else b""


def _read_payload() -> str:
    """The hook payload, decoded as the UTF-8 that JSON is defined to be.

    `sys.stdin.read()` decodes with the process's locale encoding, which on
    Windows is the ANSI code page (cp1252) with `errors="surrogateescape"`. Claude
    writes hook JSON as UTF-8, so every non-ASCII character arrived mojibaked —
    `⚠️` (`E2 9A A0 EF B8 8F`) became `â` `š` `\\xa0` `ï` `¸` plus a *lone
    surrogate* `\\udc8f`, because 0x8F is one of the five bytes cp1252 leaves
    undefined and surrogateescape is where undecodable bytes go.

    The mojibake alone was silent corruption of every prompt, title, and history
    entry containing an emoji or an accent. The lone surrogate was worse: it is
    not encodable UTF-8 at all, so the first thing downstream to call `.encode()`
    raised, and for the titler that meant panes opened from a phone (where the
    pasted text carries emoji) never got a name.

    Reading bytes and decoding explicitly is the fix. `errors="replace"` covers
    genuinely malformed input without ever reintroducing a lone surrogate.

    No binary view means a frozen windowed build handed us a stub stream; nothing
    better is available there, and it is not the path hooks actually take.
    """
    return _read_payload_bytes().decode("utf-8", errors="replace")


def main() -> None:
    event, identity, inline_payload = _parse_argv(sys.argv)
    url = identity.get("url") or os.environ.get("MUX_HOOK_URL")
    secret = identity.get("secret") or os.environ.get("MUX_HOOK_SECRET")
    spool = identity.get("spool") or os.environ.get("MUX_HOOK_SPOOL")
    if event == _STATUS_EVENT:
        # Before the credential check: the user's status line must keep drawing
        # whether or not the daemon can be reached.
        _status_line(identity, url, secret)
        return
    agy_event: str | None = None
    if event.startswith("agy."):
        # The Antigravity CLI parses every hook's stdout as JSON, so it is answered
        # first and unconditionally: a hook that prints nothing, or that waits on a
        # slow daemon before printing, must never be what the CLI reads.
        from .agy_hooks import EVENT_PREFIX, HOOK_REPLY

        sys.stdout.write(HOOK_REPLY)
        sys.stdout.flush()
        agy_event = event[len(EVENT_PREFIX) :]
    if not url or not secret:
        return
    raw = _read_payload() or inline_payload
    try:
        payload = json.loads(raw) if raw.strip() else {}
    except json.JSONDecodeError:
        payload = {"raw": raw}
    if agy_event is not None:
        from .agy_hooks import normalize

        translated = normalize(agy_event, payload if isinstance(payload, dict) else {}, os.getcwd())
        if translated is None:
            return
        event, payload = translated
    if event == "PostToolBatch" and isinstance(payload, dict):
        # Each tool already reported separately. Don't ship its output twice.
        payload.pop("tool_calls", None)
    if event == "codex_notify" and isinstance(payload, dict) and payload.get("type"):
        event = str(payload["type"])
    if event == "SessionStart" and isinstance(payload, dict):
        from .codex_process_identity import PROCESS_FIELD, capture_codex_process

        # Derived here, never trusted from stdin or an inherited environment.
        payload.pop(PROCESS_FIELD, None)
        process_identity = capture_codex_process()
        if process_identity is not None:
            payload[PROCESS_FIELD] = process_identity
    if isinstance(payload, dict):
        from .hook_bounds import bound_hook_payload

        payload = bound_hook_payload(event, payload)
    body = json.dumps({"event": event, "payload": payload}).encode()
    if event in _DECISION_EVENTS:
        delivered, decision = _post_for_decision(url, secret, body)
        if delivered:
            if isinstance(decision, dict):
                # The daemon composes the harness-specific shape; the shim only
                # relays it, so a second harness's decision schema is a registry
                # change rather than an edit to the command every session runs.
                sys.stdout.write(json.dumps({"hookSpecificOutput": decision}))
                sys.stdout.flush()
            return
        # The decision attempt never reached the daemon, so the *record* of this
        # approval has not landed either — and a permission dialog raised during
        # a session-preserving restart has no second source. Fall through to the
        # ordinary retry-and-spool path with no decision, which leaves the prompt
        # with the user exactly as before this feature existed.
    can_spool = bool(spool) and event in _DURABLE_EVENTS
    if _post(url, secret, body, can_spool) is False and can_spool:
        _spool(spool, event, payload)


if __name__ == "__main__":
    main()
