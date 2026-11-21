"""The pure half of agy's quota reading: its stored login, its client identity, and
the quota answer, each against the shapes measured from agy 1.5.14 on 2026-11-21."""

from __future__ import annotations

import base64
import json
from datetime import UTC, datetime
from typing import Any

import pytest

from swe_mux import agy_quota

#: `retrieveUserQuotaSummary` as Google answered agy's own request (2026-11-21),
#: descriptions trimmed. It carries no identity.
MEASURED_SUMMARY: dict[str, Any] = {
    "groups": [
        {
            "buckets": [
                {
                    "bucketId": "gemini-weekly",
                    "displayName": "Weekly Limit Remaining",
                    "window": "weekly",
                    "resetTime": "2026-11-28T15:04:03Z",
                    "remainingFraction": 0.9413674,
                },
                {
                    "bucketId": "gemini-5h",
                    "displayName": "Five Hour Limit Remaining",
                    "window": "5h",
                    "resetTime": "2026-11-21T20:04:03Z",
                    "remainingFraction": 0.81478584,
                },
            ],
            "displayName": "Gemini Models",
        },
        {
            "buckets": [
                {
                    "bucketId": "3p-weekly",
                    "window": "weekly",
                    "resetTime": "2026-11-28T16:56:15Z",
                    "remainingFraction": 1,
                },
                {
                    "bucketId": "3p-5h",
                    "window": "5h",
                    "resetTime": "2026-11-21T21:56:15Z",
                    "remainingFraction": 1,
                },
            ],
            "displayName": "Claude and GPT models",
        },
        {
            "buckets": [
                {
                    "bucketId": "gemini-argon-wtu-weekly",
                    "window": "weekly",
                    "resetTime": "2026-11-28T16:56:15Z",
                    "remainingFraction": 1,
                }
            ],
            "displayName": "Gemini 4 Argon",
        },
    ],
}


def stored_login(**overrides: Any) -> bytes:
    value: dict[str, Any] = {
        "token": {
            "access_token": "ya29.not-a-real-token",
            "token_type": "Bearer",
            "refresh_token": "1//not-a-real-refresh-token",
            # Go's RFC 3339 with nanoseconds and a local offset, as agy writes it.
            "expiry": "2026-11-21T11:13:21.5728521-08:00",
            "expires_in": 3599,
        },
        "auth_method": "consumer",
        "id_token_email": "person@example.com",
    }
    value.update(overrides)
    return json.dumps(value).encode()


def test_the_stored_login_is_read_for_what_mux_needs_and_nothing_else() -> None:
    credential = agy_quota.parse_credential(stored_login())

    assert credential.access_token == "ya29.not-a-real-token"
    assert credential.email == "person@example.com"
    assert credential.auth_method == "consumer"
    assert credential.expires_at == datetime(2026, 11, 21, 19, 13, 21, 572852, UTC).timestamp()
    # The token never reaches a repr, so it cannot reach a log line by accident.
    assert "ya29" not in repr(credential)


def test_a_login_stored_as_utf16_is_still_read() -> None:
    blob = stored_login().decode().encode("utf-16-le")

    assert agy_quota.parse_credential(blob).email == "person@example.com"


@pytest.mark.parametrize(
    ("blob", "reason"),
    [
        (b"\xff\xfe\xfa", "not text"),
        (b"refresh=1", "not JSON"),
        (b"[]", "not a JSON object"),
        (stored_login(token={"refresh_token": "x"}), "no access token"),
    ],
)
def test_an_unusable_login_says_what_is_wrong_without_quoting_it(blob: bytes, reason: str) -> None:
    with pytest.raises(ValueError, match=reason) as raised:
        agy_quota.parse_credential(blob)

    assert "refresh" not in str(raised.value)


def test_expiry_is_judged_with_a_margin_and_an_unknown_expiry_never_expires() -> None:
    credential = agy_quota.parse_credential(stored_login())
    assert credential.expires_at is not None

    assert not credential.expired(credential.expires_at - agy_quota.EXPIRY_MARGIN_SECONDS - 1)
    assert credential.expired(credential.expires_at - agy_quota.EXPIRY_MARGIN_SECONDS + 1)
    undated = agy_quota.parse_credential(stored_login(token={"access_token": "t"}))
    assert not undated.expired(4_000_000_000)


def test_the_client_identity_is_the_one_the_server_answers_in_full() -> None:
    agent = agy_quota.user_agent("1.5.14", "consumer", system="Windows", machine="AMD64")

    assert agent == (
        "antigravity/cli/1.5.14 (aidev_client; os_type=windows; arch=amd64; auth_method=consumer)"
    )
    assert agy_quota.user_agent(None, "consumer", system="Darwin", machine="arm64").startswith(
        f"antigravity/cli/{agy_quota.MEASURED_VERSION} (aidev_client; os_type=darwin; arch=arm64"
    )


def test_request_headers_carry_the_token_only_in_authorization() -> None:
    credential = agy_quota.parse_credential(stored_login())
    headers = agy_quota.request_headers(credential, "1.5.14")

    assert headers["Authorization"] == "Bearer ya29.not-a-real-token"
    assert headers["User-Agent"].startswith("antigravity/cli/1.5.14 ")
    assert sum("ya29" in value for value in headers.values()) == 1


