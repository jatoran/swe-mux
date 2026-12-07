"""Discover the skills an agent CLI can see, by reading the directories it reads.

Both vendors settled on the same on-disk contract — a directory holding a
`SKILL.md` whose YAML frontmatter carries `name` and `description` — so one
scanner serves both, and the vendor difference reduces to *which roots* are
scanned and *how a skill is invoked* (`/name` on Claude, `$name` on Codex).

What this cannot see, stated here because the gap is invisible from the output:

- **Claude's built-in skills are compiled into the CLI binary**, not installed on
  disk, and there is no headless enumeration of them (`/skills` is a TUI-only
  command, and `claude plugin details` only covers installed plugins). A Claude
  inventory is therefore user + project + plugin skills, and says so through
  `builtin_skills_hidden` rather than quietly under-reporting.
- **Codex can be asked directly** — its app-server protocol has `skills/list`
  (with enable state) and a `skills/changed` notification. We deliberately do not
  speak it: it is flagged experimental, costs a JSON-RPC handshake per query, and
  the directory scan answers the drawer's question without one. The single thing
  the scan cannot recover is a skill disabled through the Codex TUI, whose state
  is persisted neither in `config.toml` nor in the `CODEX_HOME` state database.
- An inventory describes **the disk now**, not what a running CLI loaded at
  startup. `added_after_start` marks entries newer than the session's agent run,
  so a skill the live process cannot possibly know about is legible as such.
- **Claude's account-synced skills are read for the signed-in account only.**
  The store under `skills/synced/` keeps one bucket per account the CLI has
  been signed in as, and the CLI reads exactly one: the account its global
  config (`oauthAccount`) names. What can still withhold the whole store -
  managed policy, a `--settings` file, the organization's server-side switch -
  is not on disk, so it is not seen here.

Roots are verified against Claude Code 2.1.220 and Codex 0.145 (skills 0.146):
Codex reads repo skills from both `.codex/skills` and `.agents/skills` under its
cwd, and does *not* read `.claude/skills`. Claude surfaces `commands/*.md` in the
same list as skills, which is why command roots are scanned here too. The synced
store's layout and the bucket rule are verified against Claude Code 2.1.337.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
import tomllib
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, assert_never

from .adapters.claude import claude_data_home
from .adapters.codex import codex_data_home
from .harness import Backend, descriptor, is_agent_harness
from .ui_messages import ui_message

logger = logging.getLogger(__name__)

# Enough to cover any real frontmatter block without reading a whole skill body.
FRONTMATTER_BYTES = 16 * 1024
# A ceiling on one inventory. Nothing near this exists in practice; it is here so
# a symlinked or generated tree cannot turn a drawer click into an unbounded read.
MAX_SKILLS = 500
# Claude namespaces nested command files (`commands/git/sync.md` -> `/git:sync`).
MAX_COMMAND_DEPTH = 3
# Collapses the burst of requests a drawer open produces without holding a result
# long enough to be wrong: skills change on the order of days, and a scan is a few
# dozen stats. Bypassed by an explicit refresh.
CACHE_TTL_SECONDS = 10.0

_KEY = re.compile(r"[A-Za-z0-9_.-]+\Z")
_SCOPE_RANK = {"project": 0, "user": 1, "plugin": 2, "system": 3}

# Claude Code's account-skills sync store (verified against Claude Code 2.1.337).
# `<skills root>/synced/` is not a skill and the CLI never loads it as one: it is a
# store holding one bucket per account the CLI has been signed in as, named
# `<organizationUuid>_<accountUuid>` in lowercase, each announced by an empty
# `.bucket-<bucket>` marker file beside it. The CLI reads only the signed-in
# account's bucket and names every skill in it `anthropic-skills:<directory>`; the
# bare `/<directory>` is an alias it withdraws whenever another command claims that
# name, so the namespaced form is the one that always works.
CLAUDE_SYNC_ROOT = "synced"
CLAUDE_SYNCED_NAMESPACE = "anthropic-skills"
CLAUDE_SYNCED_ORIGIN = "account-synced skills"
_SYNC_BUCKET_MARKER = ".bucket-"
# The account half of a bucket whose token was injected without an account id.
_SYNC_UNBOUND_ACCOUNT = "unbound"
_UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\Z", re.IGNORECASE)
# Format characters the CLI strips before it compares a directory name to `synced`.
_NAME_INVISIBLES = re.compile("[‌-‏‪-‮⁪-⁯﻿]")


@dataclass(frozen=True, slots=True)
class SkillRoot:
    """One directory the CLI reads, reported whether or not it exists.

    Returned even when empty: a root that silently stopped being scanned (a CLI
    update moving one, a Project opened from the wrong cwd) is otherwise
    indistinguishable from a root with nothing in it.
    """

    path: str
    scope: str
    kind: str
    origin: str
    exists: bool
    count: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "scope": self.scope,
            "kind": self.kind,
            "origin": self.origin,
            "exists": self.exists,
            "count": self.count,
        }


@dataclass(slots=True)
class DiscoveredSkill:
    name: str
    description: str
    path: str
    scope: str
    origin: str
    kind: str
    invocation: str
    mtime: float
    # Codex only: `policy.allow_implicit_invocation: false` keeps a skill out of
    # the model's list while leaving it invocable by name. Claude has no
    # equivalent, so its skills are always implicit.
    implicit: bool = True
    display_name: str | None = None
    short_description: str | None = None
    # Set on the loser of a name collision, naming the root that wins.
    shadowed_by: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "path": self.path,
            "scope": self.scope,
            "origin": self.origin,
            "kind": self.kind,
            "invocation": self.invocation,
            "mtime": self.mtime,
            "implicit": self.implicit,
            "display_name": self.display_name,
            "short_description": self.short_description,
            "shadowed_by": self.shadowed_by,
        }


@dataclass(slots=True)
class SkillInventory:
    backend: str
    cwd: str
    generated_at: float
    roots: list[SkillRoot] = field(default_factory=list)
    skills: list[DiscoveredSkill] = field(default_factory=list)
    errors: list[dict[str, str]] = field(default_factory=list)
    truncated: bool = False
    # Installed but switched off in settings, so not scanned. Named rather than
    # dropped: "my plugin's skill is missing" has exactly one honest answer.
    skipped_plugins: list[str] = field(default_factory=list)
    builtin_skills_hidden: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "backend": self.backend,
            "cwd": self.cwd,
            "generated_at": self.generated_at,
            "roots": [root.to_dict() for root in self.roots],
            "skills": [skill.to_dict() for skill in self.skills],
            "errors": list(self.errors),
            "truncated": self.truncated,
            "skipped_plugins": list(self.skipped_plugins),
            "builtin_skills_hidden": self.builtin_skills_hidden,
        }


def _unquote(value: str) -> str:
    text = value.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in {'"', "'"}:
        return text[1:-1]
    return text


def parse_yaml_head(text: str) -> dict[str, str]:
    """Parse the flat, at-most-one-level-nested YAML a skill's metadata uses.

    Deliberately not a YAML parser. Skill frontmatter in the wild is `key: value`
    pairs plus one level of nesting (`metadata:`, `interface:`, `policy:`), and
    taking a YAML dependency to read four keys would be the wrong trade. Nested
    keys flatten to `parent.child`; an indented line that is not itself a key
    folds into the previous value, the way a plain scalar continuation does.

    A description containing a colon parses correctly (the split is on the first
    one, and a key may not contain spaces), which is the case that would
    otherwise corrupt half the descriptions in a real skills directory.
    """
    out: dict[str, str] = {}
    parent: str | None = None
    last: str | None = None
    for raw in text.splitlines():
        stripped = raw.strip()
        if stripped in {"---", "..."}:
            break
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip(" \t"))
        key, sep, value = stripped.partition(":")
        if sep and _KEY.fullmatch(key.strip()):
            name = key.strip()
            full = name if indent == 0 or not parent else f"{parent}.{name}"
            if indent == 0:
                parent = name if not value.strip() else None
            out[full] = _unquote(value)
            last = full
        elif last and indent > 0:
            out[last] = f"{out[last]} {_unquote(stripped)}".strip()
    return out


def parse_frontmatter(text: str) -> dict[str, str]:
    """Parse a `---`-delimited frontmatter block; `{}` when there is none."""
    lines = text.lstrip("﻿").splitlines()
    if not lines or lines[0].strip() != "---":
        return {}
    return parse_yaml_head("\n".join(lines[1:]))


def _read_head(path: Path) -> str:
    with path.open("rb") as handle:
        return handle.read(FRONTMATTER_BYTES).decode("utf-8", "replace")


def _body_summary(text: str) -> str:
    """Description for a file whose frontmatter has none.

    Claude falls back to the body — a skill with no frontmatter at all still
    appears in its list, described by its opening heading — so this prefers the
    first heading and settles for the first prose line, in that order.
    """
    lines = text.lstrip("﻿").splitlines()
    if lines and lines[0].strip() == "---":
        for index in range(1, len(lines)):
            if lines[index].strip() in {"---", "..."}:
                lines = lines[index + 1 :]
                break
        else:
            lines = []
    prose = ""
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("#"):
            return stripped.lstrip("# ").strip()[:300]
        if stripped and not prose and not stripped.startswith(("<!--", "```")):
            prose = stripped[:300]
    return prose


def _codex_agent_meta(directory: Path) -> dict[str, str]:
    """Codex's per-skill display/policy sidecar (`agents/openai.yaml`)."""
    path = directory / "agents" / "openai.yaml"
    try:
        if not path.is_file():
            return {}
        return parse_yaml_head(_read_head(path))
    except OSError:
        return {}


