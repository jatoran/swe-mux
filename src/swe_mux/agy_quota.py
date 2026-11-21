"""The Antigravity CLI's quota, read with the login agy already holds.

agy is a report-only provider (`report-only-providers.md`): mux
reads its quota and never saves, switches or writes its login. Everything here is
measured against agy 1.5.14 on Windows (2026-11-21) unless a comment says otherwise.

**Where the login lives.** agy keeps its OAuth token in the operating system's
credential store through go-keyring, under service `gemini` and user `antigravity` -
the Windows Credential Manager target `gemini:antigravity`. The secret is a JSON
object: `token.access_token`, `token.refresh_token`, `token.expiry` (RFC 3339 with
nanoseconds), `auth_method` (`consumer`), and `id_token_email`. There is no auth
file on disk, and agy has no login or usage subcommand to ask instead. The macOS and
Linux readers follow go-keyring's documented storage on those hosts and have not been
measured against a real agy install there.

**What agy sends.** Measured by pointing agy's own `CLOUD_CODE_URL` override at a
loopback pass-through: on startup and every few minutes after, agy posts
`{"metadata":{"ideType":"ANTIGRAVITY"}}` to `v1internal:loadCodeAssist`, which
answers with the Cloud Code project (`cloudaicompanionProject`, `aicode-consumers`
for a consumer login) and the plan (`paidTier.name`, e.g. `Google AI Pro`), then
`{"project": ...}` to `v1internal:retrieveUserQuotaSummary`, on
`daily-cloudcode-pa.googleapis.com`. The User-Agent is what the server keys on: the
same request under any agent not starting `antigravity/cli/<version>` is answered with
the third-party group alone, and `loadCodeAssist` refuses it as an unsupported client.
The parenthesised client details agy appends are not needed; mux sends them anyway,
with its own platform, minus the build number it cannot know.

**What comes back.** Groups of buckets, each `{bucketId, window, resetTime,
remainingFraction}`: `gemini-5h` and `gemini-weekly` for the Gemini models (shown as
the provider's session and weekly windows, the sidebar's one row), `3p-5h` and
`3p-weekly` for the Claude and GPT models agy also serves, and
`gemini-argon-wtu-weekly` for Gemini 4 Argon on a Pro plan. Everything but the Gemini
pair travels as `extra_windows`, named by the group the provider gave it.

**Cost.** One ~2 KB request per poll, plus the plan request at most every six hours.
No request is made at all while the stored token is past its expiry: agy renews it
whenever it runs, and a request with an expired token can only fail.

Nothing here logs, stores, or returns a token. Credentials are sent only to Google,
which issued them.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import logging
import math
import platform
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal

from .subprocess_flags import background_creation_flags

log = logging.getLogger(__name__)

PROVIDER = "agy"
CREDENTIAL_SERVICE = "gemini"
CREDENTIAL_USER = "antigravity"
#: go-keyring's Windows target: `<service>:<user>`.
WINDOWS_CREDENTIAL_TARGET = f"{CREDENTIAL_SERVICE}:{CREDENTIAL_USER}"
#: The host agy 1.5.14 talks to (66 of 66 Cloud Code URLs in its own log). Fixed rather
#: than read from `CLOUD_CODE_URL`, because that variable would let anything that can
#: set the daemon's environment choose where the operator's Google token is sent.
CLOUD_CODE_URL = "https://daily-cloudcode-pa.googleapis.com"
LOAD_CODE_ASSIST_URL = f"{CLOUD_CODE_URL}/v1internal:loadCodeAssist"
QUOTA_SUMMARY_URL = f"{CLOUD_CODE_URL}/v1internal:retrieveUserQuotaSummary"
LOAD_CODE_ASSIST_BODY: dict[str, Any] = {"metadata": {"ideType": "ANTIGRAVITY"}}
#: The agy version this contract was measured against, sent only when the installed
#: CLI cannot be asked for its own.
MEASURED_VERSION = "1.5.14"
#: How often the plan and project are re-read. Both change on an upgrade or a new
#: login, and a new login is caught by its email rather than by this timer.
PLAN_REFRESH_SECONDS = 6 * 60 * 60
#: A token this close to its recorded expiry is treated as already expired, so a
#: request is not sent with one that lapses in flight.
EXPIRY_MARGIN_SECONDS = 60.0
#: The provider's own bucket ids for the pair the sidebar draws.
PRIMARY_BUCKETS: dict[str, Literal["session", "weekly"]] = {
    "gemini-5h": "session",
    "gemini-weekly": "weekly",
}
WINDOW_MINUTES = {"5h": 300, "weekly": 10080}
MAX_EXTRA_WINDOWS = 16
MAX_LABEL_CHARS = 80
#: Bounds on the macOS and Linux credential-store commands.
STORE_COMMAND_TIMEOUT_SECONDS = 5.0
#: go-keyring's encodings of a secret on macOS (`keyring_darwin.go`).
MACOS_HEX_PREFIX = "go-keyring-encoded:"
MACOS_BASE64_PREFIX = "go-keyring-base64:"

CredentialState = Literal["present", "absent", "unreadable"]


@dataclass(frozen=True)
class AgyCredential:
    """The parts of agy's stored login mux uses. The token never reaches a repr."""

    access_token: str = field(repr=False)
    expires_at: float | None
    email: str | None
    auth_method: str

    def expired(self, now: float) -> bool:
        return self.expires_at is not None and now >= self.expires_at - EXPIRY_MARGIN_SECONDS


