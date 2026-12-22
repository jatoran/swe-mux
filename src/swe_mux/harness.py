from __future__ import annotations

import json
import os
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from enum import IntEnum
from pathlib import Path
from typing import Literal, TypeGuard

from .composer_input import DEFAULT_NEWLINE_KEYS
from .host_platform import IS_WINDOWS
from .ui_messages import ui_message

StateSource = Literal["hook", "transcript", "pty", "cli_state"]
# Where tokens, cost, and model come from. `transcript` parses the harness's own
# conversation file. `database` reads a harness-owned store instead: opencode
# maintains running totals on its `session` row, so measurement is one indexed
# read rather than a parse, with no byte offsets and no timestamp-derived
# liveness. Both are exact and native; the difference is the reader, not the
# confidence.
MeasurementSource = Literal["transcript", "database", "none"]
# The *shape* of a harness's conversation records, as distinct from the harness
# itself. Two harnesses share a dialect when one reader can parse both: pi and
# oh-my-pi forked from a common ancestor and still write the same
# `{"type":"session"}` header, `id`/`parentId` entry tree, and `usage`/`cost`
# block, so both declare `pi`.
#
# Every consumer that parses records dispatches on this rather than on the
# harness name. That is deliberate: a name-keyed `if/elif` chain has no
# exhaustiveness guard unless someone remembers to add `assert_never`, and the
# one place that forgot (`transcript_view`) silently rendered an empty
# Transcript tab for a newly added harness rather than failing. Dispatching on a
# closed dialect makes the compiler ask the question instead.
#
# `None` means the harness writes no parseable conversation records at all
# (opencode keeps its conversations as rows in `opencode.db`).
TranscriptDialect = Literal["claude", "codex", "pi", "opencode", "agy"]
ToolCatalogSource = Literal["documented_catalog", "runtime_dependent"]
# How, if at all, this harness can be asked which tools its configured MCP servers
# actually publish - the one question a passive configuration scan provably cannot
# answer, because the answer exists only inside a running MCP client.
#
# `live_process`  the running session itself reports it to swe-mux (an injected
#                 extension), so nothing is spawned and the reading is that
#                 session's own.
# `app_server`    a short-lived sidecar of the same CLI answers it over a control
#                 protocol.
# `client_dial`   the CLI offers no headless path at all, so the daemon dials the
#                 configured server itself with an MCP client. Strictly weaker
#                 evidence: it reaches neither account connectors nor plugin
#                 gating, and its health is not the running CLI's.
# `none`          nothing to ask. Reported as such rather than as an empty catalog,
#                 which would read as "this server publishes no tools".
#
# Declared here rather than in `mcp_tools.py` so adding a harness is a decision
# rather than a silent `none`. See `.docs/design/features/agent-environment.md`.
McpToolSource = Literal["live_process", "app_server", "client_dial", "none"]
Backend = Literal["shell", "claude", "codex", "omp", "pi", "opencode", "agy"]

#: Where swe-mux may install its own agent skill for a harness; see
#: `HarnessDescriptor.skill_install_roots` for what each kind resolves to.
SkillInstallRoot = Literal[
    "project-claude", "project-agents", "user-data-home", "user-agents", "user-gemini-config"
]
AdapterFamily = Literal["claude", "codex", "omp", "pi", "opencode", "agy"]
# How a harness forks a conversation, for the harnesses that can.
#
# `transcript_fork` is mux's own: it writes a **new** conversation file holding the
# source conversation's records up to a chosen message and resumes that. The source
# file is opened read-only, no process is asked to participate, and the cut can land
# anywhere in the conversation rather than only at its end - so a session that is
# mid-turn, waiting on an approval, or already exited forks exactly as well as an
# idle one. It can branch from a *point*.
#
# `cli_fork` uses the CLI's explicit fork command to create a new conversation.
# It can only fork from now, because the CLI decides what the child inherits.
#
# `acp_fork` asks the CLI's own Agent Client Protocol server to copy the conversation
# up to a chosen turn (`acp_fork.py`). It is for a CLI whose conversation is a private
# database mux cannot write, and it needs no cooperation from the running pane, so it
# branches from a point and from a busy or ended session as `transcript_fork` does.
#
# `app_server_fork` asks Codex's app server for the copy (`codex_fork.py`). It branches
# from a chosen turn, and also from the middle of a running one, which it keeps and marks
# interrupted. A Codex too old for it falls back to `cli_fork`, which no harness declares.
#
# `None` means mux has no implemented strategy and the server refuses the request
# rather than reaching for a generic one: resuming a live conversation whose writer
# is still attached would interleave two writers into one session file.
BranchStrategy = Literal["transcript_fork", "cli_fork", "acp_fork", "app_server_fork"]
# The strategies that honour a chosen message rather than forking from now.
POINT_BRANCH_STRATEGIES: frozenset[BranchStrategy] = frozenset(
    {"transcript_fork", "acp_fork", "app_server_fork"}
)
# The strategies that can also copy a conversation exactly as it stands, without being
# told where to cut it. The rest are always cut somewhere, the newest place included.
WHOLE_BRANCH_STRATEGIES: frozenset[BranchStrategy] = frozenset({"app_server_fork", "cli_fork"})
MemoryInventoryKind = Literal["claude_project_markdown", "codex_feature_flag"]
# What puts a TUI's *own* scroll viewport back on its newest output, for a pane that
# can only track that viewport by dead reckoning (`trackAppTailDistance`).
#
# Scrolling is the only thing the browser can total, because it is the only thing the
# browser performs. Everything else that moves the application's viewport moves it
# behind the pane's back, and the estimate then describes a position the reader left -
# which is what keeps a jump-to-latest chip up over a viewport already on its tail.
#
# `submit` is the case that matters and the one that is observable from outside: a
# submitted prompt appends to the conversation and the CLI follows its own newest
# output, so the estimate is void the moment a submission is written. `input` is the
# stronger claim that *any* keystroke does it, and is deliberately not asserted for a
# harness whose composer has not been measured - it would take the chip down over a
# viewport that never moved. `none` is the honest answer for a TUI whose scroll
# behaviour on input is unknown, and it preserves the pre-existing behaviour exactly.
AppTailReset = Literal["none", "submit", "input"]


@dataclass(frozen=True, slots=True)
class ConversationDiscovery:
    """How mux finds conversations this harness wrote that mux did not run.

    Retroactive discovery is what puts a CLI's own past sessions into History, so it
    can be searched and resumed alongside the ones mux launched. It is a capability
    every harness has to answer, and answering it accidentally is the failure this
    declaration exists to stop: the scanner used to hold a hardcoded two-vendor
    tuple, so omp, pi, and opencode were silently undiscoverable with nothing saying
    so, in prose or in a test.

    `subdirectory` is relative to the harness's `data_home`, and `pattern` is the
    glob that matches one conversation inside it. `cwd_scoped` marks a layout that
    stores each conversation under a directory encoding its working directory, which
    lets a project-scoped backfill read a handful of directories instead of every
    conversation on the machine.

    `store` means the conversations are rows, found by querying rather than walking;
    the harness's `conversation_store_file` names the database.

    `compressed_suffix` marks a CLI that compresses cold conversations in place
    (`<file><suffix>` beside a removed `<file>`), which is read through
    `transcript_files` and reported under the plain name. Codex does this to every
    rollout a week after its last write, so without it discovery stops seeing a
    conversation exactly when it goes cold.

    `conversation_spans_files` marks a CLI that can continue one conversation in a
    new file, every file of which names the conversation; the newest (whose name sorts
    last) is the one it is read from, so discovery reports only that one. Codex does
    this on a resume, and reporting each file made every reconcile re-index such a
    conversation from its oldest part.

    `None` on the whole field is a *declared* refusal: mux does not discover this
    harness's past conversations, and the reason belongs beside the declaration.
    """

    subdirectory: tuple[str, ...] | None = None
    pattern: str | None = None
    cwd_scoped: bool = False
    store: bool = False
    compressed_suffix: str | None = None
    conversation_spans_files: bool = False

    def __post_init__(self) -> None:
        if self.store:
            if self.subdirectory is not None or self.pattern is not None:
                raise ValueError(ui_message("harness.ddff8aad96"))
        elif not self.subdirectory or not self.pattern:
            raise ValueError(ui_message("harness.660f11d073"))


@dataclass(frozen=True, slots=True)
class HeadlessProbes:
    """Non-interactive invocations the live conformance canary drives.

    Each is argv after the executable, with the prompt appended last. The canary runs
    a real authenticated CLI and replays what it wrote through the observer, so a CLI
    that changes its record shape or stops emitting a terminal signal is caught
    against the actual binary rather than against a fixture.

    Declared per harness because every CLI spells these differently, and declared
    *here* so the canary parametrizes from the registry: it used to name two vendors,
    which left three later harnesses with no live tier and nothing reporting the hole.

    `None` on a probe means the harness cannot be asked for that shape. That is a
    capability statement, not a deferral: pi ships no subagent tool, so a subagent
    canary for it would be asserting on behaviour that does not exist.
    """

    # One prompt, no tools at all. The baseline conformance run.
    read_only: tuple[str, ...] | None = None
    # One prompt with a read-only file or shell tool permitted, so the run produces
    # tool_use/tool_result records for the telemetry canary.
    read_tool: tuple[str, ...] | None = None
    # One prompt permitted to spawn a subagent, for the subagent-signal canary.
    subagent: tuple[str, ...] | None = None
    # One prompt permitted to write files, run shell commands, and run tests, so
    # the run produces the file_write/file_read/test_result Tier 0 facts the
    # automations canary replays through the deterministic detectors and the mux
    # cross-session memory tools. Distinct from `read_tool`, which permits only a
    # read: provenance and declared-vs-verified need a write and a test result,
    # not just a tool_use. `None` is a capability statement — the harness keeps no
    # transcript to replay (opencode), so the automations canary cannot drive it.
    automations: tuple[str, ...] | None = None


@dataclass(frozen=True, slots=True)
class MemoryInventory:
    """Stable learned-memory inventory a harness exposes to Agent Context.

    ``None`` on :class:`HarnessDescriptor` is a declared unsupported capability.
    A concrete kind names a measured resolver, never a guessed private store.
    ``detail`` is the honest unavailable explanation when that resolver cannot
    return files for the current installation.
    """

    kind: MemoryInventoryKind
    detail: str


# How a CLI's own "what models do I have" output is shaped. Declared rather than
# sniffed, because a parser that guesses returns *fewer* models on a layout it
# does not recognize, and a short list reads exactly like a small account.
#
# `qualified_lines`  one `provider/model` per line, nothing else (opencode).
# `selector_json`    a JSON document whose `models[]` entries carry the exact
#                    string the CLI's own model flag takes, in `selector` (omp).
# `provider_columns` a whitespace-aligned table with a `provider`/`model` header
#                    row; the id is the two columns joined by `/` (pi).
# `id_tab_label`     one model per line as `<id>\t<display label>`, no header; the id
#                    is the exact string the model flag takes (agy).
ModelCatalogFormat = Literal["qualified_lines", "selector_json", "provider_columns", "id_tab_label"]


@dataclass(frozen=True, slots=True)
class ModelCatalog:
    """How to ask one CLI which models it actually has.

    Advisory by construction. A catalogue answers "what is authenticated here
    right now", which no static declaration can, and it is the right thing to put
    in front of an agent that has to *choose* a model rather than confirm one.
    What it must never become is the gate: a catalogue lags every vendor release,
    so refusing a model for being absent from one would refuse models that work -
    the precise failure `ModelSelection` is built to avoid.
    """

    #: Appended to the CLI's own executable, so the command is the harness's.
    argv: tuple[str, ...]
    format: ModelCatalogFormat

    def __post_init__(self) -> None:
        if not self.argv:
            raise ValueError(ui_message("harness.808f6952ba"))


# How a CLI spells the models it accepts. The three are not styles; they are
# three different questions a name has to answer, and getting the question wrong
# either refuses a model that works or forwards one that cannot.
#
# `namespaced`   the CLI has its own short aliases and its own id namespace
#                (`claude --model opus`, `codex --model gpt-5.6-terra`). A name
#                belonging to another vendor is recognizably wrong.
# `qualified`    the CLI addresses models as `provider/model` and nothing else
#                (`opencode -m anthropic/claude-sonnet-4-5`). A bare name is
#                refused here, because the CLI refuses it too - measured
#                2026-08-29, unhelpfully: `opencode run --model <bogus>` exits 1
#                with an opaque `UnknownError` that never names the model.
# `pattern`      the CLI fuzzy-matches whatever it is given against its own
#                catalogue (`omp --model opus`, `pi --model gpt-5.4`), accepting
#                bare names, `provider/id`, and - for pi - a `:<thinking>` suffix.
#                There is no vocabulary to check against, so the gate is the shape
#                of the token alone, and *what it actually resolved to* is a
#                question only the running session can answer (`agreement`).
ModelVocabulary = Literal["namespaced", "qualified", "pattern"]
# What a session's observed model says about the one its launch asked for.
#
# `agreed`       the requested name appears in what the harness reports it ran.
# `divergent`    it does not. On a `pattern` harness that is a fuzzy match that
#                landed somewhere else; on any harness it is the launch flag not
#                having taken.
# `pending`      the session has not reported a model yet. Every harness reports
#                one only once a turn has produced usage, so this is the ordinary
#                state of a session that has not answered yet - never a fault.
# `unverifiable` the request named a *mode* rather than a model (`opusplan`), so
#                no observed id can confirm or refute it. Distinguished from
#                `divergent` deliberately: claiming a divergence that cannot be
#                proven is worse than admitting the question does not apply.
ModelAgreement = Literal["agreed", "divergent", "pending", "unverifiable"]
# A `provider/model` pair: exactly one slash, both halves non-empty. Anchored, so
# a bare name cannot pass for one.
_QUALIFIED_MODEL = re.compile(r"[a-z0-9][a-z0-9._\-\[\]:]*/[a-z0-9][a-z0-9._\-\[\]:]*")


@dataclass(frozen=True, slots=True)
class ModelSelection:
    """How a launch tells one CLI which model to run.

    Declared per harness because "takes a model flag" is not a property every
    agent CLI has, and assuming it fails in the expensive direction: the flag is
    handed to a CLI that does not know it, the CLI exits during startup, and the
    operator gets a pane that appears and dies instead of a sentence saying the
    model could not be chosen. ``None`` on :class:`HarnessDescriptor` is that
    sentence - a declared absence mux refuses on, not a silent default.

    Recognition is by **vocabulary**, never by an enumerated catalogue of
    released models. A catalogue lags every vendor release and would refuse a
    model that works, which is the failure `claude_models.py` already had to grow
    a family fallback to escape. A vocabulary check still catches the failure
    that matters here: a name meant for another harness - or for none - reaching
    a CLI that will die on it.

    What a vocabulary check cannot catch is a CLI that accepts anything and finds
    out later. Codex is that CLI (measured 2026-08-29: `codex exec --model
    <bogus>` warns "Model metadata not found. Defaulting to fallback metadata",
    sends the request anyway, and dies on the provider's 400), which is why the
    catalogue (`model_catalog.py`) and the observed-model check (:meth:`agreement`)
    exist beside this one rather than instead of it.
    """

    # Tokens that introduce the value, canonical first. Every entry is recognized
    # when an earlier argument slot's model is stripped, so a short form a user's
    # profile happens to use is replaced rather than left to fight with the
    # request's own flag.
    argv: tuple[str, ...]
    # Short names the CLI accepts *as* a model. These are the whole reason a
    # spoken "open an opus session" works without the operator knowing an id.
    aliases: frozenset[str]
    # Namespaces a full model id belongs to, canonical first. The first entry is
    # also what a family alias carrying a version suffix resolves into, so the
    # spoken "opus 5" becomes this harness's own spelling rather than being
    # refused for not looking like an id. Required for `namespaced`, and empty for
    # the other two, which have no namespace to check against.
    id_prefixes: tuple[str, ...]
    vocabulary: ModelVocabulary = "namespaced"
    # Value-token prefixes that set the model through the CLI's *generic* config
    # flag (Codex's `-c model=…`). Stripped together with the flag introducing
    # them, so "the request's model replaces the profile's" is true rather than
    # nearly true.
    config_prefixes: tuple[str, ...] = ()
    # Aliases naming a *mode* rather than a model, so no observed id can ever
    # confirm one. Kept apart from `aliases` because the difference is invisible
    # from outside: `opus` is checkable against what ran and `opusplan` is not,
    # and treating the second as the first reports a divergence against a session
    # that is doing exactly what it was asked to.
    unverifiable_aliases: frozenset[str] = frozenset()
    # How this CLI can be asked which models it actually has, or `None` when it
    # offers no such command. Discovery, never authority - see `model_catalog.py`.
    catalog: ModelCatalog | None = None

    def __post_init__(self) -> None:
        if not self.argv:
            raise ValueError(ui_message("harness.36e428e58b"))
        if self.vocabulary == "namespaced" and not self.id_prefixes:
            raise ValueError(ui_message("harness.e69c73c341"))
        if self.vocabulary != "namespaced" and self.id_prefixes:
            raise ValueError(ui_message("harness.4b2169a919", value1=self.vocabulary))
        if not self.unverifiable_aliases <= self.aliases:
            raise ValueError(ui_message("harness.5d6f98a06e"))

    def resolve(self, name: str) -> str | None:
        """The value the CLI is given for `name`, or ``None`` when unrecognized."""
        model = normalize_model_name(name)
        if not model:
            return None
        if model in self.aliases:
            return model
        if self.vocabulary == "qualified":
            return model if _QUALIFIED_MODEL.fullmatch(model) else None
        if self.vocabulary == "pattern":
            # Anything shaped like a model name is a pattern this CLI will try to
            # match, so there is nothing left here to refuse that
            # `normalize_model_name` has not refused already. Being honest about
            # that is the point: a namespace invented for a fuzzy matcher would
            # refuse working models while promising a check it cannot perform.
            return model
        if any(model.startswith(prefix) for prefix in self.id_prefixes):
            return model
        # "opus 5" is how an operator says `claude-opus-5`. A family alias with a
        # version suffix resolves into this harness's own namespace instead of
        # being refused for not being spelled as an id.
        family, _, suffix = model.partition("-")
        if suffix and family in self.aliases:
            return f"{self.id_prefixes[0]}{model}"
        return None

    @property
    def release_aliases(self) -> tuple[str, ...]:
        """Aliases that follow one model family to its newest release at every launch.

        The modes (`opusplan`, `default`) are left out: they name no family, so
        they are not an answer to "keep this on the latest Opus".
        """
        return tuple(sorted(self.aliases - self.unverifiable_aliases))

    def describe(self) -> str:
        """The accepted vocabulary, for a refusal the operator can act on."""
        if self.vocabulary == "qualified":
            return "a provider-qualified id such as anthropic/claude-sonnet-4-5"
        if self.vocabulary == "pattern":
            return (
                "a model name or pattern it fuzzy-matches, such as opus, gpt-5.4, or openai/gpt-5.4"
            )
        namespaces = ", ".join(self.id_prefixes)
        ids = f"a full model id beginning {namespaces}"
        if not self.aliases:
            return ids
        modes = "".join(f", {name}" for name in sorted(self.unverifiable_aliases))
        return (
            f"{', '.join(self.release_aliases)} (each runs its newest release){modes}, "
            f"or {ids} (which stays on that release)"
        )

    def agreement(self, requested: str, provider: str, observed: str) -> ModelAgreement:
        """Whether `observed` is what a launch asking for `requested` should get.

        Containment rather than equality, because every accepted spelling is
        *shorter* than what a harness reports running: an alias (`opus` ->
        `claude-opus-5`), a fuzzy pattern (`gpt-5.4` -> `openai/gpt-5.4`), and a
        qualified id whose provider the harness reports in its own field rather
        than inside the model string. Equality would call all three a divergence.

        The direction of the remaining error is deliberate. A false `agreed` costs
        one unnoticed model; a false `divergent` costs trust in every reading, and
        this check is worth nothing if it is not believed.
        """
        wanted = normalize_model_name(requested)
        if not wanted:
            return "unverifiable"
        if wanted in self.unverifiable_aliases:
            return "unverifiable"
        # pi carries the thinking level in the same token (`gpt-5.4:high`). It is a
        # setting rather than part of the id, and no harness reports it back.
        wanted = wanted.split(":", 1)[0]
        seen = str(observed or "").strip().lower()
        if not seen:
            return "pending"
        qualified = f"{str(provider or '').strip().lower()}/{seen}"
        return "agreed" if wanted in seen or wanted in qualified else "divergent"


