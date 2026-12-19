"""The path questions of the command check: a path a hook is asked to judge
for a session, as a function of the session's context and the path's text.

A hook route that takes a path from a session judges none of its text on
the server's loop: it sends the text across as a ``path`` or ``paths`` call
(``auth/check_call.py``) through ``core/check_pool.py`` and reads the
result. The route keeps what waits (a pull from a paired computer), what it
answers, and its landing judge (``api/hooks/paths._judge``), which it calls
in a thread on the place the result names. An item and a result are plain
objects, so both cross as they are.

An item's keys (``item``): ``text`` (the path as sent), ``writing``,
``first_look``, and for a batch ``json_path``, ``realpath_verify`` and
``relative_anchor``. ``first_look`` names the look a route takes under the
agents' folder before any resolution: ``""`` none (the batch), ``"agent"``
the single path route's (a read of a text that names the session's own
agent first), ``"agents"`` the shared helper's (any text with no leading
slash).

A result's keys: every field of ``path_policy_v2.PathResolution``
(``access_path``, ``allowed``, ``error``, ``path_ref_kind`` and
``path_ref_value``, ``is_remote_pull``, ``is_remote_push``,
``sandbox_relative``, ``protected``), then the role check's ``role_allowed``
and ``role_reason``, and ``direct``: the place under the agents' folder the
first look found, or ``""``. A result with ``direct`` holds nothing else of
weight: the route hands that place to its landing judge. A failed reading's
result refuses (``check_call.closed``) and holds no ``direct``.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

from auth import check_call
from auth.security_context import SecurityContext

if TYPE_CHECKING:
    from services.path_policy_v2 import PathResolution

#: The first looks under the agents' folder (``first_look``).
NO_LOOK, AGENT_LOOK, AGENTS_LOOK = "", "agent", "agents"


def item(text: str, *, writing: bool = False, first_look: str = NO_LOOK, json_path: str = "",
         realpath_verify: bool = False, relative_anchor: str = "") -> dict[str, Any]:
    """A path question's item."""
    return {"text": text, "writing": writing, "first_look": first_look, "json_path": json_path,
            "realpath_verify": realpath_verify, "relative_anchor": relative_anchor}


def judge(question: str, context: SecurityContext, items: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """The answer to a ``path`` or ``paths`` call: each item's first look,
    else its resolution and its role check, in the items' order."""
    from auth.path_policy import enforce_agent_tree_rbac
    from services import path_policy_v2 as v2
    policy = v2.context_from_security(context)
    results: list[dict[str, Any] | None] = [_first_look(context, it) for it in items]
    rest = [(i, it) for i, it in enumerate(items) if results[i] is None]
    if question == check_call.PATH:
        resolutions = [v2.resolve_path_for_session(policy, _text(it), writing=_flag(it, "writing"))
                       for _i, it in rest]
    else:
        resolutions = v2.resolve_path_batch(policy, [
            v2.ResolveItem(
                raw_path=_text(it), write=_flag(it, "writing"), json_path=str(it.get("json_path") or ""),
                realpath_verify=_flag(it, "realpath_verify"),
                relative_anchor=str(it.get("relative_anchor") or ""),
            )
            for _i, it in rest
        ])
    for (i, it), resolution in zip(rest, resolutions, strict=True):
        # The batch's role check is asked of an admitted path alone, the
        # single path's of every resolution: as each route asked it.
        role = None
        if question == check_call.PATH or resolution.allowed:
            role = enforce_agent_tree_rbac(resolution, context, writing=_flag(it, "writing"))
        ref = resolution.path_ref
        results[i] = {
            "access_path": resolution.access_path, "allowed": resolution.allowed, "error": resolution.error,
            "path_ref_kind": ref.kind if ref is not None else "", "path_ref_value": ref.value if ref is not None else "",
            "is_remote_pull": resolution.is_remote_pull, "is_remote_push": resolution.is_remote_push,
            "sandbox_relative": resolution.sandbox_relative, "protected": resolution.protected,
            "role_allowed": role.allowed if role is not None else True,
            "role_reason": role.reason if role is not None else "",
            "direct": "",
        }
    return [r for r in results if r is not None]


def _first_look(context: SecurityContext, it: dict[str, Any]) -> dict[str, Any] | None:
    """The result of an item's first look under the agents' folder, or
    ``None`` when it finds no file there and the item is resolved.

    ``"agent"``: a read of a text with no leading slash whose first part is
    the session's own agent, naming a regular file inside that agent's
    folder (a display path a tool's result printed). ``"agents"``: any text
    with no leading slash, naming a regular file inside the agents' folder
    (the agents-relative answer of the single path route, posted back)."""
    import config
    from auth.path_policy import _path_under
    look, text = it.get("first_look"), _text(it)
    if not text or text.startswith("/") or "\x00" in text:
        return None
    if look == AGENT_LOOK:
        if _flag(it, "writing") or text.split("/", 1)[0] != context.agent:
            return None
        root = (config.AGENTS_DIR / context.agent).resolve()
        joined = config.AGENTS_DIR / text
    elif look == AGENTS_LOOK:
        root = config.AGENTS_DIR.resolve()
        joined = root / text
    else:
        return None
    # A name no system opens names no file: the item is resolved as any other.
    try:
        candidate = joined.resolve()
        if not (_path_under(candidate, root) and candidate.is_file()):
            return None
    except (OSError, ValueError):
        return None
    return {"access_path": "", "allowed": True, "error": "", "path_ref_kind": "", "path_ref_value": "",
            "is_remote_pull": False, "is_remote_push": False, "sandbox_relative": "", "protected": False,
            "role_allowed": True, "role_reason": "", "direct": str(candidate)}


def resolution_of(result: dict[str, Any]) -> PathResolution:
    """A result as the resolver's own ``PathResolution``, for a route that
    hands one on. A key a refusing result lacks reads as nothing."""
    from services import path_policy_v2 as v2
    kind, value = result.get("path_ref_kind"), str(result.get("path_ref_value") or "")
    ref: v2.PathRef | None = None
    if kind == "agent_tree":
        ref = v2.PathRef(kind="agent_tree", value=value)
    elif kind == "satellite_host":
        ref = v2.PathRef(kind="satellite_host", value=value)
    return v2.PathResolution(
        access_path=str(result.get("access_path") or ""), allowed=result.get("allowed") is True,
        error=str(result.get("error") or ""), path_ref=ref,
        is_remote_pull=result.get("is_remote_pull") is True, is_remote_push=result.get("is_remote_push") is True,
        sandbox_relative=str(result.get("sandbox_relative") or ""), protected=result.get("protected") is True,
    )


def _text(it: dict[str, Any]) -> str:
    text = it.get("text")
    return text if isinstance(text, str) else ""


def _flag(it: dict[str, Any], key: str) -> bool:
    return it.get(key) is True
