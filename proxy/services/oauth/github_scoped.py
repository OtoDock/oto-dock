"""The token GitHub narrows for an account of OtoDock's hosted GitHub App.

An agent's GitHub reach on such an account (a row of the agent's own set
bound as the account itself, or a person's own choice of it for an agent)
that names repositories of one owner where OtoDock's App is installed: the
relay asks GitHub for a user token narrowed to those repositories and to
the permissions ``github_reach.NARROWED_PERMISSIONS`` names, made from the
account's own user token (``relay_client.oauth_app_scoped_token``). Before
its file is written the new token reads with itself (``held``). Only a file
that records those answers lets the session's git and gh run with the
checks relaxed (``credential_resolver._resolve_oauth_mcp``). Any other
answer raises ``NotHeld``, and the session keeps today's checks on the
account's own token.

The file, ``sessions/<provider>-tokens/_app/s-<account>-<reach digest>.json``
beside the installation files, flow ``github_scoped``, holds no refresh
token. GitHub's ``expires_at`` bounds it. The refresh worker renews it while
a standing row uses it (``remint_file``), and every tick marks a file no
standing row uses dead and asks the relay to end a dead file's token at
GitHub until GitHub refuses it (``sweep``). It is handed out only while the
account it was made from serves (``serves``).

Synchronous: every function here reads the store and asks the relay or
GitHub, so a caller on the event loop runs it in a thread. On the loop
nothing is minted. A mint waits on the relay and on GitHub under the file's
lock, and a session's start begins no call after 20 seconds
(``ensure_held_token``).
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx

from auth import github_reach
from auth.github_reach import Reach
from auth.oauth_providers import github_app
from auth.oauth_providers.base import OAuthTokenError
from services.billing import relay_client
from services.mcp import mcp_registry
from services.oauth import github_apps, oauth_account_store
from services.oauth.credential_resolver import (
    SCOPED_CHANGED,
    SCOPED_NOT_HELD,
    SCOPED_RENEWING,
)
from storage import database as task_store
from storage.identity import credential_store, oauth_app_kinds as kinds

if TYPE_CHECKING:
    from collections.abc import Iterable

logger = logging.getLogger("otodock.github-scoped")

FLOW = oauth_account_store.GITHUB_SCOPED_FLOW
# The prefix of a narrowed file's stem: an installation file's is its id.
_STEM_PREFIX = "s-"
# GitHub's user tokens of an App start so; the relay hands out no other.
_USER_TOKEN_PREFIX = "ghu_"
# GitHub's listings read past this many repositories in all are no proof.
MAX_REPOSITORIES = 1000
# A relay that does not answer the narrowed-token routes, or does not serve
# them, is not asked again for this long.
_RELAY_SILENT_S = 60.0
# The relay's refusals of one account, never kept: any other answer says
# the relay does not serve the routes now.
_ACCOUNT_REFUSALS = frozenset({"invalid_grant", "scope_refused", relay_client.RATE_LIMITED})
# A session's start waits this long at most for its narrowed token, the wait
# for the file's lock included; each step of a GitHub read waits this long.
_BUILD_BUDGET_S = 20.0
_READ_TIMEOUT_S = 5.0
# The relay's refusal of a dead account token. At a renewal it can be the
# account's own refresh in the same tick, so the renewal tries again; a dead
# account is caught by its own file (``_base_problem``).
_BASE_DEAD = "invalid_grant"
# Not an answer of GitHub's: it was not reached.
_UNREACHED = "unreachable"
# A sweep asks the relay to end this many tokens at most.
_ENDS_PER_SWEEP = 10
# A list GitHub said no to (its read-back, or the relay's ``scope_refused``)
# is not minted again for this long, unless a change of the account's reach
# comes first (``end_unused``). The relay's limit for one person keeps a list
# a minute.
_UNHELD_S = 3600.0
_LIMITED_S = 60.0
_SCOPE_REFUSED = "scope_refused"
_DEAD_WHYS = frozenset({SCOPED_CHANGED, SCOPED_NOT_HELD})


class NotHeld(Exception):
    """GitHub does not hold this reach for this session: the caller keeps
    today's path, the account's own token and the whole reach. The message
    is the reason, for the admin's log; ``code`` is the relay's refusal or
    ``unreachable`` when that is what stopped it."""

    def __init__(self, reason: str, *, code: str = "") -> None:
        self.code = code
        super().__init__(reason)


class RenewalFailed(Exception):
    """A renewal that may work later (the relay's limit, no answer, GitHub
    not reached): the file serves to its ``expires_at``, the worker backs
    off and tries again."""


@dataclass(frozen=True)
class _Target:
    """What the relay is asked for one reach, all read from the store."""

    mcp_name: str
    provider_id: str
    installation_id: str
    account_id: int
    names: tuple[str, ...]
    permissions: dict[str, str]


# ---------------------------------------------------------------------------
# The relay's state and the locks
# ---------------------------------------------------------------------------

_silent_until = 0.0
_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()
# A narrowed file's path, by the moment its list may be asked for again.
_unheld: dict[str, float] = {}
# The installations whose permissions beyond the table were logged, with them.
_left_out_logged: set[tuple[str, tuple[str, ...]]] = set()


def _silence() -> None:
    global _silent_until
    _silent_until = time.monotonic() + _RELAY_SILENT_S


def relay_silent() -> bool:
    """Whether the relay was found not serving the routes within the minute."""
    return time.monotonic() < _silent_until


def _keep_unheld(path: Path, seconds: float) -> None:
    now = time.monotonic()
    with _locks_guard:
        for key in [k for k, until in _unheld.items() if until <= now]:
            del _unheld[key]
        _unheld[str(path)] = max(_unheld.get(str(path), 0.0), now + seconds)


def _kept_unheld(path: Path) -> bool:
    with _locks_guard:
        return _unheld.get(str(path), 0.0) > time.monotonic()


def _forget_unheld(provider_id: str, owner_sub: str, label: str) -> None:
    prefix = str(github_apps.app_token_dir(provider_id) / f"{_STEM_PREFIX}{_account_key(owner_sub, label)}-")
    with _locks_guard:
        for key in [k for k in _unheld if k.startswith(prefix)]:
            del _unheld[key]


def _lock_for(path: Path) -> threading.Lock:
    with _locks_guard:
        lock = _locks.get(str(path))
        if lock is None:
            lock = _locks[str(path)] = threading.Lock()
        return lock


def _on_loop() -> bool:
    return github_apps._on_loop()


def _left(deadline: float | None) -> float:
    return float("inf") if deadline is None else deadline - time.monotonic()


def _in_time(deadline: float | None) -> None:
    """``NotHeld`` once a session's start has waited its whole budget."""
    if _left(deadline) <= 0:
        raise NotHeld("the session's start waited its whole budget for GitHub and the relay", code=_UNREACHED)


