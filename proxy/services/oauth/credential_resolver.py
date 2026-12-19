"""Credential resolution engine for per-user MCP sessions.

Given a user context and agent name, resolves which MCPs are available
and what environment variables to inject for each.

Resolution priority for per-user MCPs:
  User-scoped session/task → pick_account(mcp, agent, user_sub=..., account_choices=...):
      1. the chat's choice, when the agent's set (agent_account_bindings) holds it
      2. the default row of agent_account_bindings(user, mcp, agent)
      3. an empty set only: user_credential_accounts default (is_default=TRUE)
      4. None → MCP excluded with "no account connected" reason
  Agent scope (a task, a call, a Shared-only chat) → pick_account(mcp, agent, account_choices=...):
      1. a Shared-only chat's choice, when the agent's own set holds it and
         its lender still manages the agent; a choice that does not resolve
         gives None (never another person's account in its place)
      2. the default row of service_agent_bindings(mcp, agent) → its lender's account
      3. None → MCP excluded with "no account bound to this agent" reason

Infrastructure MCPs: infra_credentials(mcp_name) — read from DB only.

If required keys are missing OR no account bound → MCP excluded from
session with a reason string.

Credential schemas are read from MCP manifests via mcp_registry.
"""

from __future__ import annotations

import logging
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

import config
from auth import github_reach
from auth.github_reach import Reach
from core import layout
from core.session.visibility import SCOPE_USER
from services.infra import git_writer
from storage import database as task_store
from storage.identity import credential_store, oauth_app_kinds
from storage.mcp import mcp_store

if TYPE_CHECKING:  # the broker's type only; services import core lazily
    from core.credentials.mcp_gateway import CliCredential, TokenCredential

logger = logging.getLogger("otodock")

# The credential type of an MCP that signs in with one person's own account.
PER_USER = "per_user"
# The credential type of an MCP an admin's shared key serves.
INFRA = "infra"

# The installation token's life margins (services/oauth/github_apps.py).
MIN_REMAINING_S = 300
STEP_MIN_REMAINING_S = 1800


class CredentialUnavailable(Exception):
    """A passing failure of a credential (GitHub or the relay unreachable
    for an installation token): the MCP is left out of THIS session with
    the message, nothing is marked, the next session tries again."""


@dataclass
class ResolvedCredentials:
    """Result of credential resolution for a session."""

    env_vars: dict[str, str] = field(default_factory=dict)
    available_mcps: set[str] = field(default_factory=set)
    excluded_mcps: set[str] = field(default_factory=set)
    exclusion_reasons: dict[str, str] = field(default_factory=dict)
    # Per-MCP credential env, keyed by mcp_name — the SAME secrets as the flat
    # ``env_vars`` union, attributed to their owning MCP. The credential broker
    # needs per-MCP attribution to store each MCP's own secrets under a
    # per-(session, mcp) capability token instead of bleeding the flat union.
    env_by_mcp: dict[str, dict[str, str]] = field(default_factory=dict)
    # Secret classification. ``secret_keys`` = env-var names that are PURE
    # MCP secrets (infra + per-user creds) — stripped from the flat ``env_vars``
    # union and the config files, delivered ONLY via the broker bundle.
    # ``bash_env_keys`` = the git configuration entries (``GIT_CONFIG_*``) that
    # point the agent's shell at the platform's credential helper: they carry
    # no covered value (on a Linux computer whose exit carries the GitHub
    # token, the proxy entry names the exit with the session's door secret),
    # STAY in the flat env, and are listed in OTO_STRIP_KEYS so wrapped MCP
    # children drop them.
    secret_keys: set[str] = field(default_factory=set)
    bash_env_keys: set[str] = field(default_factory=set)
    # Per-MCP command-line credentials (``git_credential_helper`` manifests):
    # the token by reference, fetched per command through the broker; the
    # config builder puts the one of each host's owner (``git_owner``) on its
    # MCP's bundle.
    cli_credentials: dict[str, CliCredential] = field(default_factory=dict)
    # git's hosts: the tools that delivered settings and a credential for one,
    # in the agent's order ``(mcp, host)``, the hosts of tools withheld here,
    # and each host's owner (``settle_git_hosts``).
    git_order: list[tuple[str, str]] = field(default_factory=list)
    git_withheld: list[str] = field(default_factory=list)
    git_owner: dict[str, str] = field(default_factory=dict)
    # Per-MCP account tokens a stdio tool holds in its own environment
    # (``mcp_env_injection``): the value's reference, read at every fetch.
    token_credentials: dict[str, TokenCredential] = field(default_factory=dict)
    # The account each available MCP was resolved on (``pick_account``), in
    # both scopes: which account a build took, and the one a re-adoption
    # must take again (``mcp_gateway._resolved_envs``).
    accounts: dict[str, AccountRef] = field(default_factory=dict)
    # Agent scope: the same, the accounts of the agent's own set, the
    # session's record of what it holds (empty in a person's own scope).
    agent_accounts: dict[str, AccountRef] = field(default_factory=dict)


@dataclass(frozen=True)
class AccountRef:
    """Identity of a labeled account owned by a user.

    ``owner_sub`` is always the user_sub of the account's owner (non-empty for
    both scopes). For user scope it's the acting user; for agent (service)
    scope it's the user whose account a manager bound as the agent's service
    identity. Callers read from ``user_credential_accounts`` + the owner's
    ``{username}/`` token dir. ``installation_id`` names a GitHub App
    installation of the account bound as the identity (``""`` = the account
    itself): its own token then serves the session's command-line tools.
    """

    label: str
    owner_sub: str
    installation_id: str = ""


class AccountNeedsReconnect(Exception):
    """The bound account's token file can no longer serve a session; the
    message is the reason (``expired``, ``revoked``, ``mechanism_changed``,
    ``registration_unavailable``, ``issuer_changed``, ``refused``, or an
    installation binding's: ``storage/identity/oauth_app_kinds.INSTALLATION_REASONS``)."""


# The reason an MCP whose own server refused the file's token reads
# (``services/oauth/token_refusals.py`` writes the mark).
REFUSED_REASON = "refused"
# Why a token GitHub narrowed for an account of OtoDock's GitHub App
# (``services/oauth/github_scoped.py``) cannot serve: its life ended while the
# worker renews it, GitHub's answers no longer hold the list, the list
# changed or the account went.
SCOPED_RENEWING = "github_scoped_renewing"
SCOPED_NOT_HELD = "github_scoped_not_held"
SCOPED_CHANGED = "github_scoped_changed"
# ``extra.refused_by``: ``{<manifest name>: {"at": <iso>, "methods": [...]}}``,
# one entry per MCP whose server refused the token, so another MCP of the
# same file keeps its own verdict.
REFUSED_BY = "refused_by"


def marked_methods(raw: dict, manifest_name: str) -> tuple[str, ...]:
    """The JSON-RPC methods whose refusal marked the file for
    ``manifest_name`` (``()`` when it carries no mark for it); an answer
    to one of them clears the mark."""
    extra = raw.get("extra") or {}
    marks = extra.get(REFUSED_BY) if isinstance(extra, dict) else None
    mark = marks.get(manifest_name) if isinstance(marks, dict) and manifest_name else None
    if not isinstance(mark, dict):
        return ()
    methods = mark.get("methods")
    named = tuple(m for m in methods if isinstance(m, str) and m) if isinstance(methods, list) else ()
    return named or ("tools/call",)


