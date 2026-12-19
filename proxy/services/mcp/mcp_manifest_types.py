"""MCP manifest data classes + their parse/validation enums.

The dataclasses describing a parsed ``manifest.json`` (``McpManifest`` and its
nested config / credential / hosted / instance / agent-context / companion-app /
network-target types), the small validation enums (``_VALID_*``), the public
``DEVICE_CAPABILITIES`` alias, and the ``companion_app`` block parser. Pure
data + stdlib only — no I/O, no ``config`` / ``logger`` / registry state — so
the manifest schema is importable without pulling in the registry engine.

``services.mcp.mcp_registry`` re-exports every name here, so the public surface
(``mcp_registry.McpManifest`` etc.) and all internal references are unchanged.
"""

import re
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TypeGuard


@dataclass
class ConfigField:
    key: str
    label: str
    input_type: str = "text"
    default: str = ""
    required: bool = False
    user_overridable: bool = False
    # The longer text behind the field's info button; the label stays short.
    description: str = ""


# Skill loading modes. "always" = full body inlined into the system prompt
# (the pre-2026-07 behavior; right for behavior-shaping skills the agent must
# know before deciding anything). "on_demand" = standard Agent Skills
# progressive disclosure: the body is materialized into the session's CLI
# skills dir and loaded only when a task matches the description. Absent
# field defaults to on_demand (agentskills.io semantics); bundled manifests
# stamp behavior-shaping skills "always" explicitly.
VALID_SKILL_LOADING = {"always", "on_demand"}
SKILL_LOADING_DEFAULT = "on_demand"

# Skill ids become filesystem path components at materialization
# (<config>/skills/<id>/) and folder names in skill packages, so they are
# constrained to the agentskills.io ``name`` grammar: lowercase alnum runs
# separated by single hyphens, max 64 chars. NEVER interpolate an id that
# fails this into a path.
SKILL_ID_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
SKILL_ID_MAX_LEN = 64

# A skill's audience names the tier of ``auth/roles.py`` a person needs for
# the skill to be listed and materialized for them: ``owner`` (manager,
# admin), ``editor`` (adds editor), ``workspace`` (adds contributor). Empty
# = everyone. The readers in ``mcp_registry`` judge it when told the person;
# a skill whose word is outside the three is dropped at parse.
SKILL_AUDIENCES = ("owner", "editor", "workspace")


@dataclass
class SkillDef:
    id: str
    file: str  # relative to MCP folder
    description: str = ""
    default_exclude_from: list[str] = field(default_factory=list)
    loading: str = SKILL_LOADING_DEFAULT  # "always" | "on_demand"
    audience: str = ""  # "" | "owner" | "editor" | "workspace"


# ``replaces``: a catalog entry's declaration of the sources it supersedes and
# the credential keys it renames. Information for the admin's switch decision,
# never an authorization. A key is
# a plain identifier; the platform's control keys start with ``_`` and are
# never renamed.
REPLACES_KEY_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")


@dataclass
class ReplacesDecl:
    source: str
    credentials: dict[str, str] = field(default_factory=dict)


@dataclass
class ServerConfig:
    # "none"/"none" = CONTEXT-ONLY MCP: no server process at all. The MCP
    # contributes instances (admin UI + per-agent authorization), skills,
    # dynamic prompt context, and network_targets, but emits no mcpServers
    # entry and never installs on satellites (a skill package is the shape;
    # ssh-hosts runs a small stdio server beside its instances and keys).
    runtime: str  # python, node, docker, none
    transport: str  # stdio, sse, none
    command: str = ""
    args: list[str] = field(default_factory=list)
    source: str = ""
    docker_compose: str = ""
    port: int = 0
    health_endpoint: str = ""
    # A Docker tool's own answer to "are you working?" (``GET`` this path,
    # ``{"busy": true|false}``): the idle sweep keeps a tool that says yes
    # awake for a bounded time (``services/containers/idle.py``). "" = never
    # asked, the tool sleeps by its use alone.
    busy_endpoint: str = ""
    # A Docker tool's tools whose calls the platform's door may hand on as a
    # job (``services/containers/door_jobs.py``), ``("*",)`` for every tool;
    # () keeps every call inside its call. Read by the door alone.
    jobs: tuple[str, ...] = ()
    url_template: str = ""
    # Opt-in for a Docker tool the platform runs that calls the proxy back
    # (the five file callbacks and listen): its door adds a callback token to
    # each call it forwards (``mcp_gateway.GatewayCredential.callbacks``). The
    # install refuses it on any other package, and the build reads it for
    # none. Default false; file-tools and video-tools set it.
    proxy_callbacks: bool = False
    # T2 (Docker-Compose) service-DNS name for this Docker MCP's container.
    # Absent ⇒ the manifest's canonical ``name``. Only consulted when the proxy
    # runs containerised (RUNNING_IN_DOCKER); on bare-metal the MCP is reached
    # on ``localhost`` and this is ignored. The T2 compose rewrite adds this as
    # a network alias so it resolves regardless of the compose service key.
    # See core/config/deployment.mcp_service_name + ${docker_mcp_host}.
    service_name: str = ""
    # T2/T3 pull target — the pre-built image a containerised proxy PULLS instead
    # of building (the docker-socket-proxy blocks `docker build`). Absent ⇒
    # build-from-context, which only works on a bare-metal proxy (T1) driving a
    # local daemon. The T2 compose rewrite swaps the catalog's `build:` for this
    # `image:`. See services/mcp/compose_rewrite.py.
    image: str = ""
    # Optional auto-update bound for unpinned node/python community MCPs — a PEP 440
    # specifier set (e.g. ">=2,<3"). Empty ⇒ unbounded (auto-update tracks the
    # absolute latest published version). When set, detection + install resolve the
    # latest version *within* the bound, so an upstream major can't auto-apply until
    # a contributor widens the bound in the catalog. Ignored for docker/git+.
    # See services/mcp/mcp_updater.resolve_latest_in_bound.
    version_constraint: str = ""
    # For a ``pypi:`` source: the packages the installer may build from a
    # source distribution. Everything else installs from wheels only, so no
    # build backend runs on the host; a catalog entry names an exception here
    # (a dependency with no wheel) and the curation review sees it.
    source_build: list[str] = field(default_factory=list)
    # Seconds one tool call of this server may take; 0 leaves each engine its
    # own (Codex's 60 s, Claude Code's 5 silent minutes over HTTP), short of a
    # media generation or a document conversion. Written as each engine's own
    # key (``mcp_session_config.call_limit_s``).
    tool_timeout_sec: int = 0
    # When a session starts this server's program: at the agent's first call
    # to one of its tools (the default; a stand-in answers its tool list
    # until then, services/mcp/tool_listing.py), or with the chat, for a
    # server whose list reads live data a saved answer could not repeat.
    starts: str = "first_call"