@dataclass(frozen=True)
class CredentialRead:
    """One look at the credential store: a login, no login, or one that cannot be read."""

    state: CredentialState
    credential: AgyCredential | None = None
    #: Why a login could not be read. Never carries any part of the secret.
    detail: str | None = None


def _string(value: object) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _timestamp(value: object) -> float | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return datetime.fromisoformat(value.strip().replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def parse_credential(blob: bytes) -> AgyCredential:
    """agy's stored secret, or `ValueError` naming what is wrong with it (never its content)."""
    # go-keyring stores UTF-8 (measured), but UTF-16 is what a Windows credential blob
    # often holds, and UTF-16 ASCII is also valid UTF-8 - so the test is whether the
    # text parses, not whether the bytes decode.
    texts: list[str] = []
    for encoding in ("utf-8", "utf-16-le"):
        try:
            texts.append(blob.decode(encoding))
        except UnicodeDecodeError:
            continue
    if not texts:
        raise ValueError("stored login is not text")
    value: object = None
    for text in texts:
        try:
            value = json.loads(text)
            break
        except json.JSONDecodeError:
            continue
    else:
        raise ValueError("stored login is not JSON")
    if not isinstance(value, dict):
        raise ValueError("stored login is not a JSON object")
    token = value.get("token")
    token = token if isinstance(token, dict) else {}
    access_token = _string(token.get("access_token"))
    if not access_token:
        raise ValueError("stored login has no access token")
    return AgyCredential(
        access_token=access_token,
        expires_at=_timestamp(token.get("expiry")),
        email=_string(value.get("id_token_email")),
        auth_method=_string(value.get("auth_method")) or "consumer",
    )


#: What one store reader found: the secret's bytes, or why there are none.
StoreResult = bytes | CredentialRead
ABSENT = CredentialRead("absent")


def _read_windows() -> StoreResult:
    """The blob under `gemini:antigravity`."""
    if sys.platform != "win32":
        return CredentialRead("absent", detail="the Windows credential store is not on this host")
    import ctypes
    from ctypes import wintypes

    class CREDENTIALW(ctypes.Structure):
        _fields_ = [
            ("Flags", wintypes.DWORD),
            ("Type", wintypes.DWORD),
            ("TargetName", wintypes.LPWSTR),
            ("Comment", wintypes.LPWSTR),
            ("LastWritten", wintypes.FILETIME),
            ("CredentialBlobSize", wintypes.DWORD),
            ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
            ("Persist", wintypes.DWORD),
            ("AttributeCount", wintypes.DWORD),
            ("Attributes", ctypes.c_void_p),
            ("TargetAlias", wintypes.LPWSTR),
            ("UserName", wintypes.LPWSTR),
        ]

    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    cred_read = advapi32.CredReadW
    cred_read.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.POINTER(CREDENTIALW)),
    ]
    cred_read.restype = wintypes.BOOL
    cred_free = advapi32.CredFree
    cred_free.argtypes = [ctypes.c_void_p]
    cred_free.restype = None
    pointer = ctypes.POINTER(CREDENTIALW)()
    # CRED_TYPE_GENERIC, which is what go-keyring writes.
    if not cred_read(WINDOWS_CREDENTIAL_TARGET, 1, 0, ctypes.byref(pointer)):
        error = ctypes.get_last_error()
        # ERROR_NOT_FOUND: agy has never signed in here, or has signed out.
        if error == 1168:
            return ABSENT
        return CredentialRead("unreadable", detail=f"CredReadW failed with Windows error {error}")
    try:
        credential = pointer.contents
        return ctypes.string_at(credential.CredentialBlob, credential.CredentialBlobSize)
    finally:
        cred_free(pointer)