# A model name after normalization: lowercase, no whitespace, and never opening
# with `-`, so a value that would read as another argument can never become one.
#
# `/`, `:` and `~` are inside the class because three of the five harnesses
# cannot spell a model without them: `anthropic/claude-sonnet-4-5` is opencode's
# only accepted form, pi appends `:<thinking>`, and omp's own listing routes
# through a second slash and a tilde (`openrouter/~anthropic/claude-opus-latest`).
# None of them weakens the guarantee that matters - the charset still excludes
# whitespace and the anchor still excludes a leading `-`, so this value cannot
# become a second flag, and it never reaches a shell for `~` to mean anything to.
# Shape rules that depend on where a `/` falls belong to the vocabulary
# (`_QUALIFIED_MODEL`), not here.
_MODEL_NAME = re.compile(r"[a-z0-9][a-z0-9._\-\[\]:/~]{0,79}")


def normalize_model_name(value: str) -> str:
    """Canonicalize a spoken or typed model name, or `""` when it is not one.

    Speech arrives as words, so "Opus" and "claude opus 5" have to become `opus`
    and `claude-opus-5` before anything can recognize them. The charset is closed
    and anchored deliberately: this value ends up as an argv token beside a flag,
    and the one thing it must never be able to do is turn into a second flag.
    """
    text = "-".join(str(value or "").strip().lower().split())
    return text if _MODEL_NAME.fullmatch(text) else ""


DataHomeResolver = Callable[[], Path]
ToolCatalog = tuple[tuple[str, str], ...]

# Claude, Codex, omp, and pi all mint UUID conversation ids.
_UUID_NATIVE_ID = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"


class HarnessLevel(IntEnum):
    """Derived product surface available for a harness."""

    launchable = 0
    identified = 1
    observed = 2
    hooked = 3
    managed = 4


@dataclass(frozen=True, slots=True)
class NativeTelemetry:
    """How this CLI is told to export OTLP to the daemon, measured on a real run.

    Declared here so the telemetry reducer asks the registry rather than naming a
    harness: a CLI with no entry exports nothing and is reported as unsupported,
    never given another vendor's exporter contract by default.
    """

    # `env` hands the exporter its OTEL_* environment; `config_arg` passes the
    # exporter as a configuration argument on the command line.
    transport: Literal["env", "config_arg"]
    # The CLI version the attribute set was captured from
    # (`tests/fixtures/telemetry/otlp-<name>-<version>.json`).
    measured_version: str
    # Call-id prefix under which a nested execution is reported beside the
    # model-facing call that dispatched it, or None when the provider reports
    # only one layer.
    runtime_call_id_prefix: str | None = None
    # Whether `api_request` events are HTTP plumbing (listings, connection
    # setup) rather than model requests; model traffic then completes elsewhere.
    http_requests_are_plumbing: bool = False
    # Whether the CLI also exports OTLP metrics to the daemon's metrics path.
    exports_metrics: bool = False
    # The facts the export was *measured* to carry, by the capability names the
    # ledger's quality view reports (`telemetry_otlp.CAPABILITIES`). A name absent
    # here is reported as unsupported for the harness rather than as missing on
    # every row, which is the difference between "the provider cannot say" and
    # "the provider said nothing this time".
    provides: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class HarnessDescriptor:
    """Declared identity and capabilities for one agent harness."""

    name: str
    display_name: str
    executable: str
    default_args: tuple[str, ...]
    data_home: DataHomeResolver
    adapter_family: AdapterFamily
    # Which record reader parses this harness's conversation. `None` for a
    # harness that writes no parseable transcript.
    transcript_dialect: TranscriptDialect | None
    # The shape a conversation id takes for this harness, as an anchored regex.
    #
    # A sanity filter on hook input, not identity logic: the ingress is
    # authenticated, but the id it carries still ends up in file paths and
    # database keys, so an unbounded value is not accepted. Declared per harness
    # because the shape is a genuine deviation — four harnesses mint UUIDs and
    # opencode mints `ses_<base62>`. It was previously a single hardcoded UUID
    # pattern, which silently refused every opencode id and left those sessions
    # permanently unbound with no error anywhere.
    native_id_pattern: str
    config_dir_name: str
    script_base_name: str
    rollout_file_prefix: str | None
    # The file under `data_home` holding conversations, for a harness that keeps
    # them in a store rather than one file per conversation. `None` for the
    # file-per-conversation harnesses, whose location is an adapter computation from
    # the conversation id and (sometimes) the working directory.
    #
    # Declared because two independent readers need it: the adapter, for exact token
    # and cost figures off the session row, and the transcript reader, for the
    # messages themselves.
    conversation_store_file: str | None
    # How mux finds this harness's past conversations. See :class:`ConversationDiscovery`.
    conversation_discovery: ConversationDiscovery | None
    reports_transcript_path: bool
    provider_account_management: bool
    hook_ordering_guarantee: bool
    # Whether the harness's TUI repaints or reflows content that already sits in
    # xterm scrollback (Codex reflows its normal-screen transcript on resize; OMP
    # continuously repaints its tail on the normal screen). The frontend keeps
    # such harnesses on the DOM renderer under the `auto` preference because
    # full-screen redraws can corrupt WebGL scrollback while the viewport is
    # off-tail. An alternate-screen TUI (Claude) never rewrites scrollback, so
    # it stays WebGL-eligible.
    repaints_scrollback: bool
    # Whether this harness lets a hook *answer* a permission request rather than
    # only observe one — i.e. whether it reads a decision back off the hook
    # command's stdout. Claude's `PermissionRequest` does (it fires only when a
    # prompt would be shown, carries `tool_name`/`tool_input`, and takes
    # `hookSpecificOutput.decision`); the others publish their permission events
    # on an observational bus with no return path, so for them the only lever is
    # spawn-time CLI configuration and the control-plane mode cannot exist.
    #
    # Declared rather than inferred because the failure is silent in the worst
    # direction: a harness wrongly marked capable would render an approval-mode
    # selector that changes nothing, and the operator would believe requests were
    # being answered while every one of them sat waiting.
    hook_approval_decisions: bool
    # The keystroke that accepts this CLI's permission dialog when its default
    # option is highlighted, or None when mux has not measured one.
    #
    # This is the *delivery* half of an approval mux has already decided through
    # `hook_approval_decisions`, for CLIs that publish the request but ignore the
    # answer. It is never a way to decide anything: nothing may be typed without a
    # matching structured request, so a trust dialog or a `/clear` confirmation —
    # neither of which raises a permission request — can never be answered here.
    #
    # Declared rather than assumed because "Enter accepts" is a measured property
    # of one CLI's dialog at one version, and the cost of it drifting is a
    # keystroke sent into whatever replaced the dialog. `tests/fixtures/pty_tails/`
    # pins the screens this is read against.
    approval_accept_key: str | None

    state_sources: tuple[StateSource, ...]
    measurement_source: MeasurementSource

    reports_conversation_rollover: bool
    assigns_conversation_id: bool
    resolves_transcript_by_cwd: bool

    # Argv tokens that immediately precede a conversation id, as the harness's own
    # CLI spells them. `spawn_id_argv` is how mux *dictates* an id at spawn (only a
    # harness with `assigns_conversation_id` has one); `resume_argv` is how the CLI
    # is asked to reopen an existing conversation.
    #
    # Declared rather than pattern-matched because three consumers need the same
    # answer and each used to re-derive it from strings: recovering a pane's
    # conversation id from its recorded argv, refusing a resume whose id is still a
    # placeholder, and rendering the human-pasteable resume command. The string
    # matching recognized Claude and Codex only, so the other three harnesses fell
    # into an `else` that quietly did nothing.
    spawn_id_argv: tuple[str, ...]
    resume_argv: tuple[str, ...]
    # What goes in front of a seed prompt, the one a new session runs as soon as it
    # starts (`SpawnRequest.seed_text`). Empty is a positional prompt, which is what
    # claude, codex, omp and pi take. Declared because a positional is not a prompt
    # everywhere, and getting it wrong ends the pane rather than the prompt: agy
    # refuses a positional with exit 2 ("Prompts are read only from -p/--print,
    # -i/--prompt-interactive, or stdin"), and opencode reads one as the project
    # directory to start in ("Failed to change directory to <cwd>\<prompt>").
    seed_prompt_argv: tuple[str, ...]
    # Argv this harness's adapter builds for itself, which a user-authored launch
    # profile may not set. Every entry is something mux depends on: the conversation
    # id it dictated, the per-session settings file carrying hook credentials, the
    # MCP registration, and the resume selector.
    #
    # Declared rather than inferred because the consequence of missing one is silent
    # and total. A profile that passes its own `--settings` replaces the file holding
    # this pane's hook identity, so the CLI runs, the pane looks healthy, and nothing
    # ever reports a turn: the session is unobserved for the rest of its life with no
    # error anywhere. Refusing the profile is the only point at which that is visible.
    #
    # An entry ending in `=` or `.` matches by prefix, which is how a value-carrying
    # config override is named without reserving the flag that introduces it. Codex
    # takes arbitrary `-c key=value` pairs and mux injects two of them, so `-c` itself
    # stays available and only `notify=` and `mcp_servers.mux.` are reserved.
    reserved_launch_args: tuple[str, ...]
    # How a launch names the model this CLI should run. See :class:`ModelSelection`.
    #
    # Deliberately **not** reserved argv: a launch profile setting `--model` is the
    # documented way to keep a "Claude (opus)" entry in the Run menu, and reserving
    # the flag would take that away. What a request-level model does instead is
    # *replace* whatever the profile set (`strip_model_args`), because two `--model`
    # flags on one command line is a per-CLI coin toss and "the request wins" has to
    # be a fact rather than a hope.
    #
    # `None` is a declared absence: mux has measured no model argument for this
    # harness, so a spawn asking for one is refused before anything starts rather
    # than started with a flag the CLI will reject.
    model_selection: ModelSelection | None
    # How a live conversation is forked, or `None` when mux implements no strategy.
    branch_strategy: BranchStrategy | None
    # The root instruction file this CLI reads from a project, and the directory
    # holding its user-level counterpart. `None` on both when mux has measured none,
    # which is a declared absence rather than an oversight: Agent Context lists no
    # instruction source for such a harness instead of guessing a filename.
    #
    # The user-level counterpart is its own home-relative path because no existing
    # field predicts it and every harness answers differently: Claude and Codex keep
    # it under `config_dir_name`, pi under its agent directory, oh-my-pi under
    # `~/.agent`, and opencode under `~/.config/opencode`.
    #
    # Home-relative rather than a resolver, because the reader of these files is
    # given the home to look under: tests point it at a temporary directory, which a
    # resolver reading the real environment would silently defeat. An env-relocated
    # data home is therefore not followed here, which is the behaviour Claude and
    # Codex already had.
    instruction_file_name: str | None
    global_instruction_parts: tuple[str, ...] | None
    # Stable learned-memory inventory, or None when none has been measured.
    # Agent Context enumerates this declaration for every harness so an absent
    # capability is visible as ``unsupported`` rather than as an omitted row.
    memory_inventory: MemoryInventory | None
    # What a user types to invoke an authored skill. Published to the browser so the
    # command rail stops re-deriving it: the rail's own copy knew `$` for Codex and
    # `/` for everything else, which types `/name` on oh-my-pi where the CLI wants
    # `/skill:name`.
    skill_invocation_prefix: str
    # The minimal covering set of skill roots swe-mux installs its own skill into
    # for this harness (`skill_install.py`), named by kind rather than by path so
    # one declaration serves project and user scope. It is deliberately *not* the
    # exhaustive list of roots the CLI reads - `agent_skills.py` owns that scan -
    # but every kind here must be one the CLI verifiably reads, because a write
    # into a root the CLI ignores is litter that teaches nothing. Kinds:
    # `project-claude` = `<cwd>/.claude/skills`, `project-agents` =
    # `<cwd>/.agents/skills` (the shared Agent Skills root), `user-data-home` =
    # `<data_home()>/skills`, `user-agents` = `~/.agents/skills`,
    # `user-gemini-config` = `~/.gemini/config/skills` (the Antigravity global
    # customization root, which its CLI and desktop app share).
    skill_install_roots: tuple[SkillInstallRoot, ...]
    # npm package prefix and entrypoint suffix, when the CLI ships as an npm package
    # whose `.cmd` shim resolves to a JS entrypoint. Used to recognize a harness from
    # an already-launched command line. `None` when unmeasured; recognition then falls
    # back to the executable name, which every harness declares.
    npm_entrypoint: tuple[str, str] | None
    # The PTY must launch this CLI's JS entrypoint directly instead of its `.cmd`
    # shim, because an argument it needs cannot survive cmd.exe. Codex passes a
    # JSON-valued `-c notify=...` that npm's batch shim mangles; every other
    # npm-shipped harness reads its shim generically, which is cheaper and needs no
    # knowledge of the package layout.
    requires_direct_entrypoint: bool
    # Non-interactive invocations the live conformance canary drives against the real
    # CLI. See :class:`HeadlessProbes`.
    headless_probes: HeadlessProbes
    # The native OTLP export contract, or None when none has been measured. See
    # :class:`NativeTelemetry`.
    native_telemetry: NativeTelemetry | None
    # The model-facing tool that runs code which itself dispatches runtime tool
    # calls (Codex's `exec`), so its transport is classified as code mode rather
    # than as a shell. None for a harness whose every model call is a direct call.
    code_mode_tool: str | None
    # Whether this CLI's tool hooks report the nested runtime execution rather than
    # the model-facing call. Codex fires PreToolUse/PostToolUse for the command its
    # code-mode `exec` dispatches, so a hook-observed call is a runtime-layer entity
    # and never a peer of the transcript's model-layer call.
    hook_reports_runtime_layer: bool

    submission: str
    root_completion: str
    screen: str

    # Whether this CLI publishes its own liveness to a state file mux reads. The
    # single home for that question: a consumer that hardcoded the Claude answer
    # gave every other harness Claude's veto semantics without saying so.
    publishes_cli_state: bool

    # --- Terminal surface traits -------------------------------------------------
    # Each answers a question the browser must ask before it can render a pane, and
    # each was previously a harness name compiled into the frontend. A new harness
    # declares them here and the browser reads them off the registry payload.
    #
    # `webgl_unsafe` is *not* `repaints_scrollback` and must not be merged with it.
    # `repaints_scrollback` excludes a harness from WebGL under the `auto` preference
    # and an explicit `webgl` preference overrides it. `webgl_unsafe` is absolute:
    # Claude's retained alternate screen and OMP's continuous tail repaint both leave
    # a live WebGL context intermittently mangled with no context-loss event to
    # recover from, so neither exposes the override.
    webgl_unsafe: bool
    # The TUI keeps its own scroll viewport, so reaching the newest output has to be
    # asked of the application as well as of xterm. False does not mean "never": a
    # pane that has negotiated mouse tracking is handed scroll gestures dynamically
    # and answers the same way at runtime.
    owns_scroll_viewport: bool
    # The desktop column envelope (`claude_max_columns`) applies to this harness.
    applies_width_envelope: bool
    # A published minimum column count below which desktop panes reduce the font
    # rather than accept a narrower grid. `None` when the vendor publishes none.
    min_desktop_columns: int | None
    # The CLI's startup palette probe accepts OSC 10/11 replies for a bounded
    # interval and treats a late reply as composer input, so such replies are dropped
    # rather than delivered.
    suppresses_late_color_response: bool
    # Rows this TUI scrolls for one wheel report, which is the unit a touch drag
    # forwarded to it has to be measured in. Most TUIs move one row per report;
    # Claude Code moves three. A larger multiplier is a measured application-input
    # trait, not something the browser may infer from the harness name.
    touch_scroll_rows_per_report: int
    # What returns this TUI's own scroll viewport to its newest output, other than the
    # scroll the browser forwards and can therefore total itself. See
    # :data:`AppTailReset`; `.docs/design/features/ui.md` carries the chip's rules.
    app_tail_reset: AppTailReset
    # The key sequence that discards this CLI's *whole* composer.
    #
    # Declared rather than assumed, because the obvious answer is wrong on the
    # harness most people use. Measured 2026-08-20 against Claude Code v2.1.238 on
    # a four-line draft: Ctrl+U killed one line and left the other three, and a
    # bare Esc did nothing at all; only a double Esc cleared it. Ctrl+U remains
    # right for the shells mux also drives and for every harness measured so far.
    #
    # Two consumers read this and must agree: the Action rail's Clear button sends
    # it, and `composer_input.py` decides from it whether a write emptied the
    # composer. A browser-side copy is what this field exists to prevent.
    composer_clear_keys: str
    # The key sequence that puts a newline *into* this CLI's composer instead of
    # submitting it.
    #
    # xterm.js encodes Enter as CR and speaks neither the kitty keyboard protocol
    # nor modifyOtherKeys, so Shift+Enter and Ctrl+Enter can never reach an agent:
    # both arrive as a plain submit. ESC+CR (Alt+Enter) is the one legacy sequence
    # both measured agents read as "insert a newline" - Codex reports alt+enter
    # bound to `editor.insert_newline`, and Claude keeps the draft on a second
    # line. omp, pi, and opencode carry the same value because that is the blanket
    # constant the browser sent them before this field existed; only claude and
    # codex are measured, and a later measurement changes one row here rather than
    # anything downstream.
    composer_newline: str
    # What the browser sends for Ctrl+Backspace, the delete-previous-word key.
    #
    # xterm.js encodes Ctrl+Backspace as a bare BS (0x08), which a CLI may read as an
    # ordinary one-character backspace. Measured 2026-11-21 against agy 1.5.13 over a
    # real ConPTY, on `alpha beta gamma`: BS removed one character, while Ctrl+W
    # (0x17) and Alt+Backspace (ESC DEL) each removed the last word. agy declares
    # Ctrl+W, a single byte, rather than ESC DEL, whose ESC is agy's cancel key if the
    # pair were ever split. Empty means "send what xterm sends", which is the bytes
    # every harness was given before this field existed and is the only honest
    # value for a CLI nobody has measured.
    composer_word_erase: str
    # Whether this CLI reads a bracketed paste whose *first* character is a
    # newline as Enter, submitting whatever the composer already held.
    #
    # Measured 2026-08-22 against Codex v0.149.0 over a real pseudoterminal, with
    # `PREVIOUSTEXT` sitting unsent in the composer. A paste carrying interior
    # newlines is content on both agents; a paste that *begins* with one submits
    # the draft on Codex and is content on Claude Code v2.1.240. A leading LF is
    # worse than useless on Codex besides - it is dropped, and the pasted text is
    # concatenated onto the standing draft.
    #
    # True means the insertion builder must lift a leading newline run out of the
    # paste and send it as `composer_newline` key presses first
    # (`composer_input.composer_insertion`). False is also the answer for a
    # harness nobody has measured: it keeps the bytes mux has always sent.
    paste_leading_newline_submits: bool
    # How long this CLI needs between a bracketed paste and the Enter that
    # submits it, as a base plus a term scaled by the payload.
    #
    # An agent TUI applies a paste on its own render/input loop, and a large one
    # becomes a placeholder chip it is busy building. An Enter that arrives while
    # that is still happening is not merely ignored: on Codex it is *consumed as
    # a newline into the composer*, so the body sits there unsubmitted and the
    # next delivery pastes on top of it.
    #
    # The Codex figures are inferred from the 2026-09-04 fantasy-football
    # incident rather than from a rig, and the arithmetic is on the record so a
    # later measurement can replace them: seven relay messages of 3.4-4.3 KB,
    # settled 0.46-0.52 s by the constants these fields replace. Four of the
    # seven never submitted, and the one retry press (~0.6 s later, so ~1.1 s
    # total) rescued exactly one of them. The three that reached the CLI as a
    # single merged 11,499-character prompt were three bodies totalling 11,497
    # characters joined by two newlines - the delivered carriage returns
    # themselves, landed in the composer as text. So 4 KB needs more than 1.1 s
    # here, and 0.6 + 0.25/KiB gives it 1.6 s.
    #
    # Claude's values are the constants that were global before this field
    # existed, which is also what an unmeasured harness keeps
    # (`prompt_queue.submit_settle_rules`). The settle is a first guess, never
    # the guarantee: the queue's retry ladder is what actually closes the case,
    # because no constant can be right for every host under every load.
    paste_submit_settle_seconds: float
    paste_submit_settle_per_kib_seconds: float

    native_hooks: bool
    transcript: str | None
    pty: str | None
    normalized_events: tuple[str, ...]

    tool_catalog: ToolCatalog
    tool_catalog_source: ToolCatalogSource
    mcp_tool_source: McpToolSource
    hook_events: tuple[str, ...]
    # A reporter that can also receive context. Use a receipt where hook text
    # is privileged. A missing capability always keeps the guarded PTY route.
    inbox_hook: Literal["inline", "receipt"] | None = None

    # Some CLIs use SessionStart/startup for an in-process conversation change.
    # The named proof is required before the generic foreign-startup guard yields.
    startup_rollover_proof: Literal["codex_process"] | None = None
    # An in-band run-state protocol this CLI speaks on its own terminal, read from
    # the live output stream with hook authority (`terminal_status.py`). `osc7501`
    # is Antigravity's: it is the only report agy makes of a permission dialog.
    # `None` for every CLI that speaks none, which is also what keeps a program that
    # merely prints the sequence in some other pane from moving that pane's state.
    terminal_status_protocol: Literal["osc7501"] | None = None
    # Whether this CLI's transcript writes an explicit end record for every root turn,
    # so a tail that shows a turn begun and not ended proves one is running and no
    # screen reading may end it (`session.open_turn_is_proven`). Codex: 1,143 of 1,158
    # archived turns closed with `task_complete` or `turn_aborted`, the rest were the
    # last turn in their file, and no turn ever began over an open one (measured
    # 2026-12-18). Leave False unless it was measured for the CLI: claimed wrongly, a
    # missed end leaves the session `working` until the next prompt.
    transcript_closes_every_turn: bool = False
    # Whether this CLI keeps writing to its terminal for as long as a turn runs (a
    # spinner, or a timer that ticks each second). Such a CLI's idle-looking screen is
    # an idle screen only once the output stops: Codex shows its "? for shortcuts"
    # footer during a turn too, and repaints only the cells that change, so the
    # "esc to interrupt" it drew earlier falls behind that footer in the stream.
    repaints_while_working: bool = False
    # Whether Ctrl+C discards a draft in this CLI's composer, which the composer
    # estimate (`composer_input.py`) counts as emptying it. True for every CLI
    # measured before agy; agy keeps the draft and only arms "press ctrl+c again to
    # exit" (measured 2026-11-20 against 1.5.13: a draft survived Ctrl+C and Esc and
    # was sent whole by the next Enter), so counting it there reads "empty" over a
    # standing draft - the false *safe* the estimate exists to avoid.
    interrupt_clears_composer: bool = True
    # Environment that makes this CLI draw on the screen `screen` declares, for a CLI
    # whose renderer is chosen by its environment rather than by a launch argument.
    # Every terminal trait above is a measurement of one renderer, so a CLI that picks
    # the other one on its own runs under rules written for a different program.
    # Claude Code chooses between its fullscreen renderer (alternate screen, its own
    # scroll viewport) and the main-screen one from its `tui` setting, which it can
    # also ignore: 2.1.353 drew on the main screen under ConPTY despite
    # `"tui": "fullscreen"` (measured 2026-12-21). On the main screen, mux's attach replay
    # put bytes written at one width into xterm scrollback at another, and that scrollback
    # read as garbled text (`features/backends.md`, "Pinned renderer"). `CLAUDE_CODE_NO_FLICKER=1`
    # selects the fullscreen renderer whatever the setting says. Session policy rather
    # than ambient configuration, like the forced-colour pair: applied below every
    # per-session override (`spawn_contract.session_terminal_env`), dropped from the
    # inherited environment (`spawn_contract.base_session_env`), and added by the agent
    # shim for a CLI typed into a shell (`agent_launcher.child_environment`).
    screen_env: tuple[tuple[str, str], ...] = ()

    def __post_init__(self) -> None:
        if not self.name or not self.display_name:
            raise ValueError(ui_message("harness.5c63a8793a"))
        if len(set(self.state_sources)) != len(self.state_sources):
            raise ValueError(ui_message("harness.95234c4bd2", value1=self.name))
        if self.touch_scroll_rows_per_report < 1:
            raise ValueError(ui_message("harness.e3b53f4297", value1=self.name))
        if not self.resume_argv:
            raise ValueError(ui_message("harness.a680dd9b8c", value1=self.name))
        if not self.skill_invocation_prefix:
            raise ValueError(ui_message("harness.513a892d87", value1=self.name))
        if not self.composer_clear_keys:
            raise ValueError(ui_message("harness.23ac0bc76c", value1=self.name))
        if not self.composer_newline:
            raise ValueError(ui_message("harness.117276cc79", value1=self.name))
        if self.paste_submit_settle_seconds <= 0:
            raise ValueError(ui_message("harness.44e3b9677a", value1=self.name))
        if self.paste_submit_settle_per_kib_seconds < 0:
            raise ValueError(ui_message("harness.8908cbea85", value1=self.name))
        if bool(self.spawn_id_argv) != self.assigns_conversation_id:
            # The two say the same thing from opposite ends. A harness that dictates
            # its conversation id has argv that carries it, and a harness with such
            # argv is dictating one; letting them disagree is how a placeholder id
            # gets treated as authoritative.
            raise ValueError(ui_message("harness.a1ba3c6719", value1=self.name))

    @property
    def level(self) -> HarnessLevel:
        """Derive the display tier from state and measurement capabilities.

        Measurement without lifecycle state can identify a transcript. Any state
        source makes the harness observed. Hooks add the hooked tier, while hooks
        plus transcript measurements provide the complete managed surface.
        """
        has_hooks = "hook" in self.state_sources
        has_measurements = self.measurement_source != "none"
        if has_hooks and has_measurements:
            return HarnessLevel.managed
        if has_hooks:
            return HarnessLevel.hooked
        if self.state_sources:
            return HarnessLevel.observed
        if has_measurements:
            return HarnessLevel.identified
        return HarnessLevel.launchable

    def delivery_etiquette(self) -> dict[str, str]:
        return {
            "submission": self.submission,
            "root_completion": self.root_completion,
            "screen": self.screen,
        }

    def automation_capabilities(self) -> dict[str, object]:
        return {
            "native_hooks": self.native_hooks,
            "transcript": self.transcript,
            "pty": self.pty,
            "normalized_events": list(self.normalized_events),
        }