@dataclass
class CredentialConfig:
    type: str = "none"  # none, per_user, infra
    label: str = ""
    description: str = ""
    fields: list[dict[str, str]] = field(default_factory=list)
    service_account: bool = False
    oauth: dict | None = None
    # Vendor webhook receiver declaration. Dict kept as-is so the
    # GenericWebhookProvider + dispatcher walk the manifest at runtime — same
    # pattern as `oauth`. None = MCP doesn't receive vendor webhooks.
    webhooks: dict | None = None
    # A header-style API key for a vendor-hosted MCP server: ``{name,
    # value_from, proposed_hosts}``. The credential gateway adds the header
    # named ``name`` with the value of the declared ``credentials.fields``
    # key or env-delivered instance field ``value_from`` on the way out;
    # the manifest proposes the hosts, the admin approves them on the
    # Security tab under the manifest's name. Validated at parse
    # (``mcp_manifest_parse._validate_api_key_header``).
    api_key_header: dict | None = None
    # The secrets the tool sends in a header of its own toward declared
    # hosts: ``[{key, header, prefix, hosts}]``, the dicts as declared. The
    # credential exit may hand the tool a placeholder for ``key`` and write
    # ``prefix`` + the value in ``header`` on the way out; the hosts join
    # the MCP's allowlist rows under the manifest's name. Validated at parse
    # (``mcp_manifest_blocks._validate_exit``).
    exit: list[dict] | None = None
    ui_type: str = ""
    has_service_account: bool = False
    app_credential_fields: list[dict[str, str]] = field(default_factory=list)
    # The kinds of vendor application an admin may register for the
    # provider, each with its own admin fields (``credentials.oauth.app_kinds``,
    # validated at parse; storage/identity/oauth_app_kinds.py). None = the
    # OAuth App alone, its fields ``app_credential_fields``.
    app_kinds: dict | None = None


@dataclass
class HostedOAuthApp:
    """Hosted OAuth: the OtoDock relay performs the OAuth
    code→token exchange and every refresh server-side with OtoDock's
    ``client_secret``. The install holds NO secret — it receives only the
    user's own access/refresh tokens. No credential slug: the relay maps
    provider→app internally.
    """
    available: bool = False
    default_mode: str = "hosted"  # "self_managed" | "hosted"


@dataclass
class HostedApiKeyRelay:
    """Hosted paid-API relay: the MCP calls the relay (not the
    vendor) with the user's OtoDock token; the relay injects its vendor key,
    meters, and returns the result. The vendor key never reaches the install.

    ``relay_path`` is appended to ``config.OTODOCK_RELAY_BASE`` at runtime.
    Only declarable by MCPs whose code supports relay mode (ours / forks);
    only valid for ``instances.delivery == "env"``.
    """
    available: bool = False
    default_mode: str = "hosted"  # "self_managed" | "hosted"
    relay_path: str = ""
    min_balance_to_enable_usd: float = 0.0
    billing_setup_url: str = ""


@dataclass
class HostedConfig:
    """OtoDock hosted-relay offering for an MCP.

    Two independent sub-blocks — a manifest may declare either or both. Both
    route through the relay, which holds every OtoDock-owned secret; no secret
    ever lives in any install (self-hosted or cloud). Replaces the legacy
    ``hosted_service`` block.
    """
    oauth_app: HostedOAuthApp | None = None
    api_key_relay: HostedApiKeyRelay | None = None


@dataclass
class SystemRequirements:
    """OS-level package dependencies for an MCP.

    Each OS key is a list of package names understood by that distro's package
    manager. The installer uses these for pre-install dependency checks and
    logs a clear warning for a missing one, so admins can install it.

    node_min is an interpreter version floor — the installer rejects an MCP
    early if the local node is too old, avoiding cryptic npm errors later. (A
    Python MCP's floor lives in its upstream `requires-python`, which uv reads +
    auto-fetches at install, so no separate `python_min` gate is needed.)
    """
    debian: list[str] = field(default_factory=list)
    ubuntu: list[str] = field(default_factory=list)
    rhel: list[str] = field(default_factory=list)
    arch: list[str] = field(default_factory=list)
    macos_brew: list[str] = field(default_factory=list)
    node_min: str = ""    # e.g. "18"
    notes: str = ""       # free-text explanation shown to admin on soft-fail


@dataclass
class SandboxMountDef:
    """Conditional mount from an MCP manifest's sandbox config."""
    host: str       # template string (supports ${mcp_dir}, ${platform_root})
    sandbox: str    # mount point inside sandbox
    mode: str = "ro"  # "ro" or "rw"


