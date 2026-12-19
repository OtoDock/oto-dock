"""GitHub App: the app's own half of the ``github`` provider.

The person's half (the consent page, the user token, its refresh) is the
manifest-built generic provider. This module is what the APP does with its
private key: the app JWT, installation access tokens, the installations a
person can reach and what they may do with each, and the confirmations the
app webhook's lifecycle events need. Synchronous over ``httpx.Client``: a
caller on the event loop runs it in a thread.

The three token kinds (docs.github.com, "Authenticating with a GitHub App"):
the app JWT (RS256, ten minutes at most, the issuer is the client id or the
app id), an installation access token (``POST
/app/installations/{id}/access_tokens``, about one hour, narrowed by the
installation's repositories and permissions), a user access token (the web
flow, eight hours with a six-month refresh token).
"""

from __future__ import annotations

import hashlib
import logging
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

import httpx
import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from auth.oauth_providers.base import INVALID_GRANT, OAuthTokenError, TokenSet
from storage.identity import oauth_app_kinds as kinds

logger = logging.getLogger("otodock.oauth-providers.github-app")

PROVIDER_ID = "github"
API_BASE = "https://api.github.com"
_API_HEADERS = {
    "Accept": "application/vnd.github+json",
    "X-GitHub-Api-Version": "2022-11-28",
}
_TIMEOUT_S = 15.0
# The JWT: issued a minute in the past against clock drift (GitHub's own
# advice), good for nine minutes, renewed a minute before its end.
_JWT_BACKDATE_S = 60
_JWT_LIFE_S = 540
_JWT_RENEW_BEFORE_S = 60
_PAGE = 100
_MAX_INSTALLATION_PAGES = 5
_MAX_REPOSITORY_PAGES = 2
# One GraphQL query asks for this many repositories at most, one alias each.
GRAPHQL_BATCH = 100
# What a GraphQL lookup of one repository answered: found, refused by
# GitHub (``FORBIDDEN`` or ``NOT_FOUND`` at its alias), or anything else.
FOUND = "found"
REFUSED = "refused"
UNREAD = "unread"
_GRAPHQL_REFUSALS = frozenset({"FORBIDDEN", "NOT_FOUND"})
# GitHub's "not now" to a user token: a limit, by REST or by GraphQL.
RATE_LIMITED = "rate_limited"
_GRAPHQL_LIMIT = "RATE_LIMITED"

# The bundle keys the slug and the name are written under after a save.
APP_SLUG_KEY = "GITHUB_APP_SLUG"
APP_NAME_KEY = "GITHUB_APP_NAME"
# GitHub's organization membership vocabulary: the role that owns the
# organization and the state of a membership in force.
_ORG_OWNER_ROLE = "admin"
_MEMBERSHIP_ACTIVE = "active"

_PEM_RE = re.compile(
    r"-----BEGIN (?P<label>[A-Z ]+)-----(?P<body>.*?)-----END (?P=label)-----", re.S,
)


@dataclass
class GitHubApp:
    """An admin's GitHub App as the bundle holds it."""

    app_id: str = ""
    client_id: str = ""
    client_secret: str = ""
    private_key_pem: str = ""
    webhook_secret: str = ""
    slug: str = ""
    name: str = ""

    @property
    def issuer(self) -> str:
        return self.client_id or self.app_id


@dataclass
class RepositoryListing:
    """One installation's repositories as GitHub lists them for a user
    token: their full names, the ones GitHub marks public (a repository
    whose ``private`` is not ``false`` is not among them), GitHub's
    ``total_count`` (None when it did not say), its
    ``repository_selection``, and whether the listing stopped at its
    bound."""

    names: list[str] = field(default_factory=list)
    public: frozenset[str] = frozenset()
    total_count: int | None = None
    selection: str = ""
    truncated: bool = False

    @property
    def complete(self) -> bool:
        """Every repository GitHub counts is listed."""
        return not self.truncated and self.total_count == len(self.names)


@dataclass
class UserInstallations:
    """What ``GET /user/installations`` says for one person: who they are
    on GitHub and the installations of this app they can reach."""

    login: str = ""
    user_id: int = 0
    installations: list[dict[str, Any]] = field(default_factory=list)