def account_unusable_reason(raw: dict, manifest, *, refused: bool = True) -> str:
    """Why a token file cannot serve a session on this manifest, or ``""``:
    the file's own verdict (``oauth_account_store.token_dead_reason``), an
    installation token past its hour (the worker re-mints it; a session
    never carries an expired one), a token GitHub narrowed whose account no
    longer serves, which is dead or past its life
    (``github_scoped.dead_reason``), the token-origin invariant of a
    manifest that names its own authorization server
    (``mcp_authorization.token_origin_problem``), and the manifest's own
    MCP server refusing the token (``REFUSED_REASON``). ``refused=False``
    leaves that last one out: the gateway keeps forwarding for a session
    that already holds the MCP, so an answered call can clear the mark."""
    from services.oauth import github_scoped, mcp_authorization, oauth_account_store
    dead = oauth_account_store.token_dead_reason(raw)
    if dead:
        return dead
    extra = raw.get("extra") or {}
    if github_scoped.is_scoped(raw):
        return github_scoped.dead_reason(raw)
    if isinstance(extra, dict) and str(extra.get("flow") or "") == oauth_app_kinds.INSTALLATION_FLOW:
        expiry = oauth_account_store._parse_expiry(str(raw.get("expires_at") or ""))
        if expiry is None or expiry <= datetime.now(timezone.utc):
            return oauth_app_kinds.INSTALLATION_EXPIRED
    problem = mcp_authorization.token_origin_problem(raw, manifest)
    if problem:
        return problem
    if refused and marked_methods(raw, str(getattr(manifest, "name", "") or "")):
        return REFUSED_REASON
    return ""


_RECONNECT_WORDING = {
    "expired": "the account's access expired and the vendor issued no refresh token",
    "revoked": "the vendor ended the account's grant",
    "mechanism_changed": "this MCP now signs in through the vendor's own authorization server",
    "registration_unavailable": "the install's client registration at the vendor is gone",
    "issuer_changed": "the vendor's authorization server moved",
    REFUSED_REASON: "the vendor no longer accepts the account's access",
}
# An installation binding's reasons and a narrowed token's carry their own remedy.
_INSTALLATION_WORDING = {
    oauth_app_kinds.APP_KEY_REJECTED: (
        "GitHub refused this install's GitHub App credentials; an admin updates them "
        "in MCP Servers"),
    oauth_app_kinds.INSTALLATION_GONE: (
        "the app is no longer installed where the agent's GitHub identity pointed; "
        "a manager adds another installation in Agent Settings > MCPs"),
    oauth_app_kinds.INSTALLATION_SUSPENDED: (
        "GitHub suspended the installation the agent's GitHub identity uses"),
    oauth_app_kinds.INSTALLATION_EXPIRED: (
        "the agent's GitHub access lapsed; a new session renews it"),
    oauth_app_kinds.APP_CHANGED: (
        "this install's GitHub credentials are no longer the GitHub App the account "
        "signed in through; reconnect the account in Settings > Integrations"),
    oauth_app_kinds.INSTALLATION_NOT_OWNED: (
        "the account's owner no longer owns the installation the agent's GitHub "
        "identity uses; a manager adds another in Agent Settings > MCPs"),
    oauth_app_kinds.INSTALLATION_HOSTED: (
        "hosted sign-in gives an agent no app identity; a manager adds the account "
        "itself in Agent Settings, MCPs"),
    oauth_app_kinds.INSTALLATION_REACH_OUTDATED: (
        "a repository the agent may reach is no longer in the installation; a manager "
        "picks the repositories again in Agent Settings, MCPs"),
    SCOPED_RENEWING: "the agent's GitHub token is being renewed; try again in a few minutes",
    SCOPED_NOT_HELD: (
        "GitHub no longer lists the repositories this agent may reach; a manager picks "
        "them again in Agent Settings, MCPs"),
    SCOPED_CHANGED: (
        "what this agent may do on GitHub changed; new work uses the new setting"),
}


# The same reasons at the moment of choosing an installation (a bind, a
# subscription): nothing "pointed" anywhere yet.
_CHOICE_WORDING = {
    oauth_app_kinds.INSTALLATION_GONE: "the app is not installed there any more",
    oauth_app_kinds.INSTALLATION_SUSPENDED: "GitHub suspended this installation",
    oauth_app_kinds.INSTALLATION_NOT_OWNED: "this installation is not one you own on GitHub",
}


def reconnect_wording(reason: str) -> str:
    """The sentence a session reads for an account that needs a reconnect."""
    if reason in _INSTALLATION_WORDING:
        return _INSTALLATION_WORDING[reason]
    return (
        _RECONNECT_WORDING.get(reason, "the account can no longer be refreshed")
        + "; reconnect it in Settings > Integrations"
    )


def bind_wording(reason: str) -> str:
    """The sentence for an installation a person picks and cannot have."""
    return _CHOICE_WORDING.get(reason) or reconnect_wording(reason)


def choice_kw(account_choices: Mapping[str, str] | None) -> dict[str, Any]:
    """The keyword a reader of a session's account takes the chat's choice
    in: ``{"account_choices": ...}`` with a choice, ``{}`` without one, so a
    call without a choice stays the call it was (the characterization
    goldens record the keywords a collaborator is called with)."""
    return {"account_choices": dict(account_choices)} if account_choices else {}


def _picked_binding(
    mcp_name: str, agent_name: str, user_sub: str, account_choices: Mapping[str, str] | None,
) -> credential_store.AccountAgentBinding | None:
    """The row of the agent's set a user-scope session runs on: the chat's
    choice for ``mcp_name`` when the set holds it, else the set's default
    (``None`` for an empty set)."""
    choice = (account_choices or {}).get(mcp_name)
    if choice:
        row = credential_store.get_account_agent_binding(
            user_sub, mcp_name, agent_name, account_label=choice,
        )
        if row is not None:
            return row
    return credential_store.get_account_agent_binding(user_sub, mcp_name, agent_name)


def _picked_service_binding(
    mcp_name: str, agent_name: str, account_choices: Mapping[str, str] | None,
) -> credential_store.ServiceBinding | None:
    """The row of the agent's own set an agent-scope session runs on: the
    chat's choice for ``mcp_name`` when it has one, else the set's default.
    A choice that names no standing row gives None, never the default: the
    set's accounts are different people's, and a session must not move to
    another mailbox by itself (the chat's stored choice goes with its row,
    so the next session start has none)."""
    from services.mcp import account_context
    if not account_context.holds_own_accounts(agent_name):
        # A Personal-only agent has none: a row left from another mode serves nothing.
        return None
    choice = (account_choices or {}).get(mcp_name)
    if choice:
        return credential_store.get_service_agent_binding(mcp_name, agent_name, account_label=choice)
    return credential_store.get_service_agent_binding(mcp_name, agent_name)


def chosen_account_gone(
    mcp_name: str, agent_name: str, account_choices: Mapping[str, str] | None,
) -> bool:
    """Whether an agent-scope session's choice for ``mcp_name`` names no
    account it may run on (its row removed, or its lender no longer manages
    the agent)."""
    return bool((account_choices or {}).get(mcp_name)) and _picked_service_binding(
        mcp_name, agent_name, account_choices) is None