@dataclass
class PathEnvValueRef:
    """One entry inside a multi-value ``path_env`` list.

    Same shape as a shorthand ``PathEnvDecl`` (role + optional subpath); the
    multi-value resolver iterates these, drops empty resolutions, and joins
    the rest into a single env var value.
    """
    role: str
    subpath: str = ""


@dataclass
class PathEnvDecl:
    """Declares an env var that holds a sandbox-style workspace path for an MCP.

    Two equivalent shapes — pick whichever fits the use-case:

    - **Shorthand** — single role + optional subpath. The env var receives
      one resolved path as its value.
    - **Multi-value** — ``values`` is a non-empty list of ``PathEnvValueRef``.
      Each entry resolves independently; empty resolutions are dropped, the
      rest are joined with ``join`` (default ``":"``). Used for allowlist-style
      env vars (``ALLOWED_FILE_DIRS`` etc.) that mirror the bwrap mount roots.

    The framework resolves each role via ``services.path_roles.resolve_role``
    using the session's user/agent scope and access level (viewer/manager/
    admin). bwrap (local) or the satellite path translator (remote) maps the
    sandbox-style value(s) to real filesystem paths.

    Roles (see ``services/path_roles.py::ROLES``):
      - ``workspace``: `/users/{u}/workspace` (user-scoped) | `/workspace`
      - ``user_root``: `/users/{u}` (user-scoped) | empty (agent-scoped)
      - ``shared_workspace``: `/workspace` (manager+ user-scoped, agent-scoped) |
        empty (viewer)
      - ``config``: `/config` (manager+ user-scoped only) | empty

    Exactly one of ``role`` or ``values`` must be set; the parser enforces
    this and skips invalid entries.
    """
    role: str = ""
    subpath: str = ""
    values: list[PathEnvValueRef] = field(default_factory=list)
    join: str = ":"

    @property
    def is_multi(self) -> bool:
        """True if this entry is a multi-value list (non-empty ``values``)."""
        return bool(self.values)


@dataclass
class ToolArgPathDeclaration:
    """Declares that a specific tool argument carries a filesystem path
    so the satellite stdio interceptor can translate it
    before forwarding the JSON-RPC ``tools/call`` to the MCP.

    Fields:
      * ``tool`` — MCP tool name (e.g. ``display_images``).
      * ``json_path`` — JSONPath-flavored expression into the tool's
        ``arguments`` object. Subset supported (see
        ``_validate_tool_arg_json_path``):
          - ``name`` (top-level field)
          - ``a.b`` (nested object field)
          - ``name[*]`` (every element in an array)
          - ``a[*].b`` / ``a.b[*].c[*].d`` (nested combinations)
        Predicates, recursive descent, bracket-string and numeric
        indices are rejected at parse time.
      * ``mode`` — ``"read"`` (default) or ``"write"``. Drives the
        ``writing`` flag passed to ``path_policy_v2`` and triggers
        push-back semantics for Docker MCPs on writes.
      * ``optional`` — the tool works without the argument, so a refusal
        of its value says it may be left out. A missing field is never
        judged, whatever this says.
      * ``relative_anchor`` — the folder a relative path of this argument
        is placed below: a sandbox-virtual prefix (``/...``), or the word
        ``workspace`` for the session's own workspace folder. Empty, the
        session's own root.
      * ``web_address`` — the argument also takes a web address
        (``http://`` or ``https://``), which the tool never opens as a
        file. Without it every text is judged as a path.
    """
    tool: str
    json_path: str
    mode: str = "read"
    optional: bool = False
    relative_anchor: str = ""
    web_address: bool = False


_VALID_TOOL_ARG_MODES = {"read", "write"}


@dataclass
class OutputRelocationDef:
    """Declares that an MCP writes files to a shared directory that should
    be *relocated* into the session's workspace after each tool call. Primary
    use: camoufox's shared screenshot dir → the user's hidden ``.screenshots``.

    ``source``: template path where the MCP writes (e.g. ``${mcp_dir}/screenshots``)
    ``destination_template``: template for the (flat) target dir, e.g.
        ``${workspace_dir}/.screenshots`` — kept HIDDEN so the bounded copy is
        excluded from the platform↔satellite file-sync.
    ``after_tools``: tool names that trigger relocation. Use ``["*"]`` for all.
    ``keep_recent``: keep only the N newest files in the dest dir (0/None = keep
        all). The dest dir is relocation-dedicated, so this caps it directly.
    ``gc_after``: legacy per-session GC (``"session_close"``). ``None`` (the
        default) → no GC; prefer ``keep_recent``.
    """
    source: str
    destination_template: str
    after_tools: list[str] = field(default_factory=lambda: ["*"])
    keep_recent: int | None = None
    gc_after: str | None = None


@dataclass
class ResultFilesDecl:
    """The tools whose results the platform keeps: each picture (an MCP
    ``image`` block) and each embedded resource blob of such a result is
    saved under ``subdir`` of the session's workspace and shown in the chat
    (``services/mcp/result_files.py``). Opt-in per tool, never a glob."""
    tools: list[str]
    subdir: str


@dataclass
class InstanceFieldDef:
    """Declares a field for an MCP instance (e.g., host, port, API key)."""
    key: str
    label: str
    input_type: str = "text"  # text, url, number, password, ssh_key_select, phone_route_outbound_select
    default: str = ""
    required: bool = False
    secret: bool = False


