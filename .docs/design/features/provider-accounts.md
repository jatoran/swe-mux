# Provider accounts

## What it is

- App-owned credential snapshots for harnesses that explicitly declare provider-account management, reconciled against one live system login per provider.
- The provider inventory comes from the independent `provider_account_management` descriptor capability, not the derived `managed` level.
- Claude Code and Codex are the current providers with account-manager implementations.
- OMP is report-only.
  Its session and history surfaces expose the current message provider, model, exact native cost, and each `credential_pin` provider-to-pseudonymous-hash mapping.
  The hashes are linkable SHA-256 account/scope identifiers, not anonymous values, and raw account identities are never copied into mux.
  Mux does not start OMP's auth broker, generate account-pool files, select OMP accounts, or poll broker usage.
  This avoids the broker's default collision with mux on `127.0.0.1:8765` and preserves OMP's own account-routing policy.
- agy is report-only in a second sense (`report-only-providers.md`): its quota is read and drawn beside Claude's and Codex's, its login lives in the OS credential store and is never written, and every account verb refuses it.
- Provider CLI discovery uses the registry-backed `harness_exe` configuration map.
- Continuous durable quota tracking for every saved account. Selection never creates isolated
  config, skill, project, or transcript directories.

## Scope and terms

The feature is **one operator switching between accounts they personally own**, replacing
the manual logout/login cycle the provider CLIs otherwise require.
Read cold - by a reviewer, an investor's diligence scan, or a provider - it could instead be
read as account pooling or rate-limit circumvention, so the boundaries that make it the
former are design constraints rather than incidental behaviour, and each is enforced by the
model rather than by convention.

- **One live system login per provider, always.** There is no concurrent multi-account
  execution: sessions run against whatever single credential is in the provider's normal auth
  file. Selection replaces that file; it does not multiplex over it.
- **Switching is an explicit user action.** No code path selects an account in response to a
  quota reading, an exhausted limit, or a failed request. Quota polling is observation that
  informs the operator, never an input to selection.
- **No pooling and no sharing.** Saved snapshots live in the operator's own data directory on
  their own machine. Nothing distributes credentials between people or machines, and the
  tailnet surface exposes no credential material.
- **Credentials are sent only to the provider that issued them**, for identity verification
  and quota reads (`CLAUDE_USAGE_URL`, `CLAUDE_PROFILE_URL`, `CODEX_USAGE_URL` in
  `provider_accounts.py`, and agy's `LOAD_CODE_ASSIST_URL` and `QUOTA_SUMMARY_URL` in
  `agy_quota.py`). swe-mux proxies no provider traffic and resells no access.
- **Each account remains subject to the operator's own agreement with that provider**, which
  swe-mux neither modifies nor mediates. The same holds for the optional OpenRouter and
  Hugging Face integrations: the user's own key, the user's own quota, the user's own
  agreement.

Quota polling reaches the endpoints the provider CLIs themselves use rather than a documented
public API, so those endpoints can change or be withdrawn without notice.
The **Failure modes** rule "provider/network/auth failure ⇒ stale-retention policy; no account
switch" is what keeps that dependency from being load-bearing: an unreadable quota degrades to
the last good reading and changes no state.

## Key concepts

- Saved account: identity metadata plus one private provider auth-file snapshot.
- Live system auth: credentials currently present in the provider's normal system auth file;
  always authoritative.
- Verified identity: the owning provider account resolved by asking the provider *with that
  credential* (Claude OAuth profile endpoint; Codex token claims). Recorded as
  `identity_source: token` and keyed on the provider's account UUID, never an organization
  UUID, because several logins can share one organization.
- Weak identity: an email or organization read from the provider CLI's cached profile or from
  legacy credential-file fields. It describes machine-global state that any provider process can
  rewrite, so it may label and hint but never authorize a credential write.
- Selected account: saved account matching live system auth by exact digest or verified identity.
- External login: valid live system auth that does not match a saved account by either strong
  rule, including one that a weak identity merely resembles.
- Duplicate account: two saved slots whose verified identities are the same provider account.
- Inactive account: a saved account the operator has set aside (`inactive_at`).
  It keeps its credential snapshot, its name and every durable reading, is not polled, and is
  folded out of the switcher, the Settings list and the quota views until restored.
  Inactive is not "not selected": a saved account that is not the live login is still polled and
  offered, and this document calls that one a non-selected account.
- Removed account record: the non-secret name (`label`, email, organization, provider account
  id) of an account that was removed while its quota history stayed on file.
  It names that history and holds nothing a login could be rebuilt from.
- Quota sample: append-only retained observation of session/weekly utilization, reset times,
  source, freshness, raw precision, error, active-account state, and auth state.

## Data model