# ---------------------------------------------------------------------------
# The file
# ---------------------------------------------------------------------------

def _account_key(owner_sub: str, label: str) -> str:
    return hashlib.sha256(f"{owner_sub}\x00{label}".encode()).hexdigest()[:12]


def scoped_file(provider_id: str, owner_sub: str, label: str, reach: Reach) -> Path:
    """The narrowed file of an account and a reach (who narrowed is no part
    of its name: two rows of one reach share it)."""
    stem = f"{_STEM_PREFIX}{_account_key(owner_sub, label)}-{reach.digest()}"
    return oauth_account_store.account_token_path(github_apps.app_token_dir(provider_id), stem)


def _account_files(provider_id: str, owner_sub: str, label: str) -> list[Path]:
    prefix = f"{_STEM_PREFIX}{_account_key(owner_sub, label)}-"
    return sorted(github_apps.app_token_dir(provider_id).glob(f"{prefix}*.json"))


def _read(path: Path) -> dict | None:
    return oauth_account_store.read_account_token(path.parent, path.stem)


def _extra(raw: dict | None) -> dict:
    extra = (raw or {}).get("extra")
    return extra if isinstance(extra, dict) else {}


def is_scoped(raw: dict | None) -> bool:
    return str(_extra(raw).get("flow") or "") == FLOW


def _ended(raw: dict | None) -> bool:
    return bool(_extra(raw).get("ended_at"))


def _remaining_s(raw: dict | None) -> float | None:
    expiry = oauth_account_store._parse_expiry(str((raw or {}).get("expires_at") or ""))
    return None if expiry is None else (expiry - datetime.now(timezone.utc)).total_seconds()


def file_reach(raw: dict | None) -> Reach | None:
    """The reach a narrowed file was made for (the list GitHub holds)."""
    return Reach.from_dict(_extra(raw).get("reach"))


def _base_raw(raw: dict | None) -> dict | None:
    """The token file of the account a narrowed file was made from, found by
    the username and the label the file records (no store read)."""
    extra = _extra(raw)
    username, label = str(extra.get("owner") or ""), str(extra.get("label") or "")
    provider_id = str((raw or {}).get("provider") or "")
    if not (username and label and provider_id):
        return None
    try:
        base = oauth_account_store.get_token_base_dir(provider_id, create=False) / username
        return oauth_account_store.read_account_token(base, label)
    except ValueError:
        return None


