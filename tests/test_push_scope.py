"""Which sessions may send a Web Push at all (`settings_store.default_push_scope`).

The scope sits in front of every per-device rule in `test_push.py` and is a
filter, never a grant: these tests cover both halves - an out-of-scope session
never pushes, and an in-scope one still meets every gate that was already there.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from swe_mux import push as push_module
from swe_mux.device_presence import DevicePresenceStore, DeviceReport
from swe_mux.event_bus import EventBus
from swe_mux.models import MuxEvent
from swe_mux.push import (
    PushSender,
    PushStore,
    push_reach,
    push_scope_decision,
    session_project_resolver,
)
from swe_mux.settings_store import (
    INTERPRETED_DOMAINS,
    PUSH_SCOPE_DOMAIN,
    PUSH_SCOPE_PROFILE,
    SettingsStore,
    default_push_scope,
    normalize_push_scope,
)

# The one table both suites read, so the menu that draws a session's state
# (`frontend/src/pushScope.ts`) and the sender that enforces it share a definition.
_CASES = json.loads(
    (
        Path(__file__).resolve().parents[1]
        / "frontend"
        / "test"
        / "fixtures"
        / "pushScopeCases.json"
    ).read_text(encoding="utf-8")
)

SUBSCRIPTION = {"endpoint": "https://push/e1", "keys": {"p256dh": "p", "auth": "a"}}


def _event(event_type: str, *, session_id: str | None = "s1", **payload: object) -> MuxEvent:
    return MuxEvent(
        ts=0.0, session_id=session_id, source="daemon", type=event_type, payload=dict(payload)
    )


class _Recorder:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    def __call__(self, *, subscription_info: dict[str, Any], data: str, **_kw: object) -> None:
        self.sent.append({"endpoint": subscription_info["endpoint"], "data": data})


class _DecisionRecorder:
    def __init__(self) -> None:
        self.rows: list[dict[str, object]] = []

    async def record_notification_decision(self, **decision: object) -> None:
        self.rows.append(decision)


class _Gate:
    """A hold the test releases by hand instead of waiting on a real clock."""

    def __init__(self) -> None:
        self.released = asyncio.Event()

    async def __call__(self, _seconds: float) -> None:
        await self.released.wait()


@pytest.fixture
def recorder(monkeypatch: pytest.MonkeyPatch) -> _Recorder:
    rec = _Recorder()
    monkeypatch.setattr(push_module, "webpush", rec)
    return rec


def _write_scope(settings: SettingsStore, scope: dict[str, Any]) -> None:
    """Store a scope the way the browser does: the whole document, canonical profile."""
    settings.update(PUSH_SCOPE_PROFILE, {PUSH_SCOPE_DOMAIN: scope})


def _sender(
    tmp_path: Path,
    *,
    scope: dict[str, Any] | None = None,
    projects: dict[str, str] | None = None,
    decisions: _DecisionRecorder | None = None,
    sleep: _Gate | None = None,
    presence: DevicePresenceStore | None = None,
    events: EventBus | None = None,
) -> tuple[SettingsStore, PushSender]:
    store = PushStore(tmp_path, clock=lambda: 100.0)
    store.add(SUBSCRIPTION, "mobile")
    settings = SettingsStore(tmp_path)
    if scope is not None:
        _write_scope(settings, scope)
    owners = projects or {}
    sender = PushSender(
        store,
        settings,
        events or EventBus(),
        clock=lambda: 100.0,
        presence=presence,
        decision_store=decisions,
        session_project=owners.get,
        **({"sleep": sleep} if sleep else {}),
    )
    return settings, sender


# --------------------------------------------------------------------- the rule


@pytest.mark.parametrize("case", _CASES["decisions"], ids=lambda case: case["name"])
def test_the_scope_rule_matches_the_shared_table(case: dict[str, Any]) -> None:
    verdict = push_scope_decision(
        normalize_push_scope(case["scope"]),
        session_id=case["session"],
        project_id=case["project"],
    )
    assert verdict == (case["on"], case["reason"])


@pytest.mark.parametrize("case", _CASES["normalized"], ids=lambda case: case["name"])
def test_a_stored_scope_is_read_through_the_shared_normalization(case: dict[str, Any]) -> None:
    assert normalize_push_scope(case["stored"]) == case["scope"]


def test_the_default_scope_is_every_session() -> None:
    # An install that never opened the setting must behave exactly as it did before
    # the scope existed.
    assert default_push_scope() == {"mode": "all", "sessions": {}, "projects": {}}


def test_the_scope_is_one_document_the_daemon_interprets(tmp_path: Path) -> None:
    store = SettingsStore(tmp_path)
    assert PUSH_SCOPE_DOMAIN in INTERPRETED_DOMAINS
    assert store.push_scope() == default_push_scope()
    store.update("desktop", {"pushScope": {"mode": "selected", "sessions": {"s1": "on"}}})
    assert store.push_scope() == {"mode": "selected", "sessions": {"s1": "on"}, "projects": {}}
    # The phone's profile is not where it lives: a scope written there is not the scope.
    store.update("mobile", {"pushScope": {"mode": "all", "sessions": {"s1": "off"}}})
    assert store.push_scope()["mode"] == "selected"


# ------------------------------------------------------------------- the sender


async def test_an_unchosen_session_does_not_push_in_selected_mode(
    tmp_path: Path, recorder: _Recorder
) -> None:
    decisions = _DecisionRecorder()
    _settings, sender = _sender(tmp_path, scope={"mode": "selected"}, decisions=decisions)
    await sender._handle(_event("approval_needed"))
    assert recorder.sent == []
    # Recorded, not silently dropped: the symptom of a wrong scope is a push that
    # never arrives, so the decision trail has to say why.
    assert [(row["stage"], row["outcome"], row["reason"]) for row in decisions.rows] == [
        ("classification", "eligible", "classified"),
        ("route", "skipped", "scope_unselected"),
    ]
    assert decisions.rows[-1]["profile"] is None


async def test_a_chosen_session_pushes_in_selected_mode(
    tmp_path: Path, recorder: _Recorder
) -> None:
    _settings, sender = _sender(tmp_path, scope={"mode": "selected", "sessions": {"s1": "on"}})
    await sender._handle(_event("approval_needed"))
    assert len(recorder.sent) == 1
    # And only that one.
    await sender._handle(_event("approval_needed", session_id="s2"))
    assert len(recorder.sent) == 1


async def test_a_chosen_project_covers_its_sessions_and_a_session_can_opt_out(
    tmp_path: Path, recorder: _Recorder
) -> None:
    _settings, sender = _sender(
        tmp_path,
        scope={"mode": "selected", "projects": {"p1": "on"}, "sessions": {"s2": "off"}},
        projects={"s1": "p1", "s2": "p1", "s3": "p2"},
    )
    await sender._handle(_event("approval_needed", session_id="s1"))
    assert len(recorder.sent) == 1
    await sender._handle(_event("approval_needed", session_id="s2"))  # opted out
    await sender._handle(_event("approval_needed", session_id="s3"))  # another Project
    assert len(recorder.sent) == 1


async def test_a_muted_session_is_quiet_while_the_rest_still_push(
    tmp_path: Path, recorder: _Recorder
) -> None:
    decisions = _DecisionRecorder()
    _settings, sender = _sender(
        tmp_path, scope={"mode": "all", "sessions": {"s1": "off"}}, decisions=decisions
    )
    await sender._handle(_event("approval_needed", session_id="s1"))
    assert recorder.sent == []
    assert decisions.rows[-1]["reason"] == "scope_session_off"
    await sender._handle(_event("approval_needed", session_id="s2"))
    assert len(recorder.sent) == 1


async def test_choosing_sessions_does_not_silence_an_alert_that_has_no_session(
    tmp_path: Path, recorder: _Recorder
) -> None:
    """A provider quota reset is nobody's session. Its per-event opt-in decides."""
    settings, sender = _sender(tmp_path, scope={"mode": "selected"})
    settings.update("mobile", {"notifications": {"events": {"reset": True}}})
    await sender._handle(_event("unexpected_quota_reset", session_id=None, provider="codex"))
    assert len(recorder.sent) == 1