- `<data_dir>/provider-accounts.json`: versioned (v2) account metadata including identity
  provenance, selected IDs, recent compatibility quota state, private auth digests, a
  bounded digest→identity map, each account's `inactive_at`, the bounded `removed` list of
  removed account records, and `reported`, the report-only providers' live logins
  (`report-only-providers.md` § Data); atomic replacement. v1 manifests migrate in place: Codex IDs are
  kept, Claude organization-scoped IDs are dropped as unverified.
- `<data_dir>/mux.db`: durable quota samples/rollups, reset evidence, and probabilistic
  mux-activity attribution. The latest account quota API derives from these samples. Each sample
  records the verified provider account it describes alongside the local slot it was filed
  under, so a slot that changes hands cannot silently re-attribute its own history; reset
  detection only compares samples of the same verified account. Removing an account leaves its
  rows on file (**Removal**); an explicit purge deletes them, and a bounded purge can discard
  only the period after credentials changed hands.
- `<data_dir>/provider-accounts/claude/<id>/.credentials.json`: Claude auth snapshot.
- `<data_dir>/provider-accounts/claude/<id>/oauth-account.json`: snapshot of the CLI's cached
  profile block (`oauthAccount` from `~/.claude.json`), saved only when token-verified as this
  slot's owner; restored into the CLI config on selection.
- `<data_dir>/provider-accounts/codex/<id>/auth.json`: Codex auth snapshot.
- `<snapshot>.prev`: the credential a slot held before its most recent replacement.
- `<data_dir>/provider-accounts/credential-events.jsonl`: append-only, rotated audit of every
  credential-affecting decision (action, matched-by, truncated digests, non-secret identity).
- System selection targets: `~/.claude/.credentials.json`, `~/.codex/auth.json`.
- Public snapshots omit auth digests, credential contents, and filesystem paths.
- Public `current` state per provider: `saved | external | signed_out | unreadable`, matched
  account ID when saved, and non-secret identity metadata when available.

## Operations

- Sign in + save runs the provider's ordinary host login command, then captures the
  resulting system auth file. Save current login captures without launching login.
  Neither takes a label: a new slot is named from the identity the capture just verified
  (email, then organization, then `<Provider> account`), and renaming is an in-place edit on
  the saved row.
