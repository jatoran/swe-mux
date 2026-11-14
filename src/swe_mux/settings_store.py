"""Server-persisted UI settings, split into per-device-class profiles.

swe-mux is single-user, so settings are global rather than per-account, but the
same install is driven from both a desktop browser and an Android phone, which
want different sound/notification behaviour. Rather than let each device keep its
own localStorage (unshareable, invisible to the push sender that runs on the
server), settings live here keyed by a device *class* — ``desktop`` or
``mobile`` — and every device can read and edit either profile.

The ``sounds``, ``commandRail``, ``fileTree``, ``drawerTabs``, ``sessionRows``, ``sessionTopbar``
and ``notices`` domains are stored
opaquely: the browser owns their schema and normalization (custom sound data URLs,
per-event sound ids, the file-tree's ``{projectId: expandedPaths[]}`` blob, the
utility drawer's ``{order: tabId[]}``, the sidebar row layout, the session pane top-bar
layout, the advisory notices hidden for good). The ``alerts``,
``notifications`` and ``pushScope`` domains
are interpreted server-side because the Web Push sender must apply the shared
master, quiet hours, push-channel policy and the push scope before any tab is
alive to filter it.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import time
from pathlib import Path
from typing import Any

from .settings_patch import apply_operations
from .ui_messages import ui_message

log = logging.getLogger(__name__)

SETTINGS_SCHEMA_VERSION = 1
PROFILES: tuple[str, ...] = ("desktop", "mobile")
DOMAINS: tuple[str, ...] = (
    "alerts",
    "sounds",
    "notifications",
    "commandRail",
    "fileTree",
    "drawerTabs",
    "sessionRows",
    "sessionTopbar",
    # What this device class measured about its own keyboard, and whether it may
    # take the browser's reserved chords in fullscreen. Both are properties of a
    # *browser*, not of the install: the daemon's shipped table says what a browser
    # is expected to swallow and is wrong somewhere by construction (its predecessor
    # refused Ctrl+F while Settings was intercepting Ctrl+F in the same browser), so
    # the measurement corrects it per device. Stored verbatim; only the browser
    # reads it.
    "keyboard",
    # Advisory notices the operator has asked never to see again, by notice id
    # (``{"hidden": [id, ...]}``). One document under ``desktop`` regardless of the
    # device asking, because "never show this again" is a fact about the operator's
    # understanding, not about a screen: a notice dismissed for good on the desktop
    # must not come back on the phone. Stored verbatim; only the browser reads it.
    "notices",
    # Which sessions' alerts may be pushed at all: an install-wide default (every
    # session, or only the chosen ones) plus the operator's own choice for single
    # sessions and Projects. One document under ``desktop`` regardless of the device
    # asking, like ``notices``: "tell me about this session" is a fact about the
    # session, not about the screen it was said on, and the phone has to honour a
    # choice made at the desk. See ``default_push_scope``.
    "pushScope",
)
#: The ones the daemon reads and enforces policy over, because the Web Push sender
#: has to apply the master switch, quiet hours and the push scope before any tab is
#: alive to filter. Everything else in ``DOMAINS`` is stored verbatim and understood
#: only by the browser - which is the distinction an agent editing them has to be
#: told, because it decides whether a malformed entry is ignored or merely stored.
INTERPRETED_DOMAINS: tuple[str, ...] = ("alerts", "notifications", "pushScope")


def domain_digest(document: Any) -> str:
    """A stable fingerprint of one domain's document.

    Canonical JSON so key order cannot change the answer: the browser and this
    module both round-trip these documents through `json`, and a digest that
    moved on re-serialization would refuse every second write for no reason.
    """
    encoded = json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


NOTIFICATION_EVENTS: tuple[str, ...] = ("complete", "waiting", "attention", "failure", "reset")
#: Which presence silences a profile's push. See ``default_notifications``.
SUPPRESS_MODES: tuple[str, ...] = ("never", "focused", "anyDevice")
#: Where the push scope document lives, and the vocabulary it holds. See
#: ``default_push_scope``.
PUSH_SCOPE_DOMAIN = "pushScope"
PUSH_SCOPE_PROFILE = "desktop"
PUSH_SCOPE_MODES: tuple[str, ...] = ("all", "selected")
PUSH_SCOPE_CHOICES: tuple[str, ...] = ("on", "off")
# Sound customization allows a base64 data URL up to 512 KiB, so a domain blob
# can be large; bound it generously to reject only runaway or hostile payloads.
_MAX_DOMAIN_BYTES = 1024 * 1024


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.write_bytes(data)
    os.replace(temporary, path)


def default_notifications(profile: str = "mobile") -> dict[str, Any]:
    """Fresh-profile notification defaults.

    Only "the agent stopped and is waiting for you" (``waiting``) and "the agent
    needs approval or asked a question" (``attention``) notify by default;
    per-turn completions and failures stay quiet until the user opts in.

    ``suppress`` decides which presence silences this profile:

    * ``never`` — always deliver.
    * ``focused`` — skip while *this* device is looking at the app; its foreground
      sound already covers that case.
    * ``anyDevice`` — also skip (or defer) while the user is demonstrably working on
      another device. The default for the phone, which is otherwise notified about
      approvals the user is watching happen on the desktop in front of them.

    The desktop defaults to ``focused``: it is the device the user works at, so
    "someone is active elsewhere" is not a reason to keep it quiet.
    """

    return {
        "enabled": True,
        "events": {
            "complete": False,
            "waiting": True,
            "attention": True,
            "failure": False,
            "reset": False,
        },
        "suppress": "anyDevice" if profile == "mobile" else "focused",
        "quietStart": "",
        "quietEnd": "",
    }


def _minutes(value: str) -> int | None:
    if len(value) == 5 and value[2] == ":" and value[:2].isdigit() and value[3:].isdigit():
        return int(value[:2]) * 60 + int(value[3:])
    return None


def in_quiet_time(notifications: dict[str, Any], now: time.struct_time | None = None) -> bool:
    """Mirror the client's ``isQuietTime`` so foreground and background agree."""

    start = _minutes(str(notifications.get("quietStart", "")))
    end = _minutes(str(notifications.get("quietEnd", "")))
    if start is None or end is None or start == end:
        return False
    moment = now or time.localtime()
    current = moment.tm_hour * 60 + moment.tm_min
    if start < end:
        return start <= current < end
    return current >= start or current < end