# ---------------------------------------------------------------------------
# The bundle
# ---------------------------------------------------------------------------

def app_from_bundle(creds: dict[str, str], fields: list[dict[str, Any]]) -> GitHubApp:
    """The app the admin's bundle holds, read through the GitHub-App kind's
    declared fields only (the OAuth-App kind's keys share the bundle)."""
    app = GitHubApp(slug=str(creds.get(APP_SLUG_KEY) or ""), name=str(creds.get(APP_NAME_KEY) or ""))
    for f in fields:
        key = str(f.get("key") or "")
        attr = kinds.app_field_role(key)
        if attr and key in creds:
            value = str(creds.get(key) or "")
            setattr(app, attr, value if attr == kinds.FIELD_PRIVATE_KEY else value.strip())
    return app


def normalize_pem(text: str) -> str:
    """The private key as a well-formed PEM: a key pasted into a single-line
    input loses its newlines, so the header, the base64 body and the footer
    are found by regex and the body re-wrapped at 64 columns. The result must
    be an RSA key (PKCS#1 or PKCS#8), else ``ValueError``."""
    m = _PEM_RE.search(text or "")
    if m is None:
        raise ValueError("not an RSA private key in PEM form")
    label = m.group("label").strip()
    body = re.sub(r"\s+", "", m.group("body"))
    lines = [body[i:i + 64] for i in range(0, len(body), 64)]
    pem = f"-----BEGIN {label}-----\n" + "\n".join(lines) + f"\n-----END {label}-----\n"
    try:
        key = serialization.load_pem_private_key(pem.encode("ascii"), password=None)
    except (ValueError, TypeError, UnicodeEncodeError) as exc:
        raise ValueError("not an RSA private key in PEM form") from exc
    if not isinstance(key, rsa.RSAPrivateKey):
        raise ValueError("not an RSA private key in PEM form")
    return pem


# ---------------------------------------------------------------------------
# The app JWT
# ---------------------------------------------------------------------------

_jwt_lock = threading.Lock()
_jwt_cache: dict[tuple[str, str, str], tuple[str, float]] = {}


def _key_fingerprint(pem: str) -> str:
    return hashlib.sha256(pem.encode("utf-8")).hexdigest()


def app_jwt(app: GitHubApp) -> str:
    """The app's JWT, cached per app, issuer and key until a minute before
    its end."""
    cache_key = (app.app_id, app.issuer, _key_fingerprint(app.private_key_pem))
    now = time.time()
    with _jwt_lock:
        hit = _jwt_cache.get(cache_key)
        if hit is not None and hit[1] - _JWT_RENEW_BEFORE_S > now:
            return hit[0]
    expires = int(now) + _JWT_LIFE_S
    claims = {"iat": int(now) - _JWT_BACKDATE_S, "exp": expires, "iss": app.issuer}
    try:
        token = jwt.encode(claims, app.private_key_pem, algorithm="RS256")
    except (ValueError, TypeError, jwt.exceptions.PyJWTError) as exc:
        raise ValueError("not an RSA private key in PEM form") from exc
    with _jwt_lock:
        _jwt_cache[cache_key] = (token, float(expires))
    return token


def forget_jwts() -> None:
    """Drop every cached JWT (an admin saved new credentials)."""
    with _jwt_lock:
        _jwt_cache.clear()


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------

def _client() -> httpx.Client:
    """The client every call here uses (tests replace it)."""
    return httpx.Client(timeout=_TIMEOUT_S, headers=_API_HEADERS)


def _request(action: str, method: str, path: str, *, token: str, **kw: Any) -> httpx.Response:
    try:
        with _client() as client:
            return client.request(
                method, f"{API_BASE}{path}", headers={"Authorization": f"Bearer {token}"}, **kw,
            )
    except (httpx.HTTPError, httpx.InvalidURL) as exc:
        raise OAuthTokenError(PROVIDER_ID, action, "unreachable", str(exc)) from exc


def _json(resp: httpx.Response) -> Any:
    try:
        return resp.json()
    except ValueError:
        return None


def _message(resp: httpx.Response) -> str:
    payload = _json(resp)
    return str(payload.get("message") or "") if isinstance(payload, dict) else ""


