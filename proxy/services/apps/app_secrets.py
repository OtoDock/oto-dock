"""App secrets: the declared names live in the signed
``secrets`` block of the row, the values in ``app_secrets`` (Fernet, the
credential store's key), set by a person after the deploy and never by the
agent. Three uses, said by the declaration: ``sends_to`` — the platform adds
the value to the app's outbound calls to one egress host (``api/apps/
app_egress.py``) and the value never enters the sandbox; ``env`` — the
server reads it from its environment (the supervisor merges it at launch
and scrubs it from the log); neither — the platform alone uses it (an
inbound hook's signing secret).

Synchronous helpers over the store; the routes and the supervisor call
them through ``asyncio.to_thread``.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence

from services.apps import manifest as _mf
from storage.apps import db_app_secrets

logger = logging.getLogger("otodock.apps")


#: A bearer hook's secret is the whole key a sender shows, behind an address
#: every client may share: it takes at least this many characters where its
#: value is set. A shorter value set before keeps working, and the agent's
#: status says so.
BEARER_SECRET_MIN = 32


def _live(row: dict):
    """The live release's own declaration (``app_json.live_declaration``),
    None when it has none that can be read."""
    from services.apps.app_json import live_declaration
    from storage.apps import db_apps
    if not (row.get("release_path") and db_apps.app_kind_of(row).may_serve):
        return None
    return live_declaration(row)


def _bearer_hooks(row: dict) -> list[tuple[str, str]]:
    """(hook, secret) of every bearer hook the row or the live copy declares:
    the row's may be a waiting release's, the live copy's are the served ones."""
    live = _live(row)
    specs = [*_mf.parse_inbound(row).items(), *((live.inbound.items()) if live else ())]
    return [(name, spec["secret"]) for name, spec in specs
            if spec.get("verify") == "bearer" and spec.get("secret")]


def bearer_secret_names(row: dict) -> set[str]:
    """The secrets the app's bearer inbound hooks name, the row's and the
    live copy's."""
    return {secret for _name, secret in _bearer_hooks(row)}


def short_bearer_hooks(row: dict) -> list[str]:
    """The bearer hooks whose secret is set and shorter than
    ``BEARER_SECRET_MIN``. Synchronous: it reads the values (never returned)."""
    hooks = _bearer_hooks(row)
    values = db_app_secrets.values(row["id"], sorted({secret for _n, secret in hooks}))
    return sorted({n for n, secret in hooks if secret in values and len(values[secret]) < BEARER_SECRET_MIN})


def declared(row: dict) -> list[dict]:
    """The row's declared secrets. What holds a release and what a program
    is given read the row or the live copy itself, never :func:`declared_now`."""
    return _mf.parse_secrets(row)


def _use(secret: dict) -> tuple:
    return bool(secret.get("env")), secret.get("sends_to") or None


def declared_now(row: dict) -> list[dict]:
    """What the settings list and the set route take: the row's declared
    secrets, then each one the live copy declares and the row does not
    (``live_only``; the row may hold a waiting release's manifest). Where
    both declare a name with another use, the entry shows the live copy's
    use: what the running program does with it."""
    own = declared(row)
    live = _live(row)
    if live is None:
        return own
    theirs = {s["name"]: s for s in live.secrets}
    out: list[dict] = []
    for s in own:
        t = theirs.get(s["name"])
        if t is not None and _use(t) != _use(s):
            s = {**{k: v for k, v in s.items() if k not in ("env", "sends_to")},
                 **{k: t[k] for k in ("env", "sends_to") if k in t}}
        out.append(s)
    names = {s["name"] for s in own}
    out.extend({**s, "live_only": True} for s in live.secrets if s["name"] not in names)
    return out


def status_for(row: dict) -> list[dict]:
    """Every secret the row or the live copy declares (:func:`declared_now`)
    with ``set``, ``set_by`` and ``updated_at`` (a names-only read — nothing
    decrypted), then any stored name neither declares (``declared: False``)
    so it can be removed."""
    stored = db_app_secrets.list_set(row["id"])
    out: list[dict] = []
    names: set[str] = set()
    for s in declared_now(row):
        names.add(s["name"])
        hit = stored.get(s["name"])
        out.append({**s, "required": bool(s.get("required")), "declared": True,
                    "set": hit is not None,
                    "set_by": hit["set_by"] if hit else "",
                    "updated_at": hit["updated_at"] if hit else ""})
    for name, hit in stored.items():
        if name not in names:
            out.append({"name": name, "required": False, "declared": False, "set": True,
                        "set_by": hit["set_by"], "updated_at": hit["updated_at"]})
    return out


def missing_required(row: dict, secrets: Sequence[dict] | None = None) -> list[str]:
    """The declared required names without a value, in declaration order:
    of ``secrets`` (a live release's own copy's), else of the row."""
    wanted = [s["name"] for s in (declared(row) if secrets is None else secrets) if s.get("required")]
    if not wanted:
        return []
    stored = db_app_secrets.list_set(row["id"])
    return [n for n in wanted if n not in stored]


def waiting_reason(row: dict) -> str:
    """Why a release waits on its secrets, in the card's words; empty when
    nothing waits."""
    missing = missing_required(row)
    if not missing:
        return ""
    if len(missing) == 1:
        return f"{missing[0]} is not set"
    return f"{', '.join(missing)} are not set"


def waiting_refusal(row: dict, waiting: str) -> str:
    """What a step that cannot go on reads while a required secret has no
    value (``waiting_reason``): who sets it, and where. A manager of the
    agent sets a shared app's keys, its owner a personal app's."""
    if row.get("username"):
        return f"{waiting}. Set it in the app's settings first"
    return f"{waiting}. A manager of this agent sets it in the app's settings first"


def env_values(row: dict, secrets: Sequence[dict] | None = None) -> dict[str, str]:
    """The values of the ``env`` secrets of ``secrets`` (a live release's own
    copy's), else of the row, for a live launch: a preview and a check get
    none."""
    names = [s["name"] for s in (declared(row) if secrets is None else secrets) if s.get("env")]
    return db_app_secrets.values(row["id"], names)


def outbound_headers(row: dict, host: str, secrets: Sequence[dict]) -> dict[str, str]:
    """The headers the egress route adds to a call to ``host``:
    ``{header: prefix + value}`` for every set ``sends_to`` secret of that
    host among ``secrets``, the declaration of the release that made the
    call (its own copy's, never the row's). Decrypted here, used once, never
    logged."""
    wanted = [s for s in secrets if (s.get("sends_to") or {}).get("host") == host]
    if not wanted:
        return {}
    vals = db_app_secrets.values(row["id"], [s["name"] for s in wanted])
    out: dict[str, str] = {}
    for s in wanted:
        value = vals.get(s["name"])
        if value is None:
            continue
        st = s["sends_to"]
        out[st["header"]] = f"{st.get('prefix') or ''}{value}"
    return out


async def restart_after_change(row: dict) -> int:
    """A value changed: stop the live and preview instances so the next
    request relaunches them with the new env (the rollback pattern — nobody
    starts a server no one asked for). Returns how many were stopped."""
    from services.apps import app_supervisor
    stopped = await app_supervisor.stop(row["id"], app_supervisor.LIVE)
    stopped += await app_supervisor.stop(row["id"], app_supervisor.PREVIEW)
    return stopped