def pick_account(
    mcp_name: str, agent_name: str, *, user_sub: str = "", only_owner: str | None = None,
    account_choices: Mapping[str, str] | None = None,
) -> AccountRef | None:
    """Resolve which labeled account to use for (mcp_name, agent_name, scope).

    Scope is inferred from ``user_sub``:
      * Truthy → user scope: reads ``agent_account_bindings`` (the agent's
        set of the person's accounts) + ``user_credential_accounts.is_default=TRUE``.
        Returns ``AccountRef(label=…, owner_sub=user_sub)``.
      * Empty → service scope (agent-scoped session / phone / Shared-only
        agent): reads ``service_agent_bindings(mcp, agent)``. Returns
        ``AccountRef(label=…, owner_sub=<user_sub>)`` — the binding points
        at the user's own account a manager designated as the agent's
        service identity.

    Resolution order (service scope):
      1. A Shared-only chat's choice (``account_choices``) → that row of the
         agent's own set, or None when it does not stand
         (``_picked_service_binding``).
      2. The default row of ``service_agent_bindings(mcp, agent)`` → its
         lender's account.
      3. None — no platform default; the agent's account must be explicit.

    ``only_owner`` (service scope only): the build of an agent-scope session
    on a person's own machine reads every binding through it, so a binding
    answers only when its account is that person's (``""`` matches none,
    every ``account_owner_sub`` being a real sub). None is no filter.

    User scope:
      1. The chat's choice for ``mcp_name`` (``account_choices``,
         ``{mcp_name: account_label}``), when the agent's set holds it.
      2. The default row of the agent's set.
      3. Only when the set is empty: the person's ⭐ default for the MCP.
      4. None.
    Only a Shared-only chat's build hands service scope a choice
    (``account_context.session_choices``); a task, a call, a meeting or an
    outside person's session never does.

    Used by ``_resolve_per_user``, ``_resolve_oauth_mcp``, the bearer
    header injector, the token map (``dynamic_context._build_token_map``),
    and the end-of-session writeback to pick the correct credential blob
    to load / persist.
    """
    if user_sub:
        row = _picked_binding(mcp_name, agent_name, user_sub, account_choices)
        label = row.account_label if row is not None else None
        if not label:
            label = credential_store.get_default_account(user_sub, mcp_name)
        if not label:
            return None
        return AccountRef(label=label, owner_sub=user_sub)

    # Service scope: the agent's own set is the only source — each row points
    # at a user's own account (owner_sub is always a real user_sub). No
    # platform default fallback.
    binding = _picked_service_binding(mcp_name, agent_name, account_choices)
    if binding is None:
        return None
    if only_owner is not None and binding.account_owner_sub != only_owner:
        return None
    return AccountRef(
        label=binding.account_label, owner_sub=binding.account_owner_sub,
        installation_id=binding.installation_id,
    )


def carries_to_personal_machine(manifest) -> bool:
    """Whether an MCP's credential is one person's account and nothing else,
    so the binding of a machine's owner may go with an agent-scope session
    to that owner's computer: a ``per_user`` credential with no admin
    instance and no header key (re-read without the owner filter when a
    session is adopted after a restart). A token its tool renews stays
    behind on top of this (``_renews_in_session``; a bundle holding one:
    ``config_builder.personal_machine_bundles``)."""
    creds = manifest.credentials
    return creds.type == PER_USER and not manifest.instances and not creds.api_key_header


def _renews_in_session(manifest, binding) -> bool:
    """Whether the tool's account token, on this binding's account, expires
    within a session's life, so a session would hold a renewal for it. A
    file that cannot be read is judged as a token that renews."""
    from core.credentials.mcp_gateway import (
        TOKEN_RENEWAL_LIFE_S,
        TokenRef,
        resolved_token_of,
    )
    from services.oauth import oauth_account_store
    oauth = manifest.credentials.oauth or {}
    if not oauth.get("mcp_env_injection"):
        return False
    username = task_store.get_username_by_sub(binding.account_owner_sub) or ""
    if not username:
        return True
    source = oauth_account_store.get_token_dir(username, provider_id=str(oauth.get("provider_id") or ""))
    raw = oauth_account_store.read_account_token(source, binding.account_label)
    if not raw:
        return True
    left = resolved_token_of(raw, TokenRef(str(source), binding.account_label)).expires_in
    return left is not None and left < TOKEN_RENEWAL_LIFE_S


def exit_declares_token(manifest) -> bool:
    """Whether every name a tool's account token lands under
    (``mcp_env_injection``) is declared for the credential exit, so a session
    the exit carries holds a placeholder for the token and no renewal (the
    build's ``_exit_placeholders`` reads the same condition)."""
    oauth = manifest.credentials.oauth or {}
    names = oauth.get("mcp_env_injection") or []
    declared = {str(e.get("key") or "") for e in (manifest.credentials.exit or []) if isinstance(e, dict)}
    return bool(names) and set(str(n) for n in names) <= declared


def personal_withheld_reason(
    manifest, agent_name: str, only_owner: str, account_choices: Mapping[str, str] | None = None,
    *, exit_carries: bool = False,
) -> str:
    """Why a ``per_user`` MCP stays off a personal machine in an agent-scope
    session whose owner filter is ``only_owner`` (the sentence the session
    reads), or ``""`` when the MCP may go: the row the session picks
    (``_picked_service_binding``) then answers through the filter or not at
    all. ``exit_carries`` is the build's answer that the credential exit
    carries this session's declared secrets (the one machine rule): a tool whose token the exit then holds by reference renews
    nothing in the session, so it is not withheld for renewing."""
    label = manifest.credentials.label or manifest.label or manifest.name
    if manifest.credentials.api_key_header:
        return f"{label} uses a key that stays on the platform"
    if not carries_to_personal_machine(manifest):
        return f"{label} uses the agent's own account, which stays on the platform"
    binding = _picked_service_binding(manifest.name, agent_name, account_choices)
    if binding is not None and binding.account_owner_sub != only_owner:
        return (f"{label} uses an account another person connected for this agent, "
                "which stays on the platform")
    through_exit = exit_carries and exit_declares_token(manifest)
    if binding is not None and not through_exit and _renews_in_session(manifest, binding):
        return f"{label} signs in with an account that stays on the platform"
    return ""


def binding_reach(
    mcp_name: str, agent_name: str, *, user_sub: str | None, task_scope: str,
    only_owner: str | None = None, account_choices: Mapping[str, str] | None = None,
) -> Reach | None:
    """The GitHub reach a session's credential for ``mcp_name`` carries,
    when it narrows (``None`` otherwise), by the scope the session resolves
    in (the same rule as ``_bound_token_source``): in user scope the row of
    the account ``pick_account`` picks for the same ``account_choices`` (a
    session on their default account, with an empty set for the agent,
    reaches what the account reaches), so a token and a reach never come
    from two accounts, else the row of the agent's own set it picks. With ``only_owner``
    (the owner filter, ``pick_account``) a binding that is gone or another
    person's raises ``CredentialUnavailable``: the token was read from the
    owner's binding, and an unnarrowed answer would let it go unjudged."""
    from core.session.visibility import SCOPE_USER
    if user_sub and task_scope == SCOPE_USER:
        own = _picked_binding(mcp_name, agent_name, user_sub, account_choices)
        if own is None:
            return None
        mine = github_reach.reach_of(own.repositories, own.read_only, personal=True)
        return mine if mine.narrows else None
    binding = _picked_service_binding(mcp_name, agent_name, account_choices)
    if only_owner is not None and (binding is None or binding.account_owner_sub != only_owner):
        raise CredentialUnavailable("the agent's account for it changed while the session started")
    if binding is None:
        return None
    reach = github_reach.reach_of(binding.repositories, binding.read_only)
    return reach if reach.narrows else None


