"""The tools no session gets for now, read from memory: the bundled tools
whose environment is not built, and the packages the registry's scan could
not read.

The boot scans the bundled MCPs before the server listens
(``mcp_venv_bootstrap.scan_bundled_venvs``) and builds nothing: an image
carries every environment, and an install from source builds them with its
setup script (``scripts/dev-setup.sh``, which runs ``python -m
services.mcp.mcp_venv_bootstrap --build``). An MCP the scan found stale is
handed to no session (``mcp_session_filter.session_exclusion_reason``) until
a boot's scan reads it built: the script runs with OtoDock stopped. The
health parts read the names, and admins are told once per start
(``notice``, ``mcp_venv_bootstrap.tell_admins``).

A package whose manifest the scan could not read is left out of the
registry, never uninstalled: its rows, accounts and containers stay, and the
next boot that reads it puts it back. Sessions are told
(``mcp_manifest_store._left_out_assigned``), a call through the platform is
refused (``mcp_gateway.prepare_forward``), and the same health parts and
notice name it.

A stdlib leaf: the session filter and the health answer import it at module
level, and nothing here touches the disk.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

_stale: frozenset[str] = frozenset()
_notice = ""


@dataclass(frozen=True)
class Unreadable:
    """A package the registry's scan could not read. ``name`` is what its
    readers compare (the state row, the assignments, the stored accounts):
    the manifest's own name when its JSON loads, its folder when it does
    not. ``folder`` is what a machine keys its copy by, ``label`` what a
    person reads, ``keys`` what a session's config calls it, ``provider``
    the sign-in provider its manifest names ("" for none, ``None`` when the
    JSON did not load)."""
    name: str
    folder: str
    label: str = ""
    bundled: bool = False
    keys: frozenset[str] = frozenset()
    provider: str | None = None


_unreadable: tuple[Unreadable, ...] = ()


def note_stale(names: frozenset[str] | set[str], notice: str = "") -> None:
    """What the boot's scan found stale, in place of what an earlier scan
    found, and the sentence that names it to admins
    (``mcp_venv_bootstrap.build_notice``)."""
    global _stale, _notice
    _stale = frozenset(names)
    _notice = notice if _stale else ""


def stale_names() -> frozenset[str]:
    return _stale


def notice() -> str:
    """What admins are told of the stale MCPs, "" when none is."""
    return _notice


def note_unreadable(packages: Iterable[Unreadable]) -> None:
    """The packages the registry's scan could not read, in place of what an
    earlier scan found (``mcp_manifest_store.scan_manifests``)."""
    global _unreadable
    _unreadable = tuple(packages)


def unreadable_names() -> frozenset[str]:
    return frozenset(p.name for p in _unreadable)


def unreadable_folders() -> frozenset[str]:
    """The folders of the packages left out: a machine keys a tool by its
    folder (``machine_tools.key_of``)."""
    return frozenset(p.folder for p in _unreadable)


def left_out_folder(name: str) -> str:
    """The folder of the left-out package of the tool ``name``, "" for none:
    an install of that tool goes there, as an update would."""
    return next((p.folder for p in _unreadable if p.name == name), "")


def unreadable_keys() -> frozenset[str]:
    """Every name a session's config calls a left-out package by."""
    return frozenset(k for p in _unreadable for k in (p.name, *p.keys))


def unreadable_of_provider(provider_id: str) -> frozenset[str]:
    """The left-out packages a sign-in of ``provider_id`` may be shared
    with: those whose manifest names that provider, and those known by
    their folder alone, whose provider cannot be read."""
    return frozenset(p.name for p in _unreadable
                     if p.provider is None or (provider_id and p.provider == provider_id))


def label_of(name: str) -> str:
    """What a person reads for the left-out package ``name``: its label,
    else its name."""
    package = _package(name)
    return (package.label or package.name) if package else name


def left_out() -> frozenset[str]:
    """Every tool no session gets for now: the stale and the unreadable."""
    return _stale | unreadable_names()


def _package(name: str) -> Unreadable | None:
    return next((p for p in _unreadable if name == p.name or name in p.keys), None)


def unreadable_reason(name: str) -> str:
    """The words a session is built without such a package with, and a call
    to it is refused with: a sentence an agent can repeat to a person."""
    package = _package(name)
    tool = (package.label or package.name) if package else name
    if package is not None and package.bundled:
        return (f"OtoDock could not read the tool {tool}. "
                "It comes with OtoDock, so an admin needs to update OtoDock.")
    return f"OtoDock could not read the tool {tool}. An admin needs to install it again."


def unreadable_notice() -> str:
    """What admins are told of the unreadable packages, "" when none is."""
    installed = sorted(p.label or p.name for p in _unreadable if not p.bundled)
    bundled = sorted(p.label or p.name for p in _unreadable if p.bundled)
    said: list[str] = []
    if len(installed) == 1:
        said.append(f"OtoDock could not read the tool {installed[0]}. "
                    "No agent can use it until an admin installs it again.")
    elif installed:
        said.append(f"OtoDock could not read these tools: {', '.join(installed)}. "
                    "No agent can use them until an admin installs them again.")
    if len(bundled) == 1:
        said.append(f"OtoDock could not read the tool {bundled[0]}. "
                    "It comes with OtoDock, and no agent can use it until an admin updates OtoDock.")
    elif bundled:
        said.append(f"OtoDock could not read these tools: {', '.join(bundled)}. "
                    "They come with OtoDock, and no agent can use them until an admin updates OtoDock.")
    return " ".join(said)


def stale_reason(label: str) -> str:
    """The words a session is built without such an MCP with: a sentence an
    agent can repeat to a person."""
    return (f"{label} needs its environment built. An admin stops OtoDock, runs `scripts/dev-setup.sh` on the "
            "server and starts OtoDock again.")


def reset_for_tests() -> None:
    global _stale, _notice, _unreadable
    _stale, _notice = frozenset(), ""
    _unreadable = ()
