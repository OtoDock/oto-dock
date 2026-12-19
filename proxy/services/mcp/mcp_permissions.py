"""Per-MCP-tool permission tiers — manifest declaration → mode decision.

A manifest's optional ``permissions`` block assigns each tool one of four
tiers (weakest gate first): ``open`` never prompts in any mode (including
plan), ``standard`` asks only in Ask, ``sensitive`` asks in Ask and goes to
the engine's own reviewer in Auto, ``critical`` always asks — and is denied
outright in no-human contexts (the unattended ``auto`` of tasks and phone
calls) rather than hanging. Tools without a manifest declaration fall back
to ``sensitive`` (asked in the asking modes, run silently in Don't Ask and
unattended).

A tool's own annotations decide its tier where no manifest rule names it
(the MCP standard's ``readOnlyHint`` / ``destructiveHint`` /
``openWorldHint``, with the standard's defaults for a missing one: not
read-only, destructive, open-world), read in Codex's order (``hint_tier``):
read-only → ``open`` first (a tool that only reads changes nothing, whatever
else it claims); then an explicit destructive hint → ``sensitive``;
non-destructive AND closed-world, both sent → ``standard``; anything else →
``sensitive``. Codex's own MCP approval rule reads the same hints the same
way. A tool that sent no hints, or whose
list the platform never read, takes the manifest's ``default_tier``. The
hints are the server's own word; the platform keeps what it read from the
tool lists it fetches (a Direct LLM session's, the listing job's, a Docker
tool's door) in the ``mcp_tool_labels`` table, where the Outside people
picks read them too (``record_tool_hints``). A stored label counts until a
read replaces it. A label never makes a function looser than its manifest's
rule: the rule decides the tier, and Read only grants no function a rule
rates above a function that only reads (``rule_tier``). For a tool that
ships with the platform, a function that no rule names never asks less with
no label than its own label says, and a function an earlier release
labelled read-only gets a rule above ``open`` on the day it changes; until a
read replaces it, a stored label can be older than the code.

Consulted from the ``mcp__`` branch of ``decide_tool_permission`` (all CLI
layers + the Codex approval bridge) and from the Direct-LLM inline gate. The
tool name arrives canonical: an engine that mangles the server key in its
hook names (Codex) restores it in its own ``canonical_tool_name``.

Trust rail: a manifest that ships with the platform (``mcps/custom/``) may
declare any tier through any rule form. A catalog-installed manifest
(``mcps/community/``, ``mcps/skills/``) gets ``open`` honored ONLY from an
EXACT tool-name rule — a glob or ``default_tier`` resolving to ``open``
clamps to ``standard``. The catalog review process is the trust gate, and
requiring each silent tool to be named individually makes a T0 grant
impossible to hide in a wildcard and trivially auditable in a catalog PR
diff. The rail keys off the SCAN DIRECTORY (``manifest.mcp_dir``), never the
self-declared ``category`` field.
"""

import json
import logging
import threading
from collections.abc import Iterable
from fnmatch import fnmatchcase
from pathlib import Path

from core.permission_modes import (
    AUTO_REVIEW_MODE,
    DONT_ASK_MODE,
    PLAN_MODE,
    UNATTENDED_MODE,
)
from services.mcp.mcp_manifest_parse import ships_with_platform
from services.mcp.mcp_manifest_types import (
    PERMISSION_TIERS,
    McpManifest,
    PermissionRule,
    PermissionsBlock,
)

logger = logging.getLogger(__name__)

# Global fallback for tools with no manifest declaration — asked in Ask,
# reviewed in Auto, silent in Don't Ask and unattended.
DEFAULT_TIER = "sensitive"

# Modes with no human to answer a prompt: a ``critical`` tool is denied with
# an explanation instead of blocking forever.
_NO_HUMAN_MODES = {UNATTENDED_MODE}


def _is_glob(pattern: str) -> bool:
    """True if a permission rule's tool pattern is a glob (vs exact name)."""
    return any(ch in pattern for ch in "*?[")


def _is_bundled(manifest: McpManifest) -> bool:
    """True if the manifest ships with the platform (``mcps/custom/``).

    Directory-keyed on purpose: the ``category`` field is self-declared JSON
    a catalog manifest could spoof, while the install directory is
    operator-controlled (the installer writes catalog MCPs to
    ``mcps/community/``). The parser lowers ``critical`` by the same test.
    """
    return ships_with_platform(manifest.mcp_dir)


def manifest_for_server(server_name: str) -> McpManifest | None:
    from services.mcp import mcp_registry
    for m in mcp_registry.get_all_manifests().values():
        if (m.server_name or m.name) == server_name:
            return m
    return None