def resolve_credentials(
    agent_name: str,
    user_sub: str | None,
    *,
    task_scope: str = "user",
    only_owner: str | None = None,
    account_choices: Mapping[str, str] | None = None,
    team_floor_refusal: str = "",
    exit_carries: bool = False,
    git_exit: Mapping[str, str] | None = None,
    may_mint: bool = False,
) -> ResolvedCredentials:
    """Resolve all credentials for a session's MCPs. Synchronous — call via asyncio.to_thread.

    Reads credential schemas from MCP manifests.
    Mode-based exclusions (phone/task) are handled upstream by mcp_registry.build_session_mcp_config().

    Args:
        agent_name: Agent being used (determines which MCPs are in scope).
        user_sub: User sub ID, or None for agent-scoped tasks / phone.
        task_scope: "user" or "agent" — determines credential source for per-user MCPs.
        only_owner: the owner filter of an agent-scope session on a person's
            own machine (``pick_account``): a ``per_user`` MCP that may not go
            there is left out with ``personal_withheld_reason``'s sentence,
            and every binding is read through the filter.
        account_choices: the chat's choice of account per MCP
            (``{mcp_name: account_label}``, ``pick_account``): a person's
            own chat's among their set, a Shared-only chat's among the
            agent's own set.
        team_floor_refusal: the sentence for a person below the team
            account's floor (``account_context.team_floor_refusal``): every
            ``per_user`` MCP is left out with it.
        exit_carries: the build's answer that the credential exit carries
            this session's declared secrets (``personal_withheld_reason``).
        git_exit: on a paired Linux computer whose exit carries the GitHub
            token, the machine's exit variables (``credential_exit
            .machine_env``): git's entries then name the exit as the host's
            proxy and the machine's bundle as its trust file.
        may_mint: a session's build, the one caller that may ask the relay
            and GitHub for a token GitHub narrows to a list
            (``github_scoped.ensure_held_token``); every other caller takes
            a narrowed file that is ready, or today's checks.
    """
    from services.mcp import mcp_registry

    result = ResolvedCredentials()
    picks: dict[str, AccountRef] = {}

    # Get MCPs assigned to this agent (enabled ones only). Configuration view:
    # resolve credentials for every assigned MCP regardless of device placement
    # — a credentialed MCP that ends up not attaching just leaves its creds
    # unused, whereas dropping it here would break it on a remote session.
    assigned = mcp_registry.get_agent_mcps_all_placements(agent_name)
    if not assigned:
        return result

    for manifest in assigned:
        mcp_name = manifest.name
        cred_schema = mcp_registry.get_credential_schema(mcp_name)
        if not cred_schema:
            cred_schema = {"type": "none"}

        mcp_type = cred_schema.get("type", "none")

        if mcp_type == "none":
            result.available_mcps.add(mcp_name)
            continue

        if mcp_type == "infra":
            env_vars = _resolve_infra(mcp_name, cred_schema)
            if env_vars is not None:
                result.env_vars.update(env_vars)
                result.env_by_mcp[mcp_name] = env_vars
                result.secret_keys.update(env_vars)  # infra creds are pure secrets
                result.available_mcps.add(mcp_name)
                # NOTE: IMAGE_SAVE_DIR (and any other workspace path) is now
                # injected via the manifest `path_env` field — see
                # `proxy/services/path_roles.py` and the path_env loop in
                # `config_builder.py` / `task_config_builder.py`.
            else:
                result.excluded_mcps.add(mcp_name)
                result.exclusion_reasons[mcp_name] = (
                    f"Infrastructure credentials not configured for {cred_schema.get('label', mcp_name)}. "
                    f"Admin must set these in the Integrations page."
                )
            continue

        if mcp_type == "per_user":
            if team_floor_refusal:
                result.excluded_mcps.add(mcp_name)
                result.exclusion_reasons[mcp_name] = team_floor_refusal
                _keep_git_refusal(result, manifest)
                continue
            if only_owner is not None:
                why = personal_withheld_reason(manifest, agent_name, only_owner, account_choices,
                                               exit_carries=exit_carries)
                if why:
                    logger.info("credentials: %s for %s stays off the personal machine (%s)",
                                mcp_name, agent_name, why)
                    result.excluded_mcps.add(mcp_name)
                    result.exclusion_reasons[mcp_name] = f"{why}."
                    _keep_git_refusal(result, manifest)
                    continue
            # OAuth-based MCPs: check token file instead of DB credentials
            if cred_schema.get("oauth"):
                label = cred_schema.get("label", mcp_name)
                try:
                    oauth_env = _resolve_oauth_mcp(
                        mcp_name, cred_schema, user_sub, task_scope,
                        agent_name=agent_name, cli_credentials=result.cli_credentials,
                        token_credentials=result.token_credentials,
                        only_owner=only_owner, picked=picks, git_exit=git_exit, may_mint=may_mint,
                        **choice_kw(account_choices),
                    )
                except AccountNeedsReconnect as needs:
                    result.excluded_mcps.add(mcp_name)
                    result.exclusion_reasons[mcp_name] = (
                        f"{label}: {reconnect_wording(str(needs))}."
                    )
                    continue
                except CredentialUnavailable as why:
                    result.excluded_mcps.add(mcp_name)
                    result.exclusion_reasons[mcp_name] = f"{label}: {why}."
                    continue
                if oauth_env is not None:
                    if _GIT_COUNT in oauth_env:
                        result.git_order.append((mcp_name, _git_host_of(manifest)))
                    result.env_vars.update({k: v for k, v in oauth_env.items() if not k.startswith(_GIT_PREFIX)})
                    result.env_by_mcp[mcp_name] = oauth_env
                    # OAuth env = the git helper entries (GIT_CONFIG_*,
                    # bash-only, no covered value; on a Linux computer whose
                    # exit carries the GitHub token, the proxy entry names
                    # the exit with the session's door secret) + mcp_env_injection (the MCP
                    # subprocess's own token env, e.g. notion NOTION_TOKEN,
                    # with the expiry and renewal names beside it). The git
                    # entries aren't secrets; the token env IS: secret_keys
                    # → broker bundle only, never config files or the bash env.
                    # NB: cred_schema["oauth"] is a presence FLAG (bool) — the
                    # field list lives on the manifest's raw oauth dict.
                    _manifest_oauth = getattr(
                        getattr(manifest, "credentials", None), "oauth", None,
                    ) or {}
                    from core.credentials.mcp_gateway import TOKEN_ENV_NAMES
                    _mcp_secret_keys = (
                        set(_manifest_oauth.get("mcp_env_injection") or []) | set(TOKEN_ENV_NAMES)
                    ) & set(oauth_env)
                    result.secret_keys.update(_mcp_secret_keys)
                    result.bash_env_keys.update(set(oauth_env) - _mcp_secret_keys)
                    result.available_mcps.add(mcp_name)
                else:
                    result.excluded_mcps.add(mcp_name)
                    if user_sub and task_scope == "user":
                        result.exclusion_reasons[mcp_name] = (
                            f"{label} is not connected. "
                            f"Connect your {label} account in User Settings, Integrations."
                        )
                    elif chosen_account_gone(mcp_name, agent_name, account_choices):
                        result.exclusion_reasons[mcp_name] = _chosen_gone_reason(label)
                    elif _personal_only(agent_name):
                        result.exclusion_reasons[mcp_name] = _personal_only_reason(label)
                    else:
                        result.exclusion_reasons[mcp_name] = (
                            f"No service account is set up for {label}. "
                            "Here the agent acts as itself. A manager picks "
                            f"one of their connected {label} accounts for it "
                            "in the agent's settings, MCPs."
                        )
                continue

            try:
                env_vars = _resolve_per_user(
                    mcp_name, cred_schema, user_sub, task_scope,
                    agent_name=agent_name, only_owner=only_owner, picked=picks,
                    **choice_kw(account_choices),
                )
            except AccountMissingFields as missing:
                label = cred_schema.get("label", mcp_name)
                fields = ", ".join(missing.args[0])
                result.excluded_mcps.add(mcp_name)
                result.exclusion_reasons[mcp_name] = (
                    f"{label} needs {fields}, which your account does not hold yet. "
                    f"Update the account in User Settings, Integrations."
                    if user_sub and task_scope == "user" else
                    f"The account chosen for {label} on this agent lacks {fields}. "
                    "Its owner updates it in User Settings, Integrations."
                )
                continue
            if env_vars is not None:
                result.env_vars.update(env_vars)
                result.env_by_mcp[mcp_name] = env_vars
                result.secret_keys.update(env_vars)  # per-user creds are pure secrets
                result.available_mcps.add(mcp_name)
            else:
                result.excluded_mcps.add(mcp_name)
                if user_sub and task_scope == "user":
                    result.exclusion_reasons[mcp_name] = (
                        f"{cred_schema.get('label', mcp_name)} is not configured. "
                        f"Set up your credentials in User Settings, Integrations."
                    )
                elif chosen_account_gone(mcp_name, agent_name, account_choices):
                    result.exclusion_reasons[mcp_name] = _chosen_gone_reason(
                        cred_schema.get("label", mcp_name))
                elif _personal_only(agent_name):
                    result.exclusion_reasons[mcp_name] = _personal_only_reason(
                        cred_schema.get("label", mcp_name))
                else:
                    result.exclusion_reasons[mcp_name] = (
                        f"No service account is set up for "
                        f"{cred_schema.get('label', mcp_name)}. "
                        "Here the agent acts as itself. A manager picks one "
                        "of their connected accounts for it in the agent's "
                        "settings, MCPs."
                    )
            continue

        # Unknown type — treat as available (no credentials needed)
        result.available_mcps.add(mcp_name)

    settle_git_hosts(result)
    result.accounts = {m: ref for m, ref in picks.items() if m in result.available_mcps}
    if not (user_sub and task_scope == SCOPE_USER):
        result.agent_accounts = dict(result.accounts)
    return result