def _base_problem(raw: dict | None) -> str:
    """Why the account a narrowed file was made from no longer serves, or
    ``""``: its file is gone, needs a reconnect, is not the relay's, is
    another GitHub account's since, or holds this very token."""
    base = _base_raw(raw)
    if not base:
        return SCOPED_CHANGED
    dead = oauth_account_store.token_dead_reason(base)
    if dead:
        return dead
    if not _extra(base).get("via_relay"):
        return SCOPED_CHANGED
    if str(base.get("account_id") or "") != str(_extra(raw).get("base_account_id") or ""):
        return SCOPED_CHANGED
    own = oauth_account_store.get_canonical_access_token(base)
    if not own or own == oauth_account_store.get_canonical_access_token(raw or {}):
        return SCOPED_CHANGED
    return ""


def serves(raw: dict | None) -> bool:
    """Whether the account a narrowed file was made from still serves: its
    own token file is there and can serve a session. A disconnect, a
    person's removal or a dead account refuses the narrowed token at the
    next command."""
    return not _base_problem(raw)


def dead_reason(raw: dict | None) -> str:
    """Why a narrowed file cannot serve a session now, or ``""``
    (``credential_resolver.account_unusable_reason``): its account does not
    serve, it was marked dead (its list changed, or GitHub's answers did),
    or its life ended while the worker renews it."""
    problem = _base_problem(raw)
    if problem:
        return problem
    extra = _extra(raw)
    if extra.get("ended_at"):
        why = str(extra.get("ended_why") or "")
        return why if why in _DEAD_WHYS else SCOPED_CHANGED
    remaining = _remaining_s(raw)
    if remaining is None or remaining <= 0 or not isinstance(extra.get("held"), dict):
        return SCOPED_RENEWING
    return ""


def _end_locked(path: Path, raw: dict | None, why: str) -> bool:
    if not raw or not is_scoped(raw) or _ended(raw):
        return False
    extra = dict(_extra(raw))
    extra["ended_at"] = oauth_account_store.now_iso()
    extra["ended_why"] = why if why in _DEAD_WHYS else SCOPED_CHANGED
    try:
        oauth_account_store.write_token_payload(path, {**raw, "extra": extra})
    except OSError:
        logger.warning("github scoped: a narrowed token file was not marked ended", exc_info=True)
        return False
    logger.info("github scoped: a narrowed token file ends (%s): the worker ends its token at GitHub", why)
    return True


def end_file(path: Path, why: str = SCOPED_CHANGED) -> bool:
    """Mark a narrowed file dead: it keeps its value for the worker's end
    call and serves nobody. Under the file's lock, the one a mint takes.
    Whether it was marked now."""
    with _lock_for(path):
        return _end_locked(path, _read(path), why)


# ---------------------------------------------------------------------------
# The rows that use a file
# ---------------------------------------------------------------------------

def _row_stands(provider_id: str, owner_sub: str, label: str, digest: str) -> bool:
    """Whether a standing row of this account still has this reach: a
    person's own choice of the account for an agent, or a row of an agent's
    own set bound as the account itself whose lender still manages the
    agent (``credential_store.get_service_agent_binding``)."""
    for mcp_name in github_apps._mcp_names_of(provider_id):
        for row in credential_store.list_agent_account_bindings(owner_sub, mcp_name):
            if row["account_label"] != label:
                continue
            if github_reach.reach_of(row["repositories"], row["read_only"]).digest() == digest:
                return True
        for row in credential_store.list_service_agent_bindings_for_owner(owner_sub):
            if row["mcp_name"] != mcp_name or row["account_label"] != label or row["installation_id"]:
                continue
            live = credential_store.get_service_agent_binding(mcp_name, row["agent_name"], account_label=label)
            if live is None or live.installation_id or live.account_owner_sub != owner_sub:
                continue
            if github_reach.reach_of(live.repositories, live.read_only).digest() == digest:
                return True
    return False


def _file_stands(provider_id: str, raw: dict | None) -> bool:
    """A file whose facts read and whose reach a standing row still has."""
    extra = _extra(raw)
    reach = file_reach(raw)
    owner_sub, label = str(extra.get("owner_sub") or ""), str(extra.get("label") or "")
    if reach is None or not reach.repositories or not owner_sub or not label:
        return False
    return _row_stands(provider_id, owner_sub, label, reach.digest())


def end_unused(mcp_name: str, owner_sub: str, label: str) -> int:
    """After a row's reach changed: every narrowed file of this account that
    no standing row uses any more is marked dead (``end_file``), so the
    sessions on it read why at their next command. How many were marked."""
    manifest = mcp_registry.get_manifest(mcp_name)
    oauth = getattr(getattr(manifest, "credentials", None), "oauth", None)
    provider_id = str(oauth.get("provider_id") or "") if isinstance(oauth, dict) else ""
    if not provider_id:
        return 0
    _forget_unheld(provider_id, owner_sub, label)
    marked = 0
    for path in _account_files(provider_id, owner_sub, label):
        with _lock_for(path):
            raw = _read(path)
            if raw is None or _ended(raw) or _file_stands(provider_id, raw):
                continue
            marked += _end_locked(path, raw, SCOPED_CHANGED)
    return marked