def _rule_for(block: PermissionsBlock, tool_name: str) -> PermissionRule | None:
    """The first rule of a ``permissions`` block that names the tool, by
    exact name or glob; None when none does."""
    for rule in block.rules:
        if rule.tool == tool_name or (_is_glob(rule.tool) and fnmatchcase(tool_name, rule.tool)):
            return rule
    return None


def rule_tier(server_name: str, tool_name: str) -> str | None:
    """The tier a manifest rule names for ``mcp__<server_name>__<tool_name>``,
    as written (before the exact-name rail), None when no rule names it."""
    manifest = manifest_for_server(server_name)
    if manifest is None or manifest.permissions is None:
        return None
    rule = _rule_for(manifest.permissions, tool_name)
    return rule.tier if rule is not None else None


def resolve_tool_tier(server_name: str, tool_name: str) -> str:
    """Resolve the permission tier for ``mcp__<server_name>__<tool_name>``.

    Manifest lookup matches the hook convention (``server_name`` is the
    mcpServers key — ``manifest.server_name`` falling back to the manifest
    name). First-match-wins over ``permissions.rules``; no match → the
    tool's own hints (``hint_tier``); no hints → ``default_tier``; no block
    / unknown server → ``DEFAULT_TIER``.
    """
    if not server_name or not tool_name:
        return DEFAULT_TIER
    manifest = manifest_for_server(server_name)
    block = manifest.permissions if manifest is not None else None
    if block is None:
        return hint_tier(tool_hints(server_name, tool_name)) or DEFAULT_TIER

    bundled = manifest is not None and _is_bundled(manifest)
    rule = _rule_for(block, tool_name)
    if rule is not None:
        if (
            rule.tier == "open"
            and not bundled
            and rule.tool != tool_name  # matched via glob, not exact name
        ):
            logger.info(
                "MCP permissions: %s/%s — community glob rule %r grants "
                "'open'; clamped to 'standard' (exact-name rail)",
                server_name, tool_name, rule.tool,
            )
            return "standard"
        return rule.tier
    hinted = hint_tier(tool_hints(server_name, tool_name))
    if hinted:
        return hinted
    if block.default_tier == "open" and not bundled:
        logger.info(
            "MCP permissions: %s/%s — community default_tier 'open' clamped "
            "to 'standard' (exact-name rail)",
            server_name, tool_name,
        )
        return "standard"
    return block.default_tier


# --- The tools' own hints ------------------------------------------------------

#: The MCP standard's tool annotations the tier reads.
HINT_KEYS: tuple[str, ...] = ("readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint")
# A tier's strictness, to log a tier a server's new hints loosen.
_STRICTNESS = {"open": 0, "standard": 1, "sensitive": 2, "critical": 3}
# The file the labels lived in before 2.0, under the data dir: read once
# into the table when the table is empty, then left alone.
_HINTS_FILE = "mcp-tool-hints.json"
_hints: dict[str, dict[str, dict]] = {}
#: The stamp (``tool_listing.stamp_of``) each tool that ships with the
#: platform had at the last read whose labels were written, by manifest
#: name, kept in the setting ``tool_listing.BUNDLED_VERSIONS_KEY``: the first
#: start of a new version lists again each tool whose stamp moved.
_stamps: dict[str, str] = {}
_hints_loaded = False
_hints_lock = threading.Lock()


def reads_only(hints: dict | None) -> bool:
    """Whether a function's labels say it only reads (``readOnlyHint``
    true). A function with no label, or an unlisted one, does not."""
    return hints is not None and hints.get("readOnlyHint") is True


def reset_cache() -> None:
    """Forget the loaded labels (a test's fixture): the next read loads
    the table again."""
    global _hints_loaded
    with _hints_lock:
        _hints.clear()
        _stamps.clear()
        _hints_loaded = False


def hint_tier(hints: dict | None) -> str | None:
    """The tier a tool's annotations give it, None when it sent none. Read
    in Codex's order: read-only first (a tool that only reads changes
    nothing, whatever else it claims)."""
    if not hints or not any(k in hints for k in HINT_KEYS):
        return None
    if hints.get("readOnlyHint") is True:
        return "open"
    if hints.get("destructiveHint") is True:
        return "sensitive"
    if hints.get("destructiveHint") is False and hints.get("openWorldHint") is False:
        return "standard"
    return "sensitive"


def codex_asks(hints: dict | None) -> bool:
    """Whether Codex's own MCP approval rule asks for a tool with these
    annotations (an unannotated tool asks)."""
    tier = hint_tier(hints)
    return tier is None or tier == "sensitive"


def _hints_path() -> Path:
    import config
    return Path(config.PLATFORM_DATA_DIR) / _HINTS_FILE


