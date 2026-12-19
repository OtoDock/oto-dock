"""A Docker tool's container never gets the tool's own folder, its compose
file or its ``.env`` (decision 41).

On an install without Docker Compose a tool's compose runs as its admin
uploaded it; Docker Compose mode's rewrite (``compose_rewrite``) holds the
rule there. The judge reads every file the run names (``compose_files``:
the tool's compose file and the override beside it, OtoDock's or the
tool's own) and places every host folder a service mounts, by its text and
by its real path. What it cannot place is refused too: a source or a
mount's type that a variable fills (but for the agents-tree form, whose
value must be the platform's agents folder), a path through a link inside
the tool's folder, ``include``, ``extends.file``, and a declared volume's
driver options or a driver other than ``local``. A named or an external
volume binds no folder of the host and passes.

It runs at the install and the update (``mcp_install_rules``), before every
compose run that starts a container (``docker_manager._compose_up``, the
door's wake too) and at the boot for a container that already runs.
"""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

import yaml

import config
from core.config import deployment
from services.containers.compose_files import OVERRIDE_NAME, compose_files, env_values
from services.mcp import mcp_manifest_types as _mt
from services.mcp.compose_rewrite import (
    _AGENTS_SHORT_RE,
    _interpolates,
    _is_host_bind_source,
    filled,
)

logger = logging.getLogger("otodock.compose-rewrite")

FOUND = ("OtoDock does not run this tool. Its setup gives its container the tool's own folder, its "
         "compose file or its .env. A tool may keep its files in a folder inside its own folder.")
UNCHECKED = ("OtoDock cannot check which folders this tool's setup gives its container, so it does not "
             "run it. The log names the part.")
UNREADABLE = "OtoDock cannot read this tool's compose file, so it does not run it."

#: The two kinds of finding: a source that is or holds one of the three, and
#: a part the judge cannot place.
_FOUND, _UNCHECKED = "found", "unchecked"

_AGENTS_VAR = "HOST_AGENTS_DIR"
#: The agents-tree form, ``${HOST_AGENTS_DIR}`` with compose's ``-`` or
#: ``:-`` default: its value is read as compose reads it.
_AGENTS_FORM_RE = re.compile(r"^\$\{HOST_AGENTS_DIR(?:(?P<op>:?-)(?P<default>[^}]*))?\}$")
#: The mount types that bind no folder of the host.
_NO_HOST_TYPES = frozenset({"volume", "tmpfs", "image"})
_VOLUME_KEYS = frozenset({"driver", "labels", "name", "external"})


def _readable(text: str) -> bool:
    """Whether the judge reads ``text`` as compose does: no ``$`` (compose
    fills a variable and reads ``$$`` as one ``$``), and a ``~`` only as the
    home itself, ``~`` or ``~/…``. Anything else is refused, not imitated."""
    return "$" not in text and (not text.startswith("~") or text == "~" or text.startswith("~/"))


@dataclass(frozen=True)
class _Place:
    """Where the sources of one run resolve and what they may not reach."""
    own: frozenset[Path]
    held: frozenset[Path]
    base: Path
    agents: Path
    values: tuple[Mapping[str, str] | None, ...]

    def source(self, where: str, src: object) -> list[tuple[str, str]]:
        """A host source: none of the held paths nor a folder that holds one,
        no link inside the tool's folder on its way, no variable."""
        if isinstance(src, str) and _AGENTS_FORM_RE.match(src):
            return self.agents_form(where, src)
        if not isinstance(src, str) or not _readable(src):
            return [(_UNCHECKED, f"{where}: {src!r} cannot be placed")]
        path = Path(os.path.normpath(self.base / os.path.expanduser(src)))
        for p in (path, Path(os.path.realpath(path))):
            if any(h == p or p in h.parents for h in self.held):
                return [(_FOUND, f"{where}: {src!r} is or holds the tool's folder, compose file or .env")]
        for top in self.own:
            if top in path.parents:
                rel = path.relative_to(top).parts
                if any((top / Path(*rel[:n])).is_symlink() for n in range(1, len(rel) + 1)):
                    return [(_UNCHECKED, f"{where}: {src!r} passes through a link inside the tool's folder")]
        return []

    def agents_form(self, where: str, form: str) -> list[tuple[str, str]]:
        """The agents-tree form passes only when compose fills it with the
        platform's agents folder, from every ``.env`` it could read."""
        m = _AGENTS_FORM_RE.match(form)
        if m is None:
            return [(_UNCHECKED, f"{where}: {form!r} cannot be placed")]
        for values in self.values:
            if values is None:
                return [(_UNCHECKED, f"{where}: {form!r}: a .env holds a line OtoDock cannot read")]
            value = filled(values.get(_AGENTS_VAR), m["op"], m["default"])
            if not value or not _readable(value):
                return [(_UNCHECKED, f"{where}: {form!r} has no value OtoDock can place")]
            if Path(os.path.realpath(self.base / os.path.expanduser(value))) != self.agents:
                found = [f for f in self.source(where, value) if f[0] == _FOUND]
                return found or [(_UNCHECKED, f"{where}: {form!r} is {value!r}, not the platform's agents folder")]
        return []