def _is_claude_sync_root(name: str) -> bool:
    """Whether a skills-root entry is Claude's sync store rather than a skill.

    Folded the way the CLI folds a name before making the same comparison:
    trailing dots and spaces dropped, invisible format characters removed, NFD,
    then upper- and lower-cased, so `Synced` on a case-insensitive volume is the
    store as well.
    """
    stripped = _NAME_INVISIBLES.sub("", name.rstrip(". ")).replace("ẞ", "\xdf")
    return unicodedata.normalize("NFD", stripped).upper().lower() == CLAUDE_SYNC_ROOT


def _scan_skill_root(
    directory: Path,
    scope: str,
    origin: str,
    vendor: str,
    errors: list[dict[str, str]],
    *,
    skip_sync_root: bool = False,
    namespace: str | None = None,
) -> list[DiscoveredSkill]:
    """List one skills directory.

    The two CLIs disagree about what names a skill, and the disagreement is not
    cosmetic — it decides what the drawer types into the terminal. Claude keys a
    skill by its **directory** name (a `~/.claude/skills/CreateSkill` declaring
    `name: skill-creator` is invoked as `/CreateSkill`), while Codex keys it by
    the **frontmatter** name (verified by probing both CLIs with a skill whose
    two names differ). Getting this backwards produces a button that types a
    command the agent does not have.

    `skip_sync_root` is set for a Claude skills root, whose `synced` entry is the
    account-skills store and not a skill missing its manifest. `namespace` is
    set for a synced bucket: the CLI calls those skills `<namespace>:<directory>`
    and never writes a directory whose name holds a `:`, so such an entry is not
    one of its skills.
    """
    # Declared on the descriptor, because the browser needs the same answer: pi
    # prompt templates and opencode commands are typed as `/<name>`, Codex keeps
    # `$`, and omp namespaces its skills under `/skill:`. Computing it here as well
    # is how the command rail came to type `/name` into an omp pane.
    prefix = descriptor(vendor).skill_invocation_prefix
    found: list[DiscoveredSkill] = []
    try:
        entries = sorted(directory.iterdir(), key=lambda item: item.name.lower())
    except OSError as exc:
        errors.append(
            {"path": str(directory), "message": ui_message("agent_skills.7c30277300", value1=exc)}
        )
        return found
    for entry in entries:
        # A leading dot is how Codex hides its own bundled tree inside the user
        # root (`skills/.system`), which is scanned separately as its own scope.
        if entry.name.startswith(".") or not entry.is_dir():
            continue
        if skip_sync_root and _is_claude_sync_root(entry.name):
            continue
        if namespace is not None and ":" in entry.name:
            continue
        manifest = entry / "SKILL.md"
        if not manifest.is_file():
            errors.append({"path": str(entry), "message": ui_message("agent_skills.bc51232416")})
            continue
        try:
            head = _read_head(manifest)
            mtime = manifest.stat().st_mtime
        except OSError as exc:
            errors.append(
                {
                    "path": str(manifest),
                    "message": ui_message("agent_skills.7c30277300", value1=exc),
                }
            )
            continue
        meta = parse_frontmatter(head)
        name = entry.name if vendor == "claude" else (meta.get("name") or entry.name)
        if namespace is not None:
            name = f"{namespace}:{name}"
        description = meta.get("description") or _body_summary(head)
        if not description:
            errors.append({"path": str(manifest), "message": ui_message("agent_skills.e15943a57e")})
        sidecar = _codex_agent_meta(entry) if vendor == "codex" else {}
        found.append(
            DiscoveredSkill(
                name=name,
                description=description,
                path=str(manifest),
                scope=scope,
                origin=origin,
                kind="skill",
                invocation=f"{prefix}{name}",
                mtime=mtime,
                implicit=sidecar.get("policy.allow_implicit_invocation", "true").strip().lower()
                != "false",
                display_name=sidecar.get("interface.display_name") or None,
                short_description=(
                    sidecar.get("interface.short_description")
                    or meta.get("metadata.short-description")
                    or None
                ),
            )
        )
    return found