def _run_store_command(argv: list[str]) -> tuple[int, bytes] | None:
    executable = shutil.which(argv[0])
    if executable is None:
        return None
    try:
        completed = subprocess.run(  # noqa: S603 - fixed argv naming a system tool
            [executable, *argv[1:]],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=STORE_COMMAND_TIMEOUT_SECONDS,
            check=False,
            creationflags=background_creation_flags(),
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return completed.returncode, completed.stdout


def _read_macos() -> StoreResult:
    # `-w` prints only the secret. go-keyring writes its items through this same
    # binary, so the item's access list already trusts it and no prompt appears.
    result = _run_store_command(
        [
            "security",
            "find-generic-password",
            "-s",
            CREDENTIAL_SERVICE,
            "-a",
            CREDENTIAL_USER,
            "-w",
        ]
    )
    if result is None:
        return CredentialRead("absent", detail="the macOS security tool could not be run")
    code, output = result
    # 44 is `errSecItemNotFound` as the tool reports it.
    if code == 44:
        return ABSENT
    if code != 0:
        return CredentialRead("unreadable", detail=f"security exited with status {code}")
    text = output.decode("utf-8", errors="replace").strip()
    try:
        if text.startswith(MACOS_HEX_PREFIX):
            return binascii.unhexlify(text[len(MACOS_HEX_PREFIX) :])
        if text.startswith(MACOS_BASE64_PREFIX):
            return base64.b64decode(text[len(MACOS_BASE64_PREFIX) :], validate=True)
    except (binascii.Error, ValueError):
        return CredentialRead("unreadable", detail="stored login is not in go-keyring's encoding")
    return text.encode("utf-8")


def _read_linux() -> StoreResult:
    # go-keyring stores a Secret Service item with these two attributes.
    result = _run_store_command(
        ["secret-tool", "lookup", "service", CREDENTIAL_SERVICE, "username", CREDENTIAL_USER]
    )
    if result is None:
        return CredentialRead("absent", detail="secret-tool is not installed")
    code, output = result
    if code != 0 or not output.strip():
        # secret-tool says nothing and exits 1 for a missing item.
        return ABSENT
    return output.strip()


def read_credential() -> CredentialRead:
    """Look agy's login up in this host's credential store. Never raises."""
    try:
        if sys.platform == "win32":
            found = _read_windows()
        elif sys.platform == "darwin":
            found = _read_macos()
        else:
            found = _read_linux()
    except OSError as exc:
        return CredentialRead("unreadable", detail=f"credential store error: {exc.strerror}")
    # A host without the store's tool has nowhere for agy to have put a login, so that
    # is "no login" rather than a fault; the reason rides along for the log.
    if isinstance(found, CredentialRead):
        return found
    try:
        return CredentialRead("present", credential=parse_credential(found))
    except ValueError as exc:
        return CredentialRead("unreadable", detail=str(exc))


def account_key(email: str | None) -> str | None:
    """A stable, non-reversible key for the Google account a login belongs to."""
    if not email:
        return None
    return hashlib.sha256(f"agy:{email.casefold()}".encode()).hexdigest()[:32]


def account_id(email: str | None) -> str:
    """The id the live agy login is listed under. A new email is a new account."""
    key = account_key(email)
    return f"agy-{key[:12]}" if key else "agy-live"


def _go_platform(system: str, machine: str) -> tuple[str, str]:
    os_type = {"windows": "windows", "darwin": "darwin", "linux": "linux"}.get(
        system.casefold(), system.casefold() or "unknown"
    )
    arch = {
        "amd64": "amd64",
        "x86_64": "amd64",
        "arm64": "arm64",
        "aarch64": "arm64",
    }.get(machine.casefold(), machine.casefold() or "unknown")
    return os_type, arch


def user_agent(
    version: str | None,
    auth_method: str,
    *,
    system: str | None = None,
    machine: str | None = None,
) -> str:
    """The agent agy introduces itself with, which decides what the server answers."""
    os_type, arch = _go_platform(
        platform.system() if system is None else system,
        platform.machine() if machine is None else machine,
    )
    return (
        f"antigravity/cli/{version or MEASURED_VERSION} "
        f"(aidev_client; os_type={os_type}; arch={arch}; auth_method={auth_method})"
    )


def request_headers(credential: AgyCredential, version: str | None) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {credential.access_token}",
        "Content-Type": "application/json",
        "User-Agent": user_agent(version, credential.auth_method),
    }


