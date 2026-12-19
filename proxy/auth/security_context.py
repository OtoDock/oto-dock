"""The security context of a session: who the session acts as, where it runs,
what it may reach. Every gate reads it (the path policy, the shell check, the
permission hook, the route wall); the session's build writes it once.
"""

from dataclasses import dataclass, field

from auth import roles
from core.placement import PlacementCapabilities

# ``SecurityContext.press_reach``: an app button's press at a member's own
# role in the agent scope, or with no folder of the agent at all.
PRESS_MEMBER = "member"
PRESS_NONE = "none"


@dataclass(frozen=True)
class SecurityContext:
    """Immutable security context for a session."""

    role: str  # the effective per-agent role (auth/roles.EFFECTIVE_ROLES)
    username: str  # filesystem-safe slug, or "" for tasks/phone without user
    agent: str  # current agent name
    is_admin_agent: bool  # True if agent is in HIGH_CLEARANCE_AGENTS
    display_name: str = ""  # user's full display name
    email: str = ""  # user's email
    # Where the session runs — the resolved placement (``core.placement``):
    # the kind (the local sandbox, the agent's admin-paired default machine,
    # the person's own paired machine) and the machine's facts the path
    # policy, the prompt's ``# Execution Environment`` section, the bash
    # tier gating and the device-tool gate ask. Built once per session by
    # ``remote_store.placement_of``; persisted under the security index's
    # own ``target_*`` keys by ``core.session.state.security_codec``;
    # ``allow_full_fs`` and ``device_grants`` are live-refreshed on a
    # machine toggle. The local placement for local sessions (every fact
    # empty).
    placement: PlacementCapabilities = field(default_factory=PlacementCapabilities)
    # otodock-CLI: extra absolute satellite-host roots this ONE session may
    # read/write, beyond the home/sandbox/full-FS matrix — the session's own
    # arbitrary cwd subtree (the folder the user ran `otodock` in). Per-session
    # (never a module global → no cross-session leak), realpath-normalized at
    # build time. Empty for every normal session.
    session_allowed_roots: tuple = ()
    # otodock-CLI: the session's actual working directory on the satellite
    # (the folder the user ran `otodock` in; realpath-normalized by the
    # client, persisted on the chat row). When set, the path policy anchors
    # RELATIVE tool-arg paths here instead of the sandbox /workspace
    # convention — resolve-then-check, so the collapsed absolute target
    # still passes the same roots/home/RBAC admission. Empty for every
    # normal session (dashboard-spawned sessions keep the workspace anchor).
    work_cwd: str = ""
    # This session's CLI session id (== chats.session_id, the value spawned
    # via --session-id/--resume). Stamped centrally by
    # ``session_state.set_session_security`` when the registration key is a
    # UUID — empty disables the runtime-tree carve (the placement's
    # ``claude_runtime_root`` is the other half). Used ONLY to scope that
    # carve to the session's own subtree.
    cli_session_id: str = ""
    # --- Visibility-modes decouple (see core/session/visibility.py) ---
    # ``session_scope`` is the MOUNT scope ("user"|"agent") — distinct from
    # ``username`` (which stays the REAL human, for attribution + the identity
    # prompt line). A Shared-only human chat has ``username`` set but
    # ``session_scope == "agent"``. Prompt sections key folder/scope rendering
    # on ``session_scope`` and human-presence on ``username``.
    session_scope: str = "user"
    # Owner-tier human → mounts /config + curates knowledge. False for service
    # sessions (the admin-only-task /config regression guard). ``None`` = not
    # resolved → derive historically (owner role + a real human), so a builder
    # that hasn't been wired to the resolver yet never regresses.
    config_visible: bool | None = None
    # The agent's mode scopes — drives Personal-only's dropped shared dirs and
    # the scope-aware prompt variants.
    available_scopes: tuple = ("user", "agent")
    # Attached knowledge libraries: ``((source_slug, subdir, writable), …)``
    # — the session's snapshot of knowledge_library_attachments, baked at
    # build time like the mounts themselves (``subdir == ''`` = whole-folder
    # share; the mirror path is ``knowledge/shared/<slug>/<subdir>/``).
    # Drives the mirror-subtree write gate (clean denials where the kernel
    # would give a bare EROFS) and the prompt's shared-knowledge rows.
    knowledge_libraries: tuple = ()
    # Manager-provenance knowledge writes for AGENT-SCOPE task fires: True
    # only when ``resolve_task_identity`` computed it from the dynamic
    # task's creator (platform admin / per-agent manager) under the
    # scheduler's explicit opt-in (scheduled / one-time / trigger fires).
    # Chats, meetings, phone, headless apps and delegate workers stay False
    # by construction. Grants ``/knowledge`` RW (mount + hook + satellite
    # write-back); ``/config`` is deliberately untouched (human-manager-only).
    knowledge_rw: bool = False
    # The judge profile: a check's judge session — every mount
    # row flipped read-only (the CLI state dirs excepted), the ``judge``
    # gate mode, the write tools off the CLI. Set by the task config builder
    # for a ``task_type='check'`` run only; False for every other session.
    read_only: bool = False
    # --- External routes (core/session/external_identity.py) ---
    # ``principal`` says what kind of session this is: "user" (a human, or
    # any session that is not external — the default), "agent" (reserved for
    # platform-internal service sessions), "external" (a phone caller who is
    # not a platform user). An external session has its own caller tree at
    # ``external_home`` (host path; "" when the mode has no personal scope or
    # the target is remote), mounted at /caller; no shared memory; none of
    # the platform-management MCPs; no shell; and a proxy API confined to
    # the endpoints its tools use (auth/external_endpoints.py). The JWT
    # minted into its processes carries ``external_claim`` — derived from
    # this context at mint time, which is why the layers register the
    # context BEFORE the spawn.
    principal: str = "user"
    external_channel: str = ""
    external_id: str = ""            # normalised caller id ("" when withheld)
    external_home: str = ""
    external_ephemeral: bool = False
    external_verified: bool = False  # the daemon's PIN gate passed
    external_claim: str = ""
    # What a manager picked for outside people, resolved when the session
    # was built (services/mcp/outside_picks.py): whether the engine's write
    # tools may write the person's own files, whether the web tools are on,
    # the knowledge folders bound read-only, and per attached server key the
    # functions the session may call (None: every function). The hook, the
    # gateway, the route list and the sandbox read these; an external
    # context with none of them set gets nothing.
    outside_files_write: bool = False
    outside_web: bool = False
    outside_knowledge: tuple = ()
    outside_grants: tuple = ()
    # The apps opened to outside people when the session started (app row
    # ids): the app's door asks it, then the picks as they stand now.
    outside_apps: tuple = ()
    # The agent's tool limits for this session's kind, resolved when it was
    # built (services/mcp/tool_limits.py): per limited server key the
    # functions the session may call. A server with no pair keeps every
    # function. The hook, the gateway, an app button's run and the engines'
    # tool lists read it; a chat's or a run's default is no limit.
    tool_limits: tuple = ()
    # "two" for an agent whose persona has two parts, read off the loop by the
    # builder (community_persona.parts_word): the path prompt's persona words.
    persona_parts: str = ""
    # A session with no person to ask and a narrower engine: ``no_shell``
    # (no shell, nor the sub-agents, workflows, escalations and cross-session
    # tools that could carry one) and ``no_web``. The wrap-up after a
    # conversation sets both, the agent's own phone line ``no_shell``.
    no_shell: bool = False
    no_web: bool = False
    # The wrap-up after a conversation (services/phone/wrapup.py): the
    # conversation's chat id ("" for every other session), the person's tree
    # it writes into ("" for none: it writes nothing) and their identity row
    # (the ``subj`` claim of its token, which maps the memory API to that
    # person's memory alone).
    wrapup: str = ""
    wrapup_home: str = ""
    subject_id: str = ""
    # The agent's own phone line (``mcp_session_filter.agent_line_rule``):
    # anyone who dials acts as the agent, from a scratch engine home, with
    # the agent's memory and every other session's engine state shut.
    open_line: bool = False
    # The agent's own accounts the session's tools were built on, as
    # ``(tool, lender's sub, account label)`` triples: set when the session
    # registers (``session_state.set_session_security``), read when an
    # account leaves the agent's set, to close the sessions built on it.
    agent_accounts: tuple = ()
    # An app button's press that runs below the button's identity
    # (``services/apps/headless_exec.press_reach``): ``PRESS_MEMBER`` is the
    # agent scope at the presser's own role, ``PRESS_NONE`` reaches no
    # folder of the agent. Either reaches only the routes a tool needs for
    # its files (``external_endpoints.is_press_endpoint_allowed``). "" else.
    press_reach: str = ""
    role_cap: str = ""  # built below its person's role on purpose (a tied line): its work keeps it
    # Any app button's session, at every reach (``headless_exec``): it never
    # reads an engine's state (``_agent_state_denial``), not even at the
    # app's own manager identity, since a file a member wrote can name it.
    app_press: bool = False
    # The SSH hosts the agent's ssh-hosts instances name, as ``(host, user)``
    # pairs (``path_shell_hosts.attached_host``): the opening the command gate
    # gives a manager or editor on the local sandbox. Filled by the permission
    # hook for one call from the live instances, never stored with meaning (a
    # stored context holds ``()``; compare=False keeps a reloaded one equal).
    # ``None``: the hook could not read them, and the call is refused so.
    ssh_hosts: tuple | None = field(default=(), compare=False)

    @property
    def is_external(self) -> bool:
        return self.principal == "external"

    @property
    def mount_username(self) -> str:
        """The username for the bwrap mount / path resolution — "" for any
        agent-scope mount (service sessions AND Shared-only human chats)."""
        return self.username if self.session_scope == "user" else ""

    @property
    def mount_shared(self) -> bool:
        """Does this session's mode include the shared /workspace + /knowledge?
        (False only for Personal-only.)"""
        return "agent" in self.available_scopes

    @property
    def effective_config_visible(self) -> bool:
        """Concrete /config visibility for prompt + folder rendering. Honors an
        explicitly-resolved value; otherwise derives from the REAL human +
        owner-tier role (correct for every mode, incl. Shared-only)."""
        if self.config_visible is not None:
            return self.config_visible
        return bool(self.username) and roles.can_manage(self.role)
