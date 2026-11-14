from __future__ import annotations

import asyncio
import json
import sys
import time
from collections.abc import Callable
from pathlib import Path
from types import MethodType, SimpleNamespace
from typing import Any

import pytest

from swe_mux.background_tasks import background
from swe_mux.config import Config
from swe_mux.event_bus import EventBus
from swe_mux.provider_accounts import (
    LOGIN_SUCCESS_LINGER_SECONDS,
    SELECTION_GUARD_LOOP,
    ProviderAccountConflict,
    ProviderAccountError,
    ProviderAccountManager,
)
from swe_mux.server import create_app
from tests.support.settle import until


def claude_auth(token: str, email: str) -> dict[str, Any]:
    return {
        "claudeAiOauth": {
            "accessToken": token,
            "refreshToken": f"refresh-{token}",
            "email": email,
        }
    }


def identityless_claude_auth(token: str) -> dict[str, Any]:
    return {
        "claudeAiOauth": {
            "accessToken": token,
            "refreshToken": f"refresh-{token}",
            "expiresAt": 1_900_000_000_000,
            "subscriptionType": "max",
        }
    }


async def no_status(self: ProviderAccountManager, provider: str) -> dict[str, Any]:
    return {"email": None, "provider_account_id": None, "organization": None, "source": None}


async def fake_refresh(
    self: ProviderAccountManager, account_id: str | None = None, **kwargs: Any
) -> dict[str, Any]:
    return self.snapshot()


def token_identity(email: str, account_uuid: str) -> dict[str, Any]:
    return {
        "email": email,
        "provider_account_id": account_uuid,
        "organization": "Test Org",
        "source": "token",
    }


def oauth_account_block(uuid_value: str, email: str) -> dict[str, Any]:
    """A ~/.claude.json `oauthAccount` block as the CLI writes it."""
    return {
        "accountUuid": uuid_value,
        "emailAddress": email,
        "organizationUuid": f"org-{uuid_value}",
        "billingType": "stripe_subscription",
        "profileFetchedAt": 1_700_000_000_000,
    }