def _personal_only(agent_name: str) -> bool:
    from services.mcp import account_context
    return not account_context.holds_own_accounts(agent_name)


def _personal_only_reason(label: str) -> str:
    """The sentence for a tool an agent-scope session of a Personal-only
    agent cannot have: the agent holds no account of its own, and its own
    set refuses every write (``api/mcp/credentials._service_gates``), so no
    manager can bind one."""
    from services.mcp import account_context
    return f"{label} needs an account. {account_context.PERSONAL_ONLY}"


def _chosen_gone_reason(label: str) -> str:
    """The sentence for a tool whose account this chat chose is no longer
    one of the agent's."""
    return (f"{label}: the account this chat chose is no longer one of the agent's. "
            "An editor can switch the chat back to the default.")


def _git_host_of(manifest) -> str:
    """The command-line host a manifest's git helper serves, ``""`` for none."""
    oauth = getattr(getattr(manifest, "credentials", None), "oauth", None) or {}
    helper = oauth.get("git_credential_helper") or {}
    return str(helper.get("host") or "").strip().lower() if isinstance(helper, dict) else ""


def _keep_git_refusal(result: ResolvedCredentials, manifest) -> None:
    """A command-line host the platform holds an account for but withholds
    here keeps git pointed at the platform's helper (no secret: the git
    entries name the helper), so git stops with the platform's reason
    instead of asking the machine's own credential manager, unless another
    tool gives git that host (``settle_git_hosts``)."""
    host = _git_host_of(manifest)
    if host:
        result.git_withheld.append(host)


def _session_pairs() -> list[tuple[str, str]]:
    """The settings every session's git runs with (``git_writer.SESSION_SETTINGS``)."""
    return [(key, value) for key, _, value in (s.partition("=") for s in git_writer.SESSION_SETTINGS)]


def session_git_env() -> dict[str, str]:
    """git's env-config entries of a session that keeps no tool: the
    settings every session's git runs with, alone."""
    return _git_config_env(_session_pairs())


def settle_git_hosts(result: ResolvedCredentials, in_session: Collection[str] | None = None) -> None:
    """For each host, the one tool that gives git and gh their credential,
    settings and reach: the first in the agent's order that delivered them
    and is in the session (``in_session``, the tools the session build keeps;
    None for every tool), then the settings every session's git runs with.
    A tool left out claims nothing. A host whose tools all stayed out keeps
    git pointed at the platform's helper. git's settings are one numbered
    list, so each host's entries go beside the others'."""
    owners: dict[str, str] = {}
    for mcp, host in result.git_order:
        if host not in owners and (in_session is None or mcp in in_session):
            owners[host] = mcp
    pairs = [pair for mcp, host in result.git_order if owners.get(host) == mcp
             for pair in _git_pairs(result.env_by_mcp.get(mcp, {}))]
    for host in dict.fromkeys([*(h for _m, h in result.git_order), *result.git_withheld]):
        if host and host not in owners:
            pairs += _git_pairs(git_helper_env(host))
    for key in [k for k in result.env_vars if k.startswith(_GIT_PREFIX)]:
        del result.env_vars[key]
    result.bash_env_keys -= {k for k in result.bash_env_keys if k.startswith(_GIT_PREFIX)}
    # Last, so no tool's entry for the same key can take one back.
    result.env_vars.update(_git_config_env([*pairs, *_session_pairs()]))
    result.bash_env_keys.update(k for k in result.env_vars if k.startswith(_GIT_PREFIX))
    result.git_owner = owners


def _git_pairs(env: Mapping[str, str]) -> list[tuple[str, str]]:
    """The (key, value) entries of git's env-config form in ``env``."""
    return [(env[f"GIT_CONFIG_KEY_{i}"], env.get(f"GIT_CONFIG_VALUE_{i}", ""))
            for i in range(int(env.get(_GIT_COUNT) or 0)) if f"GIT_CONFIG_KEY_{i}" in env]


def _git_config_env(pairs: list[tuple[str, str]]) -> dict[str, str]:
    """git's env-config form of ``pairs`` (git ≥ 2.31)."""
    env = {_GIT_COUNT: str(len(pairs))}
    for i, (k, v) in enumerate(pairs):
        env[f"GIT_CONFIG_KEY_{i}"] = k
        env[f"GIT_CONFIG_VALUE_{i}"] = v
    return env


def _resolve_infra(
    mcp_name: str, cred_type_info: dict
) -> dict[str, str] | None:
    """Resolve infrastructure credentials from DB.

    Returns ``{}`` for MCPs that declare zero credential fields (e.g.
    prometheus) so the caller can distinguish "no creds needed" from
    "creds missing".
    """
    db_creds = credential_store.get_infra_credentials(mcp_name)
    if db_creds:
        return db_creds
    if not required_field_keys(cred_type_info):
        return {}  # No credentials needed (none declared, or every one optional)
    return None


class AccountMissingFields(Exception):
    """A bound account holds no value for a field the manifest requires (a
    field added as required after the account was saved). ``args[0]`` is the
    list of the missing fields' labels."""


def required_field_keys(cred_type_info: dict) -> list[str]:
    """The ``credentials.fields`` keys a saved account must hold: every field
    but one declaring ``"required": false`` (JSON false only; a missing key
    or any other value reads required)."""
    return [
        f["key"] for f in cred_type_info.get("fields", [])
        if isinstance(f, dict) and f.get("key") and f.get("required") is not False
    ]


def missing_required_labels(cred_type_info: dict, creds: dict) -> list[str]:
    """The labels of the required fields ``creds`` holds no value for."""
    keys = set(required_field_keys(cred_type_info))
    return [
        str(f.get("label") or f["key"]) for f in cred_type_info.get("fields", [])
        if isinstance(f, dict) and f.get("key") in keys and f["key"] not in creds
    ]