def _claude_data_home() -> Path:
    configured = os.environ.get("CLAUDE_CONFIG_DIR")
    return Path(configured).expanduser() if configured else Path.home() / ".claude"


def _codex_data_home() -> Path:
    configured = os.environ.get("CODEX_HOME")
    return Path(configured).expanduser() if configured else Path.home() / ".codex"


def _omp_data_home() -> Path:
    configured = os.environ.get("PI_CODING_AGENT_DIR")
    return Path(configured).expanduser() if configured else Path.home() / ".omp" / "agent"


def _pi_data_home() -> Path:
    """pi's agent directory.

    ``PI_CODING_AGENT_DIR`` is deliberately read here even though
    :func:`_omp_data_home` reads it too: oh-my-pi is a fork of pi and the two
    genuinely share the variable (measured 2026-08-10 — it is the only ``PI_*``
    directory variable pi 0.74.2 reads, and omp reads it as well). Mirroring the
    CLI's own resolution is the whole job of a data-home resolver, so when the
    user exports one value both harnesses resolve to it exactly as both CLIs
    would. Binding survives the overlap because a pi conversation is bound from
    its extension's reported session file and a live transcript may only be
    claimed by one session.

    ``PI_CONFIG_DIR`` is *not* read: it is an omp addition and pi ignores it.
    """
    configured = os.environ.get("PI_CODING_AGENT_DIR")
    return Path(configured).expanduser() if configured else Path.home() / ".pi" / "agent"


def _opencode_data_home() -> Path:
    """opencode's data directory, holding ``opencode.db``.

    opencode follows the XDG base-directory spec on every platform, including
    Windows (measured 2026-08-16: with ``XDG_DATA_HOME`` set the installed CLI wrote
    ``<XDG_DATA_HOME>/opencode/opencode.db``; unset, it defaults to
    ``~/.local/share/opencode``). ``XDG_DATA_HOME`` is therefore followed here so mux
    reads the store where the CLI actually wrote it — a plain ``~/.local/share`` guess
    silently mis-locates it whenever the user has redirected XDG, which was the
    isolation trap the opencode store canary hit. ``OPENCODE_DATA_DIR`` stays the
    highest-precedence explicit override (it may name a comma-separated list; the
    first entry is the one mux follows).
    """
    configured = os.environ.get("OPENCODE_DATA_DIR")
    if configured:
        first = configured.split(",")[0].strip()
        if first:
            return Path(first).expanduser()
    xdg = os.environ.get("XDG_DATA_HOME")
    if xdg and xdg.strip():
        return Path(xdg).expanduser() / "opencode"
    return Path.home() / ".local" / "share" / "opencode"


def _agy_data_home() -> Path:
    """The Antigravity CLI's app data directory.

    Measured 2026-11-20 against agy 1.5.13: conversations, `history.jsonl`,
    `conversation_summaries.db`, `cli.log`, and the `brain/<conversation>/` artifact
    trees all live under `~/.gemini/antigravity-cli`, and the hook payload's own
    `transcriptPath` points there. No environment variable relocating it was found in
    `agy --help`, the changelog, or the CLI log, so none is followed: a resolver
    reading a variable the CLI ignores would mis-locate the store exactly when
    someone set it.

    Not `~/.gemini/config`, which is the customization root (hooks, MCP, plugins,
    rules) the CLI shares with the Antigravity desktop app, and not `~/.gemini`
    itself, which Gemini CLI owns.
    """
    return Path.home() / ".gemini" / "antigravity-cli"


# Where each CLI looks for its user-level context file, relative to the user's home.
# Measured 2026-08-11 against the installed CLIs rather than inferred from their
# config directories, because none of them agrees with the others:
#
# - pi's usage documentation states the load order as `~/.pi/agent/AGENTS.md` first,
#   then a walk up from the working directory.
# - oh-my-pi enumerates user paths as `~/.agent/<segment>` and `~/.agents/<segment>`
#   (`AGENT_DIR_CANDIDATES` in its `discovery/agents.ts`) and loads `AGENTS.md` from
#   each. The first candidate is the one mux reports, because a reader needs one
#   canonical path rather than a search order.
# - opencode documents `~/.config/opencode/AGENTS.md`, alongside its `opencode.json`.
#   It splits config from data, and a context file is config.
_CLAUDE_GLOBAL_INSTRUCTIONS = (".claude", "CLAUDE.md")
_CODEX_GLOBAL_INSTRUCTIONS = (".codex", "AGENTS.md")
_OMP_GLOBAL_INSTRUCTIONS = (".agent", "AGENTS.md")
_PI_GLOBAL_INSTRUCTIONS = (".pi", "agent", "AGENTS.md")
_OPENCODE_GLOBAL_INSTRUCTIONS = (".config", "opencode", "AGENTS.md")
# agy loads global rules from `~/.gemini/GEMINI.md` and `~/.gemini/AGENTS.md`, plus
# their `~/.gemini/config/` counterparts (its changelog names all four, and dedupes
# them when they are symlinks of one file). `AGENTS.md` is reported so the global
# copy names the same file as the project one, which is the one every other
# non-Claude harness shares.
_AGY_GLOBAL_INSTRUCTIONS = (".gemini", "AGENTS.md")


_NORMALIZED_AGENT_EVENTS = (
    "turn_started",
    "turn_ended",
    "turn_aborted",
    "tool_use",
    "tool_result",
    "approval_needed",
)

