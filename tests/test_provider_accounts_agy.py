"""agy as a report-only provider: read beside Claude and Codex, offered none of their verbs.

Every manager here gets a fake credential reader and a fake HTTP layer. The real reader
looks in the operator's own credential store, which no test may reach; a manager built
without one - as every other test builds it - never looks.
"""

from __future__ import annotations

import copy
import time
from datetime import UTC, datetime
from pathlib import Path
from types import MethodType, SimpleNamespace
from typing import Any, get_args

import pytest

from swe_mux import agy_quota
from swe_mux.event_bus import EventBus
from swe_mux.harness import HARNESSES, provider_account_harnesses
from swe_mux.models import MuxEvent
from swe_mux.operational_telemetry import OperationalTelemetryStore
from swe_mux.provider_accounts import (
    PROVIDERS,
    REPORTED_PROVIDERS,
    ProviderAccountError,
    ProviderAccountManager,
    ReportedProvider,
)
from tests.test_agy_quota import MEASURED_SUMMARY

PLAN = {"cloudaicompanionProject": "aicode-consumers", "paidTier": {"name": "Google AI Pro"}}


def current_summary(now: float | None = None) -> dict[str, Any]:
    """`MEASURED_SUMMARY` as if Google had answered it just now.

    Its reset times are the absolute instants measured on 2026-11-21, and a held
    reading drops every window whose reset has passed - so once those dates went by,
    the tests here that ask what a stale reading keeps of the windows that have *not*
    reset had nothing left to keep, and failed on the calendar rather than the code.
    Every instant moves by the same amount, which keeps the measured layout (both
    5 h windows inside a week of the weekly ones, in the same order); the earliest
    lands an hour from now.
    """
    summary = copy.deepcopy(MEASURED_SUMMARY)
    buckets = [bucket for group in summary["groups"] for bucket in group["buckets"]]
    instants = [
        datetime.fromisoformat(bucket["resetTime"].replace("Z", "+00:00")).timestamp()
        for bucket in buckets
    ]
    shift = (time.time() if now is None else now) + 3600 - min(instants)
    for bucket, instant in zip(buckets, instants, strict=True):
        moved = datetime.fromtimestamp(instant + shift, tz=UTC)
        bucket["resetTime"] = moved.isoformat().replace("+00:00", "Z")
    return summary


class Login:
    """A credential store holding whatever login the test puts in it."""

    def __init__(self, email: str | None = "person@example.com", expires_in: float = 3600) -> None:
        self.read = agy_quota.CredentialRead("absent")
        self.calls = 0
        self.set(email, expires_in)

    def set(self, email: str | None, expires_in: float = 3600) -> None:
        self.read = agy_quota.CredentialRead(
            "present",
            credential=agy_quota.AgyCredential(
                access_token="ya29.test-token",
                expires_at=time.time() + expires_in,
                email=email,
                auth_method="consumer",
            ),
        )

    def __call__(self) -> agy_quota.CredentialRead:
        self.calls += 1
        return self.read


class Google:
    """The two Cloud Code calls agy makes, answered from fixed payloads."""

    def __init__(self) -> None:
        self.requests: list[tuple[str, dict[str, str], dict[str, Any] | None]] = []
        self.summary: tuple[int, dict[str, Any]] = (200, current_summary())
        self.plan: tuple[int, dict[str, Any]] = (200, PLAN)

    def install(self, manager: ProviderAccountManager) -> None:
        async def request(
            _self: ProviderAccountManager,
            method: str,
            url: str,
            *,
            headers: dict[str, str] | None = None,
            data: dict[str, str] | None = None,
            json_body: dict[str, Any] | None = None,
        ) -> tuple[int, dict[str, Any]]:
            assert method == "POST"
            self.requests.append((url, dict(headers or {}), json_body))
            if url == agy_quota.LOAD_CODE_ASSIST_URL:
                return self.plan
            assert url == agy_quota.QUOTA_SUMMARY_URL
            return self.summary

        manager._json_request = MethodType(request, manager)  # type: ignore[method-assign]

    def urls(self) -> list[str]:
        return [url for url, _headers, _body in self.requests]


def agy_manager(
    tmp_path: Path, login: Login | None = None, *, telemetry: Any | None = None
) -> tuple[ProviderAccountManager, Login, Google]:
    login = login or Login()
    manager = ProviderAccountManager(
        tmp_path / "mux",
        EventBus(),
        home=tmp_path / "home",
        telemetry=telemetry,
        agy_credentials=login,
    )
    # Never ask a real `agy --version`: the host running the suite may have one.
    manager._agy_version = MethodType(lambda _self: "1.5.14", manager)  # type: ignore[method-assign]
    google = Google()
    google.install(manager)
    return manager, login, google


def agy_account(snapshot: dict[str, Any]) -> dict[str, Any]:
    (account,) = [item for item in snapshot["accounts"] if item["provider"] == "agy"]
    assert isinstance(account, dict)
    return account