def _resolve_per_user(
    mcp_name: str,
    cred_type_info: dict,
    user_sub: str | None,
    task_scope: str,
    agent_name: str = "",
    only_owner: str | None = None,
    account_choices: Mapping[str, str] | None = None,
    picked: dict[str, AccountRef] | None = None,
) -> dict[str, str] | None:
    """Resolve per-user credentials. Returns merged env vars or None if missing.

    Multi-account: ``pick_account`` selects the bound account label for the
    session's scope (per-agent binding > none). User scope reads the caller's
    ``user_credentials``; agent scope reads the bound user's
    ``user_credentials`` (the binding's ``account_owner_sub``) — both keyed by
    ``account_label``. A field declaring ``"required": false`` may be left
    unset; an account lacking a required one raises ``AccountMissingFields``
    so the session says which. ``picked``: where the account is recorded
    (``ResolvedCredentials.accounts``).
    """

    if user_sub and task_scope == "user":
        if agent_name:
            ref = pick_account(mcp_name, agent_name, user_sub=user_sub,
                               **choice_kw(account_choices))
        else:
            label = credential_store.get_default_account(user_sub, mcp_name)
            ref = AccountRef(label=label, owner_sub=user_sub) if label else None
        if ref is None:
            return None
        if picked is not None:
            picked[mcp_name] = ref
        creds = credential_store.get_user_credentials(
            user_sub, mcp_name, ref.label,
        )
    else:
        # Agent scope. The binding points at a user's own account
        # (ref.owner_sub is always a real user_sub) — read their
        # user_credentials directly. No agent → no binding context → no creds.
        if not agent_name:
            return None
        ref = pick_account(mcp_name, agent_name, only_owner=only_owner,
                           **choice_kw(account_choices))
        if ref is None:
            return None
        if picked is not None:
            picked[mcp_name] = ref
        creds = credential_store.get_user_credentials(
            ref.owner_sub, mcp_name, ref.label,
        )

    missing = missing_required_labels(cred_type_info, creds)
    if missing:
        raise AccountMissingFields(missing)

    # The account's own values over the server config (the admin's saved
    # value, else the manifest's default): its credentials fields as stored,
    # and a setting each person may set where the account holds one. Nothing
    # else of the record, and nothing of another account. `_`-prefixed keys
    # are internal control state and never reach the MCP subprocess env.
    from services.mcp import mcp_registry
    manifest = mcp_registry.get_manifest(mcp_name)
    fields = {f["key"] for f in cred_type_info.get("fields", []) if isinstance(f, dict) and f.get("key")}
    marked = {f.key for f in (manifest.config if manifest else []) if f.user_overridable}
    own = {k: v for k, v in creds.items() if k in fields or (k in marked and v)}
    merged = mcp_registry.effective_config(manifest, mcp_store.get_mcp_config_values(mcp_name))
    merged.update(own)
    return merged or None