async def mark_unused(mcp_name: str, owner_sub: str, label: str) -> None:
    """``end_unused`` off the loop, after a row's reach changed or a row was
    removed: never raises, since the worker's sweep marks at its next tick
    what this missed."""
    try:
        await asyncio.to_thread(end_unused, mcp_name, owner_sub, label)
    except Exception:  # noqa: BLE001  # the sweep marks them at its next tick; the caller's work goes on
        logger.warning("github scoped: the narrowed tokens of %s/%s were not marked ended", mcp_name, label,
                       exc_info=True)


async def mark_left(mcp_name: str, accounts: Iterable[tuple[str, str]]) -> None:
    """``mark_unused`` for each ``(owner_sub, label)`` that left a set."""
    for owner_sub, label in sorted(accounts):
        await mark_unused(mcp_name, owner_sub, label)


# ---------------------------------------------------------------------------
# What the relay is asked
# ---------------------------------------------------------------------------

def _target(mcp_name: str, owner_sub: str, label: str, reach: Reach) -> _Target:
    """The installation, the names and the permissions a reach is narrowed
    to, from the account's meta. ``NotHeld`` for everything GitHub cannot
    narrow: no list, two owners, an account that is not of OtoDock's App,
    no installation there, no permissions recorded or none the table names."""
    if not reach.repositories:
        raise NotHeld("the reach names no repositories")
    owners = {name.partition("/")[0] for name in reach.repositories}
    if len(owners) != 1:
        raise NotHeld("the list names repositories of two owners")
    meta = credential_store.get_account_meta(owner_sub, mcp_name, label)
    if not kinds.is_hosted_app_meta(meta):
        raise NotHeld("the account is not one of OtoDock's GitHub App")
    if not github_apps.hosted(mcp_name):
        raise NotHeld("the tool does not sign in through OtoDock's relay")
    owner = next(iter(owners))
    rows = [r for r in kinds.installations_of(meta) if str(r.get("account") or "").lower() == owner]
    if len(rows) != 1:
        raise NotHeld("OtoDock's GitHub App is not installed on the list's owner")
    row = rows[0]
    installation_id = str(row.get("id") or "")
    try:
        account_id = int(row.get("account_id") or 0)
    except (TypeError, ValueError):
        account_id = 0
    if not installation_id.isdigit() or account_id <= 0 or row.get("suspended_at"):
        raise NotHeld("the installation on the list's owner is not known or is suspended")
    granted = row.get("permissions") if isinstance(row.get("permissions"), dict) else {}
    if not granted:
        raise NotHeld("the installation has no permissions recorded")
    left_out = tuple(sorted(str(k) for k in granted if str(k) not in github_reach.NARROWED_PERMISSIONS))
    if left_out and (installation_id, left_out) not in _left_out_logged:
        _left_out_logged.add((installation_id, left_out))
        logger.info("github scoped: permissions no narrowed token asks for: %s", ", ".join(left_out))
    permissions = github_reach.narrowed_permissions(granted, read_only=reach.read_only)
    if not permissions:
        raise NotHeld("no permission of the installation is one a narrowed token may carry")
    provider_id = str(github_apps.oauth_block_of(mcp_name).get("provider_id") or github_app.PROVIDER_ID)
    return _Target(mcp_name=mcp_name, provider_id=provider_id, installation_id=installation_id,
                   account_id=account_id, names=tuple(github_reach.repository_names(reach, owner)),
                   permissions=permissions)


def _relay_failed(exc: Exception) -> NotHeld:
    """A relay call that did not give its answer, as ``NotHeld``: a refusal
    of one account is not kept, any other answer silences the relay for a
    minute."""
    if isinstance(exc, relay_client.RelayError):
        if exc.code not in _ACCOUNT_REFUSALS:
            _silenced(exc.code)
        return NotHeld(f"the relay refused ({exc.code})", code=exc.code)
    if isinstance(exc, relay_client.RelayNotConfigured):
        return NotHeld("the relay is not available on this install", code=_UNREACHED)
    _silenced(type(exc).__name__)
    return NotHeld(f"the relay did not answer ({type(exc).__name__})", code=_UNREACHED)


def _silenced(why: str) -> None:
    _silence()
    logger.info("github scoped: the relay does not serve the narrowed-token routes now (%s): "
                "OtoDock checks the lists for a minute", why)


