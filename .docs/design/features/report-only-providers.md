# Report-only providers

## What it is

- A report-only provider is one whose quota swe-mux reads while the provider's own CLI keeps sole ownership of the login.
- agy (the Antigravity CLI) is the one report-only provider.
- It is drawn beside the managed providers (`provider-accounts.md`) in the sidebar status block, the accounts popover, Settings → Accounts, and Usage → Quota.
- It is offered none of their verbs: no saved slots, no sign-in, no switching, no rename, no setting aside, no removal.
  Every one of those routes refuses it with a `ProviderAccountError` that names it report-only (HTTP 400).
- Nothing swe-mux does writes to its credential store.

The split is a decision, not a gap.
agy keeps its login in the operating system's credential store rather than in an auth file, so a switch would mean rewriting another program's keyring item, and the operator chose observation alone on 2026-11-21.
The set is the closed literal `ReportedProvider` in `provider_accounts.py`, disjoint from `ManagedProvider`, which `tests/test_provider_accounts_agy.py` asserts.

## Where the login is read

agy stores its OAuth login through go-keyring under service `gemini` and user `antigravity`.

| Host | Store | How it is read |
| --- | --- | --- |
| Windows | Credential Manager, generic target `gemini:antigravity` | `CredReadW` through `ctypes` |
| macOS | Keychain item, service `gemini`, account `antigravity` | `security find-generic-password -s gemini -a antigravity -w`, decoding go-keyring's `go-keyring-encoded:` (hex) and `go-keyring-base64:` prefixes |
| Linux | Secret Service item with attributes `service`, `username` | `secret-tool lookup service gemini username antigravity` |

- The Windows row is measured against agy 1.5.14 (2026-11-21).
  The macOS and Linux rows follow go-keyring's documented storage and have not been measured against a real agy install.
- The secret is a JSON object, and only these fields are read:

```python
{
    "token": {"access_token": str, "expiry": str},  # RFC 3339 with nanoseconds and an offset
    "auth_method": str,                              # "consumer"
    "id_token_email": str,
}
```

- `agy_quota.read_credential()` never raises and answers one of three states: `present`, `absent`, `unreadable`.
  A host without the store's tool has nowhere for agy to have put a login, so it answers `absent` with the reason attached for the log.
- `AgyCredential` keeps the token out of its `repr`, and no reason string carries any part of the secret.
- **The reader is handed over in exactly one place**, `server.py`.
  The credential store is the operator's own and cannot be redirected to a temporary directory the way the managed providers' auth files can be redirected through `home`, so a `ProviderAccountManager` built without `agy_credentials` - every test - never looks, and its snapshot lists no report-only provider.

## What is sent, and to whom

Measured by pointing agy's own `CLOUD_CODE_URL` override at a loopback pass-through and reading the requests it made.

| Call | Body | What swe-mux takes from the answer |
| --- | --- | --- |
| `POST https://daily-cloudcode-pa.googleapis.com/v1internal:loadCodeAssist` | `{"metadata": {"ideType": "ANTIGRAVITY"}}` | `cloudaicompanionProject` (the project, `aicode-consumers` for a consumer login) and `paidTier.name` (the plan, e.g. `Google AI Pro`) |
| `POST https://daily-cloudcode-pa.googleapis.com/v1internal:retrieveUserQuotaSummary` | `{"project": "<project>"}` | the quota groups |

- The host is fixed in `agy_quota.CLOUD_CODE_URL` and is not read from `CLOUD_CODE_URL`, because that variable would let anything able to set the daemon's environment choose where the operator's Google token goes.
- The token travels only in `Authorization`, only to Google, and is never logged or stored by swe-mux.
- The User-Agent decides what the server answers:

```text
antigravity/cli/<version> (aidev_client; os_type=<windows|darwin|linux>; arch=<amd64|arm64>; auth_method=<auth_method>)
```

  Under any agent not starting `antigravity/cli/<version>`, the quota summary comes back with the third-party group alone and `loadCodeAssist` refuses the client as unsupported (measured).
  The parenthesised details agy appends are not needed and are sent anyway, minus agy's build number, which swe-mux cannot know.
- `<version>` is `cli_version.probe` of the configured `agy` executable, and `agy_quota.MEASURED_VERSION` when the CLI cannot be asked.
- `loadCodeAssist` is re-read for a new login and every `PLAN_REFRESH_SECONDS` (six hours); a failed re-read with a project already known is logged and the quota read goes ahead.

## What comes back, and where it is drawn

The summary is a list of groups, each with buckets of `{bucketId, window, resetTime, remainingFraction}`.

| Bucket | Group (provider's name) | Slot |
| --- | --- | --- |
| `gemini-5h` | Gemini Models | `session` |
| `gemini-weekly` | Gemini Models | `weekly` |
| `3p-5h`, `3p-weekly` | Claude and GPT models | `extra_windows` |
| `gemini-argon-wtu-weekly` | Gemini 4 Argon | `extra_windows` |

- `used_percent` is `(1 - remainingFraction) * 100`, clamped to 0-100.
- A bucket with a `resetTime` and no `remainingFraction` reads as 100% used.
  The answer is protobuf JSON, which omits a field at its default value, so an exhausted bucket arrives without the fraction; this is derived from the wire format rather than observed.
  A bucket with neither field, or marked `disabled`, is not a reading and is dropped.
- An extra window is `{key, group, window, used_percent, window_minutes, resets_at}`, where `group` is the provider's own name for the models it covers and is shown as it arrives.
- Surfaces:
  - The sidebar row and the condensed chips draw the Gemini pair only, exactly as a managed provider's 5h/weekly row (the operator's choice, 2026-11-21).
  - The popover draws the live login as a non-interactive row (`.account-row.report-only`) carrying the main quota row plus one line per extra group, and a `read-only` badge where a managed provider has its sign-in.
  - Settings → Accounts draws a read-only block per report-only provider: the login, its plan, every window, and no controls.
  - Usage → Quota lists the provider in its filter, and its Current card adds one line per extra window.