# pi has no native approval flow at all: the CLI runs a tool as soon as the model
# asks for it, and gating is something a *user* extension implements on top of
# `tool_call` (its own examples ship `permission-gate.ts`, which pairs `tool_call`
# with `ui.confirm`). Declaring `approval_needed` here would promise an evidence
# kind pi cannot produce, so the corpus would demand a fixture that cannot exist.
_PI_NORMALIZED_EVENTS = (
    "turn_started",
    "turn_ended",
    "turn_aborted",
    "tool_use",
    "tool_result",
)

_CLAUDE_TOOLS: ToolCatalog = (
    ("Agent", "Spawn a subagent with an isolated context"),
    ("AskUserQuestion", "Request structured user input"),
    ("Bash", "Run shell commands"),
    ("Edit", "Apply exact text edits"),
    ("EnterPlanMode", "Enter planning mode"),
    ("ExitPlanMode", "Leave planning mode"),
    ("Glob", "Find files by pattern"),
    ("Grep", "Search file contents"),
    ("LSP", "Query language servers"),
    ("NotebookEdit", "Edit notebook cells"),
    ("Read", "Read files"),
    ("Skill", "Load an installed skill"),
    ("TaskCreate", "Create tracked work"),
    ("TaskGet", "Read tracked work"),
    ("TaskList", "List tracked work"),
    ("TaskOutput", "Read background task output"),
    ("TaskStop", "Stop background work"),
    ("TaskUpdate", "Update tracked work"),
    ("WebFetch", "Fetch a web page"),
    ("WebSearch", "Search the web"),
    ("Write", "Write a file"),
)

_CODEX_TOOLS: ToolCatalog = (
    ("shell", "Run commands under the active sandbox and approval policy"),
    ("apply_patch", "Apply structured workspace patches"),
    ("plan", "Track multi-step work"),
    ("skills", "Load installed skills"),
    ("multi-agent", "Coordinate isolated agent threads"),
    ("web", "Search or fetch when enabled"),
    ("MCP", "Use tools exposed by configured MCP servers"),
    ("apps", "Use enabled app and connector tools"),
)

_OMP_TOOLS: ToolCatalog = (
    ("read", "Read files, directories, archives, databases, documents, URLs, and virtual paths"),
    ("write", "Create or overwrite files, archive entries, database rows, and xd:// devices"),
    ("edit", "Apply hashline edits with stale-anchor recovery"),
    ("ast_edit", "Preview and apply structural ast-grep rewrites [xd://]"),
    ("ast_grep", "Run structural queries across tree-sitter grammars [xd://]"),
    ("grep", "Search files, globs, and virtual paths with regular expressions"),
    ("glob", "Find paths using glob patterns"),
    ("bash", "Run workspace shell commands, PTYs, and background jobs"),
    ("eval", "Run persistent Python and JavaScript cells"),
    ("lsp", "Query language-server diagnostics and code intelligence [xd://]"),
    ("debug", "Drive Debug Adapter Protocol sessions [xd://]"),
    ("security_scan", "Plan and run native security reviews [xd://, gated]"),
    ("task", "Run parallel or workspace-isolated subagents"),
    ("hub", "Coordinate agents and background jobs"),
    ("todo", "Maintain the ordered session task list"),
    ("ask", "Request structured user input"),
    ("browser", "Drive Chromium and CDP-attached applications [xd://]"),
    ("computer", "Control host windows, input, screenshots, accessibility, and clipboard"),
    ("web_search", "Search configured web providers with citations"),
    ("github", "Operate GitHub repositories, pull requests, issues, and Actions [xd://, gated]"),
    ("generate_image", "Generate or edit images [xd://, gated]"),
    ("inspect_image", "Analyze local images with a vision model [xd://, conditional]"),
    ("tts", "Generate speech audio [xd://, gated]"),
    ("checkpoint", "Mark conversation state for later collapse [xd://, gated]"),
    ("rewind", "Prune exploratory context while retaining a report [xd://, gated]"),
    ("retain", "Store durable memory [xd://, gated]"),
    ("recall", "Search durable memory [xd://, gated]"),
    ("reflect", "Synthesize an answer from durable memory [xd://, gated]"),
    ("memory_edit", "Update or invalidate durable memories [xd://, gated]"),
    ("learn", "Capture a reusable lesson or managed skill"),
    ("manage_skill", "Create or update isolated managed skills"),
)

_PI_TOOLS: ToolCatalog = (
    ("read", "Read a file"),
    ("write", "Create or overwrite a file"),
    ("edit", "Apply an exact string replacement"),
    ("bash", "Run a workspace shell command"),
    ("glob", "Find paths using glob patterns"),
    ("grep", "Search file contents with regular expressions"),
    ("list", "List a directory"),
)

_OPENCODE_TOOLS: ToolCatalog = (
    ("read", "Read a file"),
    ("write", "Create or overwrite a file"),
    ("edit", "Apply an exact string replacement"),
    ("patch", "Apply a structured patch"),
    ("bash", "Run a workspace shell command"),
    ("glob", "Find paths using glob patterns"),
    ("grep", "Search file contents with regular expressions"),
    ("list", "List a directory"),
    ("task", "Run a subagent"),
    ("todowrite", "Maintain the session task list"),
    ("webfetch", "Fetch a web page"),
)

# agy's tool set depends on the model and the agent it runs, and has been renamed
# across releases: the conversations on this machine (2026-10-14 to 2026-11-20)
# carry `view_file` and `read_file`, `write_file` and `edit_file`, `list_dir`, and
# `find_by_name`, and a 1.5.13 session asked for its own tools named the rest. The
# catalog is the union, and `runtime_dependent` says it is not a contract.
_AGY_TOOLS: ToolCatalog = (
    ("read_file", "Read file contents"),
    ("view_file", "Read file contents (earlier name)"),
    ("write_file", "Create or overwrite a file"),
    ("edit_file", "Apply a text replacement"),
    ("list_dir", "List a directory"),
    ("find_by_name", "Find paths by name"),
    ("run_command", "Run a workspace shell command"),
    ("manage_task", "Manage background task processes"),
    ("search_web", "Search the web"),
    ("ask_question", "Ask the user a multiple-choice question"),
    ("invoke_subagent", "Run a background subagent"),
    ("define_subagent", "Define a subagent type"),
    ("manage_subagents", "List or stop subagents"),
    ("send_message", "Message another agent"),
    ("schedule", "Schedule a one-shot or recurring timer"),
    ("run_workflow", "Run a Python agent workflow"),
    ("swarm", "Coordinate agents on a message board"),
)

_CLAUDE_HOOK_EVENTS = (
    "SessionStart",
    "UserPromptSubmit",
    "PreToolUse",
    "PostToolUse",
    "PostToolUseFailure",
    "PostToolBatch",
    "PermissionRequest",
    "Notification",
    "SubagentStart",
    "SubagentStop",
    "Stop",
    "SessionEnd",
)

_CODEX_HOOK_EVENTS = (
    "SessionStart",
    "UserPromptSubmit",
    "PreToolUse",
    "PermissionRequest",
    "PostToolUse",
    "SubagentStart",
    "SubagentStop",
    "Stop",
    "SessionEnd",
)

_OMP_HOOK_EVENTS = (
    "SessionStart",
    "UserPromptSubmit",
    "turn_started",
    "turn_ended",
    "task_started",
    "task_complete",
    "PreToolUse",
    "PostToolUse",
    "PostToolUseFailure",
    "PermissionRequest",
    "approval_resolved",
    "context_compacted",
    "SessionEnd",
)


_PI_HOOK_EVENTS = (
    "SessionStart",
    "UserPromptSubmit",
    "turn_started",
    "turn_ended",
    "task_started",
    "task_complete",
    "PreToolUse",
    "PostToolUse",
    "PostToolUseFailure",
    "context_compacted",
    "SessionEnd",
)

# opencode's plugin surface is one universal `event` subscription plus a small
# number of named hooks. The set below is what the mux plugin binds and
# normalizes; opencode's full bus carries LSP, installation, TUI, and PTY events
# that say nothing about agent lifecycle.
_OPENCODE_HOOK_EVENTS = (
    "SessionStart",
    "UserPromptSubmit",
    "turn_started",
    "turn_ended",
    "PreToolUse",
    "PostToolUse",
    "PermissionRequest",
    "approval_resolved",
    "context_compacted",
    "SessionEnd",
)


# What the agy hook command posts, after `agy_hooks.normalize` has translated the
# CLI's own events. agy 1.5.13 fires SessionStart, PreInvocation, PostInvocation,
# PreToolUse, PostToolUse, and Stop from a `hooks.json`; mux installs four of them:
#
# - `SessionStart` arrives with the *first prompt*, not at launch, and again after
#   `/new` with the new conversation id (measured), so it is both the bind and the
#   rollover report.
# - `PreInvocation` fires once per model call; only `invocationNum == 0` starts a
#   turn, and it is posted as `UserPromptSubmit`.
# - `PostToolUse` is posted as `PostToolUseFailure` when the CLI reports an error.
# - `PreToolUse` is never installed: agy reads a decision off its stdout, and the
#   `{}` every other hook prints is read as *deny* ("tool call denied by pre-tool
#   hook"), measured 2026-11-20. Observing it would cost every tool call.
#
# Approvals are not here because agy raises no hook for them. They arrive in-band
# as OSC 7501 (`terminal_status.py`) and enter as `approval_needed` and
# `approval_resolved`.
_AGY_HOOK_EVENTS = (
    "SessionStart",
    "UserPromptSubmit",
    "PostToolUse",
    "PostToolUseFailure",
    "Stop",
)