def _mint(target: _Target, own_token: str) -> tuple[str, str]:
    """A narrowed token and GitHub's ``expires_at`` for it, from the account's
    own token. ``NotHeld`` when the relay gives none."""
    if relay_silent():
        raise NotHeld("the relay did not serve the route within the minute", code=_UNREACHED)
    try:
        got = relay_client.oauth_app_scoped_token(
            provider_id=target.provider_id, access_token=own_token, target_id=target.account_id,
            repositories=list(target.names), permissions=dict(target.permissions))
    except (relay_client.RelayError, relay_client.RelayNotConfigured, httpx.HTTPError, OSError,
            ValueError) as exc:
        raise _relay_failed(exc) from exc
    token, expires_at = got["access_token"], got["expires_at"]
    if token == own_token:
        raise NotHeld("the relay handed back the account's own token", code=_UNREACHED)
    if not token.startswith(_USER_TOKEN_PREFIX) or oauth_account_store._parse_expiry(expires_at) is None:
        _end_token(target.provider_id, token)
        raise NotHeld("the relay's answer is not a narrowed user token", code=_UNREACHED)
    return token, expires_at


def _end_token(provider_id: str, token: str) -> bool:
    """Ask the relay to end one narrowed token at GitHub: whether GitHub then
    refuses it. Never raises."""
    if relay_silent():
        return False
    try:
        return relay_client.oauth_app_scoped_end(provider_id=provider_id, access_token=token)
    except (relay_client.RelayError, relay_client.RelayNotConfigured, httpx.HTTPError, OSError,
            ValueError) as exc:
        why = _relay_failed(exc)
        logger.info("github scoped: the relay did not end a narrowed token (%s)", why)
        return False


# ---------------------------------------------------------------------------
# The one check: GitHub holds the list
# ---------------------------------------------------------------------------

def held(
    token: str, *, own_token: str, installation_id: str, account_id: int, reach: Reach,
    permissions: dict[str, str], deadline: float | None = None,
) -> dict:
    """GitHub's own answers for a narrowed token, read with that token: the
    record its file keeps, or ``NotHeld``. GitHub's listing shows the whole
    installation and every installation of the person, not the token's
    list, so the token reads every installation it names, each one's
    repositories, and one GraphQL lookup per repository. It holds when:

    - the permissions asked were not empty and the token is not the
      account's own;
    - every listing is complete (its names number GitHub's count), 1,000
      repositories at most in all;
    - the installation asked for is named, on the account asked for;
    - every repository of the reach is in that installation's listing and
      is found;
    - every other listed repository that GitHub does not mark public, in
      that installation and in every other one, comes back refused
      (``FORBIDDEN`` or ``NOT_FOUND``). A public one reads as for any
      account and is not counted.

    GitHub not reached, or its limit, raises ``NotHeld`` with ``code``
    ``unreachable``; GitHub's "no" raises it with no code."""
    if not permissions:
        raise NotHeld("no permissions were asked")
    if not token or token == own_token:
        raise NotHeld("the token is the account's own")
    try:
        return _held(token, installation_id=installation_id, account_id=account_id, reach=reach,
                     deadline=deadline)
    except OAuthTokenError as exc:
        # GitHub's "not now" is no answer; any other code of the read-back is
        # its "no", never the relay's (a 401 here is the new token's).
        unreached = exc.code in ("unreachable", github_app.RATE_LIMITED) or (exc.status or 0) >= 500
        raise NotHeld(f"GitHub did not answer as expected ({exc.code})",
                      code=_UNREACHED if unreached else "") from exc


def _held(token: str, *, installation_id: str, account_id: int, reach: Reach, deadline: float | None) -> dict:
    _in_time(deadline)
    installations, complete = github_app.token_installations(token, timeout=_READ_TIMEOUT_S)
    if not complete:
        raise NotHeld("GitHub's listing of the token's installations is not complete")
    ids = [str(i.get("id") or "") for i in installations]
    target = [i for i in installations if str(i.get("id") or "") == installation_id]
    target_account = target[0].get("account") if len(target) == 1 else None
    if not isinstance(target_account, dict) or target_account.get("id") != account_id:
        raise NotHeld("GitHub does not name the installation asked for on its account")
    left = MAX_REPOSITORIES
    in_target: set[str] = set()
    others: list[str] = []
    for inst in installations:
        if left <= 0:
            raise NotHeld(f"the installations hold more than {MAX_REPOSITORIES} repositories")
        _in_time(deadline)
        listing = github_app.list_installation_repositories(token, int(inst.get("id") or 0), limit=left,
                                                            timeout=_READ_TIMEOUT_S)
        if not listing.complete or len(listing.names) > left:
            raise NotHeld("a listing of GitHub is not complete within the bound")
        left -= len(listing.names)
        mine = str(inst.get("id") or "") == installation_id
        for name in listing.names:
            norm = github_reach.normalize(name)
            if mine:
                in_target.add(norm)
            if norm not in reach.repositories and name not in listing.public:
                others.append(name)
    if not reach.repositories <= in_target:
        raise NotHeld("a repository of the reach is not in the installation's listing")
    wanted = sorted(reach.repositories)
    names = [*wanted, *others]
    answers: dict[str, str] = {}
    for start in range(0, len(names), github_app.GRAPHQL_BATCH):
        _in_time(deadline)
        answers.update(github_app.read_repositories(token, names[start:start + github_app.GRAPHQL_BATCH],
                                                    timeout=_READ_TIMEOUT_S))
    if any(answers.get(name) != github_app.FOUND for name in wanted):
        raise NotHeld("a repository of the reach does not read")
    if any(answers.get(name) != github_app.REFUSED for name in others):
        raise NotHeld("GitHub does not refuse another private repository")
    return {"installations": sorted(ids), "found": wanted, "refused": len(others),
            "at": oauth_account_store.now_iso()}