@pytest.mark.parametrize(
    "patch",
    [
        {"notifications": {"enabled": False}},
        {"alerts": {"enabled": False}},
        {"notifications": {"events": {"attention": False}}},
    ],
    ids=["push channel off", "alerts muted", "event not opted in"],
)
async def test_choosing_a_session_grants_nothing_its_device_has_switched_off(
    tmp_path: Path, recorder: _Recorder, patch: dict[str, Any]
) -> None:
    """The scope narrows which sessions qualify. It is never a way past a gate."""
    settings, sender = _sender(tmp_path, scope={"mode": "selected", "sessions": {"s1": "on"}})
    settings.update("mobile", patch)
    await sender._handle(_event("approval_needed"))
    assert recorder.sent == []


async def test_the_scope_is_read_when_a_settled_alert_is_released(
    tmp_path: Path, recorder: _Recorder
) -> None:
    """`waiting` is held for two minutes; the scope that counts is the one at the end."""
    gate = _Gate()
    settings, sender = _sender(tmp_path, scope={"mode": "selected"}, sleep=gate)
    await sender._handle(_event("state_changed", state="idle", previous="working"))
    assert sender.pending_settles() == 1
    # Chosen while the alert was still being held.
    _write_scope(settings, {"mode": "selected", "sessions": {"s1": "on"}})
    gate.released.set()
    await asyncio.gather(*list(sender._settling.values()), return_exceptions=True)
    assert len(recorder.sent) == 1