def _scan_command_root(
    directory: Path,
    scope: str,
    origin: str,
    errors: list[dict[str, str]],
) -> list[DiscoveredSkill]:
    """Claude's `commands/*.md`, which it surfaces in the same list as skills.

    Nested files are namespaced with `:` the way Claude invokes them, so
    `commands/git/sync.md` is `/git:sync`.
    """
    found: list[DiscoveredSkill] = []
    try:
        files = sorted(directory.rglob("*.md"), key=lambda item: str(item).lower())
    except OSError as exc:
        errors.append(
            {"path": str(directory), "message": ui_message("agent_skills.7c30277300", value1=exc)}
        )
        return found
    for path in files:
        try:
            parts = path.relative_to(directory).parts
        except ValueError:
            continue
        if len(parts) > MAX_COMMAND_DEPTH or any(part.startswith(".") for part in parts):
            continue
        try:
            head = _read_head(path)
            mtime = path.stat().st_mtime
        except OSError as exc:
            errors.append(
                {"path": str(path), "message": ui_message("agent_skills.7c30277300", value1=exc)}
            )
            continue
        meta = parse_frontmatter(head)
        name = ":".join([*parts[:-1], path.stem])
        found.append(
            DiscoveredSkill(
                name=name,
                description=meta.get("description") or _body_summary(head),
                path=str(path),
                scope=scope,
                origin=origin,
                kind="command",
                invocation=f"/{name}",
                mtime=mtime,
            )
        )
    return found


