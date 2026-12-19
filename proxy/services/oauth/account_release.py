"""A vendor account that goes for good: its token revoked at the vendor, its
token file deleted, its route at the event relay ended.

Three places end an account: the disconnect (``api/auth/oauth.py``), a
person's deletion (``release_user_accounts``) and a tool's removal
(``release_tool_accounts``). A binding cleared, an agent deleted or an
installation detached end no account: a service binding only lends a
person's account, which stays theirs.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from auth.oauth_providers import get_provider
from services.billing import relay_client
from services.mcp import mcp_registry
from services.oauth import mcp_authorization, oauth_account_store, oauth_engine
from storage import database as task_store
from storage.identity import credential_store, oauth_app_kinds
from storage.pg import run_db

logger = logging.getLogger("otodock.oauth")

# Never revoked: a personal access token is the person's own credential made
# outside OtoDock, an installation token belongs to the app.
_NOT_REVOKED_FLOWS = ("personal_access_token", oauth_app_kinds.INSTALLATION_FLOW)

#: How a revoke ended: the vendor took it, it was never sent by rule (a
#: personal access token, an installation token, no token, a login another
#: file here uses), or it was asked and the vendor did not confirm it.
REVOKED, NOT_SENT, UNCONFIRMED = "revoked", "not sent", "unconfirmed"

#: A removal's accounts are released this many at once (offboarding's
#: width): each may wait for its vendor's timeout.
RELEASE_WIDTH = 4

# The tools whose removal runs now (``removing``): a sign-in that lands
# meanwhile is not kept (``oauth_account_store.undo_if_removed``).
_removing: set[str] = set()


def _login_held_elsewhere(provider_id: str, own: Path | None, account_id: str) -> bool:
    """Whether another token file of the provider on this install carries the
    same login (a shared mailbox, a page admin's login, a person's second
    label): a vendor revoke ends the grant behind it, theirs too."""
    for path in oauth_account_store.other_account_files(provider_id, own):
        if str((oauth_account_store._read_oauth_token(path) or {}).get("account_id") or "") == account_id:
            return True
    return False


async def revoke_account(provider_id: str, token_data: dict, manifest: Any,
                         *, path: Path | None = None) -> bool:
    """Revoke the account's token at the vendor: the refresh token, else the
    access token (Slack without token rotation, Notion). A hosted account
    through the relay, which holds the client secret; one connected through
    the MCP server's own authorization server at that server, while its
    address is on the allowlist; else with the client that issued it. Never a personal access token or an installation
    token, and never a login another token file here still uses (``path`` is
    the file being released). Whether the vendor took it. Best effort: never
    raises."""
    return await _revoke(provider_id, token_data, manifest, path=path) == REVOKED


async def _revoke(provider_id: str, token_data: dict, manifest: Any, *, path: Path | None) -> str:
    """``revoke_account``'s work, with how it ended: ``REVOKED``,
    ``NOT_SENT`` or ``UNCONFIRMED``."""
    raw_extra = token_data.get("extra")
    extra: dict = raw_extra if isinstance(raw_extra, dict) else {}
    if extra.get("flow") in _NOT_REVOKED_FLOWS:
        return NOT_SENT
    token = str(token_data.get("refresh_token") or token_data.get("token")
                or token_data.get("access_token") or "")
    if not token:
        return NOT_SENT
    # A GitHub App user token's revoke ends that token alone (the relay's
    # unbind of the person is followed by the other accounts' re-list).
    account_id = str(token_data.get("account_id") or "")
    if account_id and extra.get("app_kind") != oauth_app_kinds.KIND_GITHUB_APP \
            and await asyncio.to_thread(_login_held_elsewhere, provider_id, path, account_id):
        logger.info("Revoke skipped for a %s account: another account here uses the same login", provider_id)
        return NOT_SENT
    try:
        if extra.get("via_relay"):
            await relay_client.oauth_revoke(provider_id=provider_id, token=token)
            return REVOKED
        if extra.get("flow") == oauth_account_store.MCP_AUTHORIZATION_FLOW:
            sent = await _revoke_registered_client(provider_id, token_data, token)
            return REVOKED if sent else UNCONFIRMED
        # The client that issued the token is in the file; the bundle's
        # active kind is the fallback for an older file (the admin may have
        # switched kinds since).
        oauth_block = (manifest.credentials.oauth or {}) if manifest is not None and manifest.credentials else {}
        app_cred = oauth_block.get("app_credential", "")
        creds = await asyncio.to_thread(credential_store.get_infra_credentials, app_cred) if app_cred else {}
        client_id, client_secret = oauth_engine._resolve_app_credentials(oauth_block, creds)
        taken = await get_provider(provider_id).revoke(
            token=token,
            client_id=str(token_data.get("client_id") or client_id),
            client_secret=str(token_data.get("client_secret") or client_secret),
        )
        return REVOKED if taken else UNCONFIRMED
    except Exception as e:  # noqa: BLE001  # the vendor revoke may fail, the local delete must still run
        logger.warning("Best-effort revoke failed for %s: %s", provider_id, e)
        return UNCONFIRMED


async def _revoke_registered_client(provider_id: str, token_data: dict, token: str) -> bool:
    """Revoke a token the MCP server's own authorization server issued to
    the client this install registered: at the endpoint the file names, on
    the issuer's origin, with the registration's secret when it has one.
    Skipped while the address its connect asked is off the allowlist
    (``bearer_allowlist.may_send``): the local copy still goes. Whether it
    was sent."""
    from storage.identity import bearer_allowlist, oauth_client_registrations as regs

    extra = token_data.get("extra") or {}
    if not await run_db(bearer_allowlist.may_send, provider_id, str(extra.get("resource") or "")):
        logger.info("Revoke skipped for a %s account: an admin has not allowed its address", provider_id)
        return False
    method = str(extra.get("token_endpoint_auth_method") or "none")
    secret = ""
    if method != "none":
        reg_id = int(extra.get("registration_id") or 0)
        row = await run_db(regs.get, reg_id)
        if row is not None and row.get("issuer") == str(extra.get("issuer") or ""):
            secret = await run_db(regs.client_secret, reg_id) or ""
    await mcp_authorization.revoke(
        str(extra.get("revocation_endpoint") or ""),
        issuer=str(extra.get("issuer") or ""), token=token,
        method=method, client_id=str(token_data.get("client_id") or ""),
        client_secret=secret,
    )
    return True


async def release_user_accounts(user_sub: str) -> set[str]:
    """Every vendor account of a person being deleted, before the rows go:
    revoked, its token file deleted (nothing else removes it, and the refresh
    worker would keep refreshing it), its relay route ended. A GitHub-App
    account's other holders of the same GitHub person re-list, as at a
    disconnect. The providers of the hosted GitHub-App accounts it held: the
    caller registers them with the relay once the rows are gone."""
    username = await asyncio.to_thread(task_store.get_username_by_sub, user_sub)
    if not username:
        return set()
    seen: set[tuple[str, str]] = set()
    hosted_app_providers: set[str] = set()
    for account in await asyncio.to_thread(credential_store.list_all_user_accounts, user_sub):
        mcp_name, label = str(account.get("mcp_name") or ""), str(account.get("account_label") or "")
        manifest = mcp_registry.get_manifest(mcp_name)
        provider_id = _provider_of(manifest)
        if not provider_id or not label or (provider_id, label) in seen:
            continue
        seen.add((provider_id, label))
        try:
            meta = account.get("meta") or {}
            ended = await _release_account(user_sub, username, provider_id, label, manifest, meta,
                                           leaving_user_sub=user_sub)
            if ended is not None and oauth_app_kinds.is_github_app_meta(meta) and meta.get("hosted"):
                hosted_app_providers.add(provider_id)
        except Exception:
            logger.exception("Releasing the %s account %r of a deleted user failed (continuing)", provider_id, label)
    return hosted_app_providers


@dataclass(frozen=True)
class Released:
    """What a tool's removal released: the sign-ins whose token files went,
    and how many of those the vendor did not confirm it ended."""
    signins: int = 0
    unconfirmed: int = 0


async def release_tool_accounts(manifest: Any) -> Released:
    """Every person's account of a tool being removed, before its rows go:
    ended at the vendor, its token file deleted, its relay route ended,
    unless another installed tool of the vendor names the same label for
    that person (the file is that tool's too). ``RELEASE_WIDTH`` at once,
    but the accounts that share one login go one after another: each sees
    the others' files until they are gone, so the last of them asks the
    vendor, once, and its answer counts for every one of them."""
    provider_id = _provider_of(manifest)
    if not provider_id:
        return Released()
    accounts = await run_db(credential_store.list_mcp_accounts, manifest.name)
    gate = asyncio.Semaphore(RELEASE_WIDTH)

    async def released(account: dict) -> tuple[str, str] | None:
        """The account's owner and their username, or None when it stays."""
        user_sub, label = str(account.get("user_sub") or ""), str(account.get("account_label") or "")
        if not label or await run_db(oauth_account_store.other_mcps_naming,
                                     user_sub, provider_id, manifest.name, label):
            return None
        username = await run_db(task_store.get_username_by_sub, user_sub)
        return (user_sub, username) if username else None

    async def login(account: dict) -> str:
        """The account's login at the vendor, read from its token file."""
        try:
            owner = await released(account)
            if owner is None:
                return ""
            token_dir = oauth_account_store.get_token_base_dir(provider_id, create=False) / owner[1]
            data = await asyncio.to_thread(oauth_account_store.read_account_token, token_dir,
                                           str(account.get("account_label") or ""))
            return str((data or {}).get("account_id") or "")
        except Exception:
            logger.exception("Reading a %s account of a removed tool failed (released alone)", provider_id)
            return ""

    async def one(account: dict) -> str | None:
        label = str(account.get("account_label") or "")
        try:
            owner = await released(account)
            if owner is None:
                return None
            async with gate:
                return await _release_account(owner[0], owner[1], provider_id, label, manifest,
                                              account.get("meta") or {}, leaving_mcp=manifest.name)
        except Exception:
            logger.exception("Releasing the %s account %r of a removed tool failed (continuing)",
                             provider_id, label)
            return None

    async def chain(same_login: list[dict]) -> list[str]:
        ended = [e for e in [await one(a) for a in same_login] if e is not None]
        return [ended[-1]] * len(ended) if ended else []

    chains: dict[str, list[dict]] = {}
    for i, (account, key) in enumerate(zip(accounts, await asyncio.gather(*(login(a) for a in accounts)),
                                           strict=True)):
        chains.setdefault(key or f"\0{i}", []).append(account)
    ended = [e for done in await asyncio.gather(*(chain(c) for c in chains.values())) for e in done]
    result = Released(signins=len(ended), unconfirmed=sum(e == UNCONFIRMED for e in ended))
    logger.info("Removing %s: %d sign-in(s) released, %d not confirmed by the vendor",
                manifest.name, result.signins, result.unconfirmed)
    return result


async def _release_account(user_sub: str, username: str, provider_id: str, label: str, manifest: Any,
                           meta: dict, *, leaving_user_sub: str = "", leaving_mcp: str = "") -> str | None:
    """One account's token file, under its label's lock: revoked at the
    vendor, deleted, its relay route ended, and a GitHub person's other
    holders re-listed. How the revoke ended, or None when no file was
    there."""
    from core.credentials import credential_locks
    from services.webhooks import relay_events

    token_dir = oauth_account_store.get_token_base_dir(provider_id, create=False) / username
    async with credential_locks.get_lock(user_sub, provider_id, label):
        token_data = await asyncio.to_thread(
            oauth_account_store.read_account_token, token_dir, label) if token_dir.is_dir() else None
        if not token_data:
            return None
        ended = await _revoke(provider_id, token_data, manifest,
                              path=oauth_account_store.account_token_path(token_dir, label))
        await asyncio.to_thread(oauth_account_store.delete_account_token, token_dir, label)
    await relay_events.unbind_account(provider_id, token_data, revoked=ended == REVOKED,
                                      leaving_user_sub=leaving_user_sub)
    if oauth_app_kinds.is_github_app_meta(meta) and meta.get("user_id"):
        await _relist_other_holders(provider_id, user_sub, int(meta["user_id"]), leaving_mcp=leaving_mcp)
    return ended


def _provider_of(manifest: Any) -> str:
    oauth_block = (manifest.credentials.oauth or {}) if manifest is not None and manifest.credentials else {}
    return str(oauth_block.get("provider_id") or "")


@contextlib.contextmanager
def removing(mcp_name: str) -> Iterator[None]:
    """Mark a tool as being removed for as long as its removal runs: a
    sign-in that lands meanwhile is not kept."""
    _removing.add(mcp_name)
    try:
        yield
    finally:
        _removing.discard(mcp_name)


def being_removed(mcp_name: str) -> bool:
    return mcp_name in _removing


async def _relist_other_holders(provider_id: str, user_sub: str, github_user_id: int,
                                *, leaving_mcp: str = "") -> None:
    """The relay unbinds a GitHub person for this whole install at the
    revoke: their accounts held by other people here re-list, except those
    of ``leaving_mcp``, a tool being removed whose accounts go too."""
    from services.oauth import github_apps
    names = [m.name for m in (mcp_registry.get_mcps_by_provider(provider_id) or []) if m.name != leaving_mcp]
    others = await asyncio.to_thread(credential_store.accounts_by_github_user, names, github_user_id)
    for a in others:
        if a["user_sub"] != user_sub:
            await asyncio.to_thread(github_apps.relist_at_relay, a["user_sub"], a["mcp_name"], a["account_label"])