def test_reported_providers_are_never_managed() -> None:
    """What earns the report-only paths their place under `provider_accounts.py`'s
    exemption in `test_harness_name_literals.py`: none of them can be managed."""
    assert REPORTED_PROVIDERS == (agy_quota.PROVIDER,)
    assert set(get_args(ReportedProvider)) == set(REPORTED_PROVIDERS)
    assert set(REPORTED_PROVIDERS) <= set(HARNESSES)
    assert not set(REPORTED_PROVIDERS) & set(PROVIDERS)
    assert not set(REPORTED_PROVIDERS) & set(provider_account_harnesses())


async def test_a_manager_without_a_reader_never_looks_for_an_agy_login(tmp_path: Path) -> None:
    manager = ProviderAccountManager(tmp_path / "mux", EventBus(), home=tmp_path / "home")

    snapshot = await manager.refresh()

    assert snapshot["reported_providers"] == []
    assert "agy" not in snapshot["current"]
    assert not [item for item in snapshot["accounts"] if item["provider"] == "agy"]


async def test_the_live_login_is_listed_as_one_report_only_account(tmp_path: Path) -> None:
    manager, login, _google = agy_manager(tmp_path)

    snapshot = await manager.refresh()

    account = agy_account(snapshot)
    assert snapshot["reported_providers"] == ["agy"]
    assert snapshot["providers"] == list(PROVIDERS)
    assert account["id"] == agy_quota.account_id("person@example.com")
    assert snapshot["selected"]["agy"] == account["id"]
    assert snapshot["current"]["agy"]["state"] == "reported"
    assert account["report_only"] is True
    assert account["label"] == "person@example.com"
    assert account["plan"] == "Google AI Pro"
    assert account["identity_source"] == "cli"
    quota = account["quota"]
    assert quota["status"] == "ready"
    assert quota["session"]["used_percent"] == pytest.approx(18.521416)
    assert quota["weekly"]["used_percent"] == pytest.approx(5.86326)
    assert [item["key"] for item in quota["extra_windows"]] == [
        "3p-weekly",
        "3p-5h",
        "gemini-argon-wtu-weekly",
    ]
    # The managed verbs have nothing to say about it.
    assert "agy" not in snapshot["login"]
    assert "agy" not in snapshot["switch_reaches_live"]
    assert login.calls == 1


async def test_it_asks_google_the_way_agy_does_and_reads_the_plan_once(tmp_path: Path) -> None:
    manager, _login, google = agy_manager(tmp_path)

    await manager.refresh()
    await manager.refresh()

    assert google.urls() == [
        agy_quota.LOAD_CODE_ASSIST_URL,
        agy_quota.QUOTA_SUMMARY_URL,
        agy_quota.QUOTA_SUMMARY_URL,
    ]
    for url, headers, _body in google.requests:
        assert url.startswith("https://daily-cloudcode-pa.googleapis.com/v1internal:")
        assert headers["Authorization"] == "Bearer ya29.test-token"
        assert headers["User-Agent"].startswith("antigravity/cli/1.5.14 (aidev_client;")
    assert google.requests[0][2] == agy_quota.LOAD_CODE_ASSIST_BODY
    assert google.requests[1][2] == {"project": "aicode-consumers"}


async def test_an_expired_token_sends_nothing_and_holds_what_has_not_reset(
    tmp_path: Path,
) -> None:
    manager, login, google = agy_manager(tmp_path)
    await manager.refresh()
    account_id = agy_account(manager.snapshot())["id"]
    # One window reset since that reading; the others have not.
    manager._manifest["quota"][account_id]["session"]["resets_at"] = time.time() - 1
    login.set("person@example.com", expires_in=-10)
    google.requests.clear()

    snapshot = await manager.refresh()

    assert google.requests == []
    quota = agy_account(snapshot)["quota"]
    assert quota["status"] == "stale"
    assert "agy renews it the next time it runs" in quota["error"]
    assert quota["session"] is None
    assert quota["weekly"]["used_percent"] == pytest.approx(5.86326)
    assert len(quota["extra_windows"]) == 3


async def test_a_refused_token_is_held_the_same_way(tmp_path: Path) -> None:
    manager, _login, google = agy_manager(tmp_path)
    await manager.refresh()
    google.summary = (401, {})

    quota = agy_account(await manager.refresh())["quota"]

    assert quota["status"] == "stale"
    assert "HTTP 401" in quota["error"]
    assert quota["weekly"] is not None


async def test_a_failing_provider_follows_the_ordinary_stale_policy(tmp_path: Path) -> None:
    manager, _login, google = agy_manager(tmp_path)
    await manager.refresh()
    google.summary = (500, {})

    quota = agy_account(await manager.refresh())["quota"]
    assert (quota["status"], quota["error"]) == ("stale", "agy quota request failed (HTTP 500)")

    account_id = agy_account(manager.snapshot())["id"]
    manager._manifest["quota"][account_id]["refreshed_at"] = time.time() - 3600
    quota = agy_account(await manager.refresh())["quota"]
    assert quota["status"] == "error"
    assert quota["session"] is None and quota["weekly"] is None