# ---------------------------------------------------------------------------
# The mint
# ---------------------------------------------------------------------------

def _facts_match(raw: dict | None, target: _Target) -> bool:
    extra = _extra(raw)
    return (is_scoped(raw) and not _ended(raw) and isinstance(extra.get("held"), dict)
            and str(extra.get("installation_id") or "") == target.installation_id
            and extra.get("permissions") == target.permissions and serves(raw))


def _live(raw: dict | None, target: _Target, min_remaining_s: float) -> bool:
    remaining = _remaining_s(raw)
    return _facts_match(raw, target) and remaining is not None and remaining > min_remaining_s


def _payload(target: _Target, *, token: str, expires_at: str, extra: dict) -> dict:
    remaining = _remaining_s({"expires_at": expires_at}) or 0
    payload = oauth_account_store.render_generic_oauth_v1_token(
        provider_id=target.provider_id, account_id=str(extra.get("base_account_id") or ""),
        access_token=token, refresh_token="", expires_in=max(1, int(remaining)), scopes=[],
        client_id="", client_secret="", token_url="", extra=extra)
    payload["expires_at"] = expires_at
    return payload


def _extra_of(target: _Target, owner_sub: str, label: str, reach: Reach, *, username: str,
              base: dict, record: dict | None, expires_at: str) -> dict:
    extra: dict[str, Any] = {
        "flow": FLOW, "mcp_name": target.mcp_name,
        "reach": github_reach.reach_of(reach.repositories, reach.read_only).to_dict(),
        "installation_id": target.installation_id, "account_id": target.account_id,
        "owner_sub": owner_sub, "owner": username, "label": label,
        "base_account_id": str(base.get("account_id") or ""),
        "permissions": dict(target.permissions), "expires_at": expires_at,
    }
    if record is not None:
        extra["held"] = record
    return extra


def _base_of(owner_sub: str, mcp_name: str, label: str, provider_id: str) -> tuple[str, dict]:
    """The account's username and its own token file, which must be the
    relay's and able to serve."""
    username = task_store.get_username_by_sub(owner_sub) or ""
    base = None
    if username:
        try:
            base = oauth_account_store.read_account_token(
                oauth_account_store.get_token_base_dir(provider_id, create=False) / username, label)
        except ValueError:
            base = None
    if not base or oauth_account_store.token_dead_reason(base) or not _extra(base).get("via_relay"):
        raise NotHeld("the account's own token was not issued by the relay or cannot serve")
    if not str(base.get("account_id") or ""):
        # With no account on record a label that became another GitHub account cannot be told.
        raise NotHeld("the account's own token names no GitHub account")
    if not oauth_account_store.get_canonical_access_token(base).startswith(_USER_TOKEN_PREFIX):
        raise NotHeld("the account's own token is no user token of the App")
    return username, base


def _settle_unheld(path: Path, target: _Target, extra: dict, token: str, expires_at: str, *,
                   end_now: bool = True) -> None:
    """A narrowed token GitHub did not answer for as it must is ended at
    once. One the relay could not end is kept as a dead file the worker
    ends, unless the path holds a file that still serves, which stays as it
    is. A dead file there had its own token ended first (``_make_locked``).
    Past a start's budget the token goes to the dead file without a call."""
    if end_now and _end_token(target.provider_id, token):
        return
    prior = _read(path)
    remaining = _remaining_s(prior)
    if prior is not None and not _ended(prior) and (remaining is None or remaining > 0):
        logger.warning("github scoped: a narrowed token the relay did not end is not kept "
                       "(it ends by itself at GitHub)")
        return
    dead = {**extra, "ended_at": oauth_account_store.now_iso(), "ended_why": SCOPED_NOT_HELD}
    with contextlib.suppress(OSError):
        oauth_account_store.write_token_payload(path, _payload(target, token=token, expires_at=expires_at,
                                                               extra=dead))