@dataclass
class InstanceConfig:
    """Declares that an MCP uses per-instance, per-agent configuration.

    delivery modes:
      "env"         — inject first matching instance's fields as env vars (single-instance MCPs)
      "config_file" — generate JSON with all matching instances, pass via arg/env (multi-instance MCPs)
      "none"        — no runtime delivery; instances exist for admin UI +
                      per-agent authorization + network_targets only
                      (ssh-hosts consumes its instances through a
                      dynamic-context provider and its key files)
    """
    delivery: str  # "env" | "config_file" | "none"
    fields: list[InstanceFieldDef] = field(default_factory=list)
    config_file_arg: str = ""       # for config_file: CLI arg to override (e.g. "--config-file")
    config_file_name: str = "config.json"  # output filename
    transform: str = ""             # optional transform ID (e.g. "ssh_hosts" for key path resolution)
    max_instances: int = 0          # 0 = unlimited, 1 = single-instance


@dataclass
class CostRule:
    """A single cost rule under a manifest's `costs.rules[]`.

    First-match-wins evaluation: the engine scans rules in order and applies
    the first whose `tool` matches AND whose `match` dict is a subset of the
    actual tool args. Authors must order specific rules before catch-alls.
    """
    tool: str                                # tool name (no `mcp__` prefix); "*" matches any
    amount: float                            # base price (USD)
    match: dict[str, Any] = field(default_factory=dict)  # arg-equality conditions; {} = catch-all
    multiply_by: str = ""                    # optional integer arg name; missing/garbage → multiplier 1
    multiply_max: int = 0                    # the most any one number of the row counts; 0 = it names none
    # Words the tool's answer must contain: a default that hangs on a credential
    # cannot show in the arguments, so the answer names the model that ran.
    result_has: str = ""
    # Each named argument's price times its number (a list: its length), on
    # top of ``amount × multiplier``: the seconds of a reference video or the
    # pictures a call sends are priced from the arguments.
    extra: dict[str, float] = field(default_factory=dict)


@dataclass
class CostsBlock:
    """Per-MCP cost declaration — evaluated by ``mcp_cost_engine``."""
    currency: str                # "USD" only for v1
    provider: str                # tag written to usage_records.provider for every row this MCP produces
    rules: list[CostRule] = field(default_factory=list)


# Permission tiers a manifest may assign to a tool, weakest gate first.
# The tier → mode outcome table lives in ``services/mcp/mcp_permissions.py``;
# this ordered tuple is the validation source of truth for manifest parsing.
PERMISSION_TIERS = ("open", "standard", "sensitive", "critical")


@dataclass
class PermissionRule:
    """A single rule under a manifest's ``permissions.rules[]``.

    First-match-wins evaluation, like ``CostRule``: the resolver scans rules
    in order and applies the first whose ``tool`` matches. Unlike cost rules,
    ``tool`` accepts fnmatch globs (``list_*``) in addition to exact names and
    ``"*"`` — tier tables have natural name-prefix families. Authors must
    order specific rules before catch-alls.
    """
    tool: str   # exact tool name (no ``mcp__`` prefix), fnmatch glob, or "*"
    tier: str   # one of PERMISSION_TIERS


@dataclass
class PermissionsBlock:
    """Per-MCP tool permission tiers — resolved by ``mcp_permissions``.

    ``default_tier`` applies to tools no rule matches. Manifests under
    ``mcps/community/`` get ``open`` honored only from EXACT tool-name rules
    (glob / default ``open`` clamps to ``standard`` at resolve time) — the
    catalog-trust rail; see ``mcp_permissions.resolve_tool_tier``.
    """
    default_tier: str = "standard"
    rules: list[PermissionRule] = field(default_factory=list)


@dataclass
class ToolFilterConfig:
    """Manifest-declared support for runtime tool filtering.

    When an MCP's upstream binary accepts a CLI flag (or env var) that
    restricts which tools are exposed in ``tools/list`` — e.g. softeria's
    ``ms-365-mcp-server --enabled-tools <regex>`` or taylorwilsdon's
    ``workspace-mcp --tools <names>`` — declaring this block tells the
    framework which flag to emit. The admin sets the actual regex via
    ``mcp_state.tool_filter_regex`` (dashboard UI).

    Currently wired for **Docker MCPs only**: the framework writes the filter
    into the container's ``.env`` twice, the bare regex in
    ``regex_env_var_name`` (default ``ENABLED_TOOLS_REGEX``, for a server that
    reads it from its env or an entrypoint that passes it quoted) and the
    composed flag in ``env_var_name`` (default ``ENABLED_TOOLS_FLAG``). The
    stdio spawn path does NOT yet apply this — declaring the block on a stdio
    MCP is a no-op until that delivery is wired.
    Semantics are whatever the upstream flag does — every supported flag
    (m365 ``--enabled-tools``, workspace ``--tools``) is an allowlist / include.

    MCPs that omit this block silently get no filter — the admin's
    ``mcp_state.tool_filter_regex`` is ignored (admin UI greys out the
    field). MCPs MUST declare this block to opt into runtime filtering.
    """
    arg_name: str                # e.g. "--enabled-tools" or "--tools"
    env_var_name: str = "ENABLED_TOOLS_FLAG"  # Docker MCPs only; ignored for stdio
    regex_env_var_name: str = "ENABLED_TOOLS_REGEX"  # the bare regex; Docker only