- Extra windows carry no attribution shares: the shares under a main window come from swe-mux's own request ledger (`operational-telemetry.md` § Quota usage attribution), which has no reading for them.

## Cadence and cost

- The read rides the managed providers' poll (`POLL_SECONDS`, 15 minutes), the turn-end refresh when `provider_quota_turn_refresh_enabled` is on (an agy root turn ending, under the same throttle), and the popover's Refresh.
- One read is one request of about 2 KB; the plan request adds one more at most every six hours.
- No request is made while the stored token is within `EXPIRY_MARGIN_SECONDS` of its recorded expiry.
  agy renews the token whenever it runs, and a request with an expired token can only fail.

## Freshness

- `ready`: the read succeeded.
- **Held** (`stale`, the reason in `error`): the stored token has expired, or Google answered 401.
  The last reading is kept for every window whose reset time has not passed, and each window drops at its own reset.
  Usage within a window only rises until it resets, so a held figure is a floor on the current one until then and says nothing true after.
- Any other failure follows the managed providers' policy: `stale` with the last reading for `STALE_SECONDS`, then `error` with no windows.

## Identity

- The email is `id_token_email` from the stored login: the weak tier (`identity_source: cli`), sufficient because nothing is ever written on its strength.
- The account id is `agy-` plus the first 12 hex digits of `sha256("agy:" + casefolded email)`, and samples record the first 32 as `provider_account_uuid`, so the raw email is not the key of any row.
- A new email is a new account.
  The outgoing login's id and email move to the manifest's bounded `reported.agy.previous` list (16 entries) and are listed in `removed_accounts`, so the history they left stays named; so is the current login while it cannot be read.

## Data

- `<data_dir>/provider-accounts.json`, under `reported.agy`: `id`, `email`, `state` (`reported | signed_out | unreadable`), `detail`, `plan`, `project`, `plan_checked_at`, `first_seen_at`, `updated_at`, `previous`.
  Its compatibility quota state sits beside the managed accounts' under `quota[<id>]`.
- `quota_samples.window_detail` (telemetry schema 12): JSON `{"primary_group": str | null, "extra_windows": [...]}`, at most 16 windows and 80 characters per name; `NULL` for every managed provider's row.
  `latest_quota_by_account` returns both fields on every reading.
- Accounts payload additions:

```ts
type ProviderAccountsStatus = {
  reported_providers?: string[]                   // drawn after `providers`, offered no verbs
  current: Record<string, {state: 'saved'|'external'|'signed_out'|'unreadable'|'reported'; detail?: string | null}>
  accounts: Array<{report_only?: boolean; plan?: string | null; quota?: {primary_group?: string | null; extra_windows?: QuotaExtraWindowDisplay[]}}>
}
```

## Channels measured and not used

- agy hands the same windows, with the login's email and plan, to a configured `title` command on every screen update.
  It runs that command about 40 to 70 times a minute while the operator types, one process each, and never while no agy pane is open, where the poll costs one request every fifteen minutes and needs no pane.
- agy's in-process language server answers `RetrieveUserQuotaSummary`, but its address and CSRF token are not in a hook command's environment (a hook sees `AGY_CLI_OSC7501` and `ANTIGRAVITY_CONVERSATION_ID` alone), so the daemon has no way to reach it.

## Logging

- INFO: every successful read (windows, extra count, plan, milliseconds), a plan read, a held read, and a login observed, changed, or signed out.
- WARNING: an unreadable login, a failed read, and a failed plan re-read.
- A held or failing read logs once per distinct outcome and reason, then at DEBUG until it changes, so a token left expired for a day writes one line rather than ninety-six.
  A login state is logged when it or its reason changes, not on every poll.

## Failure modes

- No agy login on the host ⇒ the provider is not drawn.
- A login that disappears ⇒ `signed_out`, the account leaves the lists, its history stays named.
- An unreadable login ⇒ `unreadable` with the reason, drawn with a notice, and no request.
- An expired token ⇒ no request, held windows until each resets, and live readings again once agy next runs.
- A changed Google contract ⇒ the ordinary stale-then-error path; no other state moves.

## Key files

- Reader, client identity, parsing: `src/swe_mux/agy_quota.py`
- Orchestration, payload, refusals: `src/swe_mux/provider_accounts.py` (`_refresh_agy`, `_fetch_agy`, `_agy_public_account`)
- The one place the reader is wired: `src/swe_mux/server.py`
- Durable windows: `src/swe_mux/operational_telemetry.py` (`window_detail`, `_window_detail_json`)
- UI: `frontend/src/providerAccountDisplay.ts` (`allProviders`, `isReportOnly`, `extraWindowGroups`), `frontend/src/ProviderAccounts.tsx`, `frontend/src/QuotaAnalytics.tsx`, `frontend/src/style.css`
- Tests: `tests/test_agy_quota.py`, `tests/test_provider_accounts_agy.py`, `frontend/test/providerAccounts.test.ts`

## Relates to

- `provider-accounts.md`: the managed providers this one is drawn beside.
- `backends.md`: the agy harness descriptor.
- `usage.md`: the Quota views.
- `operational-telemetry.md`: quota samples and attribution.