def _refused(action: str, resp: httpx.Response) -> OAuthTokenError:
    """The error of an answer that is not the one expected."""
    message = _message(resp)
    if resp.status_code == 401:
        code = kinds.APP_KEY_REJECTED
    elif resp.status_code == 404:
        code = kinds.INSTALLATION_GONE
    elif resp.status_code == 403 and "suspend" in message.lower():
        code = kinds.INSTALLATION_SUSPENDED
    else:
        code = f"http_{resp.status_code}"
    return OAuthTokenError(PROVIDER_ID, action, code, message, resp.status_code)


# ---------------------------------------------------------------------------
# As the app (the JWT)
# ---------------------------------------------------------------------------

def get_app(app: GitHubApp) -> dict[str, Any]:
    """``GET /app``: the app the key signs for."""
    resp = _request("app", "GET", "/app", token=app_jwt(app))
    payload = _json(resp)
    if resp.status_code != 200 or not isinstance(payload, dict):
        raise _refused("app", resp)
    return payload


def get_installation(app: GitHubApp, installation_id: int) -> dict[str, Any] | None:
    """``GET /app/installations/{id}``: the installation as GitHub holds it
    now, ``None`` when it is gone (the lifecycle's confirmation)."""
    resp = _request("installation", "GET", f"/app/installations/{int(installation_id)}", token=app_jwt(app))
    if resp.status_code == 404:
        return None
    payload = _json(resp)
    if resp.status_code != 200 or not isinstance(payload, dict):
        raise _refused("installation", resp)
    return payload


def verify_app_credentials(creds: dict[str, str], fields: list[dict[str, Any]]) -> dict[str, str]:
    """An admin's GitHub-App bundle as it is about to be stored: the PEM
    normalized, the JWT minted, ``GET /app`` answered by the app whose id
    the admin entered. Returns the bundle with the normalized key, the slug
    and the name; ``ValueError`` with a plain sentence otherwise."""
    app = app_from_bundle(creds, fields)
    if not app.app_id or not app.private_key_pem:
        raise ValueError("A GitHub App needs its App ID and its private key")
    pem = normalize_pem(app.private_key_pem)
    app.private_key_pem = pem
    try:
        info = get_app(app)
    except OAuthTokenError as exc:
        if exc.code == kinds.APP_KEY_REJECTED:
            raise ValueError(
                "GitHub refused the app's key: check the App ID and the private key",
            ) from exc
        if exc.code == "unreachable":
            raise ValueError("GitHub could not be reached to verify the app") from exc
        raise ValueError(f"GitHub answered {exc.status} to the app's own request") from exc
    if str(info.get("id") or "") != app.app_id:
        raise ValueError(
            f"This key belongs to another GitHub App. GitHub says {info.get('id')}, and the form says {app.app_id}.",
        )
    out = dict(creds)
    for f in fields:
        key = str(f.get("key") or "")
        if kinds.app_field_role(key) == kinds.FIELD_PRIVATE_KEY and key in out:
            out[key] = pem
    out[APP_SLUG_KEY] = str(info.get("slug") or "")
    out[APP_NAME_KEY] = str(info.get("name") or "")
    return out