async def test_a_session_switched_off_while_its_alert_is_deferred_does_not_push(
    tmp_path: Path, recorder: _Recorder
) -> None:
    now = [100.0]
    presence = DevicePresenceStore(clock=lambda: now[0])
    presence.report(
        "desktop-1",
        DeviceReport(profile="desktop", visible=True, focused=True, interaction_age=1.0),
    )
    gate = _Gate()
    decisions = _DecisionRecorder()
    settings, sender = _sender(tmp_path, decisions=decisions, sleep=gate, presence=presence)
    await sender._handle(_event("approval_needed"))
    assert sender.pending_deferrals() == 1
    _write_scope(settings, {"mode": "all", "sessions": {"s1": "off"}})
    gate.released.set()
    await asyncio.gather(*list(sender._deferred.values()), return_exceptions=True)
    assert recorder.sent == []
    assert (decisions.rows[-1]["stage"], decisions.rows[-1]["reason"]) == (
        "delivery",
        "scope_session_off",
    )


async def test_a_failing_project_lookup_never_silences_a_session(
    tmp_path: Path, recorder: _Recorder
) -> None:
    """Fail open: an unknown Project leaves the default, and the default here pushes."""
    store = PushStore(tmp_path, clock=lambda: 100.0)
    store.add(SUBSCRIPTION, "mobile")

    def broken(_session_id: str) -> str | None:
        raise RuntimeError("registry unavailable")

    sender = PushSender(
        store, SettingsStore(tmp_path), EventBus(), clock=lambda: 100.0, session_project=broken
    )
    await sender._handle(_event("approval_needed"))
    assert len(recorder.sent) == 1


# -------------------------------------------------------------------- hygiene


async def test_removing_a_session_or_project_drops_its_choice_and_republishes(
    tmp_path: Path, recorder: _Recorder
) -> None:
    events = EventBus()
    queue = events.subscribe(name="test")
    settings, sender = _sender(
        tmp_path,
        scope={
            "mode": "selected",
            "sessions": {"s1": "on", "s2": "on"},
            "projects": {"p1": "on", "p2": "off"},
        },
        events=events,
    )
    await sender._handle(_event("session_removed", session_id="s1"))
    await sender._handle(_event("project_removed", session_id=None, project_id="p2"))
    assert settings.push_scope() == {
        "mode": "selected",
        "sessions": {"s2": "on"},
        "projects": {"p1": "on"},
    }
    # Every browser writes the document back whole from its cache, so each prune is
    # republished or the next edit elsewhere would restore the dead entry.
    published = [queue.get_nowait() for _ in range(queue.qsize())]
    assert [(event.type, event.payload.get("profile")) for event in published] == [
        ("settings_changed", "desktop"),
        ("settings_changed", "desktop"),
    ]


async def test_removing_a_session_nobody_chose_writes_and_publishes_nothing(
    tmp_path: Path, recorder: _Recorder
) -> None:
    events = EventBus()
    queue = events.subscribe(name="test")
    settings, sender = _sender(tmp_path, events=events)
    await sender._handle(_event("session_removed", session_id="s1"))
    assert queue.qsize() == 0
    assert not settings.path.exists() or PUSH_SCOPE_DOMAIN not in json.loads(
        settings.path.read_text(encoding="utf-8")
    )["profiles"].get("desktop", {})