@dataclass
class AgentContextBuilder:
    """Out-of-band MCP tool invocation for an ``agent_context`` block.

    When a block declares ``builder``, the framework invokes ``tool`` at
    session-build time with ``${...}``-substituted ``args``, captures the
    JSON-or-text result, exposes it via the ``${result.*}`` namespace, and
    renders the block's ``template`` with both source-token namespaces AND
    the result tokens.

    Fields:
      tool:           ``mcp__<server>__<tool>`` — the canonical MCP tool
                      name. Validator enforces shape AND post-load checks
                      that the referenced MCP is HTTP-class (stdio MCPs
                      cannot be called out-of-band — they're per-session
                      subprocesses).
      args:           Arbitrary JSON dict passed to the tool. ``${ns.key}``
                      tokens inside string leaves are substituted before
                      invocation (e.g. ``"phone": "${trigger.phone}"``).
      timeout_seconds: Hard wall-clock limit for the tool call. Default 5s,
                      max 30s. Multiple builder blocks in one session evaluate
                      in parallel so total latency is ``max(timeouts)`` not
                      ``sum(timeouts)``.
      account_label:  Optional override for ``pick_account(mcp, agent)``.
                      Empty string defers to the resolver — usually correct.
    """
    tool: str
    args: dict[str, Any] = field(default_factory=dict)
    timeout_seconds: int = 5
    account_label: str = ""


@dataclass
class AgentContextBlock:
    """One per-session prompt block injected by an MCP.

    Template string with ``${ns.key}`` tokens resolved at session-build time
    against built-in source namespaces (``account.*``, ``credential.*``,
    ``agent.*``, ``user.*``, ``session.*``, ``trigger.*``) plus the optional
    ``result.*`` namespace populated by a ``builder`` block. See
    ``services/mcp/dynamic_context.py`` for the resolver.

    Fields:
      template: Markdown text with ``${ns.key}`` placeholders.
      requires: Token names that must resolve non-empty for the block to
                render. If any required token is empty, the block is
                skipped silently — no broken half-prompts. Gates BOTH the
                template render AND the builder invocation (skipping the
                builder saves an MCP call).
      scope:    ``["user"]`` to skip agent-scope sessions,
                ``["agent"]`` to skip user-scope, ``[]`` for both
                (the default).
      builder:  Optional out-of-band tool invocation. When present,
                fills the ``${result.*}`` token namespace before the
                template renders.
    """
    template: str
    requires: list[str] = field(default_factory=list)
    scope: list[str] = field(default_factory=list)
    builder: AgentContextBuilder | None = None


# ---------------------------------------------------------------------------
# Device-local MCP class (computer / browser / app-connector control)
# These manifest fields gate MCPs that control a specific machine's physical
# resources (screen/input, a real browser, a running desktop app). Defaults
# preserve pre-existing behavior.
# ---------------------------------------------------------------------------

_VALID_PLACEMENTS = {"any", "satellite_only"}
# Remote-session eligibility. "admin_paired_only" MCPs (ssh-hosts) exist
# exactly where their session data (infra key material) is delivered:
# locally and on admin-paired satellites — never on user-paired machines.
_VALID_REMOTE_POLICIES = {"any", "admin_paired_only"}
_VALID_DEVICE_CAPABILITIES = {"computer", "browser", "app"}
# Public alias: the canonical device-control capability keys, for callers
# outside the registry (e.g. the per-machine device-grants endpoint validating
# user input). One source of truth.
DEVICE_CAPABILITIES = _VALID_DEVICE_CAPABILITIES


@dataclass
class CompanionAppConnect:
    host: str = "127.0.0.1"
    transport: str = "tcp_json"
    port: int = 0
    port_discovery: str = ""  # "" (static port) | "plugin_announce"


@dataclass
class CompanionAppPlugin:
    asset: str = ""  # path under the MCP dir, shipped in the sync_mcps tarball
    min_plugin_version: str = ""
    supported_host_versions: list[str] = field(default_factory=list)


@dataclass
class CompanionAppConfig:
    """Descriptor for an app-connector MCP that bridges to a running local
    program (Blender, Photoshop, ...)."""

    program: str = ""
    connect: CompanionAppConnect = field(default_factory=CompanionAppConnect)
    plugin: CompanionAppPlugin = field(default_factory=CompanionAppPlugin)
    status_tool: str = ""
    auth: str = "per_connection_token"  # "none" | "per_connection_token"