def _parse_expiry(value: str) -> datetime | None:
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def mint_installation_token(
    app: GitHubApp, installation_id: int, *,
    repositories: list[str] | None = None, permissions: dict[str, str] | None = None,
) -> TokenSet:
    """An installation access token (``POST
    /app/installations/{id}/access_tokens``), narrowed to ``repositories``
    and ``permissions`` when given, else to the whole installation. The
    token set carries GitHub's own ``expires_at`` in ``raw``."""
    body: dict[str, Any] = {}
    if repositories:
        body["repositories"] = list(repositories)
    if permissions:
        body["permissions"] = dict(permissions)
    resp = _request(
        "mint", "POST", f"/app/installations/{int(installation_id)}/access_tokens",
        token=app_jwt(app), **({"json": body} if body else {}),
    )
    payload = _json(resp)
    if resp.status_code != 201 or not isinstance(payload, dict) or not payload.get("token"):
        raise _refused("mint", resp)
    expires_at = str(payload.get("expires_at") or "")
    expiry = _parse_expiry(expires_at)
    expires_in = 0
    if expiry is not None:
        expires_in = max(0, int((expiry - datetime.now(timezone.utc)).total_seconds()))
    repos = payload.get("repositories")
    raw: dict[str, Any] = {
        "flow": kinds.INSTALLATION_FLOW,
        "installation_id": int(installation_id),
        "app_id": app.app_id,
        "expires_at": expires_at,
        "permissions": payload.get("permissions") or {},
        "repository_selection": str(payload.get("repository_selection") or ""),
    }
    if isinstance(repos, list):
        raw["repositories"] = [
            str(r.get("full_name") or "") for r in repos if isinstance(r, dict) and r.get("full_name")
        ]
    return TokenSet(
        access_token=str(payload["token"]), refresh_token="", expires_in=expires_in,
        scope="", token_type="Bearer", raw=raw,
    )


def list_hook_deliveries(app: GitHubApp, *, per_page: int = 30) -> list[dict[str, Any]]:
    """``GET /app/hook/deliveries``: the latest deliveries of the app's
    webhook (a walk replays the ones GitHub could not deliver)."""
    resp = _request("deliveries", "GET", "/app/hook/deliveries", token=app_jwt(app),
                    params={"per_page": per_page})
    payload = _json(resp)
    if resp.status_code != 200 or not isinstance(payload, list):
        raise _refused("deliveries", resp)
    return [d for d in payload if isinstance(d, dict)]


def get_hook_delivery(app: GitHubApp, delivery_id: int) -> dict[str, Any]:
    """``GET /app/hook/deliveries/{id}``: one delivery with its request."""
    resp = _request("deliveries", "GET", f"/app/hook/deliveries/{int(delivery_id)}", token=app_jwt(app))
    payload = _json(resp)
    if resp.status_code != 200 or not isinstance(payload, dict):
        raise _refused("deliveries", resp)
    return payload


# ---------------------------------------------------------------------------
# As the person (the user token)
# ---------------------------------------------------------------------------

def _limited(resp: httpx.Response) -> bool:
    """GitHub's "not now": a 429, or a 403 that carries one of its limit
    headers or says so in its message."""
    return resp.status_code == 429 or (resp.status_code == 403 and (
        resp.headers.get("x-ratelimit-remaining") == "0" or "retry-after" in resp.headers
        or "rate limit" in _message(resp).lower()))


def _user_refused(action: str, resp: httpx.Response) -> OAuthTokenError:
    code = (INVALID_GRANT if resp.status_code == 401 else RATE_LIMITED if _limited(resp)
            else f"http_{resp.status_code}")
    return OAuthTokenError(PROVIDER_ID, action, code, _message(resp), resp.status_code)


def _count(payload: dict[str, Any]) -> int | None:
    value = payload.get("total_count")
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _waits(timeout: float | None) -> dict[str, Any]:
    """A call's own wait for each step, when it has one shorter than the client's."""
    return {"timeout": timeout} if timeout else {}


def _paged(
    action: str, path: str, *, token: str, key: str, pages: int, timeout: float | None = None,
) -> tuple[list[dict[str, Any]], int | None]:
    """Up to ``pages`` pages of ``key``'s rows, with GitHub's
    ``total_count`` of the last page read (None when it did not say)."""
    out: list[dict[str, Any]] = []
    total: int | None = None
    for page in range(1, pages + 1):
        resp = _request(action, "GET", path, token=token, params={"per_page": _PAGE, "page": page},
                        **_waits(timeout))
        payload = _json(resp)
        if resp.status_code != 200 or not isinstance(payload, dict):
            raise _user_refused(action, resp)
        total = _count(payload)
        items = payload.get(key)
        rows = [i for i in items if isinstance(i, dict)] if isinstance(items, list) else []
        out.extend(rows)
        if len(rows) < _PAGE:
            break
    return out, total


def _account_of(inst: dict[str, Any]) -> dict[str, Any]:
    account = inst.get("account")
    return account if isinstance(account, dict) else {}