def test_the_gemini_pair_is_the_session_and_weekly_and_the_rest_are_named_extras() -> None:
    quota = agy_quota.parse_quota_summary(MEASURED_SUMMARY)

    assert quota["session"] == {
        "used_percent": pytest.approx(18.521416),
        "window_minutes": 300,
        "resets_at": datetime(2026, 11, 21, 20, 4, 3, tzinfo=UTC).timestamp(),
    }
    assert quota["weekly"]["used_percent"] == pytest.approx(5.86326)
    assert quota["weekly"]["window_minutes"] == 10080
    assert quota["primary_group"] == "Gemini Models"
    assert [(item["key"], item["group"], item["window"]) for item in quota["extra_windows"]] == [
        ("3p-weekly", "Claude and GPT models", "weekly"),
        ("3p-5h", "Claude and GPT models", "5h"),
        ("gemini-argon-wtu-weekly", "Gemini 4 Argon", "weekly"),
    ]
    assert all(item["used_percent"] == 0.0 for item in quota["extra_windows"])


def test_an_exhausted_bucket_reads_as_full_because_protobuf_omits_a_zero() -> None:
    payload = {
        "groups": [
            {
                "displayName": "Gemini Models",
                "buckets": [
                    {"bucketId": "gemini-5h", "window": "5h", "resetTime": "2026-11-21T20:04:03Z"},
                    # No fraction and no reset time is not a reading of anything.
                    {"bucketId": "gemini-weekly", "window": "weekly"},
                    {
                        "bucketId": "3p-5h",
                        "window": "5h",
                        "remainingFraction": 0.5,
                        "disabled": True,
                    },
                ],
            }
        ]
    }

    quota = agy_quota.parse_quota_summary(payload)

    assert quota["session"]["used_percent"] == 100.0
    assert quota["weekly"] is None
    assert quota["extra_windows"] == []


def test_an_answer_with_no_groups_has_no_windows() -> None:
    assert agy_quota.parse_quota_summary({}) == {
        "session": None,
        "weekly": None,
        "extra_windows": [],
        "primary_group": None,
        "source": "cloud_code",
    }


def test_the_plan_and_project_come_from_load_code_assist() -> None:
    payload = {
        "currentTier": {"id": "free-tier", "name": "Antigravity"},
        "paidTier": {"id": "g1-pro-tier", "name": "Google AI Pro"},
        "cloudaicompanionProject": "aicode-consumers",
    }

    assert agy_quota.parse_plan(payload) == ("aicode-consumers", "Google AI Pro")
    assert agy_quota.parse_plan({"currentTier": {"name": "Antigravity"}}) == (None, "Antigravity")


def test_a_held_reading_keeps_only_the_windows_that_have_not_reset() -> None:
    previous = {
        "session": {"used_percent": 40.0, "resets_at": 100.0},
        "weekly": {"used_percent": 10.0, "resets_at": 1_000.0},
        "extra_windows": [
            {"key": "3p-5h", "used_percent": 5.0, "resets_at": 100.0},
            {"key": "3p-weekly", "used_percent": 2.0, "resets_at": 1_000.0},
        ],
        "primary_group": "Gemini Models",
        "refreshed_at": 50.0,
    }

    held = agy_quota.held_quota(previous, now=200.0)

    assert held["session"] is None
    assert held["weekly"] == {"used_percent": 10.0, "resets_at": 1_000.0}
    assert [item["key"] for item in held["extra_windows"]] == ["3p-weekly"]
    assert held["refreshed_at"] == 50.0


def test_the_account_id_follows_the_google_account_and_not_its_spelling() -> None:
    assert agy_quota.account_id("Person@Example.com") == agy_quota.account_id("person@example.com")
    assert agy_quota.account_id("person@example.com") != agy_quota.account_id("other@example.com")
    assert agy_quota.account_id(None) == "agy-live"
    key = agy_quota.account_key("person@example.com")
    assert key is not None and "person" not in key


def test_the_macos_reader_decodes_both_go_keyring_encodings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = stored_login()
    answers = iter(
        [
            (0, (agy_quota.MACOS_HEX_PREFIX + secret.hex() + "\n").encode()),
            (0, (agy_quota.MACOS_BASE64_PREFIX + base64.b64encode(secret).decode()).encode()),
            (0, secret),
            (44, b""),
            (1, b""),
        ]
    )
    seen: list[list[str]] = []

    def run(argv: list[str]) -> tuple[int, bytes]:
        seen.append(argv)
        return next(answers)

    monkeypatch.setattr(agy_quota, "_run_store_command", run)

    assert agy_quota._read_macos() == secret
    assert agy_quota._read_macos() == secret
    assert agy_quota._read_macos() == secret
    assert agy_quota._read_macos() == agy_quota.ABSENT
    unreadable = agy_quota._read_macos()
    assert isinstance(unreadable, agy_quota.CredentialRead) and unreadable.state == "unreadable"
    assert seen[0][:6] == ["security", "find-generic-password", "-s", "gemini", "-a", "antigravity"]


def test_the_linux_reader_treats_a_missing_tool_as_no_login(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(agy_quota, "_run_store_command", lambda argv: None)
    missing = agy_quota._read_linux()
    assert isinstance(missing, agy_quota.CredentialRead) and missing.state == "absent"

    monkeypatch.setattr(agy_quota, "_run_store_command", lambda argv: (0, stored_login() + b"\n"))
    assert agy_quota._read_linux() == stored_login()
