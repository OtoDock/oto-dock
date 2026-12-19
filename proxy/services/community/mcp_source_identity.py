"""An MCP's source as stored and as shown: the identity of a git, image or package source,
whether a git ref pins a commit, and the refusal of a source change the admin did not
accept."""

from __future__ import annotations

import logging
import re
from urllib.parse import urlsplit

from fastapi import HTTPException

from services.mcp import mcp_installer, mcp_manifest_types as _mt

logger = logging.getLogger("otodock.community-installer")


# ---------------------------------------------------------------------------
# Source identity: what an update may never change without an uninstall
# ---------------------------------------------------------------------------

def _pep503(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _image_repository(image: str) -> str:
    """``ghcr.io/otodock/x:1.2@sha256:…`` → ``ghcr.io/otodock/x``; a port in
    the registry host survives (the tag colon is the one after the last
    slash)."""
    ref = image.split("@", 1)[0]
    head, sep, tail = ref.rpartition("/")
    if ":" in tail:
        tail = tail.split(":", 1)[0]
    return (head + sep + tail).lower()


def _git_identity(source: str) -> str | None:
    """``git+https://user@Host/r.git@ref#subdirectory=d`` →
    ``git+https://host/r#d``: the scheme and the host are the identity, the
    userinfo and the ref (a version) are not, and the subdirectory selects
    the package. ``None`` when the port is not a number or the fragment names
    more than one subdirectory (the identity cannot say which one is built)."""
    url, _, fragment = source.partition("#")
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    try:
        port = parts.port
    except ValueError:
        return None
    if port:
        host = f"{host}:{port}"
    path = parts.path.rsplit("@", 1)[0].rstrip("/")
    if path.endswith(".git"):
        path = path[:-4]
    subdirs = [
        value for key, _, value in (piece.partition("=") for piece in fragment.split("&"))
        if key == "subdirectory"
    ]
    if len(subdirs) > 1:
        return None
    subdir = subdirs[0].strip("/") if subdirs else ""
    return f"{parts.scheme.lower()}://{host}{path}#{subdir}"


_GIT_COMMIT_RE = re.compile(r"[0-9a-f]{40}")


def git_ref_is_commit(source) -> bool:
    """Whether a ``git+`` source pins a full commit (the ref after the last
    ``@`` before ``#``, 40 lowercase hex). A tag or a branch can be moved
    upstream without any change in the catalog; a commit cannot."""
    if not isinstance(source, str) or not source.startswith("git+"):
        return False
    parsed = mcp_installer.parse_source(source)
    return parsed is not None and bool(_GIT_COMMIT_RE.fullmatch(parsed.version))


def source_identity(*, runtime, source, image, url_template) -> tuple[str, str]:
    """The pair an unattended update may never change: the registry and the
    package for a node/python MCP, the image repository for a container,
    the vendor host for a remote MCP. Versions, tags, refs and the free-text
    label of a container source are not part of it. Never raises."""
    rt = _mt.runtime_of(runtime if isinstance(runtime, str) else "")
    if rt is not None and rt.container:
        return "image", _image_repository(image if isinstance(image, str) else "")
    if not isinstance(source, str):
        return "unknown", repr(source)
    if source.startswith("remote:"):
        host = urlsplit(url_template if isinstance(url_template, str) else "").hostname
        return "remote", (host or "").lower()
    if not source:
        return "none", ""
    if source.startswith("git+"):
        ident = _git_identity(source)
        return ("git", ident) if ident is not None else ("unknown", repr(source))
    parsed = mcp_installer.parse_source(source)
    if parsed is None or parsed.registry not in ("npm", "pypi"):
        return "unknown", repr(source)
    if parsed.registry == "pypi":
        return "pypi", _pep503(parsed.package)
    return "npm", parsed.package


def source_display(kind: str, *, source, image, url_template) -> str:
    """The source as the gate's message and the switch dialog name it."""
    if kind == "image":
        return str(image or "(built from the folder)")
    if kind == "remote":
        return str(url_template or source)
    return str(source or "(no source)")


def _refuse_source_change(
    name: str, installed, incoming: dict, *, accepted: tuple[str, str] | None = None,
) -> None:
    """409 when ``incoming`` (the new manifest's server block) names another
    source identity than the installed manifest's, unless ``accepted`` names
    exactly that new identity: the admin's switch
    (``mcp_source_swap.switch``) passes the pair it approved, and a catalog
    that moved to a third source since is refused the same way. Nothing has
    been written yet when this runs."""
    old = source_identity(
        runtime=installed.runtime, source=installed.source,
        image=installed.image, url_template=installed.url_template,
    )
    new = source_identity(
        runtime=incoming.get("runtime"), source=incoming.get("source", ""),
        image=incoming.get("image", ""), url_template=incoming.get("url_template", ""),
    )
    if old == new:
        return
    shown_old = source_display(
        old[0], source=installed.source, image=installed.image,
        url_template=installed.url_template,
    )
    shown_new = source_display(
        new[0], source=incoming.get("source", ""), image=incoming.get("image", ""),
        url_template=incoming.get("url_template", ""),
    )
    if accepted is not None:
        if new == tuple(accepted):
            logger.info("Source switch of %s accepted: %s to %s", name, shown_old, shown_new)
            return
        raise HTTPException(
            409,
            f"The catalog source of `{name}` changed again since the check. It is now "
            f"`{shown_new}`. Run Check updates and look at the change again.",
        )
    logger.warning(
        "Update of %s refused: source changed from %s to %s", name, shown_old, shown_new,
    )
    raise HTTPException(
        409,
        f"The update was refused: the source of `{name}` changed from `{shown_old}` to "
        f"`{shown_new}`. Run Check updates and switch it in Admin, MCP Servers. "
        "The switch keeps its settings and credentials. Or uninstall it "
        "and install it again.",
    )