def _is_admin(user_token: str, inst: dict[str, Any], user_id: int) -> bool:
    """Whether the person owns the installation's target: for a User target
    the account is theirs; for an Organization they are an admin of it
    (``GET /user/memberships/orgs/{org}``, which needs the app's Members
    permission: a refusal there is "not an admin"). GitHub lists every
    installation where the person can read one repository, which is not
    the standing to hand out the installation's token."""
    account = _account_of(inst)
    if str(inst.get("target_type") or "") != "Organization":
        return bool(user_id) and account.get("id") == user_id
    login = str(account.get("login") or "")
    if not login:
        return False
    resp = _request("membership", "GET", f"/user/memberships/orgs/{login}", token=user_token)
    payload = _json(resp)
    if resp.status_code != 200 or not isinstance(payload, dict):
        return False
    return payload.get("role") == _ORG_OWNER_ROLE and payload.get("state") == _MEMBERSHIP_ACTIVE


def installation_record(
    inst: dict[str, Any], repositories: list[str], *, admin: bool, repositories_truncated: bool = False,
) -> dict[str, Any]:
    """The shape an account's meta keeps for one installation
    (``repositories_truncated``: the listing stopped at its page cap)."""
    account = _account_of(inst)
    return {
        "id": int(inst.get("id") or 0),
        "account": str(account.get("login") or ""),
        "account_id": int(account.get("id") or 0),
        "target_type": str(inst.get("target_type") or ""),
        "repository_selection": str(inst.get("repository_selection") or ""),
        "repositories": list(repositories),
        "repositories_truncated": bool(repositories_truncated),
        "permissions": inst.get("permissions") if isinstance(inst.get("permissions"), dict) else {},
        "suspended_at": inst.get("suspended_at") or None,
        "admin": bool(admin),
    }