def _read_json(path: Path) -> dict[str, Any]:
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _enabled_plugins(claude_home: Path, cwd: Path) -> dict[str, bool]:
    """Merged `enabledPlugins`, user settings first so a Project can override."""
    merged: dict[str, bool] = {}
    for path in (
        claude_home / "settings.json",
        cwd / ".claude" / "settings.json",
        cwd / ".claude" / "settings.local.json",
    ):
        entries = _read_json(path).get("enabledPlugins")
        if isinstance(entries, dict):
            merged.update({str(key): bool(value) for key, value in entries.items()})
    return merged


def _claude_plugin_roots(claude_home: Path, cwd: Path) -> tuple[list[tuple[Path, str]], list[str]]:
    """(scannable skill dirs, ids skipped because they are switched off)."""
    installed = _read_json(claude_home / "plugins" / "installed_plugins.json").get("plugins")
    if not isinstance(installed, dict):
        return [], []
    enabled = _enabled_plugins(claude_home, cwd)
    roots: list[tuple[Path, str]] = []
    skipped: list[str] = []
    for plugin_id, records in sorted(installed.items()):
        if not enabled.get(str(plugin_id)):
            skipped.append(str(plugin_id))
            continue
        for record in records if isinstance(records, list) else []:
            install_path = record.get("installPath") if isinstance(record, dict) else None
            if isinstance(install_path, str) and install_path:
                roots.append((Path(install_path) / "skills", str(plugin_id).split("@")[0]))
    return roots, skipped