def offline(
    manager: ProviderAccountManager,
    identity: dict[str, Any] | Callable[[dict[str, Any]], dict[str, Any] | None] | None = None,
) -> ProviderAccountManager:
    """Keep identity verification deterministic and off the network."""

    async def verify(
        self: ProviderAccountManager, provider: str, auth: dict[str, Any]
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        if provider == "codex":
            resolved = self._identity("codex", auth)
            return (resolved if resolved.get("provider_account_id") else None), None
        resolved = identity(auth) if callable(identity) else identity
        return (resolved if isinstance(resolved, dict) else None), None

    manager._verify_token_identity = MethodType(verify, manager)  # type: ignore[method-assign]
    return manager


@pytest.mark.asyncio
async def test_capture_and_switch_copy_auth_only_and_keep_shared_config(tmp_path: Path) -> None:
    home = tmp_path / "home"
    system_auth = home / ".claude" / ".credentials.json"
    config = home / ".claude" / "settings.json"
    system_auth.parent.mkdir(parents=True)
    config.write_text('{"theme":"shared"}', encoding="utf-8")
    manager = offline(ProviderAccountManager(tmp_path / "mux", EventBus(), home=home))
    manager._status_identity = MethodType(no_status, manager)  # type: ignore[method-assign]
    manager.refresh = MethodType(fake_refresh, manager)  # type: ignore[method-assign]

    first = claude_auth("one", "one@example.com")
    system_auth.write_text(json.dumps(first), encoding="utf-8")
    snapshot = await manager.capture_current("claude", label="personal")
    first_id = snapshot["selected"]["claude"]

    second = claude_auth("two", "two@example.com")
    system_auth.write_text(json.dumps(second), encoding="utf-8")
    snapshot = await manager.capture_current("claude", label="work")
    assert len(snapshot["accounts"]) == 2

    await manager.select("claude", first_id)

    assert json.loads(system_auth.read_text(encoding="utf-8")) == first
    assert config.read_text(encoding="utf-8") == '{"theme":"shared"}'
    assert "auth_digest" not in manager.snapshot()["accounts"][0]
    assert "path" not in json.dumps(manager.snapshot())


@pytest.mark.asyncio
async def test_capture_deduplicates_provider_identity(tmp_path: Path) -> None:
    home = tmp_path / "home"
    auth_path = home / ".codex" / "auth.json"
    auth_path.parent.mkdir(parents=True)
    manager = offline(ProviderAccountManager(tmp_path / "mux", EventBus(), home=home))
    manager.refresh = MethodType(fake_refresh, manager)  # type: ignore[method-assign]
    first = {"tokens": {"access_token": "first", "account_id": "account-1"}}
    second = {"tokens": {"access_token": "rotated", "account_id": "account-1"}}

    auth_path.write_text(json.dumps(first), encoding="utf-8")
    await manager.capture_current("codex", label="before")
    auth_path.write_text(json.dumps(second), encoding="utf-8")
    snapshot = await manager.capture_current("codex", label="after")

    assert len(snapshot["accounts"]) == 1
    assert snapshot["accounts"][0]["label"] == "after"


@pytest.mark.asyncio
async def test_startup_follows_system_auth_instead_of_remembered_selection(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    system_auth = home / ".claude" / ".credentials.json"
    system_auth.parent.mkdir(parents=True)
    data_dir = tmp_path / "mux"
    manager = offline(ProviderAccountManager(data_dir, EventBus(), home=home))
    manager._status_identity = MethodType(no_status, manager)  # type: ignore[method-assign]
    manager.refresh = MethodType(fake_refresh, manager)  # type: ignore[method-assign]

    first = claude_auth("one", "one@example.com")
    system_auth.write_text(json.dumps(first), encoding="utf-8")
    first_id = (await manager.capture_current("claude", label="personal"))["selected"][
        "claude"
    ]
    system_auth.write_text(
        json.dumps(claude_auth("two", "two@example.com")), encoding="utf-8"
    )
    second_id = (await manager.capture_current("claude", label="work"))["selected"][
        "claude"
    ]
    assert second_id != first_id

    system_auth.write_text(json.dumps(first), encoding="utf-8")
    restarted = ProviderAccountManager(data_dir, EventBus(), home=home)
    snapshot = restarted.snapshot()

    assert snapshot["selected"]["claude"] == first_id
    assert snapshot["current"]["claude"]["state"] == "saved"
    assert snapshot["current"]["claude"]["account_id"] == first_id


@pytest.mark.asyncio
async def test_startup_reports_unmatched_system_auth_as_external(tmp_path: Path) -> None:
    home = tmp_path / "home"
    system_auth = home / ".claude" / ".credentials.json"
    system_auth.parent.mkdir(parents=True)
    data_dir = tmp_path / "mux"
    manager = offline(ProviderAccountManager(data_dir, EventBus(), home=home))
    manager._status_identity = MethodType(no_status, manager)  # type: ignore[method-assign]
    manager.refresh = MethodType(fake_refresh, manager)  # type: ignore[method-assign]
    system_auth.write_text(
        json.dumps(claude_auth("saved", "saved@example.com")), encoding="utf-8"
    )
    await manager.capture_current("claude", label="saved")

    external = json.dumps(claude_auth("external", "external@example.com")).encode()
    system_auth.write_bytes(external)
    restarted = ProviderAccountManager(data_dir, EventBus(), home=home)
    snapshot = restarted.snapshot()

    assert system_auth.read_bytes() == external
    assert snapshot["selected"]["claude"] is None
    assert snapshot["current"]["claude"] == {
        "state": "external",
        "account_id": None,
        "email": "external@example.com",
        "provider_account_id": None,
        "organization": None,
        "identity_source": "file",
        "match_hint": None,
    }


@pytest.mark.asyncio
async def test_startup_clears_selection_for_missing_or_unreadable_auth(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    system_auth = home / ".claude" / ".credentials.json"
    system_auth.parent.mkdir(parents=True)
    data_dir = tmp_path / "mux"
    manager = offline(ProviderAccountManager(data_dir, EventBus(), home=home))
    manager._status_identity = MethodType(no_status, manager)  # type: ignore[method-assign]
    manager.refresh = MethodType(fake_refresh, manager)  # type: ignore[method-assign]
    system_auth.write_text(
        json.dumps(claude_auth("saved", "saved@example.com")), encoding="utf-8"
    )
    await manager.capture_current("claude")

    system_auth.unlink()
    signed_out = ProviderAccountManager(data_dir, EventBus(), home=home).snapshot()
    assert signed_out["selected"]["claude"] is None
    assert signed_out["current"]["claude"]["state"] == "signed_out"

    system_auth.write_text("not-json", encoding="utf-8")
    unreadable = ProviderAccountManager(data_dir, EventBus(), home=home).snapshot()
    assert unreadable["selected"]["claude"] is None
    assert unreadable["current"]["claude"]["state"] == "unreadable"
    assert system_auth.read_text(encoding="utf-8") == "not-json"


@pytest.mark.asyncio
async def test_startup_syncs_rotated_credentials_for_matching_identity(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    system_auth = home / ".codex" / "auth.json"
    system_auth.parent.mkdir(parents=True)
    data_dir = tmp_path / "mux"
    manager = ProviderAccountManager(data_dir, EventBus(), home=home)
    manager.refresh = MethodType(fake_refresh, manager)  # type: ignore[method-assign]
    system_auth.write_text(
        json.dumps({"tokens": {"access_token": "first", "account_id": "account-1"}}),
        encoding="utf-8",
    )
    account_id = (await manager.capture_current("codex"))["selected"]["codex"]

    rotated = json.dumps(
        {"tokens": {"access_token": "rotated", "account_id": "account-1"}}
    ).encode()
    system_auth.write_bytes(rotated)
    restarted = ProviderAccountManager(data_dir, EventBus(), home=home)

    assert restarted.snapshot()["selected"]["codex"] == account_id
    assert system_auth.read_bytes() == rotated
    assert restarted._managed_auth_path("codex", account_id).read_bytes() == rotated


@pytest.mark.asyncio
async def test_claude_cli_status_email_never_relinks_rotated_credentials(
    tmp_path: Path,
) -> None:
    """The regression that mirrored one account's usage onto another.

    `claude auth status` reports machine-global cached profile state, not the
    credential, so it can name a different account than the token actually in
    `.credentials.json`. Acting on it copied the live token into the wrong saved
    slot. It may now only offer a relink hint.
    """
    home = tmp_path / "home"
    system_auth = home / ".claude" / ".credentials.json"
    system_auth.parent.mkdir(parents=True)
    data_dir = tmp_path / "mux"
    manager = offline(ProviderAccountManager(data_dir, EventBus(), home=home))
    manager._status_identity = MethodType(no_status, manager)  # type: ignore[method-assign]
    manager.refresh = MethodType(fake_refresh, manager)  # type: ignore[method-assign]
    saved = json.dumps(claude_auth("saved", "first@example.com")).encode()
    system_auth.write_bytes(saved)
    account_id = (await manager.capture_current("claude"))["selected"]["claude"]

    # A different account's login lands in the shared credential file while the
    # CLI's cached profile still names the saved one.
    rotated = json.dumps(identityless_claude_auth("other-account-token")).encode()
    system_auth.write_bytes(rotated)
    restarted = offline(ProviderAccountManager(data_dir, EventBus(), home=home))

    async def stale_status(self: ProviderAccountManager, provider: str) -> dict[str, Any]:
        return {
            "email": "first@example.com",
            "provider_account_id": None,
            "organization": None,
            "source": "cli",
        }

    restarted._status_identity = MethodType(stale_status, restarted)  # type: ignore[method-assign]
    snapshot = await restarted.reconcile_startup()

    assert snapshot["current"]["claude"]["state"] == "external"
    assert snapshot["selected"]["claude"] is None
    assert snapshot["current"]["claude"]["match_hint"] == {
        "account_id": account_id,
        "label": "first@example.com",
        "reason": "email",
    }
    assert restarted._managed_auth_path("claude", account_id).read_bytes() == saved


@pytest.mark.asyncio
async def test_token_verified_identity_relinks_an_externally_rotated_login(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    system_auth = home / ".claude" / ".credentials.json"
    system_auth.parent.mkdir(parents=True)
    data_dir = tmp_path / "mux"
    identity = token_identity("saved@example.com", "acct-1")
    manager = offline(ProviderAccountManager(data_dir, EventBus(), home=home), identity)
    manager._status_identity = MethodType(no_status, manager)  # type: ignore[method-assign]
    manager.refresh = MethodType(fake_refresh, manager)  # type: ignore[method-assign]
    system_auth.write_text(
        json.dumps(claude_auth("saved", "saved@example.com")), encoding="utf-8"
    )
    account_id = (await manager.capture_current("claude"))["selected"]["claude"]

    rotated = json.dumps(identityless_claude_auth("rotated")).encode()
    system_auth.write_bytes(rotated)
    restarted = offline(ProviderAccountManager(data_dir, EventBus(), home=home), identity)
    restarted._status_identity = MethodType(no_status, restarted)  # type: ignore[method-assign]
    restarted.refresh = MethodType(fake_refresh, restarted)  # type: ignore[method-assign]
    snapshot = await restarted.reconcile_startup()

    assert snapshot["selected"]["claude"] == account_id
    assert snapshot["current"]["claude"]["state"] == "saved"
    assert snapshot["current"]["claude"]["identity_source"] == "token"
    assert system_auth.read_bytes() == rotated
    assert restarted._managed_auth_path("claude", account_id).read_bytes() == rotated


@pytest.mark.asyncio
async def test_identity_probe_is_retried_if_live_auth_changes_during_the_probe(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    system_auth = home / ".claude" / ".credentials.json"
    system_auth.parent.mkdir(parents=True)
    data_dir = tmp_path / "mux"
    manager = offline(ProviderAccountManager(data_dir, EventBus(), home=home))
    manager._status_identity = MethodType(no_status, manager)  # type: ignore[method-assign]
    manager.refresh = MethodType(fake_refresh, manager)  # type: ignore[method-assign]
    system_auth.write_text(
        json.dumps(claude_auth("saved", "first@example.com")), encoding="utf-8"
    )
    await manager.capture_current("claude")

    system_auth.write_text(json.dumps(identityless_claude_auth("first")), encoding="utf-8")
    restarted = ProviderAccountManager(data_dir, EventBus(), home=home)
    restarted._status_identity = MethodType(no_status, restarted)  # type: ignore[method-assign]
    restarted.refresh = MethodType(fake_refresh, restarted)  # type: ignore[method-assign]
    calls = 0

    async def changing_verify(
        self: ProviderAccountManager, provider: str, auth: dict[str, Any]
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        nonlocal calls
        calls += 1
        if calls == 1:
            system_auth.write_text(
                json.dumps(identityless_claude_auth("second")), encoding="utf-8"
            )
            return token_identity("first@example.com", "acct-1"), None
        return token_identity("someone-else@example.com", "acct-2"), None

    restarted._verify_token_identity = MethodType(  # type: ignore[method-assign]
        changing_verify, restarted
    )
    snapshot = await restarted.reconcile_startup()

    assert calls == 2
    # The stale reading is discarded rather than cached against the new digest.
    assert snapshot["selected"]["claude"] is None
    assert snapshot["current"]["claude"]["state"] == "external"
    assert snapshot["current"]["claude"]["email"] == "someone-else@example.com"


@pytest.mark.asyncio
async def test_refresh_rotation_does_not_overwrite_changed_system_login(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    system_auth = home / ".claude" / ".credentials.json"
    system_auth.parent.mkdir(parents=True)
    identity = token_identity("saved@example.com", "acct-1")
    manager = offline(ProviderAccountManager(tmp_path / "mux", EventBus(), home=home), identity)
    manager._status_identity = MethodType(no_status, manager)  # type: ignore[method-assign]
    manager.refresh = MethodType(fake_refresh, manager)  # type: ignore[method-assign]
    system_auth.write_text(
        json.dumps(claude_auth("saved", "saved@example.com")), encoding="utf-8"
    )
    account_id = (await manager.capture_current("claude"))["selected"]["claude"]
    account = manager._account(account_id)

    concurrently_rotated = json.dumps(
        claude_auth("newer-system-token", "saved@example.com")
    ).encode()
    system_auth.write_bytes(concurrently_rotated)

    async def rotated_refresh(
        self: ProviderAccountManager, auth: dict[str, Any], *, allow_refresh: bool = True
    ) -> tuple[dict[str, Any], dict[str, Any] | None]:
        return {"session": None, "weekly": None}, claude_auth(
            "rotated", "saved@example.com"
        )

    manager._fetch_claude = MethodType(rotated_refresh, manager)  # type: ignore[method-assign]
    await manager._refresh_one(account)

    assert system_auth.read_bytes() == concurrently_rotated
    assert manager._account(account_id)["provider_account_id"] == "acct-1"


@pytest.mark.asyncio
async def test_quota_failure_retains_last_success_as_stale(tmp_path: Path) -> None:
    home = tmp_path / "home"
    auth_path = home / ".claude" / ".credentials.json"
    auth_path.parent.mkdir(parents=True)
    auth_path.write_text(json.dumps(claude_auth("one", "one@example.com")), encoding="utf-8")
    manager = offline(ProviderAccountManager(tmp_path / "mux", EventBus(), home=home))
    manager._status_identity = MethodType(no_status, manager)  # type: ignore[method-assign]
    manager.refresh = MethodType(fake_refresh, manager)  # type: ignore[method-assign]
    snapshot = await manager.capture_current("claude")
    account = manager._account(snapshot["selected"]["claude"])

    async def success(
        self: ProviderAccountManager, auth: dict[str, Any], *, allow_refresh: bool = True
    ) -> tuple[dict[str, Any], dict[str, Any] | None]:
        return {"session": {"used_percent": 25}, "weekly": {"used_percent": 50}}, None

    manager._fetch_claude = MethodType(success, manager)  # type: ignore[method-assign]
    await manager._refresh_one(account)

    async def failure(
        self: ProviderAccountManager, auth: dict[str, Any], *, allow_refresh: bool = True
    ) -> tuple[dict[str, Any], dict[str, Any] | None]:
        raise ProviderAccountError("temporary provider failure")

    manager._fetch_claude = MethodType(failure, manager)  # type: ignore[method-assign]
    await manager._refresh_one(account)
    quota = manager.snapshot()["accounts"][0]["quota"]

    assert quota["status"] == "stale"
    assert quota["session"]["used_percent"] == 25
    assert quota["error"] == "temporary provider failure"


@pytest.mark.asyncio
async def test_codex_backend_quota_mapping(tmp_path: Path) -> None:
    manager = ProviderAccountManager(tmp_path, EventBus(), home=tmp_path / "home")

    async def request(
        self: ProviderAccountManager,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        data: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        assert headers and headers["ChatGPT-Account-Id"] == "account-1"
        return 200, {
            "plan_type": "plus",
            "rate_limit": {
                "primary_window": {
                    "used_percent": 12,
                    "limit_window_seconds": 18_000,
                    "reset_at": 1_800_000_000,
                },
                "secondary_window": {"used_percent": 34},
            },
        }

    manager._json_request = MethodType(request, manager)  # type: ignore[method-assign]
    quota, updated = await manager._fetch_codex(
        {"tokens": {"access_token": "secret", "account_id": "account-1"}}, "id"
    )

    assert quota["session"]["used_percent"] == 12
    assert quota["session"]["window_minutes"] == 300
    assert quota["weekly"]["used_percent"] == 34
    assert quota["plan"] == "plus"
    assert updated is None


async def test_codex_weekly_only_window_maps_to_weekly_not_session(tmp_path: Path) -> None:
    """Codex temporarily returns just a 7-day window in the primary slot; it must
    be classified as weekly (not shown in the 5h/session slot) by its duration."""
    manager = ProviderAccountManager(tmp_path, EventBus(), home=tmp_path / "home")

    async def request(
        self: ProviderAccountManager,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        data: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        return 200, {
            "plan_type": "prolite",
            "rate_limit": {
                "primary_window": {
                    "used_percent": 14,
                    "limit_window_seconds": 604_800,
                    "reset_at": 1_785_126_884,
                },
                "secondary_window": None,
            },
        }

    manager._json_request = MethodType(request, manager)  # type: ignore[method-assign]
    quota, _ = await manager._fetch_codex(
        {"tokens": {"access_token": "secret", "account_id": "account-1"}}, "id"
    )

    assert quota["session"] is None
    assert quota["weekly"]["used_percent"] == 14
    assert quota["weekly"]["window_minutes"] == 10080
    assert quota["weekly"]["resets_at"] == 1_785_126_884


async def test_codex_reinstated_split_self_heals_by_duration(tmp_path: Path) -> None:
    """When Codex reinstates a 5h + weekly split — even with the windows swapped
    between the primary/secondary slots — each is routed by its real duration."""
    manager = ProviderAccountManager(tmp_path, EventBus(), home=tmp_path / "home")

    async def request(
        self: ProviderAccountManager,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        data: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        return 200, {
            "plan_type": "pro",
            "rate_limit": {
                # Weekly in the primary slot, 5h in the secondary slot — position swapped.
                "primary_window": {"used_percent": 60, "limit_window_seconds": 604_800},
                "secondary_window": {"used_percent": 25, "limit_window_seconds": 18_000},
            },
        }

    manager._json_request = MethodType(request, manager)  # type: ignore[method-assign]
    quota, _ = await manager._fetch_codex(
        {"tokens": {"access_token": "secret", "account_id": "account-1"}}, "id"
    )

    assert quota["session"]["used_percent"] == 25
    assert quota["session"]["window_minutes"] == 300
    assert quota["weekly"]["used_percent"] == 60
    assert quota["weekly"]["window_minutes"] == 10080


async def test_claude_quota_maps_fable_scoped_weekly(tmp_path: Path) -> None:
    manager = ProviderAccountManager(tmp_path, EventBus(), home=tmp_path / "home")

    async def request(
        self: ProviderAccountManager,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        data: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        return 200, {
            "five_hour": {"utilization": 29, "resets_at": "2026-07-20T17:49:59+00:00"},
            "seven_day": {"utilization": 90, "resets_at": "2026-07-23T06:59:59+00:00"},
            "seven_day_opus": None,
            "limits": [
                {"kind": "session", "group": "session", "percent": 29},
                {"kind": "weekly_all", "group": "weekly", "percent": 90, "scope": None},
                {
                    "kind": "weekly_scoped",
                    "group": "weekly",
                    "percent": 80,
                    "resets_at": "2026-07-23T06:59:59+00:00",
                    "scope": {"model": {"id": None, "display_name": "Fable"}},
                },
            ],
        }

    manager._json_request = MethodType(request, manager)  # type: ignore[method-assign]
    quota, updated = await manager._fetch_claude({"claudeAiOauth": {"accessToken": "secret"}})

    assert quota["session"]["used_percent"] == 29
    assert quota["weekly"]["used_percent"] == 90
    assert quota["fable"]["used_percent"] == 80
    assert quota["fable"]["window_minutes"] == 10080
    assert quota["fable"]["resets_at"] is not None
    assert updated is None


async def test_claude_quota_fable_absent_is_none(tmp_path: Path) -> None:
    manager = ProviderAccountManager(tmp_path, EventBus(), home=tmp_path / "home")

    async def request(
        self: ProviderAccountManager,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        data: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        return 200, {
            "five_hour": {"utilization": 10, "resets_at": "2026-07-20T17:49:59+00:00"},
            "seven_day": {"utilization": 20, "resets_at": "2026-07-23T06:59:59+00:00"},
            "limits": [{"kind": "weekly_all", "group": "weekly", "percent": 20, "scope": None}],
        }

    manager._json_request = MethodType(request, manager)  # type: ignore[method-assign]
    quota, _ = await manager._fetch_claude({"claudeAiOauth": {"accessToken": "secret"}})

    assert quota["fable"] is None


@pytest.mark.asyncio
async def test_two_slots_holding_one_account_are_flagged_and_not_double_polled(
    tmp_path: Path,
) -> None:
    """The reported symptom: two saved accounts reporting identical usage.

    Once identity is token-derived the duplicate is detectable, so the second
    slot is marked instead of quietly polling the same account twice.
    """
    home = tmp_path / "home"
    system_auth = home / ".claude" / ".credentials.json"
    system_auth.parent.mkdir(parents=True)
    manager = offline(ProviderAccountManager(tmp_path / "mux", EventBus(), home=home))
    manager._status_identity = MethodType(no_status, manager)  # type: ignore[method-assign]
    manager.refresh = MethodType(fake_refresh, manager)  # type: ignore[method-assign]
    system_auth.write_text(json.dumps(claude_auth("one", "one@example.com")), encoding="utf-8")
    first = (await manager.capture_current("claude", label="first"))["selected"]["claude"]
    system_auth.write_text(json.dumps(claude_auth("two", "two@example.com")), encoding="utf-8")
    second = (await manager.capture_current("claude", label="second"))["selected"]["claude"]
    assert first != second

    # Both slots turn out to hold credentials for one and the same account.
    offline(manager, token_identity("one@example.com", "acct-1"))
    polled: list[str] = []

    async def record_poll(self: ProviderAccountManager, account: dict[str, Any]) -> None:
        polled.append(str(account["id"]))

    manager.refresh = ProviderAccountManager.refresh.__get__(manager)  # type: ignore[method-assign]
    manager._refresh_one = MethodType(record_poll, manager)  # type: ignore[method-assign]
    await manager.verify_identities()
    snapshot = await manager.refresh()

    conflicts = {
        account["id"]: account["conflict"]
        for account in snapshot["accounts"]
        if account["conflict"]
    }
    assert set(conflicts) == {first, second}
    assert {entry["primary_id"] for entry in conflicts.values()} == {second}
    assert polled == [second]
    quota = next(item for item in snapshot["accounts"] if item["id"] == first)["quota"]
    assert quota["status"] == "conflict"


@pytest.mark.asyncio
async def test_switching_proceeds_while_live_sessions_hold_the_current_login(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    system_auth = home / ".claude" / ".credentials.json"
    system_auth.parent.mkdir(parents=True)
    manager = offline(ProviderAccountManager(tmp_path / "mux", EventBus(), home=home))
    manager._status_identity = MethodType(no_status, manager)  # type: ignore[method-assign]
    manager.refresh = MethodType(fake_refresh, manager)  # type: ignore[method-assign]
    system_auth.write_text(json.dumps(claude_auth("one", "one@example.com")), encoding="utf-8")
    first = (await manager.capture_current("claude", label="first"))["selected"]["claude"]
    system_auth.write_text(json.dumps(claude_auth("two", "two@example.com")), encoding="utf-8")
    await manager.capture_current("claude", label="second")

    manager.sessions = SimpleNamespace(
        sessions={"s1": SimpleNamespace(record=SimpleNamespace(backend="claude", state="working"))}
    )

    # Never refused, live sessions or not. What the switch does to the session
    # already running is the CLI's behaviour, declared per provider, and a
    # confirmation dialog would not change it; `session_counts` and the audit
    # line are what say which behaviour the live sessions got.
    snapshot = await manager.select("claude", first)
    assert json.loads(system_auth.read_text(encoding="utf-8"))["claudeAiOauth"]["accessToken"] == (
        "one"
    )
    assert snapshot["selected"]["claude"] == first
    assert manager._selection_guard["claude"][0] == first
    selected = [entry for entry in manager.audit_entries() if entry["action"] == "selected"]
    assert selected[-1]["detail"] == "1 live session(s), reached on their next request"
    await background.stop(f"{SELECTION_GUARD_LOOP}-claude")


def test_snapshot_declares_whether_a_switch_reaches_live_sessions(tmp_path: Path) -> None:
    """The per-account session count means two different things for the two CLIs.

    Claude Code re-reads its credential file when the mtime moves, so a live pane
    follows a switch on its next request; Codex keeps the token it read at startup
    until restarted. The surface printing the count has to say which, and it must
    get the answer from here rather than from a provider name in the browser - the
    sentence that assumed one answer for both was false for every Claude session.
    """
    manager = offline(ProviderAccountManager(tmp_path / "mux", EventBus(), home=tmp_path / "home"))
    manager._status_identity = MethodType(no_status, manager)  # type: ignore[method-assign]
    assert manager.snapshot()["switch_reaches_live"] == {"claude": True, "codex": False}


@pytest.mark.asyncio
async def test_selection_guard_restores_a_switch_a_live_session_rotated_back(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    system_auth = home / ".claude" / ".credentials.json"
    system_auth.parent.mkdir(parents=True)
    manager = offline(ProviderAccountManager(tmp_path / "mux", EventBus(), home=home))
    manager._status_identity = MethodType(no_status, manager)  # type: ignore[method-assign]
    manager.refresh = MethodType(fake_refresh, manager)  # type: ignore[method-assign]
    system_auth.write_text(json.dumps(claude_auth("one", "one@example.com")), encoding="utf-8")
    first = (await manager.capture_current("claude", label="first"))["selected"]["claude"]
    system_auth.write_text(json.dumps(claude_auth("two", "two@example.com")), encoding="utf-8")
    second = (await manager.capture_current("claude", label="second"))["selected"]["claude"]

    manager.sessions = SimpleNamespace(
        sessions={"s1": SimpleNamespace(record=SimpleNamespace(backend="claude", state="working"))}
    )
    await manager.select("claude", first)
    await background.stop(f"{SELECTION_GUARD_LOOP}-claude")

    # A refresh that was already in flight under the outgoing login lands after
    # the switch and writes that account's credentials straight back.
    system_auth.write_text(json.dumps(claude_auth("two", "two@example.com")), encoding="utf-8")
    await manager.reconcile_current()
    assert manager.snapshot()["selected"]["claude"] == second

    await manager._reassert_selection("claude")
    assert json.loads(system_auth.read_text(encoding="utf-8"))["claudeAiOauth"]["accessToken"] == (
        "one"
    )
    assert manager.snapshot()["selected"]["claude"] == first
    assert "selection_reasserted" in [entry["action"] for entry in manager.audit_entries()]


@pytest.mark.asyncio
async def test_selection_guard_leaves_an_unidentified_live_login_alone(
    tmp_path: Path,
) -> None:
    """An external rotation may hold a newer token than any saved snapshot."""
    home = tmp_path / "home"
    system_auth = home / ".claude" / ".credentials.json"
    system_auth.parent.mkdir(parents=True)
    manager = offline(ProviderAccountManager(tmp_path / "mux", EventBus(), home=home))
    manager._status_identity = MethodType(no_status, manager)  # type: ignore[method-assign]
    manager.refresh = MethodType(fake_refresh, manager)  # type: ignore[method-assign]
    system_auth.write_text(json.dumps(claude_auth("one", "one@example.com")), encoding="utf-8")
    first = (await manager.capture_current("claude", label="first"))["selected"]["claude"]

    manager.sessions = SimpleNamespace(
        sessions={"s1": SimpleNamespace(record=SimpleNamespace(backend="claude", state="working"))}
    )
    manager._selection_guard["claude"] = (first, time.monotonic() + 60)

    system_auth.write_text(json.dumps(identityless_claude_auth("rotated")), encoding="utf-8")
    await manager._reassert_selection("claude")
    assert json.loads(system_auth.read_text(encoding="utf-8"))["claudeAiOauth"]["accessToken"] == (
        "rotated"
    )


def cli_profile_manager(tmp_path: Path) -> ProviderAccountManager:
    """A manager whose verified identity is derived from the fake access token."""
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True, exist_ok=True)
    identities = {
        "one": token_identity("one@example.com", "uuid-one"),
        "two": token_identity("two@example.com", "uuid-two"),
    }
    manager = offline(
        ProviderAccountManager(tmp_path / "mux", EventBus(), home=home),
        lambda auth: identities.get(str(auth["claudeAiOauth"]["accessToken"])),
    )
    manager._status_identity = MethodType(no_status, manager)  # type: ignore[method-assign]
    manager.refresh = MethodType(fake_refresh, manager)  # type: ignore[method-assign]
    return manager


@pytest.mark.asyncio
async def test_switch_restores_the_cli_cached_profile_block(tmp_path: Path) -> None:
    manager = cli_profile_manager(tmp_path)
    system_auth = tmp_path / "home" / ".claude" / ".credentials.json"
    config = tmp_path / "home" / ".claude.json"

    system_auth.write_text(json.dumps(claude_auth("one", "one@example.com")), encoding="utf-8")
    config.write_text(
        json.dumps(
            {
                "projects": {"a": 1},
                "oauthAccount": oauth_account_block("uuid-one", "one@example.com"),
            }
        ),
        encoding="utf-8",
    )
    first = (await manager.capture_current("claude", label="first"))["selected"]["claude"]
    snapshot_path = (
        tmp_path / "mux" / "provider-accounts" / "claude" / first / "oauth-account.json"
    )
    assert json.loads(snapshot_path.read_text(encoding="utf-8"))["accountUuid"] == "uuid-one"

    system_auth.write_text(json.dumps(claude_auth("two", "two@example.com")), encoding="utf-8")
    config.write_text(
        json.dumps(
            {
                "projects": {"a": 1},
                "oauthAccount": oauth_account_block("uuid-two", "two@example.com"),
            }
        ),
        encoding="utf-8",
    )
    await manager.capture_current("claude", label="second")

    await manager.select("claude", first)
    updated = json.loads(config.read_text(encoding="utf-8"))
    # /status reads this block, not the credential file: without the restore it
    # keeps naming the outgoing account for up to a day after a switch.
    assert updated["oauthAccount"] == oauth_account_block("uuid-one", "one@example.com")
    assert updated["projects"] == {"a": 1}
    assert "oauth_profile_restored" in [entry["action"] for entry in manager.audit_entries()]


@pytest.mark.asyncio
async def test_switch_without_profile_snapshot_writes_identity_and_forces_refetch(
    tmp_path: Path,
) -> None:
    manager = cli_profile_manager(tmp_path)
    system_auth = tmp_path / "home" / ".claude" / ".credentials.json"
    config = tmp_path / "home" / ".claude.json"

    # First login is captured while ~/.claude.json does not exist yet, so no
    # profile snapshot is taken for it.
    system_auth.write_text(json.dumps(claude_auth("one", "one@example.com")), encoding="utf-8")
    first = (await manager.capture_current("claude", label="first"))["selected"]["claude"]

    system_auth.write_text(json.dumps(claude_auth("two", "two@example.com")), encoding="utf-8")
    config.write_text(
        json.dumps({"oauthAccount": oauth_account_block("uuid-two", "two@example.com")}),
        encoding="utf-8",
    )
    await manager.capture_current("claude", label="second")

    await manager.select("claude", first)
    block = json.loads(config.read_text(encoding="utf-8"))["oauthAccount"]
    assert block == {
        "accountUuid": "uuid-one",
        "emailAddress": "one@example.com",
        "organizationName": "Test Org",
    }
    # No profileFetchedAt: the CLI's 24h freshness gate fails and it refetches
    # the real profile on the next session start.
    assert "profileFetchedAt" not in block


@pytest.mark.asyncio
async def test_profile_restore_never_touches_an_unparseable_cli_config(tmp_path: Path) -> None:
    manager = cli_profile_manager(tmp_path)
    system_auth = tmp_path / "home" / ".claude" / ".credentials.json"
    config = tmp_path / "home" / ".claude.json"

    system_auth.write_text(json.dumps(claude_auth("one", "one@example.com")), encoding="utf-8")
    first = (await manager.capture_current("claude", label="first"))["selected"]["claude"]
    system_auth.write_text(json.dumps(claude_auth("two", "two@example.com")), encoding="utf-8")
    await manager.capture_current("claude", label="second")

    config.write_text("{definitely not json", encoding="utf-8")
    await manager.select("claude", first)
    assert config.read_text(encoding="utf-8") == "{definitely not json"


@pytest.mark.asyncio
async def test_claude_token_rotation_defers_to_live_sessions(tmp_path: Path) -> None:
    manager = cli_profile_manager(tmp_path)
    system_auth = tmp_path / "home" / ".claude" / ".credentials.json"
    system_auth.write_text(json.dumps(claude_auth("one", "one@example.com")), encoding="utf-8")
    first = (await manager.capture_current("claude", label="first"))["selected"]["claude"]

    rotations: list[str] = []

    async def unauthorized(
        self: ProviderAccountManager,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        data: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        return 401, {}

    async def rotate(self: ProviderAccountManager, auth: dict[str, Any]) -> None:
        rotations.append(str(auth["claudeAiOauth"]["accessToken"]))
        return None

    manager._json_request = MethodType(unauthorized, manager)  # type: ignore[method-assign]
    manager._refresh_claude_auth = MethodType(rotate, manager)  # type: ignore[method-assign]

    # A live session runs under the selected account: its CLI owns the refresh
    # token's rotation, so the managed refresh must not race it.
    manager.sessions = SimpleNamespace(
        sessions={"s1": SimpleNamespace(record=SimpleNamespace(backend="claude", state="working"))}
    )
    await manager._refresh_one(manager._account(first))
    assert rotations == []
    quota = manager._manifest["quota"][first]
    assert "live session owns" in str(quota.get("error"))

    # No live sessions: the managed refresh may rotate freely.
    manager.sessions = None
    await manager._refresh_one(manager._account(first))
    assert rotations == ["one"]


@pytest.mark.asyncio
async def test_adopt_refuses_credentials_owned_by_another_saved_account(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    system_auth = home / ".claude" / ".credentials.json"
    system_auth.parent.mkdir(parents=True)
    manager = offline(
        ProviderAccountManager(tmp_path / "mux", EventBus(), home=home),
        lambda auth: token_identity(
            f"{auth['claudeAiOauth']['accessToken']}@example.com",
            f"acct-{auth['claudeAiOauth']['accessToken']}",
        ),
    )
    manager._status_identity = MethodType(no_status, manager)  # type: ignore[method-assign]
    manager.refresh = MethodType(fake_refresh, manager)  # type: ignore[method-assign]
    system_auth.write_text(json.dumps(claude_auth("one", "one@example.com")), encoding="utf-8")
    first = (await manager.capture_current("claude", label="first"))["selected"]["claude"]
    first_snapshot = manager._managed_auth_path("claude", first).read_bytes()
    system_auth.write_text(json.dumps(claude_auth("two", "two@example.com")), encoding="utf-8")
    await manager.capture_current("claude", label="second")

    with pytest.raises(ProviderAccountError, match="belongs to the saved account"):
        await manager.adopt("claude", first)
    assert manager._managed_auth_path("claude", first).read_bytes() == first_snapshot


@pytest.mark.asyncio
async def test_credential_writes_are_audited_and_the_previous_snapshot_is_kept(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    system_auth = home / ".claude" / ".credentials.json"
    system_auth.parent.mkdir(parents=True)
    identity = token_identity("one@example.com", "acct-1")
    manager = offline(ProviderAccountManager(tmp_path / "mux", EventBus(), home=home), identity)
    manager._status_identity = MethodType(no_status, manager)  # type: ignore[method-assign]
    manager.refresh = MethodType(fake_refresh, manager)  # type: ignore[method-assign]
    original = json.dumps(claude_auth("one", "one@example.com")).encode()
    system_auth.write_bytes(original)
    account_id = (await manager.capture_current("claude"))["selected"]["claude"]

    rotated = json.dumps(identityless_claude_auth("rotated")).encode()
    system_auth.write_bytes(rotated)
    await manager.reconcile_current(force_identity_probe=True)

    managed = manager._managed_auth_path("claude", account_id)
    assert managed.read_bytes() == rotated
    assert managed.with_name(managed.name + ".prev").read_bytes() == original
    actions = [entry["action"] for entry in manager.audit_entries()]
    assert "captured" in actions
    assert "managed_auth_written" in actions
    written = next(
        entry for entry in manager.audit_entries() if entry["action"] == "managed_auth_written"
    )
    assert written["matched_by"] == "verified_identity"
    assert written["account_id"] == account_id


@pytest.mark.asyncio
async def test_quota_samples_record_the_account_they_describe(tmp_path: Path) -> None:
    """A slot that changes hands must not silently re-attribute its history."""
    from swe_mux.operational_telemetry import OperationalTelemetryStore

    store = OperationalTelemetryStore(tmp_path / "mux.db")
    quota = {"session": {"used_percent": 40.0}, "weekly": {"used_percent": 10.0}, "status": "ready"}
    await store.record_quota_sample(
        provider="claude",
        account_id="slot",
        provider_account_uuid="acct-1",
        quota=quota,
        sampled_at=1000.0,
        account_active=True,
        auth_state="saved",
    )
    # The slot now holds a different account's credentials. Its lower usage must
    # not read as a quota reset against the previous owner's sample.
    result = await store.record_quota_sample(
        provider="claude",
        account_id="slot",
        provider_account_uuid="acct-2",
        quota={
            "session": {"used_percent": 2.0},
            "weekly": {"used_percent": 1.0},
            "status": "ready",
        },
        sampled_at=2000.0,
        account_active=True,
        auth_state="saved",
    )
    assert result["reset_events"] == []

    removed = await store.purge_account("claude", "slot", since=1500.0)
    assert removed["quota_samples"] == 1
    remaining = await store.snapshot(account_id="slot")
    store.close()
    assert removed["quota_sample_rollups"] == 0
    assert [row["provider_account_uuid"] for row in remaining["quota"]["samples"]] == ["acct-1"]


def test_v1_manifest_migration_drops_organization_scoped_claude_ids(tmp_path: Path) -> None:
    """v1 keyed Claude accounts on an organization UUID, which two logins can share."""
    data_dir = tmp_path / "mux"
    data_dir.mkdir()
    (data_dir / "provider-accounts.json").write_text(
        json.dumps(
            {
                "version": 1,
                "selected": {"claude": "a", "codex": "b"},
                "accounts": [
                    {
                        "id": "a",
                        "provider": "claude",
                        "label": "claude",
                        "email": "one@example.com",
                        "provider_account_id": "org-uuid",
                        "auth_digest": "deadbeef",
                    },
                    {
                        "id": "b",
                        "provider": "codex",
                        "label": "codex",
                        "provider_account_id": "chatgpt-account",
                        "auth_digest": "cafe",
                    },
                ],
                "quota": {"a": {"status": "ready"}},
            }
        ),
        encoding="utf-8",
    )
    manager = ProviderAccountManager(data_dir, EventBus(), home=tmp_path / "home")

    accounts = {account["id"]: account for account in manager.snapshot()["accounts"]}
    assert set(accounts) == {"a", "b"}
    assert accounts["a"]["provider_account_id"] is None
    assert accounts["a"]["identity_source"] == "file"
    assert accounts["b"]["provider_account_id"] == "chatgpt-account"
    assert accounts["b"]["identity_source"] == "token"


async def test_claude_identity_is_derived_from_the_token_not_the_machine(
    tmp_path: Path,
) -> None:
    manager = ProviderAccountManager(tmp_path, EventBus(), home=tmp_path / "home")
    seen: list[str] = []

    async def request(
        self: ProviderAccountManager,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        data: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        seen.append(url)
        assert headers and headers["Authorization"] == "Bearer secret"
        return 200, {
            "account": {"uuid": "account-uuid", "email": "person@example.com"},
            "organization": {"uuid": "org-uuid", "name": "Person"},
        }

    manager._json_request = MethodType(request, manager)  # type: ignore[method-assign]
    identity, rotated = await manager._verify_token_identity(
        "claude", {"claudeAiOauth": {"accessToken": "secret"}}
    )

    assert rotated is None
    assert identity == {
        "email": "person@example.com",
        # The account UUID, not the organization UUID: two logins can share an org.
        "provider_account_id": "account-uuid",
        "organization": "Person",
        "source": "token",
    }
    assert seen == ["https://api.anthropic.com/api/oauth/profile"]


def test_provider_account_routes_are_registered(tmp_path: Path) -> None:
    app = create_app(Config(data_dir=tmp_path))
    routes = {(route.method, route.resource.canonical) for route in app.router.routes()}

    assert ("GET", "/api/provider-accounts") in routes
    assert ("POST", "/api/provider-accounts/{provider}/capture") in routes
    assert ("POST", "/api/provider-accounts/{provider}/login") in routes
    assert ("POST", "/api/provider-accounts/{provider}/{account_id}/select") in routes
    assert ("DELETE", "/api/provider-accounts/{provider}/{account_id}") in routes


def test_login_dismiss_is_not_reachable_as_an_account_named_login(tmp_path: Path) -> None:
    """Three segments, so the two-segment account routes cannot claim it.

    `DELETE /api/provider-accounts/{provider}/{account_id}` would happily read
    "login" as an account id, which is why dismissal is not spelled that way.
    """
    app = create_app(Config(data_dir=tmp_path))
    routes = {(route.method, route.resource.canonical) for route in app.router.routes()}

    assert ("POST", "/api/provider-accounts/{provider}/login/dismiss") in routes


def _login_manager(
    tmp_path: Path, run: Callable[..., Any]
) -> tuple[ProviderAccountManager, Path]:
    """A manager whose provider CLI is `run`, with everything else off the network."""
    home = tmp_path / "home"
    system_auth = home / ".claude" / ".credentials.json"
    system_auth.parent.mkdir(parents=True)
    manager = offline(ProviderAccountManager(tmp_path / "mux", EventBus(), home=home))
    manager._status_identity = MethodType(no_status, manager)  # type: ignore[method-assign]
    manager.refresh = MethodType(fake_refresh, manager)  # type: ignore[method-assign]
    manager._run_command = MethodType(run, manager)  # type: ignore[method-assign]
    return manager, system_auth


@pytest.mark.asyncio
async def test_sign_in_returns_at_once_and_reports_its_own_progress(
    tmp_path: Path,
) -> None:
    """The request that starts a login is not the request that learns how it went.

    A provider CLI can hold the daemon for the full `LOGIN_TIMEOUT_SECONDS` while a
    human finishes an OAuth flow in a browser. While that was one blocked HTTP
    request, whoever asked owned the only copy of the outcome: closing the panel,
    reloading, or asking from a second device lost it entirely.
    """
    release = asyncio.Event()

    async def run(self: ProviderAccountManager, provider: str, args: list[str], **kw: Any) -> str:
        await release.wait()
        return ""

    manager, system_auth = _login_manager(tmp_path, run)
    try:
        started = await manager.start_login("claude")

        # Returned while the CLI is still running, and says so.
        assert started["login"]["claude"]["state"] == "running"
        assert started["login"]["codex"] is None
        assert not started["accounts"]
        # Any other reader of the same daemon sees the same one.
        assert manager.snapshot()["login"]["claude"]["state"] == "running"

        system_auth.write_text(
            json.dumps(claude_auth("one", "one@example.com")), encoding="utf-8"
        )
        release.set()
        await until(
            lambda: manager.snapshot()["login"]["claude"]["state"] == "succeeded",
            what="login reports success",
        )

        finished = manager.snapshot()
        assert finished["login"]["claude"]["label"] == "one@example.com"
        assert finished["login"]["claude"]["account_id"] == finished["selected"]["claude"]
        assert finished["login"]["claude"]["error"] is None
        assert len(finished["accounts"]) == 1
    finally:
        await manager.stop()


@pytest.mark.asyncio
async def test_a_failed_sign_in_keeps_its_reason_and_is_never_retried(
    tmp_path: Path,
) -> None:
    """The record is the error's only home, and a relaunched browser is not a retry.

    Logins run under the task supervisor, whose ordinary response to a raising
    coroutine is to restart it. Restarting *this* one would reopen a login the
    operator just cancelled, so the failure is recorded rather than raised.
    """
    attempts = 0

    async def run(self: ProviderAccountManager, provider: str, args: list[str], **kw: Any) -> str:
        nonlocal attempts
        attempts += 1
        raise ProviderAccountError("claude command failed: not logged in")

    manager, _ = _login_manager(tmp_path, run)
    try:
        await manager.start_login("claude")
        await until(
            lambda: manager.snapshot()["login"]["claude"]["state"] == "failed",
            what="login reports failure",
        )

        failed = manager.snapshot()["login"]["claude"]
        assert failed["error"] == "claude command failed: not logged in"
        assert failed["account_id"] is None
        # A supervisor restart would show up here as a second run.
        await asyncio.sleep(0.05)
        assert attempts == 1
        assert manager.snapshot()["login"]["claude"]["state"] == "failed"
    finally:
        await manager.stop()


@pytest.mark.asyncio
async def test_a_second_sign_in_for_one_provider_is_refused_while_the_first_runs(
    tmp_path: Path,
) -> None:
    release = asyncio.Event()

    async def run(self: ProviderAccountManager, provider: str, args: list[str], **kw: Any) -> str:
        await release.wait()
        return ""

    manager, system_auth = _login_manager(tmp_path, run)
    try:
        await manager.start_login("claude")
        with pytest.raises(ProviderAccountConflict):
            await manager.start_login("claude")
        # The other provider is untouched: one login per provider, not per daemon.
        assert (await manager.start_login("codex"))["login"]["codex"]["state"] == "running"
    finally:
        release.set()
        await manager.stop()


@pytest.mark.asyncio
async def test_dismissing_a_running_sign_in_reaps_it(tmp_path: Path) -> None:
    """Cancel and clear are the same gesture, so they are the same endpoint.

    Cancelling matters because a misclick otherwise books the provider for five
    minutes: `start_login` refuses a second run while one is live.
    """
    started = asyncio.Event()

    async def run(self: ProviderAccountManager, provider: str, args: list[str], **kw: Any) -> str:
        started.set()
        await asyncio.Event().wait()
        return ""

    manager, _ = _login_manager(tmp_path, run)
    try:
        await manager.start_login("claude")
        await started.wait()

        cleared = await manager.dismiss_login("claude")

        assert cleared["login"]["claude"] is None
        # And the slot is free again rather than held by a task nobody is watching.
        assert (await manager.start_login("claude"))["login"]["claude"]["state"] == "running"
    finally:
        await manager.stop()


@pytest.mark.asyncio
async def test_a_finished_sign_in_lingers_only_long_enough_to_be_seen(
    tmp_path: Path,
) -> None:
    """Success expires; failure does not.

    The account appearing in the list is the real confirmation of a success, so its
    banner only has to outlast the round trip that shows it. A failure carries the
    only copy of the reason and stays until it is dismissed.
    """

    async def run(self: ProviderAccountManager, provider: str, args: list[str], **kw: Any) -> str:
        return ""

    manager, system_auth = _login_manager(tmp_path, run)
    try:
        system_auth.write_text(
            json.dumps(claude_auth("one", "one@example.com")), encoding="utf-8"
        )
        await manager.start_login("claude")
        await until(
            lambda: manager.snapshot()["login"]["claude"] is not None
            and manager.snapshot()["login"]["claude"]["state"] == "succeeded",
            what="login reports success",
        )

        manager._login["claude"]["finished_at"] = (
            time.time() - LOGIN_SUCCESS_LINGER_SECONDS - 1
        )
        assert manager.snapshot()["login"]["claude"] is None

        # The same age does nothing to a failure.
        manager._login["claude"]["state"] = "failed"
        manager._login["claude"]["error"] = "claude login timed out"
        assert manager.snapshot()["login"]["claude"]["error"] == "claude login timed out"
    finally:
        await manager.stop()


@pytest.mark.asyncio
async def test_sign_in_validates_its_replacement_target_before_starting_a_browser(
    tmp_path: Path,
) -> None:
    """A bad `replace_id` is a rejected request, not a login to sit through first."""
    ran = False

    async def run(self: ProviderAccountManager, provider: str, args: list[str], **kw: Any) -> str:
        nonlocal ran
        ran = True
        return ""

    manager, _ = _login_manager(tmp_path, run)
    try:
        with pytest.raises(ProviderAccountError, match="not found"):
            await manager.start_login("claude", replace_id="no-such-account")
        assert not ran
        assert manager.snapshot()["login"]["claude"] is None
    finally:
        await manager.stop()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows npm .cmd shim resolution")
def test_account_commands_resolve_npm_batch_shims(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = ProviderAccountManager(
        tmp_path, EventBus(), executables={"codex": "codex.exe"}
    )
    monkeypatch.setattr(
        "swe_mux.shim_paths.shutil.which",
        lambda command, path=None: r"C:\npm\codex.cmd" if command == "codex" else None,
    )
    monkeypatch.setenv("COMSPEC", r"C:\Windows\System32\cmd.exe")

    assert manager._spawn_command("codex", ["login"]) == [
        r"C:\Windows\System32\cmd.exe",
        "/d",
        "/c",
        r"C:\npm\codex.cmd",
        "login",
    ]


def _live(backend: str, **stamp: Any) -> SimpleNamespace:
    """One live session record carrying whatever spawn stamp the test is about."""
    fields: dict[str, Any] = {
        "backend": backend,
        "state": "working",
        "spawn_provider": None,
        "spawn_provider_account_id": None,
        "spawn_provider_account_uuid": None,
    }
    fields.update(stamp)
    return SimpleNamespace(record=SimpleNamespace(**fields))


@pytest.mark.asyncio
async def test_spawn_attribution_names_the_account_a_new_session_would_use(
    tmp_path: Path,
) -> None:
    """Read at spawn because that is the only moment it is knowable.

    A provider CLI reads its credential file when the process starts, so nothing
    later can say which account a session already running is on.
    """
    home = tmp_path / "home"
    system_auth = home / ".claude" / ".credentials.json"
    system_auth.parent.mkdir(parents=True)
    manager = offline(ProviderAccountManager(tmp_path / "mux", EventBus(), home=home))
    manager._status_identity = MethodType(no_status, manager)  # type: ignore[method-assign]
    manager.refresh = MethodType(fake_refresh, manager)  # type: ignore[method-assign]

    # Signed out: nothing to stamp, and a record with no stamp is honest about it.
    manager.snapshot()
    assert manager.spawn_attribution("claude") is None
    # Never a harness without a managed provider, whatever else is going on.
    assert manager.spawn_attribution("shell") is None
    assert manager.spawn_attribution("opencode") is None

    system_auth.write_text(json.dumps(claude_auth("one", "one@example.com")), encoding="utf-8")
    saved = (await manager.capture_current("claude", label="first"))["selected"]["claude"]
    stamp = manager.spawn_attribution("claude")
    assert stamp is not None
    assert stamp["provider"] == "claude"
    assert stamp["account_id"] == saved

    # An external login is a real state a fresh install sits in, and its sessions
    # still have to be counted somewhere: the provider is stamped without a slot.
    await manager.remove("claude", saved)
    manager.snapshot()
    external = manager.spawn_attribution("claude")
    assert external is not None
    assert external["provider"] == "claude"
    assert external["account_id"] is None


@pytest.mark.asyncio
async def test_session_counts_group_live_sessions_by_the_account_they_started_on(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    system_auth = home / ".claude" / ".credentials.json"
    system_auth.parent.mkdir(parents=True)
    manager = offline(ProviderAccountManager(tmp_path / "mux", EventBus(), home=home))
    manager._status_identity = MethodType(no_status, manager)  # type: ignore[method-assign]
    manager.refresh = MethodType(fake_refresh, manager)  # type: ignore[method-assign]
    system_auth.write_text(json.dumps(claude_auth("one", "one@example.com")), encoding="utf-8")
    first = (await manager.capture_current("claude", label="first"))["selected"]["claude"]
    system_auth.write_text(json.dumps(claude_auth("two", "two@example.com")), encoding="utf-8")
    second = (await manager.capture_current("claude", label="second"))["selected"]["claude"]

    manager.sessions = SimpleNamespace(
        sessions={
            "a": _live("claude", spawn_provider="claude", spawn_provider_account_id=first),
            "b": _live("claude", spawn_provider="claude", spawn_provider_account_id=first),
            "c": _live("claude", spawn_provider="claude", spawn_provider_account_id=second),
            # Started while the live login was one mux had not saved.
            "d": _live("claude", spawn_provider="claude"),
            # Adopted from a daemon predating the stamp, or started signed out.
            "e": _live("claude"),
            # An ended session is not still spending anything.
            "f": SimpleNamespace(
                record=SimpleNamespace(
                    backend="claude",
                    state="exited",
                    spawn_provider="claude",
                    spawn_provider_account_id=first,
                    spawn_provider_account_uuid=None,
                )
            ),
            # A harness with no managed provider never lands in these buckets.
            "g": _live("shell", spawn_provider="claude", spawn_provider_account_id=first),
        }
    )

    counts = manager.session_counts()
    assert counts["by_account"] == {first: 2, second: 1}
    assert counts["unsaved"] == {"claude": 1}
    assert counts["unattributed"] == {"claude": 1}
    # The same numbers reach every client on the ordinary payload rather than being
    # joined to the session list in a browser.
    assert manager.snapshot()["sessions"] == counts


@pytest.mark.asyncio
async def test_session_counts_follow_the_verified_account_not_the_slot(
    tmp_path: Path,
) -> None:
    """A slot that changed hands must not inherit its predecessor's sessions.

    The same rule the durable quota samples follow: identity is what survives a
    slot being renamed, removed, or re-authenticated into a different account.
    """
    home = tmp_path / "home"
    system_auth = home / ".claude" / ".credentials.json"
    system_auth.parent.mkdir(parents=True)
    manager = offline(ProviderAccountManager(tmp_path / "mux", EventBus(), home=home))
    manager._status_identity = MethodType(no_status, manager)  # type: ignore[method-assign]
    manager.refresh = MethodType(fake_refresh, manager)  # type: ignore[method-assign]
    system_auth.write_text(json.dumps(claude_auth("one", "one@example.com")), encoding="utf-8")
    slot = (await manager.capture_current("claude", label="first"))["selected"]["claude"]
    account = next(entry for entry in manager._accounts() if entry["id"] == slot)
    account["provider_account_id"] = "uuid-one"
    manager._write()

    manager.sessions = SimpleNamespace(
        sessions={
            # Started on this account and named by identity, so it counts even
            # though the slot it was filed under is gone.
            "a": _live(
                "claude",
                spawn_provider="claude",
                spawn_provider_account_id="a-slot-that-is-gone",
                spawn_provider_account_uuid="uuid-one",
            ),
            # Started on the account this slot used to hold. It is not on the one
            # the slot holds now, so it is not this row's session.
            "b": _live(
                "claude",
                spawn_provider="claude",
                spawn_provider_account_id=slot,
                spawn_provider_account_uuid="uuid-two",
            ),
        }
    )

    counts = manager.session_counts()
    assert counts["by_account"] == {slot: 1}
    assert counts["unsaved"] == {"claude": 1}


def _alias_manager(tmp_path: Path) -> tuple[ProviderAccountManager, Path]:
    home = tmp_path / "home"
    system_auth = home / ".claude" / ".credentials.json"
    system_auth.parent.mkdir(parents=True)
    manager = offline(ProviderAccountManager(tmp_path / "mux", EventBus(), home=home))
    manager._status_identity = MethodType(no_status, manager)  # type: ignore[method-assign]
    manager.refresh = MethodType(fake_refresh, manager)  # type: ignore[method-assign]
    return manager, system_auth


async def _saved(manager: ProviderAccountManager, system_auth: Path, token: str, email: str) -> str:
    system_auth.write_text(json.dumps(claude_auth(token, email)), encoding="utf-8")
    return str((await manager.capture_current("claude"))["selected"]["claude"])


def _account(snapshot: dict[str, Any], account_id: str) -> dict[str, Any]:
    return next(item for item in snapshot["accounts"] if item["id"] == account_id)


@pytest.mark.asyncio
async def test_an_alias_names_the_account_and_clearing_it_falls_back_to_the_email(
    tmp_path: Path,
) -> None:
    manager, system_auth = _alias_manager(tmp_path)
    account_id = await _saved(manager, system_auth, "one", "one@example.com")
    saved = _account(manager.snapshot(), account_id)
    assert (saved["label"], saved["alias"]) == ("one@example.com", None)

    snapshot = await manager.rename("claude", account_id, "  Personal \n Max  ")
    renamed = _account(snapshot, account_id)
    assert renamed["alias"] == "Personal Max", "whitespace and control characters collapse"
    assert renamed["label"] == "Personal Max"
    assert renamed["email"] == "one@example.com", "the identity is untouched"

    cleared = _account(await manager.rename("claude", account_id, ""), account_id)
    assert (cleared["alias"], cleared["label"]) == (None, "one@example.com")
    # Typing the email back is asking for the default, not pinning the name to it.
    retyped = _account(await manager.rename("claude", account_id, "one@example.com"), account_id)
    assert retyped["alias"] is None

    # It survives a restart, from the manifest alone.
    await manager.rename("claude", account_id, "Personal")
    restarted = ProviderAccountManager(tmp_path / "mux", EventBus(), home=tmp_path / "home")
    assert _account(restarted.snapshot(), account_id)["label"] == "Personal"


@pytest.mark.asyncio
async def test_without_an_alias_the_name_follows_the_identity(tmp_path: Path) -> None:
    manager, system_auth = _alias_manager(tmp_path)
    account_id = await _saved(manager, system_auth, "one", "old@example.com")
    system_auth.write_text(json.dumps(claude_auth("two", "new@example.com")), encoding="utf-8")
    snapshot = await manager.capture_current("claude", replace_id=account_id)
    assert _account(snapshot, account_id)["label"] == "new@example.com"

    await manager.rename("claude", account_id, "Work")
    system_auth.write_text(json.dumps(claude_auth("three", "newer@example.com")), encoding="utf-8")
    snapshot = await manager.capture_current("claude", replace_id=account_id)
    assert _account(snapshot, account_id)["label"] == "Work", "a chosen name is kept"


@pytest.mark.asyncio
async def test_an_alias_cannot_repeat_another_accounts_name_or_run_long(tmp_path: Path) -> None:
    manager, system_auth = _alias_manager(tmp_path)
    first = await _saved(manager, system_auth, "one", "one@example.com")
    second = await _saved(manager, system_auth, "two", "two@example.com")
    await manager.rename("claude", first, "Personal")

    with pytest.raises(ProviderAccountConflict, match="already called 'Personal'"):
        await manager.rename("claude", second, "personal")
    # Nor the email another account goes by when it has no alias.
    await manager.rename("claude", first, "")
    with pytest.raises(ProviderAccountConflict, match="one@example.com"):
        await manager.rename("claude", second, "ONE@example.com")
    with pytest.raises(ProviderAccountError, match="at most 64"):
        await manager.rename("claude", second, "x" * 65)
    # The same account may keep its own name, in any case.
    assert _account(await manager.rename("claude", first, "PERSONAL"), first)["label"] == "PERSONAL"


def test_a_manifest_from_before_aliases_keeps_names_people_chose(tmp_path: Path) -> None:
    data_dir = tmp_path / "mux"
    data_dir.mkdir()
    base = {"provider": "claude", "created_at": 1.0, "updated_at": 1.0}
    (data_dir / "provider-accounts.json").write_text(
        json.dumps(
            {
                "version": 2,
                "selected": {"claude": None, "codex": None},
                "accounts": [
                    base | {"id": "chosen", "label": "Work", "email": "w@example.com"},
                    base | {"id": "default", "label": "d@example.com", "email": "d@example.com"},
                    base | {"id": "bare", "label": "Claude account", "email": None},
                ],
                "quota": {},
                "identities": {},
            }
        ),
        encoding="utf-8",
    )
    manager = ProviderAccountManager(data_dir, EventBus(), home=tmp_path / "home")
    aliases = {item["id"]: item["alias"] for item in manager.snapshot()["accounts"]}
    assert aliases == {"chosen": "Work", "default": None, "bare": None}


@pytest.mark.asyncio
async def test_rename_route_takes_alias_and_the_older_label_field(tmp_path: Path) -> None:
    from aiohttp import web

    from swe_mux import app_keys as keys
    from swe_mux.routes.usage import patch_provider_account

    manager, system_auth = _alias_manager(tmp_path)
    account_id = await _saved(manager, system_auth, "one", "one@example.com")
    app = web.Application()
    app[keys.PROVIDER_ACCOUNTS] = manager
    app[keys.TELEMETRY] = SimpleNamespace(  # type: ignore[assignment]
        latest_quota_by_account=lambda: _resolved({}),
        reset_summary=lambda: _resolved(None),
    )

    async def patch(body: object) -> dict[str, Any]:
        async def read() -> object:
            return body

        request = SimpleNamespace(
            app=app,
            json=read,
            match_info={"provider": "claude", "account_id": account_id},
        )
        response = await patch_provider_account(request)  # type: ignore[arg-type]
        return _account(json.loads(response.body), account_id)  # type: ignore[arg-type]

    assert (await patch({"alias": "Personal"}))["label"] == "Personal"
    assert (await patch({"label": "Legacy client"}))["label"] == "Legacy client"
    assert (await patch({"alias": None}))["label"] == "one@example.com"
    with pytest.raises(ValueError, match="string or null"):
        await patch({"alias": 7})


async def _resolved(value: Any) -> Any:
    return value


class _RecordingTelemetry:
    """The durable store's two calls this module makes when an account goes away."""

    def __init__(self) -> None:
        self.purged: list[tuple[str, str, float | None]] = []

    async def purge_account(
        self, provider: str, account_id: str, *, since: float | None = None
    ) -> dict[str, int]:
        self.purged.append((provider, account_id, since))
        return {"quota_samples": 3}


def _polling(manager: ProviderAccountManager) -> list[str]:
    """Swap the provider round trip for a record of which accounts were polled."""
    polled: list[str] = []

    async def record_poll(self: ProviderAccountManager, account: dict[str, Any]) -> None:
        polled.append(str(account["id"]))

    manager.refresh = ProviderAccountManager.refresh.__get__(manager)  # type: ignore[method-assign]
    manager._refresh_one = MethodType(record_poll, manager)  # type: ignore[method-assign]
    return polled


@pytest.mark.asyncio
async def test_an_inactive_account_keeps_everything_and_is_left_alone(tmp_path: Path) -> None:
    """Setting an account aside is not a smaller removal: nothing it has is deleted."""
    manager, system_auth = _alias_manager(tmp_path)
    first = await _saved(manager, system_auth, "one", "one@example.com")
    second = await _saved(manager, system_auth, "two", "two@example.com")
    await manager.rename("claude", first, "Personal")
    snapshot_file = manager._managed_auth_path("claude", first)
    credential = snapshot_file.read_bytes()

    snapshot = await manager.set_inactive("claude", first, True)

    account = _account(snapshot, first)
    assert account["inactive"] is True
    assert account["inactive_at"] is not None
    assert account["label"] == "Personal"
    assert _account(snapshot, second)["inactive"] is False
    assert snapshot["selected"]["claude"] == second
    assert snapshot_file.read_bytes() == credential
    assert manager.audit_entries()[-1]["action"] == "set_inactive"

    # Nothing reaches the provider with its credential: not the poll of everything,
    # and not a whole-install identity check.
    polled = _polling(manager)
    verified: list[str] = []

    async def record_verify(
        self: ProviderAccountManager, account: dict[str, Any], *, force: bool = False
    ) -> None:
        verified.append(str(account["id"]))

    manager._verify_account_identity = MethodType(record_verify, manager)  # type: ignore[method-assign]
    await manager.refresh()
    await manager.verify_identities()
    assert polled == [second]
    assert verified == [second]

    # Restoring it reads its quota once, because what it holds is as old as the day
    # it was set aside.
    polled.clear()
    restored = await manager.set_inactive("claude", first, False)
    assert _account(restored, first)["inactive"] is False
    assert _account(restored, first)["inactive_at"] is None
    assert polled == [first]
    assert manager.audit_entries()[-1]["action"] == "reactivated"

    # And it survives a restart of the daemon, like every other fact about a slot.
    await manager.set_inactive("claude", first, True)
    reloaded = offline(ProviderAccountManager(tmp_path / "mux", EventBus(), home=tmp_path / "home"))
    assert _account(reloaded.snapshot(), first)["inactive"] is True


@pytest.mark.asyncio
async def test_the_live_login_cannot_be_set_inactive(tmp_path: Path) -> None:
    manager, system_auth = _alias_manager(tmp_path)
    await _saved(manager, system_auth, "one", "one@example.com")
    live = await _saved(manager, system_auth, "two", "two@example.com")

    with pytest.raises(ProviderAccountConflict, match="live login"):
        await manager.set_inactive("claude", live, True)
    assert _account(manager.snapshot(), live)["inactive"] is False


@pytest.mark.asyncio
async def test_an_inactive_account_that_becomes_the_live_login_is_restored(
    tmp_path: Path,
) -> None:
    """Selected and inactive is not a state, however the account came to be live."""
    manager, system_auth = _alias_manager(tmp_path)
    first = await _saved(manager, system_auth, "one", "one@example.com")
    second = await _saved(manager, system_auth, "two", "two@example.com")

    # A switch to it.
    await manager.set_inactive("claude", first, True)
    switched = await manager.select("claude", first)
    assert switched["selected"]["claude"] == first
    assert _account(switched, first)["inactive"] is False

    # A login made outside mux: the credential file simply holds that account again.
    await manager.set_inactive("claude", second, True)
    system_auth.write_text(json.dumps(claude_auth("two", "two@example.com")), encoding="utf-8")
    reconciled = manager.snapshot()
    assert reconciled["selected"]["claude"] == second
    assert _account(reconciled, second)["inactive"] is False
    assert manager.audit_entries()[-1]["action"] == "reactivated"
    assert manager.audit_entries()[-1]["detail"] == "became the live login"


@pytest.mark.asyncio
async def test_an_inactive_duplicate_never_becomes_the_polled_primary(tmp_path: Path) -> None:
    """The older slot is the primary unless it has been set aside.

    An inactive primary would leave the account with no readings at all: it is not
    polled, and its in-use duplicate would sit suspended behind it.
    """
    manager, system_auth = _alias_manager(tmp_path)
    older = await _saved(manager, system_auth, "one", "one@example.com")
    await _saved(manager, system_auth, "two", "two@example.com")
    newer = await _saved(manager, system_auth, "three", "three@example.com")
    live = await _saved(manager, system_auth, "four", "four@example.com")

    def identity(auth: dict[str, Any]) -> dict[str, Any]:
        token = auth["claudeAiOauth"]["accessToken"]
        shared = token in {"one", "three"}
        return token_identity(f"{token}@example.com", "acct-shared" if shared else f"acct-{token}")

    offline(manager, identity)
    await manager.verify_identities()
    assert manager.snapshot()["selected"]["claude"] == live
    assert _account(manager.snapshot(), newer)["conflict"]["primary_id"] == older

    await manager.set_inactive("claude", older, True)
    conflict = _account(manager.snapshot(), newer)["conflict"]
    assert conflict["primary_id"] == newer
    assert conflict["is_primary"] is True


@pytest.mark.asyncio
async def test_removing_an_account_keeps_its_quota_history_and_its_name(tmp_path: Path) -> None:
    """Removal forgets the login. The readings it left are not the login."""
    manager, system_auth = _alias_manager(tmp_path)
    telemetry = _RecordingTelemetry()
    manager.telemetry = telemetry
    first = await _saved(manager, system_auth, "one", "one@example.com")
    await _saved(manager, system_auth, "two", "two@example.com")
    await manager.rename("claude", first, "Personal")
    account_dir = manager._managed_auth_path("claude", first).parent
    assert account_dir.is_dir()

    snapshot = await manager.remove("claude", first)

    assert telemetry.purged == []
    assert not account_dir.exists()
    assert all(item["id"] != first for item in snapshot["accounts"])
    removed = snapshot["removed_accounts"]
    assert [(item["id"], item["label"], item["email"]) for item in removed] == [
        (first, "Personal", "one@example.com")
    ]
    assert removed[0]["removed_at"] is not None
    # Nothing a credential could be rebuilt from is kept beside the name.
    assert set(removed[0]) == {
        "id", "provider", "label", "email", "organization", "provider_account_id", "removed_at"
    }

    # Deleting that history is its own act, and it takes the name with it.
    purged = await manager.purge_telemetry("claude", first)
    assert telemetry.purged == [("claude", first, None)]
    assert purged["removed_accounts"] == []
    with pytest.raises(ProviderAccountError, match="not found"):
        await manager.purge_telemetry("claude", first)


@pytest.mark.asyncio
async def test_removal_purges_only_when_asked_or_when_the_readings_are_mirrored(
    tmp_path: Path,
) -> None:
    manager, system_auth = _alias_manager(tmp_path)
    telemetry = _RecordingTelemetry()
    manager.telemetry = telemetry
    asked = await _saved(manager, system_auth, "one", "one@example.com")
    original = await _saved(manager, system_auth, "two", "two@example.com")
    duplicate = await _saved(manager, system_auth, "three", "three@example.com")
    await _saved(manager, system_auth, "four", "four@example.com")

    snapshot = await manager.remove("claude", asked, purge_telemetry=True)
    assert telemetry.purged == [("claude", asked, None)]
    assert snapshot["removed_accounts"] == []

    # Two slots, one provider account: the newer one's readings are the older one's,
    # filed a second time, and are not history worth keeping under a second name.
    def identity(auth: dict[str, Any]) -> dict[str, Any]:
        token = auth["claudeAiOauth"]["accessToken"]
        shared = token in {"two", "three"}
        return token_identity(f"{token}@example.com", "acct-shared" if shared else f"acct-{token}")

    offline(manager, identity)
    await manager.verify_identities()
    assert _account(manager.snapshot(), duplicate)["conflict"]["primary_id"] == original

    snapshot = await manager.remove("claude", duplicate)
    assert telemetry.purged[-1] == ("claude", duplicate, None)
    assert snapshot["removed_accounts"] == []

    # The primary is a real account and keeps what it recorded.
    snapshot = await manager.remove("claude", original)
    assert len(telemetry.purged) == 2
    assert [item["id"] for item in snapshot["removed_accounts"]] == [original]


@pytest.mark.asyncio
async def test_a_removed_account_returns_under_the_slot_its_history_is_filed_under(
    tmp_path: Path,
) -> None:
    """Signing back in to a removed account continues its history rather than forking it."""
    home = tmp_path / "home"
    system_auth = home / ".claude" / ".credentials.json"
    system_auth.parent.mkdir(parents=True)

    def identity(auth: dict[str, Any]) -> dict[str, Any]:
        token = auth["claudeAiOauth"]["accessToken"]
        return token_identity(f"{token.split('-')[0]}@example.com", f"acct-{token.split('-')[0]}")

    manager = offline(ProviderAccountManager(tmp_path / "mux", EventBus(), home=home), identity)
    manager._status_identity = MethodType(no_status, manager)  # type: ignore[method-assign]
    manager.refresh = MethodType(fake_refresh, manager)  # type: ignore[method-assign]
    manager.telemetry = _RecordingTelemetry()
    first = await _saved(manager, system_auth, "one", "one@example.com")
    await _saved(manager, system_auth, "two", "two@example.com")
    await manager.remove("claude", first)

    # A different credential for the same verified account, months later.
    returned = await _saved(manager, system_auth, "one-again", "one@example.com")
    assert returned == first
    assert manager.snapshot()["removed_accounts"] == []

    # A credential nobody could verify is a new slot: a weaker reading may name the
    # wrong owner, and reuse would hand it that owner's history.
    await manager.remove("claude", first)
    offline(manager, None)
    unverified = await _saved(manager, system_auth, "one-unverified", "one@example.com")
    assert unverified != first
    assert [item["id"] for item in manager.snapshot()["removed_accounts"]] == [first]


@pytest.mark.asyncio
async def test_inactive_route_leaves_the_name_alone_and_delete_can_purge(tmp_path: Path) -> None:
    from aiohttp import web

    from swe_mux import app_keys as keys
    from swe_mux.routes.usage import patch_provider_account, remove_provider_account

    manager, system_auth = _alias_manager(tmp_path)
    telemetry = _RecordingTelemetry()
    manager.telemetry = telemetry
    account_id = await _saved(manager, system_auth, "one", "one@example.com")
    await _saved(manager, system_auth, "two", "two@example.com")
    app = web.Application()
    app[keys.PROVIDER_ACCOUNTS] = manager
    app[keys.TELEMETRY] = SimpleNamespace(  # type: ignore[assignment]
        latest_quota_by_account=lambda: _resolved({}),
        reset_summary=lambda: _resolved(None),
    )

    def request(body: object = None, query: dict[str, str] | None = None) -> Any:
        async def read() -> object:
            return body

        return SimpleNamespace(
            app=app,
            json=read,
            query=query or {},
            match_info={"provider": "claude", "account_id": account_id},
        )

    async def patch(body: object) -> dict[str, Any]:
        response = await patch_provider_account(request(body))
        return _account(json.loads(response.body), account_id)  # type: ignore[arg-type]

    assert (await patch({"alias": "Personal"}))["label"] == "Personal"
    # Only `inactive`: an absent alias here must not read as "clear the name".
    set_aside = await patch({"inactive": True})
    assert (set_aside["inactive"], set_aside["label"]) == (True, "Personal")
    both = await patch({"inactive": False, "alias": "Renamed"})
    assert (both["inactive"], both["label"]) == (False, "Renamed")
    with pytest.raises(ValueError, match="true or false"):
        await patch({"inactive": "yes"})

    response = await remove_provider_account(request(query={"purge_telemetry": "1"}))
    assert telemetry.purged == [("claude", account_id, None)]
    assert json.loads(response.body)["removed_accounts"] == []  # type: ignore[arg-type]