HARNESSES: dict[str, HarnessDescriptor] = {
    "claude": HarnessDescriptor(
        name="claude",
        display_name="Claude Code",
        executable="claude.exe",
        default_args=(),
        data_home=_claude_data_home,
        adapter_family="claude",
        transcript_dialect="claude",
        native_id_pattern=_UUID_NATIVE_ID,
        config_dir_name=".claude",
        script_base_name="claude",
        rollout_file_prefix=None,
        conversation_store_file=None,
        conversation_discovery=ConversationDiscovery(
            subdirectory=("projects",), pattern="*.jsonl", cwd_scoped=True
        ),
        reports_transcript_path=True,
        provider_account_management=True,
        hook_ordering_guarantee=False,
        repaints_scrollback=False,
        # Claude's `PermissionRequest` fires only when a prompt would be shown,
        # carries `tool_name`/`tool_input`/`tool_use_id`, and reads
        # `hookSpecificOutput.decision` back off the hook's stdout. No response
        # means `ask`, so the channel fails open by construction.
        hook_approval_decisions=True,
        # Measured on Claude Code 2.1.x: the permission dialog opens with its
        # accept option highlighted, so Enter accepts.
        approval_accept_key="\r",
        state_sources=("transcript", "hook", "pty", "cli_state"),
        measurement_source="transcript",
        reports_conversation_rollover=True,
        assigns_conversation_id=True,
        resolves_transcript_by_cwd=True,
        spawn_id_argv=("--session-id",),
        resume_argv=("--resume",),
        seed_prompt_argv=(),
        # `-c`/`-r` are Claude's own short forms of `--continue`/`--resume`.
        reserved_launch_args=(
            "--session-id",
            "--settings",
            "--mcp-config",
            "--resume",
            "-r",
            "--continue",
            "-c",
            "--fork-session",
        ),
        # Claude Code takes `--model` and accepts its own family aliases directly,
        # which is what makes "open an opus session" answerable without the
        # operator knowing an id. `opusplan` is the CLI's own mixed mode.
        #
        # It is also the strictest of the five: measured 2026-08-29, `claude -p
        # --model <bogus>` exits 1 before any request with
        # `[claude-code:unrecognized_model]`. No catalogue command - the CLI has
        # no subcommand that lists models, and the aliases cover what an operator
        # would ask for.
        model_selection=ModelSelection(
            argv=("--model",),
            aliases=frozenset({"fable", "opus", "sonnet", "haiku", "opusplan", "default"}),
            id_prefixes=("claude-",),
            # `opusplan` runs opus to plan and sonnet to execute, and `default`
            # is whatever the account resolves to; both report an ordinary model
            # id, so neither can be confirmed from what ran.
            unverifiable_aliases=frozenset({"opusplan", "default"}),
        ),
        branch_strategy="transcript_fork",
        instruction_file_name="CLAUDE.md",
        global_instruction_parts=_CLAUDE_GLOBAL_INSTRUCTIONS,
        memory_inventory=MemoryInventory(
            "claude_project_markdown",
            "Learned project memory files used by Claude. Repository worktrees share this source.",
        ),
        skill_invocation_prefix="/",
        skill_install_roots=("project-claude", "user-data-home"),
        npm_entrypoint=("@anthropic-ai/claude-code/", "/cli.js"),
        requires_direct_entrypoint=False,
        # Reads OTEL_* from its environment and posts to the logs endpoint verbatim.
        native_telemetry=NativeTelemetry(
            transport="env",
            measured_version="2.1.259",
            provides=frozenset(
                {
                    "tool_duration",
                    "tool_decision",
                    "executed_input",
                    "output_size",
                    "turn_identity",
                    "model_request",
                    "model_cost",
                }
            ),
        ),
        code_mode_tool=None,
        hook_reports_runtime_layer=False,
        headless_probes=HeadlessProbes(
            read_only=("--print", "--safe-mode", "--tools", ""),
            read_tool=("--print", "--permission-mode", "dontAsk", "--allowedTools", "Read"),
            subagent=("--print", "--allowedTools", "Agent", "--permission-mode", "dontAsk"),
            # Read,Write,Bash as one comma-joined value so the trailing prompt is
            # never swallowed as a tool name, and `--permission-mode dontAsk` keeps
            # the run non-interactive.
            automations=(
                "--print",
                "--permission-mode",
                "dontAsk",
                "--allowedTools",
                "Read,Write,Bash",
            ),
        ),
        submission="terminal_line",
        root_completion="stop_or_transcript",
        screen="alternate",
        # Pins the fullscreen renderer this descriptor's terminal traits were measured
        # against; see the field's own comment for why the `tui` setting is not enough.
        screen_env=(("CLAUDE_CODE_NO_FLICKER", "1"),),
        publishes_cli_state=True,
        # Absolute, not the `repaints_scrollback` exclusion: Claude's retained
        # alternate screen mangles a live WebGL context after a hidden pane returns
        # or a deep session is rebuilt from bounded replay, with no context-loss
        # event and no recovery short of a real resize.
        webgl_unsafe=True,
        owns_scroll_viewport=True,
        applies_width_envelope=True,
        min_desktop_columns=None,
        suppresses_late_color_response=False,
        touch_scroll_rows_per_report=3,
        # Measured behaviour, and the reason the chip used to outstay the scroll that
        # raised it: submitting a prompt puts Claude's transcript viewport back on its
        # newest output with no gesture for the pane to total. Whether an ordinary
        # keystroke does the same is unmeasured, so this stops at `submit`.
        app_tail_reset="submit",
        composer_clear_keys="",
        composer_newline="\x1b\r",
        composer_word_erase="",
        paste_leading_newline_submits=False,
        paste_submit_settle_seconds=0.18,
        paste_submit_settle_per_kib_seconds=0.08,
        native_hooks=True,
        transcript="semantic",
        pty="telemetry",
        normalized_events=_NORMALIZED_AGENT_EVENTS,
        tool_catalog=_CLAUDE_TOOLS,
        tool_catalog_source="documented_catalog",
        # No headless path exists to a running TUI's own tool registry, so the
        # daemon dials the configured server itself. Probe evidence only: it
        # reaches neither account connectors nor plugin gating.
        mcp_tool_source="client_dial",
        hook_events=_CLAUDE_HOOK_EVENTS,
        inbox_hook="inline",
    ),
    "codex": HarnessDescriptor(
        name="codex",
        display_name="Codex",
        startup_rollover_proof="codex_process",
        executable="codex.exe",
        default_args=(),
        data_home=_codex_data_home,
        adapter_family="codex",
        transcript_dialect="codex",
        native_id_pattern=_UUID_NATIVE_ID,
        config_dir_name=".codex",
        script_base_name="codex",
        rollout_file_prefix="rollout-",
        conversation_store_file=None,
        conversation_discovery=ConversationDiscovery(
            subdirectory=("sessions",),
            pattern="rollout-*.jsonl",
            compressed_suffix=".zst",
            conversation_spans_files=True,
        ),
        reports_transcript_path=True,
        provider_account_management=True,
        hook_ordering_guarantee=False,
        repaints_scrollback=True,
        # Codex fires `permission_request` and then writes nothing about the
        # outcome: there is no resolution hook and, measured across every August
        # 2026 rollout, zero approval records. Its hooks are notification-only,
        # so the only lever is spawn-time `approval_policy`/`sandbox_mode`, which
        # is whole-session and cannot change while the CLI runs.
        hook_approval_decisions=False,
        # Unmeasured. Codex publishes no resolution evidence at all, so a typed
        # answer here could not even be confirmed after the fact.
        approval_accept_key=None,
        state_sources=("transcript", "hook", "pty"),
        measurement_source="transcript",
        reports_conversation_rollover=False,
        assigns_conversation_id=False,
        resolves_transcript_by_cwd=False,
        spawn_id_argv=(),
        resume_argv=("resume",),
        seed_prompt_argv=(),
        # `-c` stays open: Codex takes arbitrary config overrides and mux injects two
        # of them, so only those two keys are reserved. `--config` is its long form.
        reserved_launch_args=("resume", "notify=", "mcp_servers.mux."),
        # Codex takes `--model`/`-m`, and separately `-c model=…` through the same
        # generic config channel `-c` already carries mux's two injected overrides.
        # Both forms are declared so a request-level model replaces either spelling
        # a profile used; no aliases, because Codex names models by their provider
        # slug and has no short forms of its own - which is also what makes a
        # Claude alias reaching a Codex pane a refusal rather than a dead session.
        #
        # This namespace is the *only* gate Codex has, and the reason the check
        # after the fact exists. Measured 2026-08-29: `codex exec --model <bogus>`
        # does not refuse. It prints "Model metadata for `<bogus>` not found.
        # Defaulting to fallback metadata", starts a session, sends the turn, and
        # dies on the provider's 400 - so a Codex pane launched on a model that
        # does not exist comes up healthy and fails on its first turn, where no
        # spawn-time probe can see it.
        model_selection=ModelSelection(
            argv=("--model", "-m"),
            aliases=frozenset(),
            id_prefixes=("gpt-", "o1", "o3", "o4", "codex-"),
            config_prefixes=("model=",),
        ),
        branch_strategy="app_server_fork",
        instruction_file_name="AGENTS.md",
        global_instruction_parts=_CODEX_GLOBAL_INSTRUCTIONS,
        memory_inventory=MemoryInventory(
            "codex_feature_flag",
            "Codex does not expose a stable project-memory file inventory.",
        ),
        skill_invocation_prefix="$",
        # Codex reads the shared project root but ignores `~/.agents` at user
        # scope; its user root is `$CODEX_HOME/skills` (agent_skills.py).
        skill_install_roots=("project-agents", "user-data-home"),
        npm_entrypoint=("@openai/codex/", "/codex.js"),
        requires_direct_entrypoint=True,
        # Takes its exporter as `-c otel.exporter=...`; reports the nested code-mode
        # execution under an `exec-` call id beside the model-facing `call_...`, and
        # its `api_request` is an HTTP call whose model traffic completes as
        # `sse_event`.
        native_telemetry=NativeTelemetry(
            transport="config_arg",
            measured_version="0.153.0",
            runtime_call_id_prefix="exec-",
            http_requests_are_plumbing=True,
            exports_metrics=True,
            provides=frozenset(
                {
                    "tool_duration",
                    "tool_decision",
                    "executed_input",
                    "output_size",
                    "output_content",
                    "runtime_parent",
                    "agent_identity",
                    "model_request",
                    "first_token",
                    "reasoning_tokens",
                    "provider_metrics",
                    "guardian_review",
                    "sandbox_outcome",
                }
            ),
        ),
        code_mode_tool="exec",
        hook_reports_runtime_layer=True,
        # One invocation covers all three: `exec` is already non-interactive and the
        # read-only sandbox still permits reads and subagent threads.
        headless_probes=HeadlessProbes(
            read_only=("exec", "--sandbox", "read-only", "--skip-git-repo-check", "--json"),
            read_tool=("exec", "--sandbox", "read-only", "--skip-git-repo-check", "--json"),
            subagent=("exec", "--sandbox", "read-only", "--skip-git-repo-check", "--json"),
            # workspace-write plus a never-ask approval policy so exec proceeds: under
            # the default policy exec cannot ask a human, so it answers
            # conversationally and invokes no tool, and the automations canary records
            # no facts. `never` makes it call apply_patch and its shell/exec tool,
            # producing the file_write/command facts the canary reads. The sandbox may
            # still deny the write itself, which does not affect fact capture — the
            # observer records the attempt with its target.
            automations=(
                "exec",
                "--sandbox",
                "workspace-write",
                "-c",
                "approval_policy=never",
                "--skip-git-repo-check",
                "--json",
            ),
        ),
        submission="terminal_line",
        root_completion="task_complete",
        screen="normal",
        publishes_cli_state=False,
        transcript_closes_every_turn=True,
        repaints_while_working=True,
        webgl_unsafe=False,
        owns_scroll_viewport=False,
        applies_width_envelope=False,
        # Codex publishes an 80-column floor in its own terminal diagnostics; below
        # it the composer wraps through visually blank rows.
        min_desktop_columns=80,
        suppresses_late_color_response=True,
        touch_scroll_rows_per_report=1,
        app_tail_reset="none",
        composer_clear_keys="",
        composer_newline="\x1b\r",
        composer_word_erase="",
        paste_leading_newline_submits=True,
        paste_submit_settle_seconds=0.6,
        paste_submit_settle_per_kib_seconds=0.25,
        native_hooks=True,
        transcript="semantic",
        pty="telemetry",
        normalized_events=_NORMALIZED_AGENT_EVENTS,
        tool_catalog=_CODEX_TOOLS,
        tool_catalog_source="runtime_dependent",
        # `app-server` answers `mcpServerStatus/list` with `toolsAndAuthOnly`,
        # the only interface that reports `codex_apps` and account connectors.
        mcp_tool_source="app_server",
        hook_events=_CODEX_HOOK_EVENTS,
        inbox_hook="receipt",
    ),
    "omp": HarnessDescriptor(
        name="omp",
        display_name="oh-my-pi",
        executable="omp",
        default_args=(),
        data_home=_omp_data_home,
        adapter_family="omp",
        transcript_dialect="pi",
        native_id_pattern=_UUID_NATIVE_ID,
        config_dir_name=".omp",
        script_base_name="omp",
        rollout_file_prefix=None,
        conversation_store_file=None,
        # `<data_home>/sessions/<cwd-bucket>/*.jsonl`. Not `cwd_scoped`: the bucket
        # name is a slug rather than a prefix-preserving encoding, so a project scan
        # cannot select directories by prefix and reads them all.
        conversation_discovery=ConversationDiscovery(subdirectory=("sessions",), pattern="*.jsonl"),
        reports_transcript_path=True,
        provider_account_management=False,
        hook_ordering_guarantee=True,
        repaints_scrollback=True,
        # OMP's in-process extension emits `PermissionRequest` and a separate
        # `approval_resolved`, both as one-way notifications on its event stream.
        # Nothing reads a value back, so mux can report an approval here but not
        # answer one.
        hook_approval_decisions=False,
        approval_accept_key=None,
        state_sources=("hook", "transcript", "pty"),
        measurement_source="transcript",
        reports_conversation_rollover=True,
        assigns_conversation_id=False,
        resolves_transcript_by_cwd=True,
        spawn_id_argv=(),
        resume_argv=("--resume",),
        seed_prompt_argv=(),
        # `--extension` is deliberately absent: the hook extension is injected only
        # when its own path is not already present, and a second extension of the
        # user's own is a legitimate thing to want.
        reserved_launch_args=("--resume",),
        # Measured 2026-08-29 against omp v17.2.10: `--model=<value>` documents
        # itself as a fuzzy match ("opus", "gpt-5.2", or "openai/gpt-5.2"), so
        # there is no namespace to check and `pattern` says so rather than
        # inventing one. A name it cannot match is refused before any request
        # (`Model "<bogus>" not found`, exit 1).
        #
        # `--smol`/`--slow`/`--plan` set the models for omp's other roles and are
        # deliberately not declared: they are not the session's model, and
        # stripping them when a request names one would silently unset a launch
        # profile's careful role assignment.
        model_selection=ModelSelection(
            argv=("--model",),
            aliases=frozenset(),
            id_prefixes=(),
            vocabulary="pattern",
            # `--json` rather than the default table: the human output is
            # box-drawn and grouped by provider header, and `selector` is the
            # exact string `--model` takes.
            catalog=ModelCatalog(argv=("models", "--json"), format="selector_json"),
        ),
        # No strategy: `--resume` reopens the same session file, so forking a live
        # OMP conversation would put two writers on one file.
        branch_strategy=None,
        instruction_file_name="AGENTS.md",
        global_instruction_parts=_OMP_GLOBAL_INSTRUCTIONS,
        memory_inventory=None,
        skill_invocation_prefix="/skill:",
        # OMP scans Claude's project root, the shared `.agents` roots, and
        # `~/.claude/skills` as well; these three cost no write of their own
        # because each is already a sibling harness's declared root.
        skill_install_roots=("project-claude", "project-agents", "user-agents"),
        npm_entrypoint=None,
        requires_direct_entrypoint=False,
        native_telemetry=None,
        code_mode_tool=None,
        hook_reports_runtime_layer=False,
        # `-p` is print mode; `--no-tools` is the read-only guarantee. Its `task`
        # tool is what makes a subagent probe meaningful, so the default tool set is
        # left in place for that one.
        headless_probes=HeadlessProbes(
            read_only=("-p", "--no-tools"),
            read_tool=("-p",),
            subagent=("-p",),
            # `-p` keeps the full default tool set, which includes write and bash,
            # so the automations canary run can produce write and command facts.
            automations=("-p",),
        ),
        submission="terminal_line",
        root_completion="assistant_stop",
        screen="normal",
        publishes_cli_state=False,
        # Its tail repaints continuously, so a mangled WebGL context is
        # indistinguishable from incomplete replay and the override is not offered.
        webgl_unsafe=True,
        owns_scroll_viewport=False,
        applies_width_envelope=False,
        min_desktop_columns=None,
        suppresses_late_color_response=False,
        touch_scroll_rows_per_report=1,
        app_tail_reset="none",
        composer_clear_keys="",
        composer_newline="\x1b\r",
        composer_word_erase="",
        paste_leading_newline_submits=False,
        paste_submit_settle_seconds=0.18,
        paste_submit_settle_per_kib_seconds=0.08,
        native_hooks=True,
        transcript="semantic",
        pty="telemetry",
        normalized_events=_NORMALIZED_AGENT_EVENTS,
        tool_catalog=_OMP_TOOLS,
        tool_catalog_source="documented_catalog",
        # The extension mux already injects publishes the running process's own
        # runtime tool inventory, so nothing has to be spawned to read it.
        mcp_tool_source="live_process",
        hook_events=_OMP_HOOK_EVENTS,
    ),
    "pi": HarnessDescriptor(
        name="pi",
        display_name="pi",
        executable="pi",
        default_args=(),
        data_home=_pi_data_home,
        adapter_family="pi",
        transcript_dialect="pi",
        native_id_pattern=_UUID_NATIVE_ID,
        config_dir_name=".pi",
        script_base_name="pi",
        rollout_file_prefix=None,
        conversation_store_file=None,
        # Same layout as oh-my-pi, which is unsurprising for a fork: sessions live
        # under `<data_home>/sessions/<cwd-bucket>/*.jsonl`.
        conversation_discovery=ConversationDiscovery(subdirectory=("sessions",), pattern="*.jsonl"),
        # The mux extension reports `ctx.sessionManager.getSessionFile()` on
        # `session_start`. That is pi's only strong pane-to-conversation link:
        # unlike oh-my-pi it writes no `terminal-sessions/<terminal-id>`
        # breadcrumb (measured 2026-08-10 — its data home holds only auth.json,
        # extensions/, and sessions/, and upstream pi-tui ships no ttyid.ts).
        reports_transcript_path=True,
        provider_account_management=False,
        # In-process extension, ordered against its own transcript writes, as omp.
        hook_ordering_guarantee=True,
        repaints_scrollback=True,
        # pi's extension emits no permission event at all (`PermissionRequest` is
        # absent from its hook set), so there is nothing here to answer.
        hook_approval_decisions=False,
        approval_accept_key=None,
        # `pty` is a working-only reading, pinned to a captured pi 0.84.1 screen
        # (`working.pi_spinner`). It can veto delivery and detect activity; it
        # never grants idle, which hooks and the transcript already prove.
        state_sources=("hook", "transcript", "pty"),
        measurement_source="transcript",
        reports_conversation_rollover=True,
        assigns_conversation_id=False,
        resolves_transcript_by_cwd=True,
        spawn_id_argv=(),
        # `--session` and not `--resume`: pi's `--resume` is an interactive picker
        # that sits waiting for a keystroke, while `--session <id-or-path>` reopens
        # the named conversation directly.
        resume_argv=("--session",),
        seed_prompt_argv=(),
        # `--resume` is reserved as well as `--session`, and for a second reason: it
        # is pi's interactive picker, so a profile carrying it opens every pane on a
        # menu waiting for a keystroke rather than on a conversation.
        reserved_launch_args=("--session", "--resume"),
        # Measured 2026-08-29: `--model <pattern>` takes a "Model pattern or ID
        # (supports "provider/id" and optional ":<thinking>")", so it is the same
        # fuzzy vocabulary as omp's. An unmatched name is refused before any
        # request (`Model "<bogus>" not found. Use --list-models…`, exit 1).
        #
        # `--provider` is deliberately not declared. pi accepts the provider
        # inside the model token, so one field carries the whole answer, and
        # stripping a profile's `--provider` on behalf of a request that names
        # only a model would change more than the request asked for.
        model_selection=ModelSelection(
            argv=("--model",),
            aliases=frozenset(),
            id_prefixes=(),
            vocabulary="pattern",
            # A whitespace-aligned table under a `provider  model  context …`
            # header. There is no JSON form: `--mode json` is the *session's*
            # output mode and does not reach this listing (measured).
            catalog=ModelCatalog(argv=("--list-models",), format="provider_columns"),
        ),
        # `--session` appends to the same file wherever pi stands, so a fork would
        # put two writers on one conversation.
        branch_strategy=None,
        instruction_file_name="AGENTS.md",
        global_instruction_parts=_PI_GLOBAL_INSTRUCTIONS,
        memory_inventory=None,
        skill_invocation_prefix="/",
        # pi also reads its own `~/.pi/agent/skills`, but the shared `.agents`
        # roots reach it without a pi-only write.
        skill_install_roots=("project-agents", "user-agents"),
        npm_entrypoint=None,
        requires_direct_entrypoint=False,
        native_telemetry=None,
        code_mode_tool=None,
        hook_reports_runtime_layer=False,
        # No subagent probe: pi's documented tool set is read/write/edit/bash/glob/
        # grep/list with no task tool, so there is no subagent for a canary to
        # observe. Declaring one would demand evidence the CLI cannot produce.
        headless_probes=HeadlessProbes(
            read_only=("-p", "--no-tools"),
            read_tool=("-p",),
            subagent=None,
            # pi runs a tool as soon as the model asks, with no approval gate, so
            # `-p` alone permits the write and bash the automations canary needs.
            automations=("-p",),
        ),
        submission="terminal_line",
        root_completion="assistant_stop",
        screen="normal",
        publishes_cli_state=False,
        webgl_unsafe=False,
        owns_scroll_viewport=False,
        applies_width_envelope=False,
        min_desktop_columns=None,
        suppresses_late_color_response=False,
        touch_scroll_rows_per_report=1,
        app_tail_reset="none",
        composer_clear_keys="",
        composer_newline="\x1b\r",
        composer_word_erase="",
        paste_leading_newline_submits=False,
        paste_submit_settle_seconds=0.18,
        paste_submit_settle_per_kib_seconds=0.08,
        native_hooks=True,
        transcript="semantic",
        pty="telemetry",
        normalized_events=_PI_NORMALIZED_EVENTS,
        tool_catalog=_PI_TOOLS,
        tool_catalog_source="documented_catalog",
        # No MCP client at all, so there is no inventory to ask for.
        mcp_tool_source="none",
        hook_events=_PI_HOOK_EVENTS,
    ),
    "opencode": HarnessDescriptor(
        name="opencode",
        display_name="opencode",
        executable="opencode",
        default_args=(),
        data_home=_opencode_data_home,
        adapter_family="opencode",
        # A dialect of its own, read from `opencode.db` rather than from a file.
        # `transcript_dialect` names the record *shape* and the reader that parses
        # it, which is a separate question from whether those records arrive as
        # lines in a file: `opencode_store` projects its `message` and `part` rows
        # into records, and `transcript_view` reads them like any other dialect.
        transcript_dialect="opencode",
        native_id_pattern=r"ses_[A-Za-z0-9]{8,64}",
        config_dir_name=".opencode",
        script_base_name="opencode",
        rollout_file_prefix=None,
        conversation_store_file="opencode.db",
        # Rows, not files: discovery queries `session` instead of walking a tree.
        conversation_discovery=ConversationDiscovery(store=True),
        # There is no transcript file to report; conversations live as rows in
        # `opencode.db`, addressed by session id.
        reports_transcript_path=False,
        provider_account_management=False,
        # The plugin posts over loopback HTTP while the server writes the store
        # on its own schedule; nothing measured guarantees the POST lands after
        # the row it describes. Declared false so the transcript-liveness rule
        # keeps arbitrating rather than trusting hook order.
        hook_ordering_guarantee=False,
        repaints_scrollback=False,
        # opencode's plugin surface *does* expose a decision-capable permission
        # hook, but the mux plugin subscribes to the observational event bus
        # (`permission.updated` / `permission.replied`) instead, which reports a
        # decision and cannot make one. Flipping this to True is a plugin change,
        # not a registry edit.
        hook_approval_decisions=False,
        approval_accept_key=None,
        # opencode keeps conversations as rows in `opencode.db`, not as an
        # append-only file, so the byte-offset transcript tailer has nothing to
        # attach to and `transcript` is absent from the state sources. Its
        # `session` row carries running token and cost totals, which the adapter
        # reads directly on turn boundaries — exact, native, and not a parse.
        # No `pty`, and this is a measured conclusion rather than a deferral.
        # opencode's screens were captured (2026-08-10): it paints
        # absolutely-positioned frames on the alternate screen, so the byte
        # stream carries no line structure for a tail rule to read. Stripping
        # its control sequences yields interleaved fragments — "hree",
        # "evenEight" — where cursor moves overwrote earlier text. Any regex
        # matching that would be matching one frame's paint order by accident,
        # which is the marker-drift problem the rule table exists to avoid.
        # Reading opencode's screen would need a real emulator applying the
        # sequences to a buffer, which `_normalize_tail_text` is not.
        state_sources=("hook",),
        measurement_source="database",
        # `/new` mints a fresh `ses_…` in the same pane and the plugin reports it
        # as `session.created`, which is a CLI-reported rollover exactly as
        # Claude's SessionStart is. There is also no filesystem transcript-switch
        # heuristic here for the flag to suppress.
        reports_conversation_rollover=True,
        assigns_conversation_id=False,
        # A session row is keyed by id and carries its own `directory`; the
        # conversation never moves when the CLI's working directory changes.
        resolves_transcript_by_cwd=False,
        spawn_id_argv=(),
        resume_argv=("--session",),
        # The TUI's own initial-prompt flag; a positional names the project
        # directory (measured 2026-11-21: `opencode --prompt <text>` ran the
        # prompt in the TUI, and a positional prompt exited on a chdir error).
        seed_prompt_argv=("--prompt",),
        reserved_launch_args=("--session",),
        # Measured 2026-08-29: `-m, --model` is a top-level flag (so it applies to
        # the interactive launch mux performs, not only to `opencode run`) and
        # documents its format as `provider/model`. `qualified` refuses a bare
        # name for that reason, and refusing it here is worth doing because the
        # CLI's own refusal is useless: `opencode run --model <bogus>` exits 1
        # with an `UnknownError`/"Unexpected server error" that never names the
        # model, so a pane that died this way explains nothing.
        model_selection=ModelSelection(
            argv=("--model", "-m"),
            aliases=frozenset(),
            id_prefixes=(),
            vocabulary="qualified",
            # Already one `provider/model` per line, and drawn from the same
            # cached models.dev data the adapter reads for context windows.
            catalog=ModelCatalog(argv=("models",), format="qualified_lines"),
        ),
        # `--session` reopens the same row, so a fork would put two writers on one
        # conversation.
        branch_strategy=None,
        instruction_file_name="AGENTS.md",
        global_instruction_parts=_OPENCODE_GLOBAL_INSTRUCTIONS,
        memory_inventory=None,
        skill_invocation_prefix="/",
        skill_install_roots=("project-agents", "user-agents"),
        npm_entrypoint=None,
        requires_direct_entrypoint=False,
        native_telemetry=None,
        code_mode_tool=None,
        hook_reports_runtime_layer=False,
        # `opencode run` is the non-interactive form. Its read-only guarantee is
        # configuration (`permission` in opencode.json) rather than a flag, so a
        # probe that needs one writes it; the argv is the same either way. Excluded
        # from the transcript canary regardless, because it writes no transcript.
        headless_probes=HeadlessProbes(
            read_only=("run",),
            read_tool=("run",),
            subagent=("run",),
            # No `automations` probe: opencode writes no transcript file to replay,
            # so the in-process automations canary cannot drive it. Its live
            # measurement is covered by the store canary (`live_store_harnesses`)
            # instead, reading its `session` row after an `opencode run`.
        ),
        submission="terminal_line",
        root_completion="session_idle",
        screen="alternate",
        publishes_cli_state=False,
        webgl_unsafe=False,
        owns_scroll_viewport=False,
        applies_width_envelope=False,
        min_desktop_columns=None,
        suppresses_late_color_response=False,
        touch_scroll_rows_per_report=1,
        app_tail_reset="none",
        composer_clear_keys="",
        composer_newline="\x1b\r",
        composer_word_erase="",
        paste_leading_newline_submits=False,
        paste_submit_settle_seconds=0.18,
        paste_submit_settle_per_kib_seconds=0.08,
        native_hooks=True,
        # Semantic records, read from the store rather than tailed from a file.
        # This is the automation-evidence label, not a claim that a byte-offset
        # tailer follows it: `transcript` is absent from `state_sources` above
        # because nothing here moves lifecycle state, while the records themselves
        # are readable on demand for the Transcript tab and history search.
        transcript="semantic",
        pty=None,
        normalized_events=_NORMALIZED_AGENT_EVENTS,
        tool_catalog=_OPENCODE_TOOLS,
        tool_catalog_source="runtime_dependent",
        # Its server surface reports connection status rather than a tool
        # inventory; revisit if upstream adds one.
        mcp_tool_source="none",
        hook_events=_OPENCODE_HOOK_EVENTS,
    ),
    "agy": HarnessDescriptor(
        name="agy",
        display_name="Antigravity",
        executable="agy",
        default_args=(),
        data_home=_agy_data_home,
        adapter_family="agy",
        # Records of its own: `{step_index, source, type, status, created_at}` with
        # USER_INPUT, PLANNER_RESPONSE (model, tokens, `tool_calls`), GENERIC (one
        # tool result per call, in call order), and SYSTEM_MESSAGE.
        transcript_dialect="agy",
        native_id_pattern=_UUID_NATIVE_ID,
        config_dir_name=".gemini",
        script_base_name="agy",
        rollout_file_prefix=None,
        conversation_store_file=None,
        # `brain/<conversation>/.system_generated/logs/transcript_full.jsonl`. The
        # file names no working directory, so the inspector reads it from the CLI's
        # own `conversation_summaries.db` beside `brain/`.
        conversation_discovery=ConversationDiscovery(
            subdirectory=("brain",), pattern="transcript_full.jsonl"
        ),
        # Every hook payload carries `transcriptPath`, which is the binding.
        reports_transcript_path=True,
        provider_account_management=False,
        # Hooks run as separate processes the CLI waits on, but nothing measured
        # orders a hook's POST against the transcript line it describes.
        hook_ordering_guarantee=False,
        # A normal-screen TUI whose spinner and footer repaint in place, so the DOM
        # renderer is the safe default.
        repaints_scrollback=True,
        # agy's only decision-capable hook is PreToolUse, which mux must never
        # install (it denies on `{}`), so nothing here can answer an approval.
        hook_approval_decisions=False,
        approval_accept_key=None,
        state_sources=("hook", "transcript", "pty"),
        measurement_source="transcript",
        # `/new` mints a conversation and its first prompt fires SessionStart with
        # the new id (measured), which is the CLI's own rollover report.
        reports_conversation_rollover=True,
        assigns_conversation_id=False,
        # A conversation lives under `brain/<id>/` wherever the CLI stands.
        resolves_transcript_by_cwd=False,
        spawn_id_argv=(),
        # `--conversation <id>` reopens the conversation directly; agy prints exactly
        # `agy --conversation=<id>` when it exits.
        resume_argv=("--conversation",),
        # `-i/--prompt-interactive` runs the prompt and keeps the session
        # (measured 2026-11-21 against 1.5.13, in a ConPTY: the prompt ran,
        # a typed second turn followed, and it waits behind the folder-trust
        # dialog when the cwd is untrusted). A positional exits 2.
        seed_prompt_argv=("-i",),
        # `-c/--continue` opens whichever conversation was last, which is not the
        # one a resume names.
        reserved_launch_args=("--conversation", "--continue", "-c"),
        # Measured 2026-11-20 against agy 1.5.13: `--model <id>` takes the exact id
        # `agy models` prints (`gemini-4-neon-high`), and an unknown name is refused
        # before any request with the available list (exit 1). The ids span vendors
        # (`gemini-`, `claude-`, `gpt-oss-`), so there is no namespace to check and
        # `pattern` states that rather than inventing one.
        model_selection=ModelSelection(
            argv=("--model",),
            aliases=frozenset(),
            id_prefixes=(),
            vocabulary="pattern",
            catalog=ModelCatalog(argv=("models",), format="id_tab_label"),
        ),
        # `/fork` is a TUI command with no CLI form, and `--conversation` reopens the
        # same conversation, so resuming one twice would put two writers on it. The
        # fork a program can ask for is `session/fork` on `agy acp` (`agy_fork.py`).
        branch_strategy="acp_fork",
        instruction_file_name="AGENTS.md",
        global_instruction_parts=_AGY_GLOBAL_INSTRUCTIONS,
        memory_inventory=None,
        skill_invocation_prefix="/",
        # agy reads `<workspace>/.agents/skills/` (walked up to the repository
        # root) and its global customization root `~/.gemini/config/skills/` - the
        # CLI's own bundled `agy-customizations` docs name both. It does *not* read
        # `~/.agents/skills` (measured: skills there are absent from `/skills`).
        # Automatic delivery uses neither: the adapter puts the skill into the
        # per-session `--add-dir` workspace, which agy loads as a workspace of its
        # own (measured), so no checkout is written. These two are what
        # `swemux install-skill` targets.
        skill_install_roots=("project-agents", "user-gemini-config"),
        npm_entrypoint=None,
        requires_direct_entrypoint=False,
        native_telemetry=None,
        code_mode_tool=None,
        hook_reports_runtime_layer=False,
        # `-p` is print mode and takes the prompt as its own value, so it is always
        # last: agy refuses `-p --dangerously-skip-permissions <prompt>` (exit 2,
        # "-p took ... as its prompt", measured live 2026-11-21). It has no
        # tool-free switch, so the read-only probe is a prompt that needs none.
        # Unattended writes and commands need `--dangerously-skip-permissions`,
        # which only the automations probe takes.
        headless_probes=HeadlessProbes(
            read_only=("-p",),
            read_tool=("-p",),
            subagent=None,
            automations=("--dangerously-skip-permissions", "-p"),
        ),
        submission="terminal_line",
        root_completion="assistant_stop",
        screen="normal",
        publishes_cli_state=False,
        webgl_unsafe=False,
        owns_scroll_viewport=False,
        applies_width_envelope=False,
        min_desktop_columns=None,
        suppresses_late_color_response=False,
        touch_scroll_rows_per_report=1,
        app_tail_reset="none",
        # agy has no whole-composer clear: Esc and Ctrl+C leave a draft alone, and
        # Ctrl+U kills one line, then joins the empty line onto the one above. A
        # burst therefore clears a draft of about half its length in lines. Measured
        # 2026-11-20 with the submitted prompt as the oracle (agy's own stderr log
        # line lands in the composer area, so no screen reading could be trusted):
        # 12 presses emptied a three-line draft and 128 a 60-line paste, and the
        # surplus does nothing to an empty composer. 256 covers ~128 lines. It is
        # one write, which is also what lets the estimate recognise it as a clear
        # while a single operator Ctrl+U, which empties nothing, is not one.
        composer_clear_keys="\x15" * 256,
        # Measured 2026-11-20: ESC+CR put a newline into the draft
        # (`line-one\nline-two` reached the PreInvocation hook as one prompt).
        composer_newline="\x1b\r",
        # Measured: BS is a one-character backspace here; Ctrl+W erases a word.
        composer_word_erase="\x17",
        paste_leading_newline_submits=False,
        paste_submit_settle_seconds=0.18,
        paste_submit_settle_per_kib_seconds=0.08,
        native_hooks=True,
        transcript="semantic",
        pty="telemetry",
        normalized_events=_NORMALIZED_AGENT_EVENTS,
        tool_catalog=_AGY_TOOLS,
        tool_catalog_source="runtime_dependent",
        mcp_tool_source="none",
        hook_events=_AGY_HOOK_EVENTS,
        terminal_status_protocol="osc7501",
        interrupt_clears_composer=False,
    ),
}