def normalize_notifications(value: Any, profile: str = "mobile") -> dict[str, Any]:
    base = default_notifications(profile)
    if not isinstance(value, dict):
        return base
    if isinstance(value.get("enabled"), bool):
        base["enabled"] = value["enabled"]
    if value.get("suppress") in SUPPRESS_MODES:
        base["suppress"] = str(value["suppress"])
    elif isinstance(value.get("suppressWhenFocused"), bool):
        # Migration from the boolean this replaced. False was a deliberate "notify me
        # anyway" and is preserved exactly; True was the default, so it maps to the
        # profile's new default rather than pinning every existing install to the old
        # behaviour it never actually chose.
        base["suppress"] = base["suppress"] if value["suppressWhenFocused"] else "never"
    for key in ("quietStart", "quietEnd"):
        if isinstance(value.get(key), str):
            base[key] = value[key]
    events = value.get("events")
    if isinstance(events, dict):
        for event in NOTIFICATION_EVENTS:
            if isinstance(events.get(event), bool):
                base["events"][event] = events[event]
    return base


def default_push_scope() -> dict[str, Any]:
    """The push scope of an install that has never chosen one: every session.

    The scope answers a question the per-profile settings cannot: *which sessions*
    are worth a push at all. It is deliberately not per device class. A choice is
    made by right-clicking a session at the desk and has to be honoured by the
    phone, and a menu can only show one effective state if there is one.

    * ``mode`` is the default for a session nobody chose: ``all`` pushes for every
      session, ``selected`` pushes only for the chosen ones.
    * ``sessions`` and ``projects`` map an id to the operator's own choice, ``on``
      or ``off``. A session's choice beats its Project's, which beats ``mode``.

    The scope only ever narrows or widens *which sessions* qualify. It grants
    nothing on its own: a device still has to be subscribed, and its profile's
    alert master, push channel, per-event opt-in and quiet hours all still apply.
    """

    return {"mode": "all", "sessions": {}, "projects": {}}


def normalize_push_scope(value: Any) -> dict[str, Any]:
    """Read a stored push scope, dropping anything that is not this vocabulary.

    The browser writes the whole document, so a malformed entry is ignored on read
    rather than refused on write, like the other interpreted domains. An unknown
    ``mode`` falls back to ``all``: the failure mode of this machinery has to be a
    redundant push, never a silenced one.
    """

    base = default_push_scope()
    if not isinstance(value, dict):
        return base
    if value.get("mode") in PUSH_SCOPE_MODES:
        base["mode"] = str(value["mode"])
    for key in ("sessions", "projects"):
        entries = value.get(key)
        if isinstance(entries, dict):
            base[key] = {
                identifier: str(choice)
                for identifier, choice in entries.items()
                if isinstance(identifier, str) and identifier and choice in PUSH_SCOPE_CHOICES
            }
    return base