def _resolve_oauth_mcp(
    mcp_name: str,
    cred_type_info: dict,
    user_sub: str | None,
    task_scope: str,
    agent_name: str = "",
    cli_credentials: dict | None = None,
    token_credentials: dict | None = None,
    only_owner: str | None = None,
    account_choices: Mapping[str, str] | None = None,
    picked: dict[str, AccountRef] | None = None,
    git_exit: Mapping[str, str] | None = None,
    may_mint: bool = False,
) -> dict[str, str] | None:
    """Resolve OAuth-based MCP credentials by checking token file existence.

    Multi-account (both scopes): ``pick_account`` selects the labeled account.

    A manifest that names ``mcp_env_injection`` gets the bound account's
    access token in those env vars for its own process, never the file
    itself, with its expiry, scopes and label beside it, and a
    ``TokenCredential`` recorded under the MCP name when
    ``token_credentials`` is given: the token by reference, read fresh at
    every fetch and asked again by the tool when it expires.

    A manifest that names a ``git_credential_helper`` host gets the git
    entries that point the shell at the platform's helper and, when
    ``cli_credentials`` is given, a ``CliCredential`` recorded under the MCP
    name: the token by reference, fetched per command, never in the answer.
    Where the reach names repositories GitHub holds for the account (a
    token GitHub narrowed, ``github_scoped.ensure_held_token``), git and gh
    get that token's file and the reach GitHub holds (no list, Read only as
    set, ``held``); else the account's own file and the whole reach.
    ``picked``: where the account is recorded
    (``ResolvedCredentials.accounts``).
    """
    from services.mcp import mcp_registry
    from services.oauth import github_scoped, oauth_account_store

    if not agent_name:
        # No agent context — can't compute a destination dir.
        return None

    # --- look up provider_id for this MCP (drives token dir name) ---
    manifest = mcp_registry.get_manifest(mcp_name)
    if manifest is None or not manifest.credentials.oauth:
        return None
    provider_id = manifest.credentials.oauth.get("provider_id", "")
    if not provider_id:
        return None

    # --- pick which account ---
    chosen: dict[str, AccountRef] = {}
    source = _bound_token_source(
        mcp_name, provider_id,
        user_sub=user_sub, task_scope=task_scope, agent_name=agent_name,
        only_owner=only_owner, picked=chosen, **choice_kw(account_choices),
    )
    if picked is not None:
        picked.update(chosen)
    if source is None:
        logger.debug(
            "oauth resolve %s: no bound account (provider=%s) — declared "
            "credential delivery skipped", mcp_name, provider_id,
        )
        return None
    source_dir, account_label, username = source

    source_file = source_dir / f"{account_label}.json"
    if not source_file.exists():
        logger.warning(
            "oauth resolve %s: bound account '%s' has no token file at %s — "
            "session spawns WITHOUT its declared credential env",
            mcp_name, account_label, source_file,
        )
        return None
    # A grant the vendor ended, an expired token nobody can refresh, or a
    # file the manifest's way of issuing tokens no longer covers: the MCP
    # is left out with the reason instead of failing on every call.
    dead = account_unusable_reason(
        oauth_account_store.read_account_token(source_dir, account_label) or {},
        manifest,
    )
    if dead:
        logger.warning(
            "oauth resolve %s: bound account '%s' needs a reconnect (%s)",
            mcp_name, account_label, dead,
        )
        raise AccountNeedsReconnect(dead)

    # The command-line delivery (manifest opt-in, github →
    # ``git_credential_helper: {host: "github.com", helper: …}`` beside
    # ``env_injection: ["GH_TOKEN", "GITHUB_TOKEN"]``): the shell's ``git``
    # is pointed at the platform's credential helper for the host through
    # git's env-config (``GIT_CONFIG_*``, git ≥ 2.31, session-scoped, no
    # ``~/.gitconfig`` mutation), and the ``gh`` wrapper sets the declared
    # names on the real command's own process. The token itself is fetched
    # per command from the broker (``core/credentials/mcp_gateway.CliCredential``,
    # ``/v1/hooks/cli-credential``) and is never placed in the session's
    # environment. The manifest's own ``helper`` string is accepted and not
    # read for a session: the platform supplies the helper for the host (an
    # app step script, which runs with no helper beside it, takes the
    # manifest's entries: ``services/apps/app_steps.credential_env_for``). The git
    # *identity* (user.name/email) is deliberately NOT injected — it stays a
    # plain, overridable `git config` the agent sets from its account per
    # the github-mcp skill, so the user can change it freely.
    env_injection_vars: dict[str, str] = {}
    _oauth = manifest.credentials.oauth
    injection_names = [str(n) for n in (_oauth.get("env_injection") or [])]
    # `mcp_env_injection` (manifest opt-in): expose the canonical
    # access_token via env vars destined for the MCP SERVER subprocess —
    # for stdio MCPs whose upstream reads its token from env (the official
    # notion server's NOTION_TOKEN). These are PURE secrets: the caller adds
    # them to `secret_keys` so they're stripped from config files and
    # delivered only via the broker bundle.
    mcp_env_names = _oauth.get("mcp_env_injection") or []
    mcp_env_vars: dict[str, str] = {}
    git_cred_helper = _oauth.get("git_credential_helper") or {}
    git_host = (str(git_cred_helper.get("host") or "").strip().lower()
                if isinstance(git_cred_helper, dict) else "")
    if git_host or mcp_env_names:
        token_data = oauth_account_store.read_account_token(
            source_dir, account_label,
        ) or {}
        access_token = oauth_account_store.get_canonical_access_token(token_data)
        if not access_token:
            logger.warning(
                "oauth resolve %s: bound account '%s' token file holds no "
                "canonical access_token — declared delivery (%s) NOT made",
                mcp_name, account_label,
                ",".join(injection_names + list(mcp_env_names)) or "git helper",
            )
        if mcp_env_names and access_token:
            for env_name in mcp_env_names:
                mcp_env_vars[env_name] = access_token
            if token_credentials is not None:
                from core.credentials.mcp_gateway import (
                    TOKEN_RENEWAL_LIFE_S,
                    TokenCredential,
                    TokenRef,
                    resolved_token_of,
                    token_env,
                )
                ref = TokenRef(str(source_dir), account_label)
                token = resolved_token_of(token_data, ref)
                cred = TokenCredential(
                    env_names=tuple(str(n) for n in mcp_env_names), token_ref=ref, manifest=mcp_name,
                    renews=token.expires_in is not None and token.expires_in < TOKEN_RENEWAL_LIFE_S,
                )
                token_credentials[mcp_name] = cred
                mcp_env_vars.update(token_env(cred, token))
        if git_host and access_token:
            reach = binding_reach(mcp_name, agent_name, user_sub=user_sub, task_scope=task_scope,
                                  only_owner=only_owner, **choice_kw(account_choices))
            account = chosen.get(mcp_name)
            held_file: Path | None = None
            if reach is not None and reach.repositories and account is not None and not account.installation_id:
                try:
                    held_file = github_scoped.ensure_held_token(
                        mcp_name, account.owner_sub, account.label, reach, may_mint=may_mint)
                except github_scoped.NotHeld as why:
                    # GitHub's or the relay's answer is logged where it came, at most once a
                    # minute or an hour for a list (``github_scoped``).
                    logger.debug("credentials: OtoDock checks the GitHub list of %s on %s (%s)",
                                 mcp_name, agent_name, why)
                except Exception:  # noqa: BLE001  # the narrowed token never stops a session's start
                    logger.warning("credentials: the narrowed GitHub token of %s on %s failed; "
                                   "OtoDock checks the list", mcp_name, agent_name, exc_info=True)
            if held_file is not None and reach is not None:
                reach = Reach(read_only=reach.read_only, personal=reach.personal, held=True)
            env_injection_vars.update(git_helper_env(
                git_host, reach=reach, proxy=(git_exit or {}).get("HTTPS_PROXY", ""),
                ca_info=(git_exit or {}).get("GIT_SSL_CAINFO", "")))
            if cli_credentials is not None:
                from core.credentials.mcp_gateway import CliCredential, TokenRef
                if held_file is not None:
                    cli_dir, cli_label = held_file.parent, held_file.stem
                else:
                    # The command-line tools of an installation binding get the
                    # installation's own token whatever the MCP server gets.
                    cli_dir, cli_label, _ = _bound_token_source(
                        mcp_name, provider_id, user_sub=user_sub, task_scope=task_scope,
                        agent_name=agent_name, purpose=PURPOSE_CLI, only_owner=only_owner,
                        **choice_kw(account_choices),
                    ) or (source_dir, account_label, username)
                cli_credentials[mcp_name] = CliCredential(
                    host=git_host,
                    token_ref=TokenRef(str(cli_dir), cli_label),
                    env_names=tuple(injection_names),
                    manifest=mcp_name,
                    reach=reach.to_dict() if reach is not None else None,
                )

    # Bearer-injected MCPs (slack, github, linear, notion) reach the vendor
    # through the credential gateway (`mcp_registry.gateway_entry` at config
    # build; the gateway adds the header per request). The token-file-exists
    # check above is enough to call them "connected"; we still emit any
    # declared env_injection so bash CLIs can use the token.
    if manifest.credentials.oauth.get("bearer_required", False):
        return {**env_injection_vars, **mcp_env_vars}

    # Token-via-env stdio MCPs (notion, the Google tools): the resolved
    # mcp_env_injection vars ARE the credential delivery. The
    # token-file-exists check above already proved "connected".
    if mcp_env_vars:
        return {**env_injection_vars, **mcp_env_vars}
    if getattr(manifest, "legacy_token_dir", False):
        raise CredentialUnavailable(
            "this tool needs its new package. An admin can install it in Admin > MCP Servers")
    return None


def purge_agent_tree_credentials() -> int:
    """Remove every ``.credentials`` directory earlier releases materialised
    inside agent trees (``knowledge/.credentials`` and
    ``users/<u>/.credentials``); the central store is the only copy now. A
    link at that name is never legitimate and, left in place, refuses every
    sandbox build of the agent: it is removed and logged. The walk enters no
    linked directory. Runs once at boot, off the loop; returns the number
    removed."""
    import shutil
    root = config.AGENTS_DIR
    if not root or not root.is_dir():
        return 0

    def _plain_dirs(parent: Path) -> list[Path]:
        try:
            return [p for p in parent.iterdir() if p.is_dir() and not p.is_symlink()]
        except OSError:
            return []

    removed = 0
    for agent in _plain_dirs(root):
        candidates = [agent / layout.KNOWLEDGE / layout.CREDENTIALS_DIR]
        users = agent / layout.USERS
        if users.is_dir() and not users.is_symlink():
            candidates += [u / layout.CREDENTIALS_DIR for u in _plain_dirs(users)]
        for d in candidates:
            if d.parent.is_symlink() or not d.parent.is_dir():
                continue
            if d.is_symlink():
                d.unlink(missing_ok=True)
                logger.warning("credentials: removed a symlink planted at %s", d)
                removed += 1
                continue
            if not d.is_dir():
                continue
            shutil.rmtree(d, ignore_errors=True)
            removed += 1
    if removed:
        logger.info("credentials: removed %d agent-tree .credentials dir(s) left by "
                    "earlier releases", removed)
    return removed


# The helper every session's git asks for a credential: the two variables
# are set by each spawn path (the sandbox's env overrides, the satellite's
# session env) and expand through the shell git runs a ``!`` helper with.
# ``credential_helper.py`` is one of ``session_config_dir.HOOK_SCRIPTS``.
PLATFORM_GIT_HELPER = '!"$OTO_HOOK_PY" -I "$OTO_HOOKS_DIR/credential_helper.py" git'