def _make_locked(path: Path, target: _Target, owner_sub: str, label: str, reach: Reach,
                 username: str, base: dict, *, deadline: float | None = None) -> dict:
    """Under the file's lock: an earlier file's token is ended first when
    the file is dead or its facts changed (never the account's own token),
    then the mint, GitHub's own answers, and the write. Returns the written
    payload. ``NotHeld`` writes no file that serves. ``deadline``: a
    session's start, read before each call of the relay and of GitHub."""
    own = oauth_account_store.get_canonical_access_token(base)
    prior = _read(path)
    if (prior is not None and not _ended(prior) and (_remaining_s(prior) or 0) > 0
            and not _facts_match(prior, target)):
        # Its account, its installation or its permissions changed.
        _end_locked(path, prior, SCOPED_CHANGED)
        prior = _read(path)
    if prior is not None and _ended(prior):
        old = oauth_account_store.get_canonical_access_token(prior)
        if old and old != own and (_remaining_s(prior) or 0) > 0:
            _in_time(deadline)
            if not _end_token(target.provider_id, old):
                raise NotHeld("the token of this list's earlier file is not ended at GitHub yet")
    _in_time(deadline)
    try:
        token, expires_at = _mint(target, own)
    except NotHeld as exc:
        if exc.code == _SCOPE_REFUSED:
            _keep_unheld(path, _UNHELD_S)
        elif exc.code == relay_client.RATE_LIMITED:
            _keep_unheld(path, _LIMITED_S)
        if exc.code in _ACCOUNT_REFUSALS:
            logger.info("github scoped: the relay made no narrowed token for %s/%s (%s)",
                        target.mcp_name, label, exc.code)
        raise
    extra = _extra_of(target, owner_sub, label, reach, username=username, base=base, record=None,
                      expires_at=expires_at)
    try:
        record = held(token, own_token=own, installation_id=target.installation_id,
                      account_id=target.account_id, reach=reach, permissions=target.permissions,
                      deadline=deadline)
        payload = _payload(target, token=token, expires_at=expires_at, extra={**extra, "held": record})
        oauth_account_store.write_token_payload(path, payload)
    except NotHeld as exc:
        _settle_unheld(path, target, extra, token, expires_at, end_now=_left(deadline) > 0)
        if not exc.code:
            _keep_unheld(path, _UNHELD_S)
        logger.info("github scoped: GitHub does not hold the list of %s/%s (%s)", target.mcp_name, label, exc)
        raise
    except Exception as exc:  # a token made is ended whatever stopped its file
        logger.warning("github scoped: the narrowed token of %s/%s was not kept", target.mcp_name, label,
                       exc_info=True)
        _settle_unheld(path, target, extra, token, expires_at, end_now=_left(deadline) > 0)
        raise NotHeld(f"the narrowed token's file was not made ({type(exc).__name__})",
                      code=_UNREACHED) from exc
    logger.info("github scoped: GitHub holds the list of %s/%s (%d repositories, %d refused beside it)",
                target.mcp_name, label, len(target.names), record["refused"])
    return payload


def ensure_held_token(
    mcp_name: str, owner_sub: str, label: str, reach: Reach, *,
    min_remaining_s: float = 300, may_mint: bool = False,
) -> Path:
    """The narrowed file a session's git and gh run on, minted when it must
    be: a live file of this account and reach whose facts still hold serves
    as it is. Only a session's build mints (``may_mint``), never on the event
    loop, under the file's lock, after a standing row of this account and
    reach is read again, with the account's current token, within a budget
    of 20 seconds that the wait for the file's lock is part of. A list GitHub
    said no to is not asked for again for an hour (a minute after the relay's
    limit), unless the account's reach changes first. Anything else raises
    ``NotHeld`` with its reason, and a mint that fails keeps a file that
    still serves."""
    target = _target(mcp_name, owner_sub, label, reach)
    path = scoped_file(target.provider_id, owner_sub, label, reach)
    raw = _read(path)
    if _live(raw, target, min_remaining_s):
        return path
    if _on_loop() or not may_mint:
        if _live(raw, target, 0):
            return path
        raise NotHeld("no narrowed token is ready and this caller does not mint")
    deadline = time.monotonic() + _BUILD_BUDGET_S
    username, base = _base_of(owner_sub, mcp_name, label, target.provider_id)
    lock = _lock_for(path)
    if not lock.acquire(timeout=max(0.0, _left(deadline))):
        # Another start of this list mints it: a file it made in time serves.
        if _live(_read(path), target, 0):
            return path
        raise NotHeld("another start of this list held its file for the whole budget", code=_UNREACHED)
    try:
        raw = _read(path)
        if _live(raw, target, min_remaining_s):
            return path
        if not _row_stands(target.provider_id, owner_sub, label, reach.digest()):
            raise NotHeld("no standing row of this account has this reach")
        if _kept_unheld(path):
            if _live(raw, target, 0):
                return path
            raise NotHeld("GitHub did not hold this list a short while ago")
        try:
            _make_locked(path, target, owner_sub, label, reach, username, base, deadline=deadline)
        except NotHeld:
            if _live(raw, target, 0) and _live(_read(path), target, 0):
                return path
            raise
        if not _row_stands(target.provider_id, owner_sub, label, reach.digest()):
            _end_locked(path, _read(path), SCOPED_CHANGED)
            raise NotHeld("the row's reach changed while its token was made")
    finally:
        lock.release()
    return path