def normalize_alerts(
    value: Any,
    *,
    notifications: Any = None,
    sounds: Any = None,
    profile: str = "mobile",
) -> dict[str, Any]:
    """Normalize the shared alert master and quiet hours.

    Profiles saved before the alerts domain existed derived their effective master
    from either delivery channel being enabled. Push quiet hours win when the push
    channel is active; otherwise the sound schedule is preserved. Once the browser
    saves the unified controls, this compatibility path is no longer consulted.
    """

    push = normalize_notifications(notifications, profile)
    sound = sounds if isinstance(sounds, dict) else {}
    sound_enabled = sound.get("enabled") is True
    push_quiet = (str(push.get("quietStart", "")), str(push.get("quietEnd", "")))
    sound_quiet = (
        str(sound.get("quietStart", "")) if isinstance(sound.get("quietStart"), str) else "",
        str(sound.get("quietEnd", "")) if isinstance(sound.get("quietEnd"), str) else "",
    )
    if push["enabled"] and any(push_quiet):
        quiet_start, quiet_end = push_quiet
    elif sound_enabled and any(sound_quiet):
        quiet_start, quiet_end = sound_quiet
    elif any(push_quiet):
        quiet_start, quiet_end = push_quiet
    else:
        quiet_start, quiet_end = sound_quiet
    result = {
        "enabled": bool(push["enabled"] or sound_enabled),
        "quietStart": quiet_start,
        "quietEnd": quiet_end,
    }
    if not isinstance(value, dict):
        return result
    if isinstance(value.get("enabled"), bool):
        result["enabled"] = value["enabled"]
    for key in ("quietStart", "quietEnd"):
        if isinstance(value.get(key), str):
            result[key] = value[key]
    return result