def list_installation_repositories(
    user_token: str, installation_id: int, *, limit: int = _PAGE * _MAX_REPOSITORY_PAGES,
    timeout: float | None = None,
) -> RepositoryListing:
    """The repositories of an installation a user token reaches (``GET
    /user/installations/{id}/repositories``), ``limit`` at most (pages of
    100; ``truncated`` says the listing stopped there), with GitHub's
    ``total_count``, which repositories are public, and its
    ``repository_selection`` (``all`` means the list is what the person
    sees, not the installation's bound). GitHub lists the whole
    installation even for a token it narrowed to some of its repositories.
    ``timeout``: the wait for each step of each call, when it is shorter
    than the client's own (the same in the two readers below)."""
    listing = RepositoryListing()
    names: list[str] = []
    public: set[str] = set()
    page_names: list[str] = []
    pages = max(1, -(-int(limit) // _PAGE))
    for page in range(1, pages + 1):
        resp = _request(
            "repositories", "GET", f"/user/installations/{int(installation_id)}/repositories",
            token=user_token, params={"per_page": _PAGE, "page": page}, **_waits(timeout),
        )
        payload = _json(resp)
        if resp.status_code != 200 or not isinstance(payload, dict):
            raise _user_refused("repositories", resp)
        listing.selection = str(payload.get("repository_selection") or listing.selection)
        listing.total_count = _count(payload)
        rows = payload.get("repositories")
        page_names = []
        for row in rows if isinstance(rows, list) else []:
            if isinstance(row, dict) and row.get("full_name"):
                name = str(row["full_name"])
                page_names.append(name)
                if row.get("private") is False:
                    public.add(name)
        names.extend(page_names)
        if len(page_names) < _PAGE:
            break
    else:
        listing.truncated = len(page_names) == _PAGE
    listing.names = names
    listing.public = frozenset(public)
    return listing


def token_installations(user_token: str, *, timeout: float | None = None) -> tuple[list[dict[str, Any]], bool]:
    """The installations GitHub names for a user token (``GET
    /user/installations``), and whether that listing is complete (its rows
    number GitHub's ``total_count``). A token GitHub narrowed still names
    every installation of the person."""
    rows, total = _paged("installations", "/user/installations", token=user_token,
                         key="installations", pages=_MAX_INSTALLATION_PAGES, timeout=timeout)
    return rows, total == len(rows)


def read_repositories(user_token: str, names: list[str], *, timeout: float | None = None) -> dict[str, str]:
    """What GitHub's GraphQL answers a user token for each ``owner/name``:
    ``FOUND``, ``REFUSED`` (null with GitHub's ``FORBIDDEN`` or
    ``NOT_FOUND`` at its alias) or ``UNREAD`` (any other answer). One query
    per 100 names, one ``repository(owner, name)`` alias each, the names
    passed as variables. ``OAuthTokenError`` when a query is not answered,
    or answered with GitHub's limit or another error than a refusal
    (``RATE_LIMITED`` or ``unreachable``: GitHub said nothing of the names)."""
    out: dict[str, str] = {}
    unique = list(dict.fromkeys(names))
    for start in range(0, len(unique), GRAPHQL_BATCH):
        batch = unique[start:start + GRAPHQL_BATCH]
        params: list[str] = []
        fields: list[str] = []
        variables: dict[str, str] = {}
        for i, full in enumerate(batch):
            owner, _, name = full.partition("/")
            params.append(f"$o{i}: String!, $n{i}: String!")
            fields.append(f"r{i}: repository(owner: $o{i}, name: $n{i}) {{ id }}")
            variables[f"o{i}"] = owner
            variables[f"n{i}"] = name
        query = f"query({', '.join(params)}) {{ {' '.join(fields)} }}"
        resp = _request("graphql", "POST", "/graphql", token=user_token,
                        json={"query": query, "variables": variables}, **_waits(timeout))
        payload = _json(resp)
        if resp.status_code != 200 or not isinstance(payload, dict):
            raise _user_refused("graphql", resp)
        data = payload.get("data")
        listed = payload.get("errors")
        errors = listed if isinstance(listed, list) else []
        seen = {str(e.get("type") or "") for e in errors if isinstance(e, dict)}
        if not isinstance(data, dict) or (listed is not None and not isinstance(listed, list)) \
                or seen - _GRAPHQL_REFUSALS:
            # A limit, a timeout or a fault of GitHub's: it did not answer for these names.
            raise OAuthTokenError(PROVIDER_ID, "graphql",
                                  RATE_LIMITED if _GRAPHQL_LIMIT in seen else "unreachable")
        refused: set[str] = set()
        for error in errors:
            if not isinstance(error, dict) or str(error.get("type") or "") not in _GRAPHQL_REFUSALS:
                continue
            path = error.get("path")
            if isinstance(path, list) and len(path) == 1 and isinstance(path[0], str):
                refused.add(path[0])
        for i, full in enumerate(batch):
            alias = f"r{i}"
            node = data.get(alias)
            if isinstance(node, dict) and node.get("id"):
                out[full] = FOUND
            elif alias in data and node is None and alias in refused:
                out[full] = REFUSED
            else:
                out[full] = UNREAD
    return out


def user_installations(user_token: str, *, app_id: str) -> UserInstallations:
    """Who the person is on GitHub and the installations of THIS app they
    can reach, each as an account-meta record with its repositories (the
    selected ones listed) and the owner standing."""
    resp = _request("user", "GET", "/user", token=user_token)
    me = _json(resp)
    if resp.status_code != 200 or not isinstance(me, dict):
        raise _user_refused("user", resp)
    user_id = int(me.get("id") or 0)
    login = str(me.get("login") or "")
    rows, _total = _paged("installations", "/user/installations", token=user_token,
                          key="installations", pages=_MAX_INSTALLATION_PAGES)
    out: list[dict[str, Any]] = []
    for inst in rows:
        if str(inst.get("app_id") or "") != str(app_id):
            continue
        repositories: list[str] = []
        truncated = False
        if str(inst.get("repository_selection") or "") == "selected":
            try:
                listing = list_installation_repositories(user_token, int(inst.get("id") or 0))
                repositories, truncated = listing.names, listing.truncated
            except OAuthTokenError as exc:
                logger.warning("installation %s: its repositories could not be listed (%s)",
                               inst.get("id"), exc.code)
        out.append(installation_record(
            inst, repositories, admin=_is_admin(user_token, inst, user_id), repositories_truncated=truncated,
        ))
    return UserInstallations(login=login, user_id=user_id, installations=out)