AGENT_BACKENDS = frozenset(HARNESSES)

# Families whose adapter attaches the swe-mux skill to the session itself rather
# than writing it into the checkout: Claude through a data-dir `--plugin-dir`, agy
# through the `.agents/skills/` of its per-session `--add-dir` workspace.
SESSION_SKILL_FAMILIES: frozenset[AdapterFamily] = frozenset({"claude", "agy"})


def host_executable(harness: HarnessDescriptor) -> str:
    """The default command for this harness on *this* host.

    The registry declares Windows-shaped names (`claude.exe`, `codex.exe`) because
    Windows was the only host. On POSIX that is not merely cosmetic - it is wrong in
    a way that silently produces a broken session. Under WSL the Windows install is
    on PATH through interop, so `shutil.which("claude.exe")` *succeeds*, resolving to
    `/mnt/c/.../claude.exe`. A Linux daemon then launches a Windows binary: it runs,
    it paints a TUI, its working directory is reported as the wsl.localhost share, its
    transcript is written into the Windows home where no Linux path points, and the
    process is not in any Linux process group so cleanup cannot reach it.

    Measured exactly that way on 2026-08-17 before this existed.
    """
    executable = harness.executable
    if not IS_WINDOWS and executable.casefold().endswith(".exe"):
        return executable[: -len(".exe")]
    return executable


def descriptor(name: str) -> HarnessDescriptor:
    return HARNESSES[name]


def inbox_hook(name: str) -> Literal["inline", "receipt"] | None:
    harness = HARNESSES.get(name)
    return harness.inbox_hook if harness else None


def native_id_matches(name: object, native_id: str) -> bool:
    """Whether ``native_id`` has the shape this harness's conversation ids take.

    Anchored: a substring match would accept an id with arbitrary text around it,
    and the value reaches file paths and database keys.
    """
    if not isinstance(name, str) or name not in HARNESSES:
        return False
    return re.fullmatch(HARNESSES[name].native_id_pattern, native_id) is not None


def transcript_dialect(name: object) -> TranscriptDialect | None:
    """Which record reader parses this backend's conversation, if any.

    The single question every transcript-parsing consumer asks. `shell` and any
    harness without parseable records answer ``None``, which callers must handle
    as "there is nothing to read" rather than "read it as the default".
    """
    if not isinstance(name, str) or name not in HARNESSES:
        return None
    return HARNESSES[name].transcript_dialect


def agent_harnesses() -> tuple[str, ...]:
    """Every registered harness, in declaration order.

    Declaration order is the product's own ordering, so the first entry is the
    reasonable default for a caller that must pick an agent and was given nothing to
    go on. Callers should prefer a configured default and fall back here.
    """
    return tuple(HARNESSES)


def harnesses_at_least(level: HarnessLevel | str) -> tuple[str, ...]:
    threshold = HarnessLevel[level] if isinstance(level, str) else level
    return tuple(name for name, harness in HARNESSES.items() if harness.level >= threshold)


def is_agent_harness(name: object) -> bool:
    return isinstance(name, str) and name in HARNESSES


def is_backend(name: object) -> TypeGuard[Backend]:
    return isinstance(name, str) and (name == "shell" or name in HARNESSES)


def require_backend(name: str) -> Backend:
    if is_backend(name):
        return name
    raise ValueError(ui_message("harness.0f887fe49e", value1=name))


def has_observable_transcript(name: object) -> bool:
    return (
        isinstance(name, str)
        and name in HARNESSES
        and HARNESSES[name].level >= HarnessLevel.observed
    )


def delivers_prompts_through_pty(name: object) -> bool:
    return (
        isinstance(name, str)
        and name in HARNESSES
        and HARNESSES[name].submission == "terminal_line"
    )


def reports_lifecycle_hooks(name: object) -> bool:
    return isinstance(name, str) and name in HARNESSES and HARNESSES[name].native_hooks


def repaints_scrollback(name: object) -> bool:
    """Whether this harness's TUI rewrites content already committed to scrollback.

    Doubles as the gate for client-requested repaints: only a harness that keeps its
    transcript on the normal screen and floods the retained ring with live-region
    repaint traffic can leave a fresh attach with no scrollback to show, and only
    such a harness restates its transcript in response to a width pulse.
    """
    return isinstance(name, str) and name in HARNESSES and HARNESSES[name].repaints_scrollback


def needs_resize_repaint(name: object) -> bool:
    """Whether a settled width change leaves this harness's screen needing a pulse.

    An alternate-screen TUI cannot recover from a width change on its own, and the
    reason is a three-way disagreement no single participant can see:

    - xterm never reflows the alternate buffer. Reflow is gated on the buffer having
      scrollback, which the alternate buffer does not, so a width change only pads or
      truncates each line in place and leaves the old wrapping behind.
    - ConPTY *does* rewrap its console buffer, then emits a diff against its own
      previous frame. Lines whose content it considers unchanged are never sent.
    - The child repaints on SIGWINCH, but into a ConPTY buffer that already holds the
      rewrapped text, so most of that repaint also diffs away to nothing.

    Everyone is individually correct and the browser is left holding cells from the
    old wrapping with nothing on the way to overwrite them. Growing is the visible
    direction because rewrapping wider changes little in ConPTY's own buffer, so it
    emits least exactly when the browser needs most; shrinking pushes text down, which
    changes enough lines that the emitted diff happens to repair the screen. Hence the
    hand workaround this replaces: drag wide, then nudge narrower to force a real one.

    Normal-screen harnesses (Codex, OMP) are excluded because they keep appending and
    repainting their live region, so any gap is overwritten within a frame. Their
    scrollback problem is the opposite one and is served by `repaints_scrollback`.
    """
    return isinstance(name, str) and name in HARNESSES and HARNESSES[name].screen == "alternate"


def publishes_cli_state(name: object) -> bool:
    """Whether this CLI writes its own liveness to a state file mux reads.

    The single home for the question. Both the layer that reads those files and the
    PTY classifier that lets a CLI-state reading veto or override a screen reading
    must agree, and the classifier used to answer it with a hardcoded ``"claude"``.
    """
    return isinstance(name, str) and name in HARNESSES and HARNESSES[name].publishes_cli_state


def transcript_closes_every_turn(name: object) -> bool:
    """Whether an unclosed turn in this CLI's transcript proves a turn is running."""
    return (
        isinstance(name, str)
        and name in HARNESSES
        and HARNESSES[name].transcript_closes_every_turn
    )