async def test_a_plan_re_read_that_fails_does_not_cost_the_quota_read(tmp_path: Path) -> None:
    manager, _login, google = agy_manager(tmp_path)
    await manager.refresh()
    manager._agy_state()["plan_checked_at"] = 0
    google.plan = (503, {})

    quota = agy_account(await manager.refresh())["quota"]

    assert quota["status"] == "ready"
    assert agy_account(manager.snapshot())["plan"] == "Google AI Pro"


async def test_signing_out_keeps_the_name_of_the_history_it_left(tmp_path: Path) -> None:
    manager, login, _google = agy_manager(tmp_path)
    await manager.refresh()
    account_id = agy_account(manager.snapshot())["id"]
    login.read = agy_quota.CredentialRead("absent")

    snapshot = await manager.refresh()

    assert snapshot["current"]["agy"]["state"] == "signed_out"
    assert snapshot["selected"]["agy"] is None
    assert not [item for item in snapshot["accounts"] if item["provider"] == "agy"]
    (named,) = [item for item in snapshot["removed_accounts"] if item["provider"] == "agy"]
    assert (named["id"], named["label"]) == (account_id, "person@example.com")


async def test_a_new_google_account_is_a_new_account_with_its_own_plan(tmp_path: Path) -> None:
    manager, login, google = agy_manager(tmp_path)
    await manager.refresh()
    first = agy_account(manager.snapshot())["id"]
    login.set("other@example.com")
    google.requests.clear()

    snapshot = await manager.refresh()

    assert agy_account(snapshot)["id"] != first
    assert agy_account(snapshot)["label"] == "other@example.com"
    assert google.urls()[0] == agy_quota.LOAD_CODE_ASSIST_URL
    assert [item["id"] for item in snapshot["removed_accounts"]] == [first]


async def test_an_unreadable_login_is_reported_without_its_contents(tmp_path: Path) -> None:
    manager, login, google = agy_manager(tmp_path)
    login.read = agy_quota.CredentialRead("unreadable", detail="stored login is not JSON")

    snapshot = await manager.refresh()

    assert snapshot["current"]["agy"] | {"state": "unreadable"} == snapshot["current"]["agy"]
    assert snapshot["current"]["agy"]["detail"] == "stored login is not JSON"
    assert google.requests == []


@pytest.mark.parametrize(
    "act",
    [
        lambda manager, account: manager.select("agy", account),
        lambda manager, account: manager.rename("agy", account, alias="mine"),
        lambda manager, account: manager.remove("agy", account),
        lambda manager, account: manager.capture_current("agy"),
        lambda manager, account: manager.start_login("agy"),
    ],
)
async def test_every_account_verb_refuses_a_report_only_provider(tmp_path: Path, act: Any) -> None:
    manager, _login, _google = agy_manager(tmp_path)
    await manager.refresh()
    account_id = agy_account(manager.snapshot())["id"]

    with pytest.raises(ProviderAccountError, match="report-only"):
        await act(manager, account_id)


async def test_refreshing_the_agy_account_by_id_touches_nothing_else(tmp_path: Path) -> None:
    manager, login, google = agy_manager(tmp_path)
    await manager.refresh()
    google.requests.clear()

    await manager.refresh(agy_account(manager.snapshot())["id"])

    assert google.urls() == [agy_quota.QUOTA_SUMMARY_URL]
    assert login.calls == 2


async def test_an_agy_turn_ending_refreshes_its_quota(tmp_path: Path) -> None:
    login = Login()
    manager = ProviderAccountManager(
        tmp_path / "mux",
        EventBus(),
        home=tmp_path / "home",
        agy_credentials=login,
        turn_refresh_enabled=True,
        turn_refresh_min_seconds=0,
        sessions=SimpleNamespace(
            sessions={"s1": SimpleNamespace(record=SimpleNamespace(backend="agy"))}
        ),
    )
    manager._agy_version = MethodType(lambda _self: "1.5.14", manager)  # type: ignore[method-assign]
    google = Google()
    google.install(manager)

    await manager._maybe_refresh_for_turn(
        MuxEvent(
            ts=time.time(),
            session_id="s1",
            source="test",
            type="turn_ended",
            payload={"scope": "root"},
        )
    )

    assert google.urls() == [agy_quota.LOAD_CODE_ASSIST_URL, agy_quota.QUOTA_SUMMARY_URL]


async def test_every_window_reaches_the_durable_reading(tmp_path: Path) -> None:
    store = OperationalTelemetryStore(tmp_path / "mux.db")
    manager, _login, _google = agy_manager(tmp_path, telemetry=store)
    try:
        await manager.refresh()
        account_id = agy_account(manager.snapshot())["id"]

        latest = (await store.latest_quota_by_account())[account_id]

        assert latest["provider"] == "agy"
        assert latest["provider_account_uuid"] == agy_quota.account_key("person@example.com")
        assert latest["session"]["used_percent"] == pytest.approx(18.521416)
        assert latest["primary_group"] == "Gemini Models"
        assert [item["key"] for item in latest["extra_windows"]] == [
            "3p-weekly",
            "3p-5h",
            "gemini-argon-wtu-weekly",
        ]
        assert latest["extra_windows"][1]["window_minutes"] == 300
    finally:
        await manager.stop()
        store.close()