def _legacy_file_labels() -> dict[str, dict[str, dict]]:
    """The labels of the file a 1.9.x install kept, by server; empty when
    there is none or it cannot be read."""
    try:
        data = json.loads(_hints_path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        logger.warning("MCP permissions: the tool hints file is unreadable; not imported")
        return {}
    out: dict[str, dict[str, dict]] = {}
    if isinstance(data, dict):
        for server, tools in data.items():
            if isinstance(server, str) and isinstance(tools, dict):
                out[server] = {t: h for t, h in tools.items()
                               if isinstance(t, str) and isinstance(h, dict)}
    return out


def _load_hints_locked() -> None:
    """The table into memory, once. An empty table takes the 1.9.x file's
    labels first, so an upgraded install keeps what its sessions listed. A
    store that cannot be read leaves the cache empty for this process and
    logs it; the next process loads again."""
    global _hints_loaded
    if _hints_loaded:
        return
    from services.mcp.tool_listing import BUNDLED_VERSIONS_KEY
    from storage import database as task_store
    from storage.mcp import mcp_store
    try:
        stored = mcp_store.get_all_tool_labels()
        if not stored:
            for server, tools in _legacy_file_labels().items():
                mcp_store.replace_tool_labels(server, tools)
                stored[server] = tools
        try:
            stamps = json.loads(task_store.get_platform_setting(BUNDLED_VERSIONS_KEY) or "{}")
        except ValueError:
            stamps = {}
    except Exception:  # noqa: BLE001  # the store is unreachable: the tiers fall back to the manifests' word
        logger.warning("MCP permissions: the tool labels could not be read; starting empty", exc_info=True)
        stored, stamps = {}, {}
    _hints.clear()
    _hints.update(stored)
    _stamps.clear()
    if isinstance(stamps, dict):
        _stamps.update({k: v for k, v in stamps.items() if isinstance(k, str) and isinstance(v, str)})
    _hints_loaded = True


def _save_hints_locked(server_name: str) -> bool:
    from storage.mcp import mcp_store
    try:
        mcp_store.replace_tool_labels(server_name, _hints.get(server_name, {}))
    except Exception:  # noqa: BLE001  # the store is unreachable: the labels stay in memory for this process
        logger.warning("MCP permissions: the tool labels of %s could not be written", server_name,
                       exc_info=True)
        return False
    return True


def _save_stamps_locked() -> None:
    from services.mcp.tool_listing import BUNDLED_VERSIONS_KEY
    from storage import database as task_store
    try:
        task_store.set_platform_setting(BUNDLED_VERSIONS_KEY, json.dumps(_stamps, sort_keys=True))
    except Exception:  # noqa: BLE001  # the next start lists the tool again
        logger.warning("MCP permissions: the stamps of the tool labels could not be written", exc_info=True)


def _shipped_stamp(server_name: str) -> tuple[str, str] | None:
    """``(manifest name, stamp now)`` for a tool that ships with the
    platform (``tool_listing.stamp_of``), None for any other tool."""
    from services.mcp import mcp_registry
    from services.mcp.tool_listing import stamp_of
    manifest = mcp_registry.get_manifest_by_config_key(server_name)
    if manifest is None or not _is_bundled(manifest):
        return None
    return manifest.name, stamp_of(manifest)


def label_stamp(mcp_name: str) -> str:
    """The stamp a tool that ships with the platform had at its last read
    whose labels were written, "" when none was."""
    with _hints_lock:
        _load_hints_locked()
        return _stamps.get(mcp_name, "")


def tool_hints(server_name: str, tool_name: str) -> dict | None:
    """The annotations a server last sent for a tool, None when unknown."""
    with _hints_lock:
        _load_hints_locked()
        return _hints.get(server_name, {}).get(tool_name)


def known_tools(server_name: str) -> list[str]:
    """The tools of a server whose list the platform has read."""
    with _hints_lock:
        _load_hints_locked()
        return sorted(_hints.get(server_name, {}))


def record_tool_hints(server_name: str, tools: Iterable[tuple[str, dict | None]]) -> None:
    """Keep the annotations a server's tool list carried (a Direct LLM
    session's ``list_tools``, the listing job's, a Docker tool's door),
    written through to the table when they change. A list adds to and updates
    what is known and never shrinks it: a server lists by the session's
    role (agent-config-mcp hands a viewer three tools, a run two), so a
    shorter list is that session's view, not the maker's word, and a Read
    only pick or limit built on the labels must not lose its functions to
    it (an empty list is a start that failed). A function the maker removed
    stays known, harmless: nothing can call it. A tier a new hint loosens is
    logged: a server can change its own word between versions.

    For a tool that ships with the platform, the read's stamp
    (``tool_listing.stamp_of``) is kept once its labels are written, never
    before (``label_stamp``)."""
    if not server_name:
        return
    listed = {name: {k: hints[k] for k in HINT_KEYS if isinstance(hints.get(k), bool)}
              for name, hints in ((n, h or {}) for n, h in tools) if name}
    if not listed:
        return
    shipped = _shipped_stamp(server_name)
    with _hints_lock:
        _load_hints_locked()
        old = _hints.get(server_name, {})
        fresh = {**old, **listed}
        stamp_moved = shipped is not None and _stamps.get(shipped[0]) != shipped[1]
        if old == fresh and not stamp_moved:
            return
        for name, hints in fresh.items():
            before, after = hint_tier(old.get(name)), hint_tier(hints)
            if before and after and _STRICTNESS[after] < _STRICTNESS[before]:
                logger.info("MCP permissions: %s/%s now labels itself %s (was %s)",
                            server_name, name, after, before)
        _hints[server_name] = fresh
        if _save_hints_locked(server_name) and shipped is not None and stamp_moved:
            _stamps[shipped[0]] = shipped[1]
            _save_stamps_locked()
    if old == fresh:
        return
    # The Outside people picks compare what Read only gave before and after.
    from services.mcp import outside_picks
    outside_picks.labels_changed(server_name, old, fresh)


def codex_server_default(server_name: str) -> str | None:
    """``default_tools_approval_mode`` for a Codex session's server:
    ``prompt`` while the platform has not read the server's tool list and a
    glob rule names some of its tools sensitive or critical (the per-tool
    tables need exact names, unknown until a session lists them, and such a
    tool's own label could have Codex run it unasked); None otherwise."""
    if known_tools(server_name):
        return None
    manifest = manifest_for_server(server_name)
    if manifest is None or manifest.permissions is None:
        return None
    if any(_is_glob(r.tool) and r.tier in ("sensitive", "critical")
           for r in manifest.permissions.rules):
        return "prompt"
    return None


def codex_tool_approvals(server_name: str) -> dict[str, str]:
    """``approval_mode`` per tool for a Codex session's ``[mcp_servers.<k>.
    tools.<t>]`` tables, where the platform's tier and Codex's own rule
    disagree: ``approve`` for a critical tool (the person's card is its one
    judge) and for an open or standard tool Codex would ask about,
    ``prompt`` for a sensitive tool it would not (a manifest rule beats a
    hint on Codex too). Over the tools whose list was read and the
    manifest's exact rule names."""
    manifest = manifest_for_server(server_name)
    names = set(known_tools(server_name))
    if manifest is not None and manifest.permissions is not None:
        names |= {r.tool for r in manifest.permissions.rules if not _is_glob(r.tool)}
    out: dict[str, str] = {}
    for name in sorted(names):
        tier = resolve_tool_tier(server_name, name)
        asks = codex_asks(tool_hints(server_name, name))
        if tier == "critical" or (tier in ("open", "standard") and asks):
            out[name] = "approve"
        elif tier == "sensitive" and not asks:
            out[name] = "prompt"
    return out


def tier_decision(tier: str, mode: str) -> str:
    """The tier × mode outcome: ``"allow"`` | ``"prompt"`` | ``"deny"``.

    ================  ===  ==========  ====  =======  =====
    tier              ask  autoReview  plan  dontAsk  auto
    ================  ===  ==========  ====  =======  =====
    open              allow allow      allow allow    allow
    standard          prompt allow     deny  allow    allow
    sensitive         prompt prompt    deny  allow    allow
    critical          prompt prompt    deny  prompt   deny
    ================  ===  ==========  ====  =======  =====

    ``plan`` allows only ``open`` (reads/recoverable writes that support
    planning). ``critical`` in a no-human mode returns ``deny``
    (deny-and-inform at the call site). Sensitive's ``prompt`` in Auto is
    the engine's own reviewer when it runs one for the call (the hook gives
    no decision), the card otherwise. Callers translate ``"prompt"`` into
    their surface's mechanism (dashboard block-and-wait, interactive
    ``"ask"``, Codex bridge answer).
    """
    if tier not in PERMISSION_TIERS:  # unknown → safest prompt-capable tier
        tier = DEFAULT_TIER
    if tier == "open":
        return "allow"
    if mode == PLAN_MODE:
        return "deny"
    if tier == "critical":
        return "deny" if mode in _NO_HUMAN_MODES else "prompt"
    if mode in (DONT_ASK_MODE, UNATTENDED_MODE):
        return "allow"
    if tier == "standard":
        return "allow" if mode == AUTO_REVIEW_MODE else "prompt"
    return "prompt"  # sensitive in Ask / Auto