def repaints_while_working(name: object) -> bool:
    """Whether this CLI writes to its terminal continuously while a turn runs."""
    return isinstance(name, str) and name in HARNESSES and HARNESSES[name].repaints_while_working


def assigns_conversation_id(name: object) -> bool:
    """Whether mux dictates this harness's conversation id at spawn.

    True makes ``record.native_session_id`` authoritative from the first moment, so
    only an exact id match may bind a transcript and a mismatched file is the wrong
    file rather than a newer identity. False means the CLI mints its own and the
    record carries a placeholder until discovery. Fails closed for a shell or an
    unknown name, because treating a placeholder as authoritative leaves a session
    permanently unobserved.
    """
    return isinstance(name, str) and name in HARNESSES and HARNESSES[name].assigns_conversation_id


def conversation_id_argv(name: object) -> tuple[str, ...]:
    """Argv tokens after which this harness's argv carries a conversation id.

    Spawn and resume tokens together, because the caller recovering an id from a
    recorded command line does not know which kind of launch produced it.
    """
    if not isinstance(name, str) or name not in HARNESSES:
        return ()
    harness = HARNESSES[name]
    return (*harness.spawn_id_argv, *harness.resume_argv)


def native_id_from_args(name: object, args: Sequence[str]) -> str | None:
    """The conversation id a recorded command line names, if it names one.

    Returns ``None`` when the argv carries no id, which is the ordinary case for a
    harness that mints its own: the id is discovered later rather than dictated.
    """
    tokens = conversation_id_argv(name)
    if not tokens:
        return None
    for token in tokens:
        if token not in args:
            continue
        index = list(args).index(token) + 1
        if index < len(args):
            return str(args[index])
    return None


def reserved_launch_args(name: object) -> tuple[str, ...]:
    """Argv a launch profile for this backend may not set.

    Empty for `shell` and for anything unrecognized: a shell profile's argv is the
    whole point of a shell profile, and mux adds only a wrapper the resolver builds
    around it rather than flags the user could collide with.
    """
    if not isinstance(name, str) or name not in HARNESSES:
        return ()
    return HARNESSES[name].reserved_launch_args


def reserved_launch_arg_conflict(name: object, args: Sequence[str]) -> str | None:
    """The first reserved token these launch-profile arguments set, if any.

    An entry ending in `=` or `.` matches by prefix so a value-carrying config
    override (`notify={...}`, `mcp_servers.mux.url=...`) is recognized without
    reserving the flag that introduces it.
    """
    reserved = reserved_launch_args(name)
    if not reserved:
        return None
    for argument in args:
        text = str(argument)
        for token in reserved:
            if token.endswith(("=", ".")):
                if text.startswith(token):
                    return token
            elif text == token or text.startswith(f"{token}="):
                return token
    return None


def model_selection(name: object) -> ModelSelection | None:
    """How `name`'s CLI is told which model to run, or `None` when unmeasured."""
    if not isinstance(name, str) or name not in HARNESSES:
        return None
    return HARNESSES[name].model_selection


def release_alias_advice() -> str:
    """What every tool that takes a model says about aliases, read off the registry.

    A full id is what an agent reaches for unprompted, because it is what its own
    session reports, and a schedule written with one keeps running that release
    long after a newer one ships. Nothing about the schedule looks wrong when that
    happens, so the choice has to be put in front of whoever writes the value.
    """
    named = "; ".join(
        f"{name}: {', '.join(harness.model_selection.release_aliases)}"
        for name, harness in HARNESSES.items()
        if harness.model_selection is not None and harness.model_selection.release_aliases
    )
    return (
        f"Prefer an alias where the CLI has one ({named}): it runs the newest release each "
        "time, while a full id stays on that release until somebody changes it."
    )


def resolve_launch_model(name: object, model: str) -> str | None:
    """The value `name`'s CLI is given for `model`, or `None` when unrecognized.

    `None` covers both refusals on purpose - a harness that declares no model
    argument and a name that harness would not accept - because a caller has to
    handle them the same way (refuse before spawning) and only the *message*
    differs. `model_refusal` builds that message.
    """
    selection = model_selection(name)
    return selection.resolve(model) if selection is not None else None


def model_refusal(name: object, model: str) -> str | None:
    """Why `name` cannot be launched on `model`, or `None` when it can.

    Both refusals name the launch profile as the way through, because a profile's
    arguments are unvalidated by design and are how a model mux has not measured
    still reaches its CLI.
    """
    selection = model_selection(name)
    label = descriptor(name).display_name if isinstance(name, str) and name in HARNESSES else name
    if selection is None:
        return (
            f"mux has not measured how to choose a model for {label} at launch, so "
            f"this session cannot be started with one; set it in a launch profile "
            f"for that harness instead"
        )
    if selection.resolve(model) is None:
        spoken = normalize_model_name(model) or str(model)
        return f"{label} does not recognize the model {spoken!r}; it takes {selection.describe()}"
    return None


def model_catalog(name: object) -> ModelCatalog | None:
    """How to ask `name`'s CLI which models it has, or `None` when it cannot be."""
    selection = model_selection(name)
    return selection.catalog if selection is not None else None


def model_agreement(
    name: object, requested: str, provider: str | None, observed: str | None
) -> ModelAgreement:
    """Whether the model `name`'s session reports running is the one it was given.

    The layer no launch-time check can replace. Two of the five harnesses
    fuzzy-match, so a request can land on a *different* real model with nothing
    said; a third (Codex) does not validate at launch at all. In every one of
    those cases the only thing that settles it is what the harness itself reports
    once a turn has produced usage.

    `pending` for a session that has not reported yet, and for a harness with no
    declared selection - not `divergent`. Silence is not disagreement.
    """
    selection = model_selection(name)
    if selection is None or not str(requested or "").strip():
        return "pending"
    return selection.agreement(requested, provider or "", observed or "")


def strip_model_args(name: object, args: Sequence[str]) -> list[str]:
    """`args` without any model this harness's CLI would read from them.

    Run before a request-level model is appended, so the request replaces the
    global harness arguments and the launch profile rather than sitting beside
    them. Two `--model` flags on one command line is a per-CLI coin toss, and the
    precedence the product promises is not something to leave to a coin toss.
    """
    selection = model_selection(name)
    if selection is None:
        return [str(argument) for argument in args]
    kept: list[str] = []
    skip = False
    for argument in args:
        text = str(argument)
        if skip:
            skip = False
            continue
        if text in selection.argv:
            # Its value is the next token and goes with it.
            skip = True
            continue
        if any(text.startswith(f"{flag}=") for flag in selection.argv):
            continue
        if any(text.startswith(prefix) for prefix in selection.config_prefixes):
            # `-c model=…` is two tokens and the flag introducing it was kept a
            # moment ago; dropping the value alone would leave a dangling `-c`.
            if kept and kept[-1].startswith("-"):
                kept.pop()
            continue
        kept.append(text)
    return kept


def model_launch_args(name: object, resolved_model: str) -> tuple[str, ...]:
    """The argv that tells `name`'s CLI to run `resolved_model`.

    Takes an already-resolved value (`resolve_launch_model`) rather than raw
    operator input, so the canonical spelling the operator confirmed on a card is
    the exact spelling handed to the CLI.
    """
    selection = model_selection(name)
    if selection is None or not resolved_model:
        return ()
    return (selection.argv[0], resolved_model)


def resume_command(name: object, native_id: str) -> str | None:
    """The plain vendor CLI command that reopens this conversation elsewhere.

    Deliberately the clean command rather than mux's instrumented argv: it exists to
    be pasted into an ordinary terminal, so it carries no hook settings, no notify
    override, and no per-session extension. ``None`` for a non-harness.
    """
    if not isinstance(name, str) or name not in HARNESSES or not native_id:
        return None
    harness = HARNESSES[name]
    return " ".join((harness.script_base_name, *harness.resume_argv, native_id))


def suppresses_late_color_response(name: object) -> bool:
    """Whether a late OSC 10/11 reply must be dropped rather than delivered.

    True for a CLI whose startup palette probe accepts such replies for a bounded
    interval and treats a later one as composer input. Dropping an optional response
    is safer than injecting one the CLI will type.
    """
    return (
        isinstance(name, str)
        and name in HARNESSES
        and HARNESSES[name].suppresses_late_color_response
    )


def composer_insertion_rules(name: object) -> tuple[str, bool]:
    """``(newline keys, lift a leading newline out of the paste)`` for a backend.

    The pair every path that writes operator text into a composer needs, resolved
    once so the daemon and the browser cannot disagree about what a byte does. An
    unregistered backend — a shell — keeps the defaults, which is the historical
    ESC+CR and no lifting.
    """
    if not isinstance(name, str) or name not in HARNESSES:
        return DEFAULT_NEWLINE_KEYS, False
    harness = HARNESSES[name]
    return harness.composer_newline, harness.paste_leading_newline_submits


#: The settle a backend nobody has characterised keeps: the pair that was a
#: global constant for every harness before the trait existed, so an unmeasured
#: CLI is sent exactly the bytes, at exactly the pace, it always was.
DEFAULT_PASTE_SUBMIT_SETTLE = (0.18, 0.08)

#: Bounded so a huge body cannot stall a delivery path behind arithmetic. Beyond
#: this the settle has stopped being a settle and the caller's retry - where it
#: has one - is the mechanism that matters.
MAX_PASTE_SUBMIT_SETTLE_SECONDS = 4.0


def paste_submit_settle_rules(name: object) -> tuple[float, float]:
    """``(base seconds, seconds per KiB)`` to wait between a paste and its Enter.

    Resolved through the registry for the same reason
    :func:`composer_insertion_rules` is: the daemon queue and the browser's own
    insert-and-submit path both need it, and a second copy of the number is what
    drifts. See ``HarnessDescriptor.paste_submit_settle_seconds`` for where the
    measured values come from and why they are only a first guess.
    """
    if not isinstance(name, str) or name not in HARNESSES:
        return DEFAULT_PASTE_SUBMIT_SETTLE
    harness = HARNESSES[name]
    return (
        harness.paste_submit_settle_seconds,
        harness.paste_submit_settle_per_kib_seconds,
    )


def paste_submit_settle_seconds(name: object, byte_count: int, *, floor: float = 0.0) -> float:
    """How long to wait before submitting a ``byte_count`` paste to ``name``.

    The one place the arithmetic lives, for the three callers that stage text and
    then press Enter: the prompt queue, the voice dictation path, and - through
    the registry payload rather than through this function - the browser. Each
    had its own constant, and the two that shared one shared Claude's.

    ``floor`` lets a caller hold a minimum of its own (the queue's configurable
    ``submit_delay``). It raises the settle and can never lower it: an operator
    slowing deliveries down must not be able to undo a harness's measured need.
    """
    base, per_kib = paste_submit_settle_rules(name)
    start = max(base, floor)
    return min(MAX_PASTE_SUBMIT_SETTLE_SECONDS, start + (byte_count / 1024.0) * per_kib)


def branch_strategy(name: object) -> BranchStrategy | None:
    """How a live conversation is forked for this harness, or ``None`` for no strategy."""
    if not isinstance(name, str) or name not in HARNESSES:
        return None
    return HARNESSES[name].branch_strategy


def branchable_harnesses() -> tuple[str, ...]:
    return tuple(name for name, harness in HARNESSES.items() if harness.branch_strategy)


def branches_from_message(name: object) -> bool:
    """Whether a branch of this harness can be cut at a chosen message.

    The distinction the browser needs: a harness with a `POINT_BRANCH_STRATEGIES`
    strategy is offered a point to branch from, while every other branchable harness
    can only fork from where the conversation currently stands, so offering it a
    picker would present a choice the daemon would then ignore.
    """
    return branch_strategy(name) in POINT_BRANCH_STRATEGIES


def branches_whole(name: object) -> bool:
    """Whether a branch of this harness can be made without naming a cut at all."""
    return branch_strategy(name) in WHOLE_BRANCH_STRATEGIES


def live_canary_harnesses() -> tuple[str, ...]:
    """Harnesses the live transcript-conformance canary can drive against a real CLI.

    Three declarations have to hold. The harness must declare a headless probe, so
    there is a non-interactive read-only invocation to run; it must declare a
    transcript dialect, because the canary's assertion is that the observer parses
    what the real binary just wrote; and it must *report a transcript path*, i.e.
    keep its conversation as a file to replay. A harness that keeps its conversation
    in its own database (opencode declares a dialect but ``reports_transcript_path``
    is false) is excluded here by derivation rather than by a skip: there is no
    transcript file for this canary to replay, and pretending otherwise would make
    the tier report a pass it never ran. Its live measurement is covered by
    :func:`live_store_harnesses` instead.
    """
    return tuple(
        name
        for name, harness in HARNESSES.items()
        if harness.headless_probes.read_only is not None
        and harness.transcript_dialect is not None
        and harness.reports_transcript_path
    )


def live_store_harnesses() -> tuple[str, ...]:
    """Harnesses whose live canary reads a store row instead of replaying a file.

    The database-measured counterpart to :func:`live_canary_harnesses`. A harness
    that keeps its conversation in its own store (``measurement_source == "database"``)
    writes no transcript file, so the transcript canary cannot see it; its live
    proof is a real ``opencode run`` followed by one indexed read of the ``session``
    row through the adapter. Excluded from the transcript canary and included here
    by the same declared capability, so a store-backed harness is covered rather
    than silently skipped.
    """
    return tuple(
        name
        for name, harness in HARNESSES.items()
        if harness.headless_probes.read_only is not None
        and harness.measurement_source == "database"
    )


def live_automation_harnesses() -> tuple[str, ...]:
    """Harnesses whose live run can feed the automations pipeline real Tier 0 facts.

    A subset of the transcript canary: the harness must additionally declare an
    ``automations`` probe (one that permits writing a file, running a command, and
    running a test), because provenance and declared-vs-verified read the
    file_write/file_read/test_result facts such a run produces. A harness with no
    automations probe is excluded by derivation, never skipped.
    """
    return tuple(
        name
        for name in live_canary_harnesses()
        if HARNESSES[name].headless_probes.automations is not None
    )


def live_control_harnesses() -> tuple[str, ...]:
    """Agent harnesses whose live sessions can be driven through the mux MCP wire.

    Every registered harness is an agent, so the one real filter is the MCP client:
    pi ships none (``adapter_family == "pi"``) and so cannot register the mux server
    or call a tool through it. pi is therefore excluded here by its declared
    capability rather than by a skip, exactly as the frontend gates its per-harness
    MCP toggle on the same fact (``public_harness_registry`` capability ``mcp``).
    """
    return tuple(name for name, harness in HARNESSES.items() if harness.adapter_family != "pi")


def live_subagent_harnesses() -> tuple[str, ...]:
    """Harnesses whose live canary can be asked to spawn a subagent.

    A harness with no subagent tool declares no subagent probe, and is excluded here
    rather than skipped inside the test: skipping reports a pass for a run that never
    happened, while a derived exclusion states that the capability is absent.
    """
    return tuple(
        name
        for name in live_canary_harnesses()
        if HARNESSES[name].headless_probes.subagent is not None
    )


def live_telemetry_harnesses() -> tuple[str, ...]:
    """Harnesses whose live canary can drive a read-only tool and produce telemetry."""
    return tuple(
        name
        for name in live_canary_harnesses()
        if HARNESSES[name].headless_probes.read_tool is not None
    )


def conversation_store_path(name: object) -> Path | None:
    """The store file holding this harness's conversations, if it keeps one.

    ``None`` for a harness with one file per conversation, whose location an adapter
    computes from the conversation id. Registry-derived so the two independent
    readers of that store - the adapter for token and cost figures, and the
    transcript reader for the messages - resolve the same file.
    """
    if not isinstance(name, str) or name not in HARNESSES:
        return None
    harness = HARNESSES[name]
    if harness.conversation_store_file is None:
        return None
    return harness.data_home() / harness.conversation_store_file


def instruction_harnesses() -> tuple[str, ...]:
    """Harnesses that read a measured root instruction file."""
    return tuple(name for name, harness in HARNESSES.items() if harness.instruction_file_name)


def harness_for_command(executable: str, arguments: Sequence[str]) -> str | None:
    """Which harness an already-launched command line is running, if any.

    Answers from the registry rather than from a hardcoded pair of vendors. The
    executable name is the primary signal and every harness declares one; the npm
    entrypoint is the fallback for a CLI launched through its JS entry rather than
    its shim, and only the harnesses that ship that way declare one.

    ``None`` for a shell or anything unrecognized, which callers must treat as "no
    claim" rather than as a default harness.

    Both separators split a path on every host, as they already do for the
    entrypoint: the answer is a property of the command line, not of the machine
    reading it. `Path.name` splits only on the host's own separator, so on Linux and
    macOS a Windows executable path was one opaque name and matched nothing.
    """
    name = (executable or "").replace("\\", "/").rsplit("/", 1)[-1].casefold()
    entrypoint = str(arguments[0]).replace("\\", "/").casefold() if arguments else ""
    for harness in HARNESSES.values():
        base = harness.script_base_name.casefold()
        if name in {base, f"{base}.exe", f"{base}.cmd", f"{base}.ps1"}:
            return harness.name
        if harness.npm_entrypoint is not None:
            package, suffix = harness.npm_entrypoint
            if package.casefold() in entrypoint and entrypoint.endswith(suffix.casefold()):
                return harness.name
    return None