def own_folder_errors(place: _Place, data: dict) -> list[tuple[str, str]]:
    """Every part of one compose file the rule refuses, each as its kind
    and where it stands."""
    out: list[tuple[str, str]] = []
    if "include" in data:
        out.append((_UNCHECKED, "include"))
    vols = data.get("volumes")
    if vols is not None and not isinstance(vols, dict):
        out.append((_UNCHECKED, "the top-level volumes are not a mapping"))
    for key, spec in (vols.items() if isinstance(vols, dict) else ()):
        # A named or an external volume binds no folder of the host; driver
        # options or another driver can.
        if spec is not None and (not isinstance(spec, dict) or set(spec) - _VOLUME_KEYS
                                 or spec.get("driver", "local") != "local"):
            out.append((_UNCHECKED, f"volume {key!r}: driver options or a driver other than local"))
    services = data.get("services")
    for name, svc in (services.items() if isinstance(services, dict) else ()):
        if not isinstance(svc, dict):
            continue
        if isinstance(svc.get("extends"), dict) and "file" in svc["extends"]:
            out.append((_UNCHECKED, f"service {name!r}: extends.file"))
        for v in svc.get("volumes") or []:
            out += _volume(place, f"service {name!r} volume", v)
        for k in ("secrets", "configs"):
            for e in svc.get(k) or []:
                if isinstance(e, dict) and "file" in e:
                    out += place.source(f"service {name!r} {k}", e["file"])
    for key in ("secrets", "configs"):
        top = data.get(key)
        for n, s in (top.items() if isinstance(top, dict) else ()):
            if isinstance(s, dict) and "file" in s:
                out += place.source(f"{key} {n!r}", s["file"])
    return out


def _volume(place: _Place, where: str, v: object) -> list[tuple[str, str]]:
    """One entry of a service's ``volumes``, short or long form."""
    if isinstance(v, dict):
        kind = v.get("type")
        if not isinstance(kind, str) or _interpolates(kind):
            return [(_UNCHECKED, f"{where}: its type {kind!r} cannot be placed")]
        return [] if kind in _NO_HOST_TYPES else place.source(where, v.get("source"))
    if not isinstance(v, str):
        return [(_UNCHECKED, f"{where}: {v!r} cannot be placed")]
    if ":" not in v:
        # A container path alone is an anonymous volume; one a variable fills
        # could name a host folder too.
        return [(_UNCHECKED, f"{where}: {v!r} cannot be placed")] if _interpolates(v) else []
    if _AGENTS_SHORT_RE.match(v):
        return place.agents_form(where, v[:v.index("}") + 1])
    src = v.split(":")[0]
    if _interpolates(src):
        return [(_UNCHECKED, f"{where}: {src!r} cannot be placed")]
    return place.source(where, src) if _is_host_bind_source(src) else []


def _values(mcp_dir: Path, compose_dir: Path,
            declared: Mapping[str, str] | None) -> tuple[Mapping[str, str] | None, ...]:
    """The variables compose may fill the agents-tree form with: the values
    of each ``.env`` it could read (beside the compose file, and the one
    OtoDock writes in the tool's folder, with ``declared`` over it at an
    install, as the start writes it), the proxy's own environment over all."""
    found: list[Mapping[str, str] | None] = []
    for path in dict.fromkeys((mcp_dir / ".env", compose_dir / ".env")):
        values = env_values(path)
        if values is not None and declared is not None and path == mcp_dir / ".env":
            values = {**values, **declared}
        found.append(values)
    if _AGENTS_VAR in os.environ:
        found = [{_AGENTS_VAR: os.environ[_AGENTS_VAR]} for _ in found]
    return tuple(found)


def check_own_folder(manifest, *, declared: Mapping[str, str] | None = None) -> None:
    """The rule on an install without Docker Compose: raises ``ValueError``
    with ``FOUND``, ``UNCHECKED`` or ``UNREADABLE``, the details in the log.
    ``declared`` is the tool's own environment at an install, before its
    ``.env`` is written."""
    files = compose_files(manifest)
    if deployment.in_docker_compose() or not _mt.is_container(getattr(manifest, "server", None)) \
            or not files[0].is_file():
        return
    mcp_dir = Path(manifest.mcp_dir)
    own = frozenset({Path(os.path.normpath(mcp_dir)), Path(os.path.realpath(mcp_dir))})
    compose = Path(os.path.relpath(os.path.normpath(files[0]), os.path.normpath(mcp_dir)))
    held = frozenset(p for top in own for p in (
        top, top / ".env", top / OVERRIDE_NAME, Path(os.path.normpath(top / compose)),
        Path(os.path.normpath(top / compose.parent / ".env"))))
    place = _Place(own, held, files[0].parent, Path(os.path.realpath(config.AGENTS_DIR)),
                   _values(mcp_dir, files[0].parent, declared))
    findings: list[tuple[str, str]] = []
    for path in files:
        try:
            data = yaml.safe_load(path.read_text())
        except (OSError, UnicodeDecodeError, yaml.YAMLError) as e:
            logger.warning("Docker tool %s refused: %s cannot be read: %s", manifest.name, path.name, e)
            raise ValueError(UNREADABLE) from e
        if data is None and path != files[0]:
            continue
        if not isinstance(data, dict):
            logger.warning("Docker tool %s refused: %s is not a compose mapping", manifest.name, path.name)
            raise ValueError(UNREADABLE)
        findings += [(kind, f"{path.name}: {where}") for kind, where in own_folder_errors(place, data)]
    if findings:
        logger.warning("Docker tool %s refused: %s", manifest.name, "; ".join(w for _, w in findings))
        raise ValueError(FOUND if any(kind == _FOUND for kind, _ in findings) else UNCHECKED)