- **An account's name is an optional `alias`; `label` is derived from it.**
  `label` is what every surface prints (the switcher, Settings, usage, the stranded-session notices, and each session row's account token), and it is `alias` when one is set, else the identity name above.
  The daemon writes `label` only through `_apply_label`, never directly, so without an alias it follows the identity: a slot re-authenticated into a different email is renamed with it, which a stored copy of the old email would not be.
  Settings → Accounts edits the alias in a "name" field whose placeholder is the email; clearing the field clears the alias, and typing the identity name back in is treated as clearing it.
  Enter or leaving the field commits, and Escape reverts an unsaved edit instead of closing the panel (the field carries `data-owns-escape`, which the panel's capture-phase Escape handler yields to).
  An alias is whitespace-collapsed, at most 64 characters, and refused with 409 when another account of the same provider already shows that name (case-insensitive), because two identical rows in the switcher cannot be told apart.
  Manifests from before aliases migrate on load: a stored `label` that differs from the identity name becomes the alias, and one that matches was a default and is not pinned.
- A session row's "Provider account" token names the saved slot a Claude or Codex session was spawned under (`spawn_provider_account_id`), by its `label`, cut to 18 characters with the full name in the tooltip.
  The names come from the accounts payload (`useAccountLabels`), not from the session record, so a rename reaches every row at once.
  The token is "notable" only when one provider has more than one account live; one Claude and one Codex account is not ambiguous.
- **A sign-in is daemon state, not request state.** `POST .../{provider}/login` starts the
  provider CLI as a supervised background task and returns immediately; the run is reported
  as `login[provider]` on every accounts snapshot as `running`, `succeeded` with the account
  it saved, or `failed` with the reason. The run holds the daemon for up to
  `LOGIN_TIMEOUT_SECONDS` while a human finishes an OAuth flow in a browser on the daemon
  host, and while that was one blocked HTTP request the caller owned the only copy of the
  outcome: closing the panel, reloading, or asking from a second device lost it. Clients poll
  it faster while one is `running`.
  - One sign-in per provider at a time. A second start is a 409 while the first runs; the
    other provider is unaffected.
  - A `replace_id` is validated before anything is spawned, so a bad target is a rejected
    request rather than a browser to finish first.
  - `POST .../{provider}/login/dismiss` cancels a running sign-in - which reaps the CLI, and
    is what frees the provider before the timeout - or clears a finished one. It is three
    path segments precisely so the two-segment account routes cannot read `login` as an
    account id.
  - A `succeeded` run stops being reported after `LOGIN_SUCCESS_LINGER_SECONDS`, because the
    saved account is the durable confirmation. A `failed` run holds the only copy of the
    reason and persists until it is dismissed or another sign-in replaces it.
  - The task supervisor's ordinary response to a failing coroutine is to restart it, which
    for this one would reopen a login the operator just cancelled. `_run_login` therefore
    records every outcome and returns normally instead of raising.
- **Every failure on that path is durable, and none of it is the payload.** A provider CLI
  that could not be started, timed out, or exited nonzero used to exist only in the HTTP
  response body of whoever happened to ask; `daemon.log` held nothing about any of it, which
  is why four failures on WSL Ubuntu took about an hour of manual archaeology on 2026-08-28.
  Unstartable is an ERROR carrying the configured value, what resolution found, and why it
  was rejected (`shim_paths.resolve_executable`); a timeout and a nonzero exit are WARNINGs
  carrying the fixed argv, the exit code, and a bounded **stderr** tail. A login start and a
  successful capture are INFO. Provider **stdout** is never logged - it is where a token or a
  credential blob would be, even when a failure printed nothing else - and the bound is the
  same `DIAGNOSTIC_TAIL_CHARS` the operator-facing error already used, so the log can never
  quietly carry more of a third-party CLI's output than the error does.
- Executable resolution refuses rather than falls through. A configured value that resolves
  only to swe-mux's own agent shim, or to a Windows binary reached through WSL interop, fails
  the operation with the resolver's own sentence instead of being exec'd anyway - running the
  binary that was just refused is how the shim recursed into itself, and on WSL it is how a
  Windows CLI would be driven from a Linux daemon. A stale `.exe` suffix is stripped and
  retried first, on every host (`backends.md` § Executable resolution).
- Selection atomically replaces only the normal system auth file. Provider config,
  skills, sessions, projects, and histories remain shared. It is never refused and never asks
  for confirmation, including while live sessions of that provider are running.
- **Whether a switch reaches sessions already running is the CLI's behaviour, declared per
  provider** (`_ProviderProfile.switch_reaches_live`, carried on the accounts payload as
  `switch_reaches_live`) **and it differs between the two.** This passage has been wrong in
  both directions: it first claimed every live session re-reads the file on an mtime change,
  then, on an observation about Codex alone, that no live session follows a switch. Read from
  the binaries rather than assumed:
  - **Claude Code follows the switch.** Its credential cache records the file's `mtimeMs`, and
    the refresh check that runs ahead of each request stats `.credentials.json` and drops the
    cached token when the mtime moved (Claude Code 2.1.257, the `lastCredentialsMtimeMs`
    check). `select()` replaces the file atomically, so a pane started before the switch sends
    its next request as the new account. Only its own `/status` line stays stale, for the
    profile-block reason under cached-profile restore. Consistent with the audit trail: four
    Claude switches on 2026-09-01 under four to five live sessions each produced no
    `selection_reasserted`, which a pane holding and refreshing the old token would have.
  - **Codex does not.** Observed by the operator: the CLI reads `auth.json` at startup and
    keeps the token in memory, so a session started before the switch keeps spending the
    outgoing account until it is restarted.
  A switch stays unrefused and unconfirmed either way, because a dialog does not help - what
  the operator needs is to see which sessions started under which login and what that means
  for them, which is the session count below and its per-provider sentence. The `selected`
  audit line records which of the two the live sessions got.
  Two Codex-only consequences are worth chasing separately and are **not** addressed here:
  the selection guard's `SELECTION_GUARD_SECONDS` (60s) is sized for a refresh already in
  flight, and an outgoing Codex CLI that rotates its own token an hour later would revert the
  switch well outside that window; and quota polling attributes a window to the *selected*
  account, which a straggling Codex session is not spending against.
  The measurement that would settle both: two saved Codex accounts, one live Codex session,
  switch, then watch the `auth.json` digest for an hour while that session works.
- Live sessions are counted against the account they were **spawned under**, per saved slot,
  in the popover and on the accounts payload (`session_counts`). The stamp is taken once, at
  spawn (`SessionRecord.spawn_provider*`), because spawn is the one moment mux can vouch for:
  what the process does with a later switch is the CLI's behaviour (`switch_reaches_live`).
  The popover draws a notice under the count only for a provider whose CLI does not
  follow - "keeps spending X until restarted" - and nothing for one that does, or when the
  daemon predates the field: a paragraph saying "these sessions are fine" under every Claude
  count was noise, and the operator asked for it to go.
  Since 2026-09-08 that notice is **one collapsed line per stranded login** ("17 live
  sessions still on X"), expanding on a click to the whole sentence, a `dismiss` button and a
  "never show this again" checkbox (`StrandedNotice` in `ProviderAccounts.tsx`). The
  explanation is the same on every switch and an operator who has read it once wants the
  number, so the line carries what changes and the expansion what does not. Two dismissals,
  deliberately different in scope. `dismiss` alone is for now: keyed by provider and login
  rather than by count (`strandedNoticeKey`, so one restarted session moving 17 to 16 is not a
  new notice), shared by every switcher on the page, and ended when that login stops being
  stranded - sessions left on the same login by a later switch are a new fact to read. The
  checkbox arms the dismissal rather than acting on its own, so ticking it never makes the
  thing being read vanish, and it is persistent: `noticePrefs.ts` writes the notice id into
  the `notices` device-settings domain under the canonical `desktop` profile (like the rail
  and the session top bar - the preference is about the operator's understanding, not a
  screen, so a phone must not re-show what the desk silenced). The undo is a checkbox under
  the explainer in Settings -> Accounts. The count on each row is untouched by either; only
  the sentence about what it means goes.
  It records what mux had *selected*, not what the process authenticates as: a `/login` typed
  inside a pane is invisible, so every surface says "spawned under" and never "using".
  Resolution goes through the provider's own account id before the local slot - the rule the
  durable quota samples already follow - so a slot re-authenticated into a different account
  does not inherit its predecessor's sessions; those fall into the same bucket as sessions
  started on an external login, because "not on any account you have saved" is what both mean.
  A record carrying no stamp at all (adopted from a daemon predating the field, or started
  while the provider was signed out) is counted as unattributed rather than guessed at.
  The popover names each non-selected account that still has live sessions, which is the whole
  point of the count: "3 elsewhere" does not say which login is still being spent.
- Cached-profile restore (Claude): the CLI shows identity (`/status`, browser bridge) from the
  `oauthAccount` block in `~/.claude.json`, not from the credential file, and refetches it at
  most daily — a credential swap alone leaves every surface naming the outgoing account for up
  to a day. Each saved Claude account therefore keeps a snapshot of that block
  (`oauth-account.json`, captured only when its `accountUuid` equals the slot's token-verified
  owner; refreshed on capture, adopt, and each quota poll of the selected account). Selection
  and the guard's re-assert restore it: only the `oauthAccount` key is rewritten, a block
  already naming the right account is left alone, and an absent or unparseable config is never
  written. With no usable snapshot, a minimal verified-identity block without
  `profileFetchedAt` is written instead — it fails the CLI's 24h freshness gate, forcing a
  refetch that self-corrects on the next session start. Restores are audited as
  `oauth_profile_restored`. Panes already running hold their config in memory and keep the old
  display until restarted; their requests still authenticate as the new account.
- Selection guard: a switch made while live sessions exist is defended for
  `SELECTION_GUARD_SECONDS` (60s). The one case that survives the mtime re-read is a token
  refresh already in flight when the swap lands — it completes with the outgoing account's
  refresh token and writes that back, silently reverting the switch. The guard polls
  reconciliation and re-applies the selection, audited as `selection_reasserted`, but only when
  the live login positively resolves to a *different saved account*; an `external` login is left
  alone, because it may hold a newer token than any saved snapshot. A newer deliberate
  selection, capture, or adoption retires the guard, so the two never fight over the file.
- Capture resolves the owner from the credential first, then falls back to weaker readings. It
  deduplicates on verified account ID, then on weak identity only when no verified ID exists,
  then on exact auth digest, so one provider account occupies exactly one slot. Capturing into
  an explicit `replace_id` fails when the credentials belong to another saved account.
- Daemon startup, provider-status reads, and quota refreshes read live system auth before other
  account work. Only two matches move credentials into a saved snapshot: an exact digest match,
  or a verified identity that uniquely names one saved account. Everything else is an external
  login. A weak identity that resembles exactly one saved account is reported as a relink hint
  and applied only by explicit adoption, which re-checks ownership first. This is deliberate:
  acting on a CLI-cached email is how a rotation belonging to one account overwrote another
  account's saved snapshot and produced two slots reporting one account's usage.
- An unrecognized live login is identified by asking the provider with that credential. The
  credential digest is re-read afterwards and a reading is cached only against the digest it was
  derived from; a credential that changed mid-probe causes one retry. Failed probes are briefly
  rate-limited on ordinary status reads, while an explicit full refresh retries immediately.
  Missing or malformed credentials clear saved selection. Reconciliation never copies an older
  saved snapshot into system auth, and never writes credentials from a snapshot read.
- Every credential write to a saved snapshot retains the previous file and appends an audit
  entry naming the action, the match that authorized it, and truncated digests.
- Every configured polling interval (15 minutes by default) quota polling reconciles again,
  then refreshes selected accounts first and the other saved accounts sequentially, leaving
  inactive accounts out. A refresh
  re-derives a slot's owner whenever that slot's credential changed, so a swapped-in token is
  detected rather than reported as a second account's usage. Optional refresh after an eligible
  root turn is disabled by default and globally rate-limited; subagent completion never triggers
  it.
- Saved accounts resolving to the same provider account are marked as duplicates. The primary is
  the selected one, otherwise the oldest; the rest stop being polled, report quota status
  `conflict`, and are excluded from durable-sample display rather than repeating the primary's
  numbers.
- Claude uses the OAuth usage endpoint. An authorization failure may rotate the public
  Claude Code refresh token — but never for the selected account while live Claude sessions
  run: those CLIs rotate the same refresh token themselves, and a managed rotation racing that
  writes a dead credential over a live one. The gated refresh fails with a typed error and
  quota goes stale until the CLI rotates and reconciliation syncs the slot. Otherwise rotated
  credentials update the saved snapshot and, when still matched to live system auth, the
  system auth file. A login changed during the network
  request is never overwritten: the slot's digest is re-checked against the one read at the
  start of the refresh, and a mismatch skips the write with an audited `rotation_skipped`.
  The rotation write itself keeps the previous credential as `.prev` and appends an audit
  entry like every other credential write — a background rotation is exactly the silent
  rewrite the audit trail exists to explain afterwards.
- Codex uses the CLI backend usage endpoint. Authorization failure falls back to a bounded
  `codex app-server` JSON-RPC request in a temporary auth-only `CODEX_HOME`; refreshed auth
  is copied back without retaining the temporary home.
  The entire fallback runs on the background subprocess loop, including executable discovery, process creation and cleanup.
- During status reconciliation and quota polling, credential I/O runs on workers under the account mutation lock for writes.
  Cancellation waits for an outstanding mutation to finish before releasing its lock.
  A rotation compares the current file digest with the bytes actually used to request the refresh.
  The daemon assembles the public session counts on its own loop.
- A failed refresh preserves the last success as `stale` for 30 minutes. Older data clears
  to `error`. Terminal/session operations never wait for background polling.
- The quota poll and turn-refresh loops run under the shared background-task supervisor, so a
  single failure costs one cycle rather than ending quota sampling, reset detection and
  managed-token rotation for the daemon's lifetime. The manifest's atomic replace additionally
  retries a transient Windows `PermissionError` (antivirus or a backup agent holding the
  destination), which was the concrete way that loop died. Loop liveness and last fault are at
  `GET /api/diagnostics/background`.
- A downward movement is scheduled when its advertised reset boundary falls between the two
  fresh samples, so a delayed poll does not mislabel it. Unexpected candidates require a reset
  timer at least one hour away, a drop of at least 20 percentage points, and a landing no higher
  than 10%; confirmation then requires a same-account/auth stable-low sample 5–45 minutes later
  while still before that boundary. Missing/ambiguous timers, stale or out-of-order data,
  rebounds, auth transitions, and account changes suppress confirmation.
- Confirmed unexpected resets expose a purple UI indicator and an optional sound. A provider
  rolls its whole plan over at once, so alerts are coalesced per provider before they are
  raised and the indicator carries the whole unreviewed group rather than its newest row.
  Attribution shows estimate ranges, ambiguity, provider lag, and an
  explicit external/unassigned remainder; it never claims shared-account identity.
- The account popover reviews one provider's whole group in one action: `seen` acknowledges it,
  `manual_usage` says somebody reset the limit by hand, `discarded` treats it as a detection
  error. All three are offered for every provider, and two providers that reset together are
  answered separately, because a person resets one at a time. Review is server-persisted, so a
  dismissal at the desk also clears the phone; it removes the rows from active notifications and
  retains them in the evidence log.
- `POST .../select` takes no body; there is no force flag and no confirmation step.
- The account popover is a way in, not only a way to switch between what already exists.
  Each provider section carries a sign-in control on its heading line, and with nothing saved
  the empty state is itself that control rather than a sentence reporting emptiness - the one
  screen a new install always lands on had no path forward on it, only a `manage…` button
  into Settings. A running sign-in draws in the popover and in Settings alike, because the
  state is the daemon's rather than either component's.
- The popover does not close on an outside click while a request it started is still out: a
  switch or a dismissal that lands on an unmounted popover takes its error with it.
- The footer holds three controls, split by whether they leave.
  Refresh acts on what is already on screen and keeps the popover open, so it is an icon
  (a circular arrow, named on `aria-label`/`title`, spinning while the poll is out) pinned
  to the left of the row.
  `view usage` and `manage…` are destinations, both close the popover, and both hand off
  through the host rather than navigating themselves - `onViewUsage` and `onManage`, wired
  at every call site in `App.tsx` to the Usage dialog, on the segment it was last left on
  (Agent usage on a device that has never opened it; `usage.md` § Navigation), and to
  Settings -> Accounts.
  A quota percentage answers how much is left, which reliably provokes the question of where
  it went; before this the popover had no way to follow it.
- Each popover row is two lines. The name line carries the selection mark, the account's
  label, its live-session count, and the quota refresh age, in that order: the count and the
  age are facts about the account rather than about one window, so the quota line below keeps
  the row's full width for its columns.
- Each provider section in the popover draws its accounts' quota as columns: 5h, weekly, and
  Fable where the provider reports it. Each figure names its own window inline (`/5h`, `/7d`,
  `fable`), so there is no detached heading row.
  The same figures joined into a sentence read fine for one account and stop reading at all
  for several - `5% 4h3m - 63% 3d1h` and `100% 22m - 7% 6d23h` are different lengths, so
  stacked, no two percentages sit above each other and the eye cannot compare the thing the
  list exists to compare.
  Every row emits every one of its section's cells, including windows it has no reading for,
  because a row that skipped one would shift every column after it; the Fable column is the
  exception and belongs to the section rather than the row, so a provider that never reports
  it carries no empty third column.
  Column tracks are sized in `ch` against the forced monospace UI font and never from a row's
  content, which is the whole mechanism: every row is its own grid inside its own `button`, so
  no `auto` track could line one row up with another, while a track that ignores content
  resolves identically in every row of the same width.
  The percentage is right-aligned within its track so `5%` and `100%` end level.
- **The columns adapt to the UI scale in two tiers, and the tier belongs to the popover.**
  The popover is a fixed width while every glyph in it scales with `--ui-scale`, so a Fable
  row that needs 38ch has about 34 at 1.4x and used to overrun the row.
  A container query on each row's quota line (`account-row`, measured in that line's own
  font) switches every row to a compact tier when the full one does not fit: the `/5h` and
  `/7d` qualifiers drop - those two columns keep their fixed order and their countdowns
  already read as hours and days, as the sidebar's grid draws them - and `fable` stays,
  because it is the one column with no countdown to identify it.
  Narrower still, the Fable label ellipsizes inside its track rather than overrunning.
  The threshold depends on whether *any* section draws a Fable column (`data-fable` on the
  popover), not on each section's own, because a per-section tier would put Codex's 5h and
  weekly columns at different offsets from Claude's.
  `frontend/test/renderer/account-switcher.spec.ts` measures the column positions in both
  tiers and across both sections, because this geometry is pure CSS and invisible to unit
  tests.
  A failed poll invalidates the whole account and replaces its cells with `unavailable`,
  the same rule `providerQuotaWindows` applies, rather than showing a stale mix that reads
  as current.
- The settings panel states policy once and only where it acts. The switching and
  credential-provenance rules fold into one disclosure; `LIVE SYSTEM AUTH` renders only for
  `external`, `signed_out`, and `unreadable`, which are the states that need explaining and
  the ones carrying the relink action - while the live login is a saved account it restated
  the row already marked active. Identity provenance is one two-state badge with the sentence
  in its tooltip, and `verify identities` is a single install-wide control rather than a copy
  per provider heading sharing one busy key.
- **A provider is drawn only once a credential for it exists on the daemon host**: a saved
  slot, or a live login in the CLI's own auth file (`external`, and `unreadable`, which is a
  credential that exists and cannot be parsed - a problem to report, not an absence to hide).
  `signed_out` with nothing saved is the one state that describes an absence.
  `providers` is the inventory of what mux *can* manage and is two entries from the first
  launch, so a machine that had never signed in to either drew two sidebar rows reporting
  "signed out", two `—` chips on the collapsed rail, and two more on the phone's toolbar, for a
  feature the user may never adopt.
  Derived rather than remembered (`visibleProviders`), which is what makes signing in to one
  provider bring back that provider's row and not the other's, with nothing to re-enable.
  The full inventory still reaches the popover and Settings, because both have to offer a
  sign-in for a provider that has no credential yet.
- With nothing visible, the **expanded sidebar** alone carries a two-button invitation
  (`add provider`, which opens the same popover, and `hide`). The collapsed rail and the mobile
  toolbar render nothing: neither has room for a call to action, and a 40px rail is not where a
  new user is invited to do anything.
  `hide` writes `provider_accounts_prompt_dismissed`, machine-side for the same reason the
  quest dismissals are - the credentials it invites you to add are the daemon host's, so
  putting it away at the desk must put it away on the phone.
  It dismisses the **invitation, not the feature**: the block is derived, so signing in later
  brings the quota rows back whatever the flag says, and there is deliberately no control to
  un-hide something that restores itself. The invitation is also held back while a first-run
  surface is up (`firstRunSurface`), because the tour has an account step of its own and two
  invitations to one thing is the overwhelm first-run exists to remove.
  With no provider configured the switcher's poll drops to five minutes rather than stopping:
  nothing on that payload can change except by a login run outside mux, and stopping would mean
  such a login never appeared at all.
- The expanded sidebar's status block uses one two-row metric grid per provider.
  The first row shows the provider icon, 5-hour reset countdown, weekly reset countdown, and optional Fable heading.
  The second row shows the selected account label's first four characters followed by the corresponding usage percentages.
  Each column centres its two rows on each other, so a percentage sits under the middle of its reset countdown and the icon over the middle of the account abbreviation rather than both being start-aligned against strings of different lengths.
  Column tracks are sized in `ch`, not pixels, because `.app-shell *` forces `--ui-font-size` onto this surface with `!important`: the 8 px monospace the block's own rule requests is never what renders, and tracks cut for it were narrower than their own content, so every countdown overflowed into the gutter and columns nearly touched.
  A track that a narrow sidebar cannot seat shrinks and ellipsizes within itself, keeping the gutter, rather than overrunning its neighbour; rows with different window counts therefore share one track width whenever they fit, which covers the shipped sidebar width at every chrome scale.
  `frontend/test/renderer/quota-grid-layout.spec.ts` measures the separation, the centring, and both regimes, because this geometry is pure CSS and invisible to unit tests.
  Both condensed surfaces — the collapsed desktop rail and the mobile toolbar — instead draw one 28 px square per provider, icon above weekly percentage: the rail's width cannot contain the grid, and the phone's toolbar cannot spare the row (see `ui.md` § quota indicators). Either square opens the same popover, which is where the window-by-window reading lives for a device with no hover.
  The full switcher is a viewport-level overlay anchored to the status block, so sidebar width and overflow never clip it.
- The Usage dashboard queries durable quota history by provider, saved local account, date range, and raw/daily resolution.
- Friendly saved-account labels are shown beside verified provider identity, while legacy samples without provider identity are marked unverified.
- Quota separates Current, History, Resets, and Attribution.
  History opens on the weekly window over the last 7 days, can switch to the 5-hour window, and draws reset markers, a per-account readout of the moment being inspected, and expandable raw/daily readings (`usage.md` § Quota views).
- These account-specific charts describe quota utilization only; they are not joined to `ccusage` historical token or model totals.
- Removing the selected saved account removes mux ownership metadata and its private
  snapshot; live system auth remains untouched and becomes external.

## Setting an account aside

- `PATCH .../{account-id} {inactive: true}` sets a saved account inactive, and `{inactive: false}`
  restores it.
  The operator's reason is a list that has stopped being useful: an account that is no longer
  paid for, or one kept only as a fallback, competing for space with the ones in daily use.
- Nothing an inactive account has is deleted.
  Its credential snapshot, its alias, its durable quota samples, rollups, reset evidence and
  attribution stay exactly as they were, and stay filed under the same slot.
- Nothing reaches the provider with its credential.
  The poll of every account and the whole-install identity verification both skip it, so it
  takes no quota read and no token rotation.
  Naming it in a refresh still reads it, which is how a restored account gets its first reading.
- The live login cannot be set inactive.
  That account is in use by definition, and an account both selected and set aside would be
  drawn nowhere while every new session authenticated as it.
  The request answers 409 and the Settings control is disabled with the reason on it.
- An inactive account that becomes the live login is restored, derived by reconciliation rather
  than remembered: a switch to it, a capture of it, and a `/login` typed outside mux all arrive
  at the same place.
  Selected and inactive is therefore never a state, and no surface has to draw it.
- An inactive slot is never the primary of a duplicate pair while an in-use slot holds the same
  provider account, because the primary is the one that is polled.
- Where it is drawn:
  - Settings → Accounts folds inactive accounts into one disclosure per provider under the
    accounts in use, each row offering `restore` and `remove` and keeping its name field.
  - The account popover lists only accounts in use, and says how many are inactive.
    An inactive account with live sessions spawned under it stays listed until the last one
    ends, because its session count is the only place that says a CLI is still spending it.
  - A provider whose only saved accounts are inactive, with no live login, draws no status row.
  - Usage → Quota folds inactive accounts out of Current and out of the default History, Resets
    and Attribution views (`usage.md` § Quota views).
- Both changes are audited (`set_inactive`, `reactivated`, with `matched_by` naming the user or
  the match that made it the live login) and logged.

## Removal

- `DELETE .../{account-id}` forgets a saved login: the slot's metadata, its selection, its
  compatibility quota state, its digest→identity entry, and its private snapshot directory
  (credentials, the cached profile block, and `.prev`).
- It deletes nothing else.
  Conversations, sessions, transcripts, the ccusage cache and the canonical activity ledger are
  not keyed on a saved account and are not reachable from removal.
  Live system auth is untouched.
- The durable quota history filed under the slot stays: samples, daily rollups, reset evidence
  and attribution intervals.
  A removed account record keeps the name that history is shown under, and Usage → Quota offers
  the account in its filter marked as removed.
- The quota history is deleted only on request: `DELETE ...?purge_telemetry=1`, or
  `POST .../purge-telemetry` afterwards, which accepts a removed account's id and drops its
  record with the rows.
- A duplicate slot that is not the primary is the exception.
  Its readings are the primary account's filed a second time, so removing it purges them and
  keeps no record.
- Signing back in to a removed account resumes the slot id its history is filed under, so the
  readings before and after the gap are one account's.
  That happens only on a verified identity; a credential nobody could verify gets a new slot,
  because a weaker reading may name the wrong owner and reuse would hand it that owner's
  history.
- To put an account away and keep its login, set it inactive instead of removing it.

## API surface

```text
GET    /api/provider-accounts
GET    /api/provider-accounts/audit
POST   /api/provider-accounts/refresh
POST   /api/provider-accounts/verify
POST   /api/provider-accounts/{provider}/capture
POST   /api/provider-accounts/{provider}/login
POST   /api/provider-accounts/{provider}/login/dismiss
PATCH  /api/provider-accounts/{provider}/{account-id}
POST   /api/provider-accounts/{provider}/{account-id}/select
POST   /api/provider-accounts/{provider}/{account-id}/adopt
POST   /api/provider-accounts/{provider}/{account-id}/purge-telemetry
DELETE /api/provider-accounts/{provider}/{account-id}
POST   /api/telemetry/quota-resets/review
GET    /api/telemetry/quota-series?provider=&account=&since=&until=&resolution=raw|daily
```

`swemux accounts [list|verify|audit]` reaches the same surface from the CLI.

```ts
type CurrentProviderAuth = {
  state: "saved" | "external" | "signed_out" | "unreadable"
  account_id: string | null
  email: string | null
  provider_account_id: string | null
  organization: string | null
  identity_source: "token" | "cli" | "file" | null
  match_hint: { account_id: string; label: string | null; reason: string } | null
}

// On every saved account in `accounts`.
type AccountActivity = {
  inactive: boolean            // never true for the live login
  inactive_at: number | null   // epoch seconds it was set aside
}

// `removed_accounts` on every accounts payload: names for quota history a removed
// account left on file. No credential exists for any of them.
type RemovedAccount = {
  id: string
  provider: string
  label: string | null
  email: string | null
  organization: string | null
  provider_account_id: string | null
  removed_at: number | null
}

type AccountConflict = {
  kind: "duplicate_account"
  provider_account_id: string
  primary_id: string
  is_primary: boolean
  account_ids: string[]
}

// Live sessions by the account they were SPAWNED UNDER, on every accounts payload.
// `unsaved` is a session started on a login that is not any saved slot now - an
// external login, or a slot since re-authenticated into a different account.
// `unattributed` carries no stamp at all and is never guessed at.
type SessionCounts = {
  by_account: Record<string, number>
  unsaved: Record<string, number>
  unattributed: Record<string, number>
}
```

## Failure modes

- Missing/malformed system credentials ⇒ capture fails without registry mutation.
- Missing/unreadable credentials during reconciliation ⇒ typed current state; remembered
  selection clears; system auth is never written.
- Login cancel, timeout, or CLI failure ⇒ visible Settings error; existing accounts remain.
- Identity verification failure or repeated credential change during reconciliation ⇒ valid login
  remains external; daemon startup and terminal use continue, and a later refresh retries safely.
  No credential is written on an unverified guess.
- Weak identity resembling a saved account ⇒ relink hint only; adoption re-checks ownership and
  refuses credentials belonging to another saved account.
- Switching under live sessions ⇒ always applied; a straggling rotation from the outgoing login
  is undone by the selection guard within its window, and an unidentifiable live login is left
  in place rather than overwritten from a saved snapshot.
- Two slots resolving to one provider account ⇒ both flagged; the duplicate stops polling instead
  of repeating the primary's usage.
- Setting the live login inactive ⇒ 409 with the reason; nothing changes.
- An inactive account's credential expires while it is set aside ⇒ nothing notices until it is
  restored, where the first refresh reports it like any other failed read.
- Provider/network/auth failure ⇒ stale-retention policy; no account switch.
- Selected Claude account's token expired while sessions are live ⇒ quota reads fail typed
  ("a live session owns this token's rotation") instead of racing the CLI's own refresh.
- `~/.claude.json` absent or unparseable during a switch ⇒ profile restore skipped; the CLI
  rebuilds its own config and `/status` self-corrects on its next profile refetch.
- Private snapshot sync failure ⇒ live login remains external; no claim that stale saved auth
  is active.
- Missing Codex app-server ⇒ direct quota failure remains visible; terminal use unaffected.

## Key files

- Service: `src/swe_mux/provider_accounts.py`
- Report-only provider reader: `src/swe_mux/agy_quota.py` (`report-only-providers.md`)
- Durable evidence: `src/swe_mux/operational_telemetry.py`
- Spawn stamp: `src/swe_mux/models.py` (`SessionRecord.spawn_provider*`),
  `src/swe_mux/session.py` (read once, at spawn)
- Composition/routes: `src/swe_mux/server.py`
- Invitation flag: `src/swe_mux/config.py` (`provider_accounts_prompt_dismissed`),
  `frontend/src/App.tsx`
- CLI: `src/swe_mux/cli.py` (`swemux accounts`)
- UI: `frontend/src/ProviderAccounts.tsx`, `frontend/src/providerAccountDisplay.ts`,
  `frontend/src/style.css`
- Tests: `tests/test_provider_accounts.py`,
  `tests/test_frontend_provider_accounts_contract.py`

## Relates to

- `report-only-providers.md`: agy, whose quota is read and whose login is never managed.
- `usage.md`: historical ccusage analytics remain a separate subsystem.
- `backends.md`: provider execution continues to use ordinary shared homes.
- `ui.md`: bottom-sidebar provider rows and the mobile account control expose selection.