# ---------------------------------------------------------------------------
# The worker: renewal and the end of dead files
# ---------------------------------------------------------------------------

def remint_file(path: Path, raw: dict, *, provider_id: str, min_remaining_s: float) -> bool:
    """The refresh worker's arm for a narrowed file, the installation arm's
    twin: a file no standing row uses, whose facts fail to read or whose
    account no longer serves ends (``SCOPED_CHANGED``); GitHub's answers no
    longer holding the list end it (``SCOPED_NOT_HELD``); a limit, a silence
    or a token the account's own refresh just replaced raises
    ``RenewalFailed`` and the file serves to its ``expires_at``. Whether a fresh token was written. Asks with the
    account's current token, never the one the file was made from."""
    with _lock_for(path):
        raw = _read(path) or {}
        if not is_scoped(raw) or _ended(raw):
            return False
        remaining = _remaining_s(raw)
        if remaining is not None and remaining > min_remaining_s:
            return False
        extra = _extra(raw)
        reach = file_reach(raw)
        mcp_name = str(extra.get("mcp_name") or "")
        owner_sub, label = str(extra.get("owner_sub") or ""), str(extra.get("label") or "")
        if reach is None or not mcp_name or not _file_stands(provider_id, raw) or _base_problem(raw):
            _end_locked(path, raw, SCOPED_CHANGED)
            return False
        try:
            target = _target(mcp_name, owner_sub, label, reach)
            username, base = _base_of(owner_sub, mcp_name, label, provider_id)
        except NotHeld as exc:
            logger.info("github scoped: a narrowed token is not renewed (%s)", exc)
            _end_locked(path, raw, SCOPED_NOT_HELD)
            return False
        try:
            _make_locked(path, target, owner_sub, label, reach, username, base)
        except NotHeld as exc:
            if exc.code in (relay_client.RATE_LIMITED, _UNREACHED, _BASE_DEAD) or relay_silent():
                raise RenewalFailed(str(exc)) from exc
            logger.info("github scoped: a narrowed token is not renewed (%s)", exc)
            _end_locked(path, _read(path), SCOPED_NOT_HELD)
            return False
    return True


def _sweep_one(path: Path, provider_id: str, ends: list[int]) -> None:
    with _lock_for(path):
        raw = _read(path)
        if raw is None or not is_scoped(raw):
            return
        if not _ended(raw):
            if _file_stands(provider_id, raw) and not _base_problem(raw):
                return
            _end_locked(path, raw, SCOPED_CHANGED)
            raw = _read(path)
            if raw is None:
                return
    token = oauth_account_store.get_canonical_access_token(raw)
    remaining = _remaining_s(raw)
    gone = not token or remaining is None or remaining <= 0
    if not gone:
        base = _base_raw(raw)
        if base and oauth_account_store.get_canonical_access_token(base) == token:
            # Never the account's own token at the end route: that would sign
            # the person out of OtoDock's App.
            gone = True
        elif ends[0] > 0 and not relay_silent():
            ends[0] -= 1
            gone = _end_token(provider_id, token)
    if not gone:
        return
    with _lock_for(path):
        now = _read(path)
        if now is not None and _ended(now) and oauth_account_store.get_canonical_access_token(now) == token:
            path.unlink(missing_ok=True)
            logger.info("github scoped: a dead narrowed token file is gone (GitHub refuses its token "
                        "or its life ended)")


def sweep(paths: list[tuple[Path, str]]) -> None:
    """Every tick of the refresh worker, over the narrowed files it found
    (``(path, provider_id)``): a file no standing row uses, or whose account
    no longer serves, is marked dead; a dead file's token is ended at GitHub
    through the relay, and the file goes once GitHub refuses the token or
    its life ended. A few end calls a tick; never while the relay is silent."""
    ends = [_ENDS_PER_SWEEP]
    for path, provider_id in paths:
        try:
            _sweep_one(path, provider_id, ends)
        except Exception:  # noqa: BLE001  # one file's fault never stops the others' ends
            logger.warning("github scoped: a narrowed token file was not swept", exc_info=True)