class SettingsStore:
    def __init__(self, data_dir: Path) -> None:
        self.path = data_dir / "settings.json"

    def _read(self) -> dict[str, Any]:
        try:
            parsed = json.loads(self.path.read_text(encoding="utf-8"))
            return parsed if isinstance(parsed, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}

    def _profiles(self) -> dict[str, dict[str, Any]]:
        stored = self._read().get("profiles")
        profiles: dict[str, dict[str, Any]] = {}
        for name in PROFILES:
            entry = stored.get(name) if isinstance(stored, dict) else None
            profiles[name] = entry if isinstance(entry, dict) else {}
        return profiles

    def all(self) -> dict[str, Any]:
        return {"schema_version": SETTINGS_SCHEMA_VERSION, "profiles": self._profiles()}

    def update(self, profile: str, patch: Any) -> dict[str, Any]:
        if profile not in PROFILES:
            raise ValueError(ui_message("settings_store.0c519d8970"))
        if not isinstance(patch, dict):
            raise ValueError(ui_message("settings_store.5fed4e65c1"))
        unknown = set(patch) - set(DOMAINS)
        if unknown:
            raise ValueError(
                ui_message("settings_store.4c2c996599", value1=", ".join(sorted(unknown)))
            )
        profiles = self._profiles()
        current = dict(profiles[profile])
        for domain, value in patch.items():
            if not isinstance(value, dict):
                raise ValueError(ui_message("settings_store.a2a0ffea77", value1=domain))
            if len(json.dumps(value).encode("utf-8")) > _MAX_DOMAIN_BYTES:
                raise ValueError(ui_message("settings_store.fd1905d147", value1=domain))
            current[domain] = value
        profiles[profile] = current
        _atomic_write(
            self.path,
            (
                json.dumps(
                    {"schema_version": SETTINGS_SCHEMA_VERSION, "profiles": profiles},
                    ensure_ascii=False,
                    indent=2,
                )
                + "\n"
            ).encode("utf-8"),
        )
        return current

    # ------------------------------------------------------ agent-facing edits
    #
    # The browser writes whole domains, which is right for it: it holds the
    # schema, it normalizes, and the value it sends is one it just built. A
    # second editor that does not hold the schema needs a narrower door, and the
    # three methods below are it (`configurator.md`, `settings_patch.py`).

    def domain(self, profile: str, name: str) -> dict[str, Any]:
        """One domain's stored document, with the digest a write must present.

        The digest is over the document rather than the file: two editors working
        on different domains do not conflict, and making them wait for each other
        would be a lock invented to protect nothing.
        """
        if profile not in PROFILES:
            raise ValueError(ui_message("settings_store.0c519d8970"))
        if name not in DOMAINS:
            raise ValueError(ui_message("settings_store.4c2c996599", value1=name))
        document = self._profiles()[profile].get(name)
        document = document if isinstance(document, dict) else {}
        return {
            "profile": profile,
            "domain": name,
            "document": document,
            "digest": domain_digest(document),
            "interpreted": name in INTERPRETED_DOMAINS,
        }

    def apply_operations(
        self, profile: str, name: str, operations: Any, expected_digest: str = ""
    ) -> dict[str, Any]:
        """Apply path-scoped operations to one domain, or change nothing.

        Three guards, and each answers a different way this can go wrong.

        ``expected_digest`` is the one that matters most in practice: this store
        has no revision and the browser writes whole domains, so an agent that
        read a rail, thought about it, and wrote it back would silently discard a
        drag the operator did in between. Requiring the digest it read makes that
        a refusal instead.

        The **backup** is what makes a bad write survivable. Nothing here can
        validate an opaque domain, so the honest position is not "this write is
        correct" but "the previous document is still on disk". `config.toml`
        already earns this through `save_config(backup=True)`; this file did not.

        And the operations themselves are the third guard, in `settings_patch`:
        everything not named is untouched because the request could not name it.
        """
        current = self.domain(profile, name)
        if expected_digest and expected_digest != current["digest"]:
            raise ValueError(
                ui_message(
                    "settings_store.12fa064c7f",
                    value1=expected_digest[:12],
                    value2=current["digest"][:12],
                )
            )
        document, notes = apply_operations(current["document"], operations)
        self._backup()
        self.update(profile, {name: document})
        return {
            **self.domain(profile, name),
            "applied": notes,
            "previous_digest": current["digest"],
        }

    def _backup(self) -> None:
        """Keep the pre-write file beside itself. Best effort by design.

        A backup that could fail the write it protects would be a way for a full
        disk to stop an operator changing a setting, which is a worse failure
        than the one it guards against.
        """
        try:
            if self.path.exists():
                shutil.copy2(self.path, self.path.with_suffix(".json.bak"))
        except OSError as exc:  # noqa: BLE001 - never fail the write over the safety net
            log.warning(
                "settings_backup_failed path=%s error_type=%s", self.path, type(exc).__name__
            )

    def notifications(self, profile: str) -> dict[str, Any]:
        """Effective push settings after the shared alert policy is applied."""

        if profile not in PROFILES:
            profile = "mobile"
        stored = self._profiles()[profile]
        notifications = normalize_notifications(stored.get("notifications"), profile)
        alerts = normalize_alerts(
            stored.get("alerts"),
            notifications=stored.get("notifications"),
            sounds=stored.get("sounds"),
            profile=profile,
        )
        notifications["enabled"] = bool(notifications["enabled"] and alerts["enabled"])
        notifications["quietStart"] = alerts["quietStart"]
        notifications["quietEnd"] = alerts["quietEnd"]
        return notifications

    def push_scope(self) -> dict[str, Any]:
        """The normalized install-wide push scope (``default_push_scope``)."""

        return normalize_push_scope(self._profiles()[PUSH_SCOPE_PROFILE].get(PUSH_SCOPE_DOMAIN))

    def forget_push_scope(self, *, session_id: str = "", project_id: str = "") -> bool:
        """Drop the choice held for a session or Project that no longer exists.

        Returns whether anything was removed, so the caller republishes the store
        only when it changed. A choice for a removed session can never match again
        (ids are not reused), so this is hygiene rather than correctness: without
        it the document grows by one dead entry per session ever chosen.
        """

        stored = self._profiles()[PUSH_SCOPE_PROFILE].get(PUSH_SCOPE_DOMAIN)
        if not isinstance(stored, dict):
            return False
        scope = normalize_push_scope(stored)
        removed = False
        if session_id and scope["sessions"].pop(session_id, None) is not None:
            removed = True
        if project_id and scope["projects"].pop(project_id, None) is not None:
            removed = True
        if removed:
            self.update(PUSH_SCOPE_PROFILE, {PUSH_SCOPE_DOMAIN: scope})
        return removed

    def move_push_scope(self, old_session_id: str, new_session_id: str) -> bool:
        """Carry a session's own choice onto the session that replaced it in place.

        Restart and Resume give the same sidebar row a new session id. The choice
        belongs to the row the operator pressed, so it follows; the retired id's
        entry is dropped either way. A choice already made for the new id wins,
        because it is the more recent statement. Returns whether anything changed.
        """

        if not old_session_id or not new_session_id or old_session_id == new_session_id:
            return False
        stored = self._profiles()[PUSH_SCOPE_PROFILE].get(PUSH_SCOPE_DOMAIN)
        if not isinstance(stored, dict):
            return False
        scope = normalize_push_scope(stored)
        choice = scope["sessions"].pop(old_session_id, None)
        if choice is None:
            return False
        scope["sessions"].setdefault(new_session_id, choice)
        self.update(PUSH_SCOPE_PROFILE, {PUSH_SCOPE_DOMAIN: scope})
        return True

    def alerts(self, profile: str) -> dict[str, Any]:
        """Normalized shared alert policy, including legacy-domain migration."""

        if profile not in PROFILES:
            profile = "mobile"
        stored = self._profiles()[profile]
        return normalize_alerts(
            stored.get("alerts"),
            notifications=stored.get("notifications"),
            sounds=stored.get("sounds"),
            profile=profile,
        )