def replay_needs_repaint(name: object) -> bool:
    """Whether a *bounded* replay window can leave this harness's screen incomplete.

    An alternate-screen TUI's retained bytes are a differential frame stream, not a
    transcript. Measured 2026-08-11 across eight live Claude panes: steady-state output
    addresses only the five rows that actually change (spinner, context meter, status),
    while the input box border and the prompt are drawn once and then left alone for as
    long as they look the same. `Session.replay_bytes` restates `?1049h` for a window
    carrying no toggle of its own, and that sequence *clears* the alternate buffer — so a
    bounded window starts the client from a blank screen and can only fill the cells it
    happens to contain.

    Whether that reconstructs to a whole screen is therefore luck: it holds only when a
    full repaint landed inside the window. The same sweep, run twice, found one pane of
    eight reconstructing with no border and no prompt — the user-visible "statusline is
    missing until I resize the window" — and it was a different pane each run.

    Normal-screen harnesses are excluded for the reason given in `needs_resize_repaint`:
    their transcript is real scrollback lines, so a bounded window is a shorter history
    rather than a partial frame. Their opposite problem — a ring wrapped until the window
    holds no transcript at all — is `repaints_scrollback`.
    """
    return isinstance(name, str) and name in HARNESSES and HARNESSES[name].screen == "alternate"


def harness_screen_env(name: object) -> dict[str, str]:
    """The environment that pins ``name`` to the screen its descriptor declares.

    Empty for a shell, an unknown name, and every harness whose renderer is not chosen
    by its environment. See `HarnessDescriptor.screen_env`.
    """
    if not isinstance(name, str) or name not in HARNESSES:
        return {}
    return dict(HARNESSES[name].screen_env)


def screen_mismatch(name: object, observed: str | None) -> str | None:
    """The screen a started CLI is drawing to, when it is not the one declared.

    ``observed`` is the daemon's own reading of the child's screen switch
    (`screen_mode.ScreenModeParser`): ``"alternate"``, ``"normal"``, or ``None`` when
    the child never switched, which is the normal screen. Returns that effective
    screen when it disagrees with the descriptor, else ``None``.

    The answer is only meaningful once the CLI has taken its terminal over and the
    reading covers every byte it wrote since its spawn; `CliStartup.screen_check_due`
    is what says both are true. Every pulse and replay rule keyed on
    `HarnessDescriptor.screen` is wrong for a session this returns non-None for.
    """
    if not isinstance(name, str) or name not in HARNESSES:
        return None
    effective = "alternate" if observed == "alternate" else "normal"
    return effective if effective != HARNESSES[name].screen else None


@dataclass(frozen=True, slots=True)
class HarnessInstallation:
    """Whether one harness's CLI is present on this machine, and where.

    Machine state, deliberately kept out of the descriptor: a `HarnessDescriptor`
    is the same on every host, while this answer differs per machine and per
    configured executable. It rides the public payload only when the daemon
    computes it (`public_harness_registry(installations=...)`); the generated seed
    carries none, because a static file cannot hold a machine fact.

    `installed` is the union of two independent signals so a freshly installed CLI
    that has not run yet, and a CLI whose executable resolves but whose data home
    is absent, both read as present. `resolved_path` is the real executable the
    launcher would run, with mux's own `~/.mux/bin` shims stripped, or ``None``
    when nothing resolves.
    """

    installed: bool
    resolved_path: str | None
    # The CLI's own reported version, best-effort. `None` when not probed or the
    # CLI did not answer. Machine state, so it rides the runtime payload only, never
    # the generated seed.
    cli_version: str | None = None


# The last CLI version mux was verified against, per harness. Empty by default so
# the "newer than mux tested" signal never fires on a guessed bound; a maintainer
# arms it by adding a version here after testing a release. A CLI newer than its
# bound degrades gracefully (unknown models fall back to their family context
# window, see claude_models.py); this only surfaces that the pairing is untested.
TESTED_CLI_VERSIONS: dict[str, str] = {}

_VERSION_TOKEN = re.compile(r"\d+(?:\.\d+)*")


def _parse_version(text: str | None) -> tuple[int, ...] | None:
    if not text:
        return None
    match = _VERSION_TOKEN.search(text)
    if not match:
        return None
    return tuple(int(part) for part in match.group().split("."))


def version_is_untested(cli_version: str | None, tested: str | None) -> bool:
    """True when a parseable CLI version is strictly newer than the tested bound.

    Fails closed: if either version cannot be parsed, or no bound is set, it
    reports untested=False rather than a false "newer than tested".
    """
    current = _parse_version(cli_version)
    bound = _parse_version(tested)
    if current is None or bound is None:
        return False
    return current > bound


def probe_cli_version(name: str, executable: str | None = None) -> str | None:
    """Best-effort `<cli> --version`, cached briefly. Never raises.

    Kept out of :func:`detect_installation` so the hot enablement path stays a
    filesystem-only check; only the registry payload pays for the subprocess.

    The probe itself is `cli_version.py`, shared with the agent-environment
    inventory. What stays here is the shape the registry wants: the version *token*,
    because :func:`version_is_untested` compares it against a tested bound, with the
    CLI's own version line as the fallback when nothing in the banner parses
    as a version. The exit status is deliberately not consulted - a CLI that prints its
    version and exits nonzero has still told us its version.
    """
    from .cli_version import probe

    harness = HARNESSES[name]
    override = executable.strip() if executable and executable.strip() else ""
    result = probe(override or harness.executable)
    if result is None:
        return None
    return result.token or (result.version_line or None)


def detect_installation(name: str, executable: str | None = None) -> HarnessInstallation:
    """Detect whether ``name``'s CLI is installed, resolving its real executable.

    ``executable`` is the user's configured override for this harness when set,
    which is what makes detection agree with what the launcher would actually run;
    it falls back to the descriptor default.

    Resolution goes through ``which_real_cli`` and never ``shutil.which``: the daemon
    prepends ``~/.mux/bin`` to PATH and writes a shim for every harness, so a plain
    ``which`` succeeds on a machine with no such CLI installed. It is the same call a
    launch resolves through, npm's ``codex.cmd`` behind a configured ``codex.exe``
    included, so a CLI that would start is never reported as missing. The data-home check
    is the second, independent signal.
    """
    from .shim_paths import which_real_cli

    harness = HARNESSES[name]
    override = executable.strip() if executable and executable.strip() else ""
    resolved = which_real_cli(override or harness.executable)
    try:
        home_exists = harness.data_home().exists()
    except OSError:
        home_exists = False
    return HarnessInstallation(installed=bool(resolved) or home_exists, resolved_path=resolved)


def detect_installations(
    harness_exe: dict[str, str] | None = None,
) -> dict[str, HarnessInstallation]:
    """Detect every registered harness, honouring per-harness executable overrides."""
    overrides = harness_exe or {}
    return {name: detect_installation(name, overrides.get(name)) for name in HARNESSES}


def detect_installations_with_versions(
    harness_exe: dict[str, str] | None = None,
) -> dict[str, HarnessInstallation]:
    """Detection plus a best-effort CLI version probe, for the registry payload.

    The version subprocess is cached (see :func:`probe_cli_version`), so only the
    first registry read after a change pays for it; the hot enablement path uses
    the version-free :func:`detect_installations`.
    """
    import dataclasses

    overrides = harness_exe or {}
    result: dict[str, HarnessInstallation] = {}
    for name in HARNESSES:
        found = detect_installation(name, overrides.get(name))
        if found.resolved_path is not None:
            found = dataclasses.replace(
                found, cli_version=probe_cli_version(name, overrides.get(name))
            )
        result[name] = found
    return result


#: How long the polled registry read may reuse the previous detection. Every browser
#: re-reads `/api/harnesses` with each fleet refresh, and detection resolves every
#: registered harness against PATH - twice for an absent one, across every PATH
#: directory and PATHEXT suffix - which measured 2026-09-24 as ~9% of the daemon's
#: GIL time at 2.5 fleet refreshes a second. What it answers changes when a CLI is
#: installed or removed, so a few seconds of reuse costs nothing; the setup panel,
#: where an install just happened, asks for a fresh read instead.
DETECTION_REUSE_SECONDS = 10.0
_detection_reuse: dict[tuple[object, ...], tuple[float, dict[str, HarnessInstallation]]] = {}


def reused_installations_with_versions(
    harness_exe: dict[str, str] | None = None,
    *,
    max_age: float = DETECTION_REUSE_SECONDS,
    clock: Callable[[], float] | None = None,
) -> dict[str, HarnessInstallation]:
    """:func:`detect_installations_with_versions`, reused for up to ``max_age`` seconds.

    Keyed by the executable overrides and PATH, so a changed setting or environment
    is never answered from an older detection. ``max_age=0`` detects afresh and
    refreshes the reuse. Only the last key is kept: there is one live configuration.
    """
    import time

    overrides = dict(harness_exe or {})
    key = (tuple(sorted(overrides.items())), os.environ.get("PATH", ""))
    now = (clock or time.monotonic)()
    previous = _detection_reuse.get(key)
    if previous is not None and now - previous[0] < max_age:
        return dict(previous[1])
    detected = detect_installations_with_versions(overrides)
    _detection_reuse.clear()
    _detection_reuse[key] = (now, detected)
    return dict(detected)


def enabled_backends(
    harness_enabled: dict[str, bool], harness_exe: dict[str, str] | None = None
) -> tuple[str, ...]:
    """Harnesses a launcher should offer, resolving the three-state enablement rule.

    ``harness_enabled`` holds only explicit user choices; an absent key means
    "follow detection". So a CLI installed later appears on its own, a user may
    force one on before installing it, and one they own but never use can be
    hidden. This is a launcher filter only: a disabled harness stays spawnable by
    an explicit API or CLI call, and every status, transcript, and history surface
    keeps seeing all registered harnesses.
    """
    overrides = harness_exe or {}
    result: list[str] = []
    for name in HARNESSES:
        if name in harness_enabled:
            if harness_enabled[name]:
                result.append(name)
        elif detect_installation(name, overrides.get(name)).installed:
            result.append(name)
    return tuple(result)


def resolve_default_harness(*, preferences: Sequence[str], available: Sequence[str]) -> str | None:
    """The agent harness to use when something needs one and nobody named it.

    ``preferences`` is the operator's stated intent in narrowing order - a
    Project's own default, then the install-wide one, then whatever the general
    launcher default happens to be - and ``available`` is what this machine can
    actually run (:func:`enabled_backends`). The first preference that is both a
    registered agent and available wins; failing all of them, the first available
    agent does, because "you have exactly one agent installed" is by far the most
    common shape and asking that operator to choose is asking nothing.

    ``None`` means there is genuinely no agent to launch, which callers must
    surface as "install or enable one" rather than silently substituting a shell.
    A shell cannot receive a seeded prompt, so falling back to one would turn a
    missing-harness problem into a launch that succeeds and does nothing.

    Non-agent preferences (``shell``, most often, since the install-wide
    ``default_backend`` defaults to it) are skipped rather than rejected: they
    are a legitimate answer to a different question.
    """
    offered = [name for name in available if is_agent_harness(name)]
    for candidate in preferences:
        name = str(candidate or "").strip()
        if name and is_agent_harness(name) and name in offered:
            return name
    return offered[0] if offered else None


def provider_account_harnesses() -> tuple[str, ...]:
    return tuple(name for name, harness in HARNESSES.items() if harness.provider_account_management)


FRONTEND_REGISTRY_SEED_PATH = ("frontend", "src", "harnessRegistrySeed.ts")


def frontend_registry_seed_source() -> str:
    """The generated TypeScript seed the browser renders with before its first snapshot.

    Generated rather than hand-written because a hand-written copy is a second
    registry: the previous one had opencode two capability levels below its
    descriptor and pi missing a state source, and nothing compared them. The daemon
    replaces this seed atomically on the first application refresh, so its only job
    is to keep that first render coherent - but "coherent" means agreeing with the
    daemon, which only generation guarantees.

    Emitted as TypeScript rather than JSON so it type-checks against the payload
    interface and needs no import attributes in any of the three runtimes that read
    it (Vite, `tsc`, and `node --experimental-strip-types`).
    """
    payload = json.dumps(public_harness_registry(), indent=2, sort_keys=False)
    return (
        "// GENERATED FILE - do not edit by hand.\n"
        "// Regenerate: uv run python packaging/generate_frontend_registry.py\n"
        "// Source of truth: src/swe_mux/harness.py (public_harness_registry).\n"
        "// tests/test_harness_registry.py fails when this file drifts from it.\n"
        "import type { HarnessRegistryPayload } from './harnessRegistry.ts'\n"
        "\n"
        f"export const HARNESS_REGISTRY_SEED: HarnessRegistryPayload = {payload}\n"
    )


def public_harness_registry(
    installations: dict[str, HarnessInstallation] | None = None,
) -> dict[str, object]:
    """Browser-safe registry projection used to gate frontend surfaces.

    Every per-harness fact the browser needs travels here. A trait absent from this
    payload is one the frontend has to hardcode, which is how a harness name ends up
    compiled into a terminal module and drifts from the descriptor that owns it.

    `version` stays stable while fields are only added: consumers read the keys they
    know and default the rest, so a browser older than the daemon keeps working.
    Version 2 removed the obsolete harness-scoped external usage capability.

    ``installations`` is the machine's live detection, added per harness as
    ``installed`` and ``resolved_path`` when the daemon supplies it. It is
    deliberately omitted from the generated seed (which passes ``None``): a static
    file cannot carry a machine fact, and the browser treats a missing ``installed``
    as "detection not yet known", which reads as enabled for the first paint until
    the daemon snapshot narrows it.
    """

    def detection(name: str) -> dict[str, object]:
        if installations is None or name not in installations:
            return {}
        found = installations[name]
        payload: dict[str, object] = {
            "installed": found.installed,
            "resolved_path": found.resolved_path,
        }
        if found.cli_version is not None:
            payload["cli_version"] = found.cli_version
            payload["version_untested"] = version_is_untested(
                found.cli_version, TESTED_CLI_VERSIONS.get(name)
            )
        return payload

    return {
        "version": 2,
        "harnesses": [
            {
                "name": harness.name,
                **detection(harness.name),
                # Static "last tested against" bound, in the seed. `None` until a
                # maintainer arms it in TESTED_CLI_VERSIONS.
                "tested_cli_version": TESTED_CLI_VERSIONS.get(harness.name),
                "display_name": harness.display_name,
                "level": harness.level.name,
                "state_sources": list(harness.state_sources),
                "measurement_source": harness.measurement_source,
                # The clean vendor CLI name and the tokens preceding a conversation
                # id, so the browser composes a resume command instead of knowing one.
                "cli_name": harness.script_base_name,
                "resume_argv": list(harness.resume_argv),
                # So the launch-profile editor can refuse an argument as it is typed
                # rather than only on save. The daemon still validates: this copy is a
                # hint, and a browser older than the daemon simply shows no hint.
                "reserved_launch_args": list(harness.reserved_launch_args),
                "skill_invocation_prefix": harness.skill_invocation_prefix,
                "composer_clear_keys": harness.composer_clear_keys,
                "composer_newline": harness.composer_newline,
                "composer_word_erase": harness.composer_word_erase,
                "paste_leading_newline_submits": harness.paste_leading_newline_submits,
                "paste_submit_settle_seconds": harness.paste_submit_settle_seconds,
                "paste_submit_settle_per_kib_seconds": (
                    harness.paste_submit_settle_per_kib_seconds
                ),
                "capabilities": {
                    "observed": harness.level >= HarnessLevel.observed,
                    "transcript": bool(harness.transcript),
                    "measurement": harness.measurement_source != "none",
                    "lifecycle_hooks": harness.native_hooks,
                    # Whether the mux MCP server can be registered for this harness,
                    # gating the per-harness MCP toggle in Settings. pi has no MCP
                    # client, so its toggle is not offered.
                    "mcp": harness.adapter_family != "pi",
                    # How the automatic swe-mux skill delivery reaches this
                    # harness, so the browser states the difference instead of
                    # implying the two routes are symmetric: "session" attaches
                    # a data-dir plugin per session (Claude's `--plugin-dir`)
                    # and writes nothing into any checkout; "project" writes
                    # `.agents/skills/` into the session's project tree at
                    # spawn, because that CLI accepts no per-session route.
                    "skill_delivery": (
                        "session" if harness.adapter_family in SESSION_SKILL_FAMILIES else "project"
                    ),
                    "pty_delivery": harness.submission == "terminal_line",
                    "provider_accounts": harness.provider_account_management,
                    "repaints_scrollback": harness.repaints_scrollback,
                    "assigns_conversation_id": harness.assigns_conversation_id,
                    # The CLI resolves a conversation's directory from its working
                    # directory, so a copied resume command only works from the
                    # session's cwd and the browser has to say so.
                    "resolves_transcript_by_cwd": harness.resolves_transcript_by_cwd,
                    "branch": harness.branch_strategy is not None,
                    # Branching from a chosen message, as distinct from branching at
                    # all. The rail offers a picker only where the daemon can honour
                    # one.
                    "branch_from_message": harness.branch_strategy in POINT_BRANCH_STRATEGIES,
                    "webgl_unsafe": harness.webgl_unsafe,
                    "owns_scroll_viewport": harness.owns_scroll_viewport,
                    "width_envelope": harness.applies_width_envelope,
                    "min_desktop_columns": harness.min_desktop_columns,
                    "suppresses_late_color_response": harness.suppresses_late_color_response,
                    "touch_scroll_rows_per_report": harness.touch_scroll_rows_per_report,
                    "app_tail_reset": harness.app_tail_reset,
                },
            }
            for harness in HARNESSES.values()
        ],
    }