def _parse_companion_app(raw: Any, mcp_name: str) -> CompanionAppConfig | None:
    """Parse + validate a manifest ``companion_app`` block. None when absent;
    raises ValueError on structural defects (strict-by-design, like the other
    manifest parsers)."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError(f"companion_app must be an object, got {type(raw).__name__}")
    connect_raw = raw.get("connect") or {}
    if not isinstance(connect_raw, dict):
        raise ValueError("companion_app.connect must be an object")
    plugin_raw = raw.get("plugin") or {}
    if not isinstance(plugin_raw, dict):
        raise ValueError("companion_app.plugin must be an object")
    auth = raw.get("auth", "per_connection_token")
    if auth not in ("none", "per_connection_token"):
        raise ValueError(
            f'companion_app.auth must be "none" or "per_connection_token", got {auth!r}'
        )
    return CompanionAppConfig(
        program=raw.get("program", ""),
        connect=CompanionAppConnect(
            host=connect_raw.get("host", "127.0.0.1"),
            transport=connect_raw.get("transport", "tcp_json"),
            port=int(connect_raw.get("port", 0) or 0),
            port_discovery=connect_raw.get("port_discovery", ""),
        ),
        plugin=CompanionAppPlugin(
            asset=plugin_raw.get("asset", ""),
            min_plugin_version=plugin_raw.get("min_plugin_version", ""),
            supported_host_versions=list(plugin_raw.get("supported_host_versions") or []),
        ),
        status_tool=raw.get("status_tool", ""),
        auth=auth,
    )


@dataclass
class NetworkTargetDecl:
    """Declares where an MCP's internal-network target address is configured.

    Drives the sandbox egress carve-out: the platform resolves the live value
    of ``host_key`` (per agent/user/session) and punches a hole to exactly that
    host — nothing else on the LAN. ``source`` says which store holds the value:

      * ``config``             — admin per-MCP config (``mcp_config_values``)
      * ``instance``           — per-agent instance ``field_values``
      * ``per_user_credential``— the session user's own credential
      * ``infra_credential``   — shared infra credential

    The value may be a bare host/IP or a URL; the port falls back to
    ``port_key`` (a sibling key) then ``port_default``.
    """
    source: str
    host_key: str
    port_key: str | None = None
    port_default: int | None = None


@dataclass
class McpManifest:
    name: str
    label: str
    description: str
    version: str
    category: str  # core, custom, community
    server: ServerConfig
    credentials: CredentialConfig
    config: list[ConfigField]
    env: dict[str, str]
    agent_env: dict[str, str]
    exclude_from: list[str]
    skills: list[SkillDef]
    server_name: str = ""  # key used in mcpServers (defaults to name)
    # Who wrote the server code the entry wraps and where it lives (the
    # community catalog contract). Empty on bundled manifests: the category
    # already says "built into the platform".
    author: str = ""
    author_url: str = ""
    # "auto" (managers can add), "explicit" (an admin assigns an instance) or
    # "platform" (the platform attaches it itself; nobody assigns it).
    assignment_mode: str = "auto"
    # The tier of ``auth/roles.py`` a person needs for this MCP to be part of
    # their session (the skills' vocabulary, ``SKILL_AUDIENCES``); empty admits
    # everyone. A session the agent runs as itself (agent scope) is not a
    # person and is admitted. ssh-hosts declares the editor tier: its keys
    # are the agent's own credentials.
    audience: str = ""
    # Platform feature this MCP needs before it is assignable / loadable. None for
    # almost every MCP (→ always available, no cost). Known tokens: "audio_transcribe"
    # (a usable STT provider) and "phone_calls" (usable call STT+TTS). Resolved by
    # manifest_capability_available().
    requires_capability: str | None = None
    # Internal-network targets this MCP dials (homelab MCPs: prometheus, ha, …).
    # When declared, the per-MCP ``_network_access`` admin toggle appears and,
    # when on, the sandbox carves egress to exactly these resolved hosts. Empty
    # for the vast majority of MCPs.
    network_targets: list[NetworkTargetDecl] = field(default_factory=list)
    network_access_default: bool = True  # default state of the _network_access toggle
    # A Docker MCP whose container closes its own local network when the
    # platform asks (``OTODOCK_LOCAL_NETWORK=closed``: the platform browser).
    # The same ``_network_access`` approval decides it, off on a hosted install.
    network_exit: bool = False
    instances: InstanceConfig | None = None  # per-instance, per-agent config
    data_dirs: dict[str, str] = field(default_factory=dict)
    sandbox_mounts: list[SandboxMountDef] = field(default_factory=list)
    hosted: HostedConfig | None = None
    system_requirements: SystemRequirements = field(default_factory=SystemRequirements)
    outputs: list[OutputRelocationDef] = field(default_factory=list)
    result_files: ResultFilesDecl | None = None
    path_env: dict[str, PathEnvDecl] = field(default_factory=dict)
    # Tool-arg path declarations. Flat list keyed by tool +
    # JSONPath for direct iteration by the satellite stdio interceptor;
    # use ``tool_arg_paths_for(tool)`` to get the per-tool slice.
    tool_arg_paths: list[ToolArgPathDeclaration] = field(default_factory=list)
    costs: CostsBlock | None = None  # per-tool cost rules (see mcp_cost_engine)
    permissions: PermissionsBlock | None = None  # per-tool permission tiers (see mcp_permissions)
    agent_context: list[AgentContextBlock] = field(default_factory=list)  # per-session prompt blocks
    tool_filter: ToolFilterConfig | None = None  # Runtime tool restriction support
    # Direct-LLM deferred tool loading (core/layers/direct/tool_catalog.py):
    # True keeps this MCP's tool schemas RESIDENT in every request instead of
    # behind `tool_search`. Bundled manifests set it on memory-mcp only (the
    # memory tool is called on most turns); community manifests may opt out
    # of deferral the same way.
    always_load: bool = False
    # Device-local MCP class (computer / browser / app-connector control)
    placement: str = "any"  # "any" | "satellite_only"
    remote_policy: str = "any"  # "any" | "admin_paired_only"
    requires_display: bool = False
    device_capability: str | None = None  # None | "computer" | "browser" | "app"
    companion_app: CompanionAppConfig | None = None
    # The sources this entry supersedes, with their credential key renames.
    replaces: list[ReplacesDecl] = field(default_factory=list)
    patched: bool = False
    patch_note: str | None = None
    # The manifest still names the token folder role an earlier release
    # delivered through: its tool needs an update from the catalog.
    legacy_token_dir: bool = False
    manifest_path: Path = field(default_factory=lambda: Path("."))
    mcp_dir: Path = field(default_factory=lambda: Path("."))


# ---------------------------------------------------------------------------
# The MCP runtime: ``server.runtime`` is ``python`` or ``node`` (installed on
# the host that runs them — a venv, ``node_modules`` — with a server
# process), ``docker`` (a container on the platform host) or ``none`` (a
# context-only MCP with no server process). Generic code asks the three
# questions below; ``mcp_installer.py`` keeps its own compares because the
# satellite runs a byte copy of it. The dashboard mirror is
# ``dashboard/src/lib/kinds/mcpRuntime.ts`` (``tests/core/test_kinds.py``).
# ---------------------------------------------------------------------------

RUNTIME_PYTHON = "python"
RUNTIME_NODE = "node"
RUNTIME_DOCKER = "docker"
RUNTIME_NONE = "none"

# The manifest's ``assignment_mode``: managers add the MCP themselves, an
# admin assigns an instance, or the platform attaches it to the sessions that
# need it (``extra_mcps``: call-control on every call) and nobody assigns it.
ASSIGNMENT_AUTO = "auto"
ASSIGNMENT_EXPLICIT = "explicit"
ASSIGNMENT_PLATFORM = "platform"
# The refusal of a request for a platform-attached MCP (the request route and
# its approval).
PLATFORM_NOT_REQUESTABLE = ("This MCP is attached by the platform to the sessions that need it, "
                            "so it cannot be requested.")


@dataclass(frozen=True)
class Runtime:
    """One runtime and the facts generic code asks of it."""
    name: str
    installed: bool   # the platform / a satellite installs it (a venv, node_modules)
    container: bool   # a container the platform host drives
    process: bool     # a server process exists (a context-only MCP has none)


RUNTIMES_BY_NAME: dict[str, Runtime] = {r.name: r for r in (
    Runtime(RUNTIME_PYTHON, installed=True, container=False, process=True),
    Runtime(RUNTIME_NODE, installed=True, container=False, process=True),
    Runtime(RUNTIME_DOCKER, installed=False, container=True, process=True),
    Runtime(RUNTIME_NONE, installed=False, container=False, process=False),
)}
RUNTIMES = frozenset(RUNTIMES_BY_NAME)


def runtime_of(word: str | None) -> Runtime | None:
    """The runtime for a manifest word (case-folded — the parser never
    validates it), ``None`` for an unknown or empty word."""
    return RUNTIMES_BY_NAME.get((word or "").strip().lower())


def _runtime_of_server(server) -> Runtime | None:
    return runtime_of(getattr(server, "runtime", "") if server is not None else "")


def is_container(server) -> TypeGuard[ServerConfig]:
    """A Docker MCP: a container the platform host drives (its status pill,
    start / stop / restart, the compose rewrite). Total over ``None``."""
    rt = _runtime_of_server(server)
    return bool(rt and rt.container)


def installs_on_host(server) -> bool:
    """A python or node MCP: installed into a venv / ``node_modules`` on
    the host that runs it, a satellite included; a Docker MCP lives on the
    platform host and a context-only one nowhere."""
    rt = _runtime_of_server(server)
    return bool(rt and rt.installed)


def has_process(server) -> bool:
    """Whether the MCP has a server process at all (a context-only MCP,
    ``runtime: none``, contributes context and skills and no process)."""
    rt = _runtime_of_server(server)
    return bool(rt and rt.process)


# ---------------------------------------------------------------------------
# A person's own value for a tool's setting: where a ``config`` row's
# ``user_overridable`` mark may stand. One answer for the parse, the install
# rule and the catalog's gate (which loads this module by path: it imports
# nothing of the proxy).
# ---------------------------------------------------------------------------

# ``${config:<tool>:<key>}``: a package reads a tool's setting by name.
_CONFIG_TOKEN_RE = re.compile(r"\$\{config:([^:}]+):([^}]+)\}")


@dataclass(frozen=True)
class OwnSettings:
    """What ``own_settings`` answers for one package."""
    # The config keys each person may set on their own account.
    keys: frozenset[str] = frozenset()
    # The 2.0 form: optional credentials fields named like a config row,
    # read as that row's mark, so they leave the credentials fields.
    from_credentials: frozenset[str] = frozenset()
    # One sentence for each mark that may not stand.
    refusals: tuple[str, ...] = ()


def _keyed(items: Any) -> dict[str, list[Mapping[str, Any]]]:
    """The entries of a list by their key, every entry of a key kept; an
    entry whose key is no text names nothing."""
    out: dict[str, list[Mapping[str, Any]]] = {}
    for item in items if isinstance(items, list) else []:
        if isinstance(item, Mapping) and isinstance(item.get("key"), str) and item["key"]:
            out.setdefault(item["key"], []).append(item)
    return out


def _rows(data: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    return [r for rows in _keyed(data.get("config")).values() for r in rows]


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _kind_refusal(data: Mapping[str, Any], tool: str) -> str:
    """Why this package's tool cannot keep a value for each person, as the
    start of a sentence; "" when it starts its own program for each session
    and keeps a plain account for each person."""
    server = data.get("server")
    server = server if isinstance(server, Mapping) else {}
    source = _text(server.get("source"))
    rt = runtime_of(_text(server.get("runtime")))
    transport = server.get("transport")
    if source.startswith("remote:"):
        return f"{tool} runs on its vendor's server"
    if not server or rt is None or not rt.process:
        return f"{tool} starts no program of its own"
    if rt.container or server.get("docker_compose") or not rt.installed \
            or (transport is not None and not isinstance(transport, str)) \
            or not is_stdio_transport(_text(transport)):
        return f"{tool} runs one copy for every chat"
    creds = data.get("credentials")
    creds = creds if isinstance(creds, Mapping) else {}
    if creds.get("oauth"):
        return f"{tool} signs each person in with its vendor"
    if creds.get("type") != "per_user":
        return f"{tool} keeps no account for each person"
    return ""


def _strings(value: Any) -> Iterator[str]:
    """Every text a package holds, its keys too, as written. It keeps a list
    of what is left to read and never calls itself, so a package is read
    however deep it nests."""
    left = [value]
    while left:
        item = left.pop()
        if isinstance(item, str):
            yield item
        elif isinstance(item, Mapping):
            for k, v in item.items():
                if isinstance(k, str):
                    yield k
                left.append(v)
        elif isinstance(item, list):
            left.extend(item)


def _tokens(data: Mapping[str, Any]) -> set[tuple[str, str]]:
    """Every ``(tool, key)`` a package's tokens read, letter for letter as
    the template reader reads them."""
    return {found for text in _strings(data) for found in _CONFIG_TOKEN_RE.findall(text)}


def own_settings(data: Mapping[str, Any], others: Iterable[Mapping[str, Any]] = ()) -> OwnSettings:
    """Which settings of a package (its raw manifest) each person may set.

    The mark stands only on a tool that starts its own program for each
    session and keeps a plain account for each person. A key is judged by
    every row and every account field the package gives it: on another
    kind of tool, on a key that any row or field calls a password, on a
    key that is a field of each person's account, on a setting a network
    target or an admin's instance field names, and on a setting a
    ``${config:...}`` token names in this package or in ``others`` (the
    other packages' raw manifests), each mark is refused with its
    sentence. A package whose token reads a setting another package marks
    is refused too. An optional ``per_user`` credentials field that is no
    password, named like a config row (the 2.0 form), is that row's mark
    where the mark may stand, and stays a credentials field elsewhere: it
    is never refused. A key that is no text names nothing, and a package's
    texts are read however deep it nests: a package the parse read on 2.0
    never makes this raise."""
    tool = str(data.get("label") or data.get("name") or "This tool")
    name = str(data.get("name") or "")
    rows = _keyed(data.get("config"))
    creds = data.get("credentials")
    creds = creds if isinstance(creds, Mapping) else {}
    fields = _keyed(creds.get("fields"))
    marked = [k for k, rs in rows.items() if any(r.get("user_overridable") is True for r in rs)]
    legacy = [] if creds.get("oauth") else [
        k for k, fs in fields.items() if k in rows and all(f.get("required") is False for f in fs)]

    def label_of(key: str) -> str:
        return str(rows[key][0].get("label") or key)

    def is_password(key: str) -> bool:
        return any(e.get("input_type") == "password" for e in (*rows.get(key, ()), *fields.get(key, ())))

    targets = data.get("network_targets")
    named_by_target = {t.get(k) for t in (targets if isinstance(targets, list) else [])
                       if isinstance(t, Mapping) for k in ("host_key", "port_key")
                       if isinstance(t.get(k), str)}
    inst = data.get("instances")
    named_by_instance = set(_keyed(inst.get("fields") if isinstance(inst, Mapping) else None))
    own_tokens = {key for ref, key in _tokens(data) if ref == name}
    others = [o for o in others if isinstance(o, Mapping) and o.get("name") != name]
    read_by: dict[str, str] = {}
    for other in others:
        for ref, key in _tokens(other):
            if ref == name:
                read_by.setdefault(key, str(other.get("label") or other.get("name") or "Another tool"))

    def setting_refusal(key: str) -> str:
        if is_password(key):
            return f"{label_of(key)} of {tool} is a password"
        if key in fields and key not in legacy:
            return f"{label_of(key)} of {tool} is a field of each person's account"
        if key in named_by_target:
            return f"OtoDock opens the network for {tool} at {label_of(key)}"
        if key in named_by_instance:
            return f"An admin sets {label_of(key)} of {tool} for each agent"
        if key in own_tokens:
            return f"{tool} reads {label_of(key)} itself, with the admin's value"
        if key in read_by:
            return f"{read_by[key]} reads {label_of(key)} of {tool}"
        return ""

    kind = _kind_refusal(data, tool)
    keys: set[str] = set()
    refusals: list[str] = []
    for key in marked:
        if kind:
            refusals.append(f"{kind}, so its package cannot let each person set {label_of(key)}.")
        elif why := setting_refusal(key):
            refusals.append(f"{why}, so its package cannot let each person set it.")
        else:
            keys.add(key)
    keys |= {key for key in legacy if not kind and not setting_refusal(key)}
    from_credentials = keys & set(legacy)
    for other in others:
        theirs = own_settings(other).keys if any(ref == other.get("name") for ref, _k in _tokens(data)) else ()
        for ref, key in sorted(_tokens(data)):
            if ref == other.get("name") and key in theirs:
                label = str(_keyed(other.get("config"))[key][0].get("label") or key)
                refusals.append(f"{tool} reads {label} of {other.get('label') or ref}, which each person sets "
                                "for themselves. A package can read only a setting an admin sets.")
    return OwnSettings(frozenset(keys), frozenset(from_credentials), tuple(refusals))


# ---------------------------------------------------------------------------
# Shared manifest-validation patterns (used by the parse + oauth validators)
# ---------------------------------------------------------------------------

# Streamable-HTTP transport names accepted for bearer-injection.
_HTTP_TRANSPORTS = {"http", "sse", "streamable_http", "streamable-http"}


def is_stdio_transport(transport: str | None) -> bool:
    """Whether a server entry runs a child process on stdio: a generated
    config entry with no ``type`` is stdio, as the Direct manager reads it."""
    return not transport or transport == "stdio"

# POSIX env-var name: leading letter or underscore, rest alphanumerics/underscore.
_ENV_VAR_NAME_RE = re.compile(r"^[A-Z_][A-Z0-9_]*$")

# Canonical MCP tool name shape: ``mcp__<server>__<tool>`` with lowercase
# slugs (letters / digits / hyphens / underscores). Server and tool names
# may not be empty. The leading ``mcp__`` prefix matches the convention
# used everywhere else (cost rules, hook routing, MCP SDK).
_BUILDER_TOOL_RE = re.compile(r"^mcp__[a-z0-9_-]+__[a-z0-9_-]+$")