def _codex_enabled_plugins(codex_home: Path) -> dict[str, bool]:
    """`[plugins."<name>@<marketplace>"] enabled` out of `config.toml`."""
    try:
        parsed = tomllib.loads((codex_home / "config.toml").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    section = parsed.get("plugins")
    if not isinstance(section, dict):
        return {}
    return {
        str(key): bool(value.get("enabled")) if isinstance(value, dict) else bool(value)
        for key, value in section.items()
    }


def _codex_plugin_roots(codex_home: Path) -> tuple[list[tuple[Path, str]], list[str]]:
    """(scannable skill dirs, ids present in the cache but not installed).

    The plugin cache is a download area, not an install list: Codex ships several
    marketplace plugins into it that no session ever loads (this machine cached
    seven, carrying 25 skills between them). Gating on `config.toml` is what keeps
    the drawer from advertising `$spreadsheet` to an agent that has never heard of
    it. Only the newest cached version of an enabled plugin is scanned.
    """
    cache = codex_home / "plugins" / "cache"
    enabled = _codex_enabled_plugins(codex_home)
    newest: dict[str, Path] = {}
    skipped: set[str] = set()
    try:
        # marketplace / plugin / version / skills
        candidates = sorted(cache.glob("*/*/*/skills"))
    except OSError:
        return [], []
    for path in candidates:
        if not path.is_dir():
            continue
        marketplace, plugin = path.parts[-4], path.parts[-3]
        plugin_id = f"{plugin}@{marketplace}"
        if not enabled.get(plugin_id):
            skipped.add(plugin_id)
            continue
        current = newest.get(plugin_id)
        if current is None or path.stat().st_mtime > current.stat().st_mtime:
            newest[plugin_id] = path
    return (
        [(path, plugin_id.split("@")[0]) for plugin_id, path in sorted(newest.items())],
        sorted(skipped),
    )


_SyncedOutcome = Literal["no_store", "sync_off", "no_account", "unmarked", "listed"]


@dataclass(frozen=True, slots=True)
class _SyncedStore:
    """What Claude's account-skills store resolved to for one scan.

    `bucket` is set only when the CLI would read it: a store exists, sync is not
    switched off, the signed-in account resolves, and its marker is present.
    `buckets` counts every account's bucket on disk, for the log line.
    """

    outcome: _SyncedOutcome
    buckets: int = 0
    bucket: Path | None = None


def _uuid(value: object) -> str | None:
    """`value` lowercased when it is UUID-shaped, the check the CLI applies to both halves."""
    return value.lower() if isinstance(value, str) and _UUID.match(value) else None


def _is_sync_bucket_name(name: str) -> bool:
    organization, _, account = name.partition("_")
    return (
        _uuid(organization) is not None
        and "_" not in account
        and (account == _SYNC_UNBOUND_ACCOUNT or _uuid(account) is not None)
    )


def _claude_global_config(claude_home: Path) -> Path:
    """The file holding the CLI's `oauthAccount`, for the config dir `claude_home`.

    The CLI keeps it in `$CLAUDE_CONFIG_DIR/.claude.json` when that variable is set
    and in `~/.claude.json`, beside the default `~/.claude`, otherwise; a non-empty
    legacy `<config dir>/.config.json` wins over either, as it does in the CLI.
    """
    legacy = claude_home / ".config.json"
    try:
        if legacy.is_file() and legacy.stat().st_size > 0:
            return legacy
    except OSError:
        pass
    if os.environ.get("CLAUDE_CONFIG_DIR"):
        return claude_home / ".claude.json"
    return claude_home.parent / ".claude.json"


def _claude_sync_bucket(config: Mapping[str, Any], environ: Mapping[str, str]) -> str | None:
    """The bucket name the signed-in CLI reads, or None when it reads none.

    The CLI's own resolution: the organization is `CLAUDE_CODE_ORGANIZATION_UUID`
    when that is set and `oauthAccount.organizationUuid` otherwise. The account is
    `oauthAccount.accountUuid` for a stored login; for a token injected through the
    environment it is `CLAUDE_CODE_ACCOUNT_UUID`, or `unbound` without one. A half
    that is not UUID-shaped means no bucket, as it does there.
    """
    block = config.get("oauthAccount")
    profile: Mapping[str, Any] = block if isinstance(block, dict) else {}
    organization = _uuid(
        environ["CLAUDE_CODE_ORGANIZATION_UUID"]
        if "CLAUDE_CODE_ORGANIZATION_UUID" in environ
        else profile.get("organizationUuid")
    )
    if organization is None:
        return None
    if environ.get("CLAUDE_CODE_OAUTH_TOKEN") or environ.get(
        "CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR"
    ):
        account = _uuid(environ.get("CLAUDE_CODE_ACCOUNT_UUID")) or _SYNC_UNBOUND_ACCOUNT
    else:
        stored = _uuid(profile.get("accountUuid"))
        if stored is None:
            return None
        account = stored
    return f"{organization}_{account}"


def _claude_skills_sync_off(claude_home: Path, cwd: Path) -> bool:
    """`syncClaudeAiSkills: false` in the user or the local settings vetoes the store.

    Those are the two layers the CLI consults that a disk read can see; managed
    policy, a `--settings` file and the organization's server-side switch can veto
    it as well, and none of them is visible here.
    """
    return any(
        _read_json(path).get("syncClaudeAiSkills") is False
        for path in (claude_home / "settings.json", cwd / ".claude" / "settings.local.json")
    )


def _claude_synced_store(claude_home: Path, cwd: Path) -> _SyncedStore:
    """Resolve which account bucket, if any, the CLI reads under `skills/synced/`.

    Conservative wherever the CLI's own answer cannot be reproduced: no signed-in
    account or no marker means no bucket, so the inventory never lists another
    account's skills, and an unresolved store is never an error - every account
    the CLI has seen leaves a bucket behind, and a fresh home gets an empty store.
    """
    root = claude_home / "skills" / CLAUDE_SYNC_ROOT
    try:
        buckets = sum(
            1 for entry in root.iterdir() if entry.is_dir() and _is_sync_bucket_name(entry.name)
        )
    except OSError:
        return _SyncedStore("no_store")
    if _claude_skills_sync_off(claude_home, cwd):
        return _SyncedStore("sync_off", buckets)
    bucket = _claude_sync_bucket(_read_json(_claude_global_config(claude_home)), os.environ)
    if bucket is None:
        return _SyncedStore("no_account", buckets)
    if not (root / f"{_SYNC_BUCKET_MARKER}{bucket}").is_file():
        return _SyncedStore("unmarked", buckets)
    return _SyncedStore("listed", buckets, root / bucket)


def _log_synced_store(claude_home: Path, store: _SyncedStore, listed: int) -> None:
    """One line per scan that met a store; never the bucket, which names the account.

    INFO when buckets exist and none was listed, because that is the line someone
    reading "my synced skills are missing" needs; DEBUG for the ordinary outcomes.
    """
    if store.outcome == "no_store":
        return
    quiet = store.outcome == "listed" or store.buckets == 0
    logger.log(
        logging.DEBUG if quiet else logging.INFO,
        "claude synced skills store scanned",
        extra={
            "synced_root": str(claude_home / "skills" / CLAUDE_SYNC_ROOT),
            "outcome": store.outcome,
            "buckets": store.buckets,
            "synced_skills": listed,
        },
    )


def _claude_inventory(cwd: Path, claude_home: Path, now: float) -> SkillInventory:
    inventory = SkillInventory(
        backend="claude", cwd=str(cwd), generated_at=now, builtin_skills_hidden=True
    )
    plugin_roots, skipped = _claude_plugin_roots(claude_home, cwd)
    inventory.skipped_plugins = skipped
    plan: list[tuple[Path, str, str, str]] = [
        (cwd / ".claude" / "skills", "project", "skill", "project skills"),
        (cwd / ".claude" / "commands", "project", "command", "project commands"),
        (claude_home / "skills", "user", "skill", "user skills"),
        (claude_home / "commands", "user", "command", "user commands"),
    ]
    plan.extend((path, "plugin", "skill", f"plugin: {label}") for path, label in plugin_roots)
    for directory, scope, kind, origin in plan:
        exists = directory.is_dir()
        found: list[DiscoveredSkill] = []
        if exists and kind == "command":
            found = _scan_command_root(directory, scope, origin, inventory.errors)
        elif exists:
            found = _scan_skill_root(
                directory,
                scope,
                origin,
                "claude",
                inventory.errors,
                skip_sync_root=scope != "plugin",
            )
        inventory.roots.append(SkillRoot(str(directory), scope, kind, origin, exists, len(found)))
        inventory.skills.extend(found)
    store = _claude_synced_store(claude_home, cwd)
    synced: list[DiscoveredSkill] = []
    if store.bucket is not None:
        exists = store.bucket.is_dir()
        if exists:
            synced = _scan_skill_root(
                store.bucket,
                "user",
                CLAUDE_SYNCED_ORIGIN,
                "claude",
                inventory.errors,
                namespace=CLAUDE_SYNCED_NAMESPACE,
            )
        inventory.roots.append(
            SkillRoot(
                str(store.bucket), "user", "skill", CLAUDE_SYNCED_ORIGIN, exists, len(synced)
            )
        )
        inventory.skills.extend(synced)
    _log_synced_store(claude_home, store, len(synced))
    return inventory


def _codex_inventory(cwd: Path, codex_home: Path, now: float) -> SkillInventory:
    inventory = SkillInventory(backend="codex", cwd=str(cwd), generated_at=now)
    plan: list[tuple[Path, str, str]] = [
        (cwd / ".codex" / "skills", "project", "project .codex/skills"),
        (cwd / ".agents" / "skills", "project", "project .agents/skills"),
        (codex_home / "skills", "user", "user skills"),
        (codex_home / "skills" / ".system", "system", "bundled skills"),
    ]
    plugin_roots, skipped = _codex_plugin_roots(codex_home)
    inventory.skipped_plugins = skipped
    plan.extend((path, "plugin", f"plugin: {label}") for path, label in plugin_roots)
    for directory, scope, origin in plan:
        exists = directory.is_dir()
        found: list[DiscoveredSkill] = []
        if exists:
            found = _scan_skill_root(directory, scope, origin, "codex", inventory.errors)
        inventory.roots.append(
            SkillRoot(str(directory), scope, "skill", origin, exists, len(found))
        )
        inventory.skills.extend(found)
    return inventory


def _project_ancestors(cwd: Path) -> list[Path]:
    """OMP's closest-first project walk, stopping at the repository root."""
    result: list[Path] = []
    current = cwd
    # unsupervised-loop-ok: finite synchronous parent walk ending at a repository or volume root.
    while True:
        result.append(current)
        if (current / ".git").exists() or current.parent == current:
            return result
        current = current.parent


def _omp_inventory(cwd: Path, omp_home: Path, now: float) -> SkillInventory:
    """Mirror OMP's authored-skill providers without invoking its TUI."""
    inventory = SkillInventory(backend="omp", cwd=str(cwd), generated_at=now)
    user_home = Path.home()
    # The flag marks Claude's own roots, whose `synced` entry is Claude's
    # account-skills store: not a skill, and not one OMP loads either.
    plan: list[tuple[Path, str, str, bool]] = []
    for ancestor in _project_ancestors(cwd):
        plan.extend(
            (
                (ancestor / ".omp" / "skills", "project", "OMP project skills", False),
                (ancestor / ".claude" / "skills", "project", "Claude project skills", True),
                (ancestor / ".agent" / "skills", "project", "Agent Skills project root", False),
                (ancestor / ".agents" / "skills", "project", "Agent Skills project root", False),
            )
        )
    plan.extend(
        (
            (cwd / ".codex" / "skills", "project", "Codex project skills", False),
            (cwd / ".github" / "skills", "project", "GitHub Copilot project skills", False),
            (omp_home / "skills", "user", "OMP user skills", False),
            (user_home / ".claude" / "skills", "user", "Claude user skills", True),
            (user_home / ".codex" / "skills", "user", "Codex user skills", False),
            (user_home / ".agent" / "skills", "user", "Agent Skills user root", False),
            (user_home / ".agents" / "skills", "user", "Agent Skills user root", False),
            (omp_home / "managed-skills", "system", "OMP managed skills", False),
        )
    )
    seen: set[str] = set()
    for directory, scope, origin, claude_root in plan:
        identity = str(directory.resolve(strict=False)).casefold()
        if identity in seen:
            continue
        seen.add(identity)
        exists = directory.is_dir()
        found = (
            _scan_skill_root(
                directory,
                scope,
                origin,
                "omp",
                inventory.errors,
                skip_sync_root=claude_root,
            )
            if exists
            else []
        )
        inventory.roots.append(
            SkillRoot(str(directory), scope, "skill", origin, exists, len(found))
        )
        inventory.skills.extend(found)
    return inventory


def _pi_inventory(cwd: Path, pi_home: Path, now: float) -> SkillInventory:
    """pi's slash-invocable surface: prompt templates.

    Paths from pi 0.84.1's own bundled docs, not the web.

    pi's *skills* are deliberately excluded even though their roots are known
    (`~/.pi/agent/skills/`, `~/.agents/skills/`, `.pi/skills/`, and
    `.agents/skills/` walked to the git root). This inventory feeds a surface
    that *types a command*, and a pi skill has no command to type: it implements
    the Agent Skills standard, where the model decides to invoke a skill rather
    than the user naming it. Listing them would produce exactly the broken button
    `_scan_skill_root` already warns about. Prompt templates are the surface a pi
    user actually types, so they are what appears here.

    Claude and Codex roots are absent for a second reason: unlike oh-my-pi,
    upstream pi does not import them automatically. A user opts in through the
    `skills` array in pi's own settings, which mux does not read or infer.
    """
    inventory = SkillInventory(backend="pi", cwd=str(cwd), generated_at=now)
    plan: list[tuple[Path, str, str]] = [
        (pi_home / "prompts", "user", "pi prompt templates"),
        (cwd / ".pi" / "prompts", "project", "pi project prompt templates"),
    ]
    return _collect_skill_roots(inventory, plan, "pi")


def _opencode_inventory(cwd: Path, now: float) -> SkillInventory:
    """opencode's slash-invocable surface: commands.

    A command is a flat `.md` whose file name is the command, invoked as
    `/<name>`.

    Skills and agents are excluded for the same reason as pi's skills. opencode
    does search six skill roots (its own, Claude's, and the shared `.agents`,
    project and global), but a skill there is model-invoked, and an agent is
    selected with `--agent` at launch rather than typed mid-session. Neither is a
    command, and this inventory's consumer types what it lists.
    """
    inventory = SkillInventory(backend="opencode", cwd=str(cwd), generated_at=now)
    user_config = Path.home() / ".config" / "opencode"
    plan: list[tuple[Path, str, str]] = [
        (cwd / ".opencode" / "commands", "project", "opencode project commands"),
        (user_config / "commands", "user", "opencode user commands"),
    ]
    return _collect_skill_roots(inventory, plan, "opencode")


def _agy_inventory(cwd: Path, now: float) -> SkillInventory:
    """agy's typed surface: skills, invoked as `/<name>` at the start of a message.

    Named by frontmatter `name`, falling back to the folder, which is the CLI's own
    rule since it stopped naming every nameless skill `SKILL`. Only the workspace
    root is listed because it is the one measured: agy also loads plugin skills
    and anything a `skills.json` names, neither of which is a directory mux can
    enumerate without re-implementing the CLI's manifest resolution.
    """
    inventory = SkillInventory(backend="agy", cwd=str(cwd), generated_at=now)
    plan: list[tuple[Path, str, str]] = [
        (cwd / ".agents" / "skills", "project", "agy workspace skills"),
    ]
    return _collect_skill_roots(inventory, plan, "agy")


def _collect_skill_roots(
    inventory: SkillInventory, plan: list[tuple[Path, str, str]], vendor: str
) -> SkillInventory:
    """Scan each planned root once, recording it whether or not it exists.

    Absent roots are still reported: "mux looked here and found nothing" is a
    different statement from "mux never looked", and the Agent Environment
    surface is the place that distinction has to survive.
    """
    seen: set[str] = set()
    for directory, scope, origin in plan:
        identity = str(directory.resolve(strict=False)).casefold()
        if identity in seen:
            continue
        seen.add(identity)
        exists = directory.is_dir()
        found = (
            _scan_skill_root(directory, scope, origin, vendor, inventory.errors) if exists else []
        )
        inventory.roots.append(
            SkillRoot(str(directory), scope, "skill", origin, exists, len(found))
        )
        inventory.skills.extend(found)
    return inventory


def _resolve(inventory: SkillInventory) -> SkillInventory:
    """Order by scope, then mark name collisions and apply the ceiling."""
    inventory.skills.sort(key=lambda skill: (_SCOPE_RANK.get(skill.scope, 9), skill.name.lower()))
    winners: dict[str, DiscoveredSkill] = {}
    for skill in inventory.skills:
        key = f"{skill.kind}:{skill.name}"
        winner = winners.get(key)
        if winner is None:
            winners[key] = skill
        else:
            skill.shadowed_by = winner.origin
    if len(inventory.skills) > MAX_SKILLS:
        inventory.skills = inventory.skills[:MAX_SKILLS]
        inventory.truncated = True
    return inventory


_CACHE: dict[tuple[str, str, str], tuple[float, dict[str, Any]]] = {}


def discover_skills(
    backend: Backend,
    cwd: Path | str,
    *,
    claude_home: Path | None = None,
    codex_home: Path | None = None,
    omp_home: Path | None = None,
    now: float | None = None,
    refresh: bool = False,
) -> dict[str, Any]:
    """Scan the roots `backend` reads from `cwd` and return a JSON-ready payload.

    Blocking (a few dozen stats and small reads); call it off the event loop.
    Results are cached per (backend, cwd, home) for `CACHE_TTL_SECONDS`, which
    collapses a drawer open into one scan without letting a stale answer outlive
    the click that follows it.
    """
    if not is_agent_harness(backend):
        raise ValueError(ui_message("agent_skills.ccbcbe3eb3"))
    moment = time.time() if now is None else now
    root = Path(cwd)
    if backend == "claude":
        home = claude_home or claude_data_home()
    elif backend == "codex":
        home = codex_home or codex_data_home()
    elif backend == "omp":
        home = omp_home or descriptor("omp").data_home()
    elif backend == "pi":
        home = descriptor("pi").data_home()
    elif backend == "opencode":
        home = descriptor("opencode").data_home()
    elif backend == "agy":
        home = descriptor("agy").data_home()
    elif backend == "shell":
        raise ValueError(ui_message("agent_skills.eafb4c4c68"))
    else:
        assert_never(backend)
    key = (backend, str(root), str(home))
    cached = _CACHE.get(key)
    if cached and not refresh and moment - cached[0] < CACHE_TTL_SECONDS:
        return cached[1]
    if backend == "claude":
        inventory = _claude_inventory(root, home, moment)
    elif backend == "codex":
        inventory = _codex_inventory(root, home, moment)
    elif backend == "omp":
        inventory = _omp_inventory(root, home, moment)
    elif backend == "pi":
        inventory = _pi_inventory(root, home, moment)
    elif backend == "opencode":
        inventory = _opencode_inventory(root, moment)
    elif backend == "agy":
        inventory = _agy_inventory(root, moment)
    elif backend == "shell":
        raise AssertionError("shell backend rejected before skill dispatch")
    else:
        assert_never(backend)
    payload = _resolve(inventory).to_dict()
    _CACHE[key] = (moment, payload)
    return payload


def clear_cache() -> None:
    _CACHE.clear()