def parse_plan(payload: dict[str, Any]) -> tuple[str | None, str | None]:
    """`(project, plan name)` from a `loadCodeAssist` answer."""
    project = _string(payload.get("cloudaicompanionProject"))
    paid = payload.get("paidTier")
    current = payload.get("currentTier")
    plan = (_string(paid.get("name")) if isinstance(paid, dict) else None) or (
        _string(current.get("name")) if isinstance(current, dict) else None
    )
    return project, plan


def _used_percent(bucket: dict[str, Any]) -> float | None:
    remaining = bucket.get("remainingFraction")
    if isinstance(remaining, bool):
        return None
    if isinstance(remaining, (int, float)) and math.isfinite(float(remaining)):
        return min(100.0, max(0.0, (1.0 - float(remaining)) * 100.0))
    # The answer is protobuf JSON, which omits a field at its default value, so a
    # bucket with nothing left arrives with no `remainingFraction` at all. An
    # exhausted bucket still names when it refills; one that names neither is not
    # a reading.
    if remaining is None and _timestamp(bucket.get("resetTime")) is not None:
        return 100.0
    return None


def _window(bucket: dict[str, Any]) -> dict[str, Any] | None:
    if bucket.get("disabled") is True:
        return None
    used = _used_percent(bucket)
    if used is None:
        return None
    return {
        "used_percent": used,
        "window_minutes": WINDOW_MINUTES.get(str(bucket.get("window") or "")),
        "resets_at": _timestamp(bucket.get("resetTime")),
    }


def parse_quota_summary(payload: dict[str, Any]) -> dict[str, Any]:
    """The Gemini pair as session and weekly, every other bucket as an extra window."""
    session: dict[str, Any] | None = None
    weekly: dict[str, Any] | None = None
    extras: list[dict[str, Any]] = []
    primary_group: str | None = None
    groups = payload.get("groups")
    for group in groups if isinstance(groups, list) else []:
        if not isinstance(group, dict):
            continue
        group_name = (_string(group.get("displayName")) or "")[:MAX_LABEL_CHARS]
        buckets = group.get("buckets")
        for bucket in buckets if isinstance(buckets, list) else []:
            if not isinstance(bucket, dict):
                continue
            bucket_id = _string(bucket.get("bucketId"))
            window = _window(bucket)
            if bucket_id is None or window is None:
                continue
            slot = PRIMARY_BUCKETS.get(bucket_id)
            if slot == "session" and session is None:
                session, primary_group = window, group_name or primary_group
                continue
            if slot == "weekly" and weekly is None:
                weekly, primary_group = window, group_name or primary_group
                continue
            if len(extras) >= MAX_EXTRA_WINDOWS:
                continue
            extras.append(
                {
                    "key": bucket_id[:MAX_LABEL_CHARS],
                    "group": group_name or bucket_id[:MAX_LABEL_CHARS],
                    "window": str(bucket.get("window") or "")[:16] or None,
                }
                | window
            )
    return {
        "session": session,
        "weekly": weekly,
        "extra_windows": extras,
        "primary_group": primary_group,
        "source": "cloud_code",
    }


def held_quota(previous: dict[str, Any], now: float) -> dict[str, Any]:
    """The last reading, kept only for the windows that have not reset since.

    Usage within a window only rises until it resets, so a held figure is a floor on
    the current one until that window's reset time, and after it says nothing true.
    """

    def alive(window: object) -> dict[str, Any] | None:
        if not isinstance(window, dict):
            return None
        resets_at = window.get("resets_at")
        if isinstance(resets_at, (int, float)) and resets_at <= now:
            return None
        return window

    extras = previous.get("extra_windows")
    return {
        "session": alive(previous.get("session")),
        "weekly": alive(previous.get("weekly")),
        "extra_windows": [
            item for item in (extras if isinstance(extras, list) else []) if alive(item)
        ],
        "primary_group": previous.get("primary_group"),
        "source": previous.get("source") or "cloud_code",
        "refreshed_at": previous.get("refreshed_at"),
    }


def expiry_text(expires_at: float | None) -> str:
    if expires_at is None:
        return "its stored login has expired"
    return "its stored login expired at " + time.strftime(
        "%Y-%m-%d %H:%M", time.localtime(expires_at)
    )