def git_helper_env(
    host: str, helper: str = PLATFORM_GIT_HELPER, *, reach: Reach | None = None,
    proxy: str = "", ca_info: str = "",
) -> dict[str, str]:
    """Git's env-config entries that make ``helper`` the only credential
    helper for ``https://<host>``: an empty value first resets the list
    read from every config file (Git Credential Manager on a Windows
    satellite, which would prompt; the host's own helper), then ours. A
    narrowed GitHub reach adds that git names the repository in each
    request (``useHttpPath``) and, under read-only, that a push asks for
    the marker path the broker refuses (``auth/github_reach.PUSH_MARKER``).
    On a paired computer whose credential exit carries the token, ``proxy``
    and ``ca_info`` route git's requests to the host alone through the exit
    (``http.https://<host>/.proxy``, ``.sslCAInfo``), where the placeholder
    the helper hands it is swapped."""
    key = f"credential.https://{host}.helper"
    pairs = [(key, ""), (key, helper)]
    if reach is not None and reach.narrows:
        pairs.append((f"credential.https://{host}.useHttpPath", "true"))
        if reach.read_only:
            base = f"https://{host}/"
            pairs.append((f"url.{base}{github_reach.PUSH_MARKER}/.pushInsteadOf", base))
    if proxy and ca_info:
        pairs.append((f"http.https://{host}/.proxy", proxy))
        pairs.append((f"http.https://{host}/.sslCAInfo", ca_info))
    return _git_config_env(pairs)


def cli_token_env(
    agent_name: str, user_sub: str | None, *, task_scope: str, providers: list[str],
) -> dict[str, str]:
    """The self-contained command-line delivery an app step's script gets
    for the providers the app requires: the manifest's ``env_injection``
    names set to the bound account's current token, and the git entries
    naming the manifest's own helper (``gh auth git-credential``, which
    reads that environment). A step has no broker helper beside it; the
    session path never produces this shape. Only the MCPs enabled on the
    local placement count, where a step runs: a provider whose MCP is
    enabled on a paired machine alone gives a step nothing. A provider's
    first tool with a usable account decides, as it owns the session's git:
    a later tool never gives a step what the first withheld. Synchronous."""
    from core import placement
    from services.mcp import mcp_registry
    from services.oauth import oauth_account_store
    out: dict[str, str] = {}
    decided: set[str] = set()
    for m in (mcp_registry.get_agent_mcps(agent_name, placement=placement.LOCAL_PLACEMENT) or []):
        oauth = (getattr(getattr(m, "credentials", None), "oauth", None) or {})
        provider_id = str(oauth.get("provider_id") or "")
        if not provider_id or provider_id not in providers or provider_id in decided:
            continue
        names = [str(n) for n in (oauth.get("env_injection") or [])]
        helper = oauth.get("git_credential_helper") or {}
        if not names and not helper:
            continue
        reach = binding_reach(m.name, agent_name, user_sub=user_sub, task_scope=task_scope)
        if reach is not None:
            # A person's own account is never an installation: their reach
            # leaves a step nothing, whatever the agent's service binding is.
            binding = None if reach.personal else credential_store.get_service_agent_binding(m.name, agent_name)
            if binding is None or not binding.installation_id:
                # A step holds its token for the whole run, unjudged: only an
                # installation's token, narrowed by GitHub itself, may go.
                logger.warning("app step: no %s credential (the agent's GitHub reach is narrowed and "
                               "a user token cannot be)", provider_id)
                decided.add(provider_id)
                continue
        try:
            picked = _bound_token_source(
                m.name, provider_id, user_sub=user_sub, task_scope=task_scope,
                agent_name=agent_name, purpose=PURPOSE_CLI, min_remaining_s=STEP_MIN_REMAINING_S,
            )
        except (AccountNeedsReconnect, CredentialUnavailable) as why:
            logger.warning("app step: no %s credential (%s)", provider_id, why)
            continue
        if picked is None:
            continue
        source_dir, label, _username = picked
        raw = oauth_account_store.read_account_token(source_dir, label) or {}
        if account_unusable_reason(raw, m):
            continue
        token = oauth_account_store.get_canonical_access_token(raw)
        if not token:
            continue
        for name in names:
            out[name] = token
        if isinstance(helper, dict) and helper.get("host") and helper.get("helper"):
            out.update(git_helper_env(str(helper["host"]).strip().lower(), str(helper["helper"])))
        decided.add(provider_id)
    return out


# git's env-config names (``GIT_CONFIG_COUNT``, ``_KEY_<n>``, ``_VALUE_<n>``).
_GIT_PREFIX = "GIT_CONFIG_"
_GIT_COUNT = "GIT_CONFIG_COUNT"

# What a token source is asked for: the MCP server's bearer, or the
# session's command-line tools (git, gh, an app step's script). An
# installation binding answers the two differently.
PURPOSE_MCP = "mcp"
PURPOSE_CLI = "cli"


def _bound_token_source(
    mcp_name: str,
    provider_id: str,
    *,
    user_sub: str | None,
    task_scope: str,
    agent_name: str,
    purpose: str = PURPOSE_MCP,
    min_remaining_s: float = MIN_REMAINING_S,
    only_owner: str | None = None,
    account_choices: Mapping[str, str] | None = None,
    picked: dict[str, AccountRef] | None = None,
) -> tuple[Path, str, str] | None:
    """Resolve which central token file backs this ``(mcp, agent, scope)``.

    Returns ``(source_dir, account_label, username)`` — the central
    OAuth-store dir + the bound account's label, plus the username the
    per-session copy is keyed under (the session user for user-scope, the
    binding's owner otherwise; callers gate the user-vs-agent destination on
    ``task_scope`` exactly as before this was extracted). ``None`` when
    there is no usable binding or the user record is gone.

    An installation binding (``AccountRef.installation_id``): the
    command-line purpose always gets the installation's own token file
    (``_app/<id>.json``, minted or renewed on the way:
    ``github_apps.ensure_installation_token``, which raises
    ``AccountNeedsReconnect`` or ``CredentialUnavailable``); the MCP purpose
    gets it only when the kind's ``mcp_token`` says so, else the owner's
    user file. ``picked``: where the account is recorded
    (``ResolvedCredentials.accounts``).
    """
    from services.oauth import github_apps, oauth_account_store

    if user_sub and task_scope == "user":
        username = task_store.get_username_by_sub(user_sub)
        if not username:
            return None
        ref = pick_account(mcp_name, agent_name, user_sub=user_sub,
                           **choice_kw(account_choices))
        if ref is None:
            return None
        if picked is not None:
            picked[mcp_name] = ref
        source_dir = oauth_account_store.get_token_dir(
            username, provider_id=provider_id,
        )
        return source_dir, ref.label, username
    # Agent scope: the binding points at a user's own account (manager
    # designated it as the agent's service identity) — read from their
    # regular user token dir. ref.owner_sub is always a real user_sub.
    ref = pick_account(mcp_name, agent_name, only_owner=only_owner, **choice_kw(account_choices))
    if ref is None:
        return None
    if picked is not None:
        picked[mcp_name] = ref
    username = task_store.get_username_by_sub(ref.owner_sub) or ""
    if not username:
        return None
    if ref.installation_id and (
        purpose == PURPOSE_CLI or github_apps.mcp_gets_installation_token(mcp_name)
    ):
        path = github_apps.ensure_installation_token(
            mcp_name, ref.owner_sub, ref.label, ref.installation_id,
            min_remaining_s=min_remaining_s,
            reach=binding_reach(mcp_name, agent_name, user_sub=user_sub, task_scope=task_scope,
                                only_owner=only_owner, **choice_kw(account_choices)),
        )
        return path.parent, path.stem, username
    if ref.installation_id:
        # The owner's user token serves the MCP server: the owner's standing
        # over the installation is still the binding's condition.
        standing = oauth_app_kinds.installation_standing(
            credential_store.get_account_meta(ref.owner_sub, mcp_name, ref.label), ref.installation_id,
        )
        if standing:
            raise AccountNeedsReconnect(standing)
    source_dir = oauth_account_store.get_token_dir(
        username, provider_id=provider_id,
    )
    return source_dir, ref.label, username