def test_forgetting_leaves_every_other_domain_alone(tmp_path: Path) -> None:
    store = SettingsStore(tmp_path)
    store.update("desktop", {"notices": {"hidden": ["stranded-sessions"]}})
    store.update("desktop", {"pushScope": {"mode": "selected", "sessions": {"s1": "on"}}})
    assert store.forget_push_scope(session_id="s1") is True
    assert store.forget_push_scope(session_id="s1") is False
    assert store.all()["profiles"]["desktop"]["notices"] == {"hidden": ["stranded-sessions"]}
    assert store.push_scope() == {"mode": "selected", "sessions": {}, "projects": {}}


@pytest.mark.parametrize("event_type", sorted(push_module.SESSION_REPLACEMENT_EVENTS))
async def test_a_choice_follows_a_session_that_is_replaced_in_place(
    tmp_path: Path, recorder: _Recorder, event_type: str
) -> None:
    """Restart and Resume put a new session id under the same sidebar row.

    The operator switched *that row* on. If the choice stayed with the retired id,
    the session would go quiet after a restart with nothing on screen to say why.
    """
    events = EventBus()
    queue = events.subscribe(name="test")
    settings, sender = _sender(
        tmp_path, scope={"mode": "selected", "sessions": {"old": "on"}}, events=events
    )
    await sender._handle(_event(event_type, session_id="new", replaced="old"))
    assert settings.push_scope()["sessions"] == {"new": "on"}
    assert [event.type for event in (queue.get_nowait() for _ in range(queue.qsize()))] == [
        "settings_changed"
    ]
    # The replacement pushes; the retired id is nobody.
    await sender._handle(_event("approval_needed", session_id="new"))
    assert len(recorder.sent) == 1


def test_a_carried_choice_never_overrides_one_made_for_the_replacement(tmp_path: Path) -> None:
    store = SettingsStore(tmp_path)
    _write_scope(store, {"mode": "all", "sessions": {"old": "off", "new": "on"}})
    assert store.move_push_scope("old", "new") is True
    # The choice made for the new id is the more recent statement, and the retired
    # id is dropped either way.
    assert store.push_scope()["sessions"] == {"new": "on"}
    # Nothing to carry, or nowhere to carry it: no write.
    assert store.move_push_scope("old", "new") is False
    assert store.move_push_scope("new", "new") is False
    assert store.move_push_scope("", "new") is False
    assert store.move_push_scope("new", "") is False
    assert store.push_scope()["sessions"] == {"new": "on"}


def test_the_replacement_events_are_the_ones_the_session_routes_emit() -> None:
    """The sender follows a row across a replacement by event name, with no shared constant.

    A rename in `routes/sessions.py` would leave the carry-over armed for an event that
    never arrives, and the only symptom would be a session going quiet after Restart.
    """
    routes = (
        Path(__file__).resolve().parents[1] / "src" / "swe_mux" / "routes" / "sessions.py"
    ).read_text(encoding="utf-8")
    for name in push_module.SESSION_REPLACEMENT_EVENTS:
        assert f'"{name}"' in routes, name


# ---------------------------------------------------------------------- reach


def test_reach_says_whether_any_subscribed_device_would_be_sent_a_push(tmp_path: Path) -> None:
    settings = SettingsStore(tmp_path)
    assert push_reach([], settings) == {
        "profiles": {
            "desktop": {"subscriptions": 0, "enabled": True},
            "mobile": {"subscriptions": 0, "enabled": True},
        },
        "subscribed": False,
        "deliverable": False,
    }
    phone = [{**SUBSCRIPTION, "profile": "mobile"}]
    assert push_reach(phone, settings)["deliverable"] is True
    # Subscribed, but its profile is switched off: nothing would arrive.
    settings.update("mobile", {"alerts": {"enabled": False}})
    reach = push_reach(phone, settings)
    assert (reach["subscribed"], reach["deliverable"]) == (True, False)
    # A desktop profile that is on does not help a phone that is the only subscriber.
    assert reach["profiles"]["desktop"] == {"subscriptions": 0, "enabled": True}


def test_the_project_resolver_reads_the_live_registry_and_fails_to_none() -> None:
    manager = SimpleNamespace(
        sessions={
            "s1": SimpleNamespace(record=SimpleNamespace(project_id="p1")),
            "s2": SimpleNamespace(record=SimpleNamespace(project_id="")),
        }
    )
    resolve = session_project_resolver(manager)
    assert resolve("s1") == "p1"
    assert resolve("s2") is None
    assert resolve("gone") is None
    # Read at call time: a session registered after the sender was built is found.
    manager.sessions["s3"] = SimpleNamespace(record=SimpleNamespace(project_id="p9"))
    assert resolve("s3") == "p9"
