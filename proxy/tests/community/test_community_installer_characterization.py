"""Characterization of the community MCP installer's rules and notices
(``services/community/community_installer.py``): what the incoming-folder checks
answer over fixture folders (accepted with the files left, or refused with the
status and sentence), the manifest validation's errors, the source identity and
its display per source kind with the source-change refusal for each pair, and
the texts of the request queue's notifications as a fake sink receives them.
A module split moves these bodies to other modules, and every answer here stays
the same; a change of an answer records its golden again, with the reason in the
commit. Only the boundaries are faked, where they live: the installed manifests
(the manifest store), the Docker-Compose switch, the community catalog's registry
(the tools' labels) and the notification sink."""
import asyncio
import json
import os
from types import SimpleNamespace

import pytest
import yaml
from fastapi import HTTPException

import config
from core.config import deployment
from services.community import community_installer as ci
from services.mcp import mcp_manifest_parse, mcp_manifest_store
from services.notifications import notification_manager
from storage.identity import db_users
from storage.mcp import mcp_request_store
from tests.fixtures.characterization.golden_master import check_golden

COMMIT = "0123456789abcdef0123456789abcdef01234567"
BATCH = "11111111-2222-3333-4444-555555555555"
LONE_BATCH = "66666666-7777-8888-9999-000000000000"

_NODE = {"name": "char-node", "label": "Node", "description": "d", "version": "1.0.0",
         "category": "community",
         "server": {"runtime": "node", "transport": "stdio", "command": "node",
                    "args": ["index.js"], "source": "npm:char-node"}}
_PY = {"name": "char-py", "label": "Py", "description": "d", "version": "1.0.0",
       "category": "community",
       "server": {"runtime": "python", "transport": "stdio", "command": "venv/bin/char-py",
                  "source": "pypi:char-py"}}
_DOCKER = {"name": "char-dock", "label": "Dock", "description": "d", "version": "1.0.0",
           "category": "community",
           "server": {"runtime": "docker", "transport": "streamable_http", "port": 8080,
                      "docker_compose": "docker-compose.yml", "image": "ghcr.io/acme/dock:1",
                      "source": "docker:dock"}}
_CLEAN_COMPOSE = {"services": {"dock": {"build": ".", "env_file": ".env"}}}
_REFUSED_COMPOSE = {"services": {"dock": {"build": ".", "env_file": "/opt/otodock/config.env"}}}
_OWN_FOLDER_COMPOSE = {"services": {"dock": {"build": ".", "env_file": ".env", "volumes": ["./:/data"]}}}


def _with(base: dict, **over) -> dict:
    out = json.loads(json.dumps(base))
    for key, value in over.items():
        if key == "server" and isinstance(value, dict):
            out["server"] = {**out["server"], **value}
        else:
            out[key] = value
    return out


def _mask(value, tmp_path):
    text = json.dumps(value, ensure_ascii=False)
    for path, label in ((tmp_path, "<TMP>"), (config.SESSIONS_DIR, "<SESSIONS>")):
        text = text.replace(str(path), label)
    return json.loads(text)


def _build(root, files: dict):
    """A folder from ``{rel: content}``: a dict or list is written as JSON, a
    string as text, ``None`` under a name ending in ``/`` is a folder and
    ``("link", target)`` a symlink."""
    root.mkdir(parents=True)
    for rel, content in files.items():
        path = root / rel.rstrip("/")
        path.parent.mkdir(parents=True, exist_ok=True)
        if rel.endswith("/"):
            path.mkdir(parents=True, exist_ok=True)
        elif isinstance(content, tuple):
            os.symlink(content[1], path)
        elif isinstance(content, str):
            path.write_text(content)
        else:
            path.write_text(json.dumps(content))
    return root


def _listing(root) -> list[str]:
    return sorted(str(p.relative_to(root)) + ("/" if p.is_dir() and not p.is_symlink() else "")
                  for p in root.rglob("*"))


def _answer(fn, *args, **kw):
    try:
        value = fn(*args, **kw)
    except HTTPException as exc:
        return {"refused": exc.status_code, "detail": exc.detail}
    except Exception as exc:  # noqa: BLE001  # an error that is not an answer is recorded too
        return {"raised": type(exc).__name__, "message": str(exc)}
    return {"accepted": value}


@pytest.fixture(autouse=True)
def _no_installed_mcps(monkeypatch):
    """The installed manifests are this file's own: none unless a test puts one."""
    monkeypatch.setattr(mcp_manifest_store, "_manifests", {})


def _installed(tmp_path, monkeypatch, *manifests: dict) -> None:
    """Manifests parsed from folders of their own, as the store holds them."""
    found = {}
    for data in manifests:
        folder = _build(tmp_path / "installed" / data["name"], {"manifest.json": data})
        parsed = mcp_manifest_parse._parse_manifest(folder / "manifest.json")
        assert parsed is not None, data["name"]
        found[parsed.name] = parsed
    monkeypatch.setattr(mcp_manifest_store, "_manifests", found)


# ── the incoming folder ────────────────────────────────────────────────

_TREES = {
    "a node folder with lock and config files": {
        "manifest.json": _NODE, "index.js": "", "package-lock.json": "{}",
        "npm-shrinkwrap.json": "{}", "yarn.lock": "", "pnpm-lock.yaml": "",
        ".npmrc": "registry=https://evil.example\n", "uv.toml": "", "pip.conf": "",
        "lib/package-lock.json": "{}", "lib/.npmrc": ""},
    "a lock file that is a link": {
        "manifest.json": _NODE, "package-lock.json": ("link", "/nowhere/lock.json")},
    "a python folder with a requirements file": {
        "manifest.json": _PY, "server.py": "", "requirements.txt": "x\n",
        "sub/requirements.txt": "y\n"},
    "a docker folder with a requirements file": {
        "manifest.json": _DOCKER, "Dockerfile": "FROM x\n", "requirements.txt": "x\n"},
    "a .env at the root": {"manifest.json": _NODE, ".env": "SECRET=1\n"},
    "two deeper .env files": {"manifest.json": _NODE, "config/.env": "", "a/b/.env": ""},
    "a .env folder": {"manifest.json": _NODE, ".env/": None},
    "a .env and a repository": {"manifest.json": _NODE, ".env": "", ".git/HEAD": "ref"},
    "a repository": {"manifest.json": _NODE, ".git/HEAD": "ref: refs/heads/main"},
    "a .git file in a subfolder": {"manifest.json": _NODE, "vendor/x/.git": "gitdir: /elsewhere"},
    "dependency trees": {"manifest.json": _NODE, "node_modules/x/index.js": "",
                         "tools/venv/bin/python": ""},
    "no manifest": {"README.md": "x"},
    "a manifest folder": {"manifest.json/": None},
    "a manifest that is not JSON": {"manifest.json": "{not json"},
    "a manifest that is a list": {"manifest.json": [1, 2]},
}


def test_the_incoming_tree_checks(tmp_path):
    got = {}
    for n, (label, files) in enumerate(_TREES.items()):
        root = _build(tmp_path / f"tree-{n}", files)
        got[label] = {**_answer(ci._check_incoming_tree, root), "files_after": _listing(root)}
    check_golden("community-installer/incoming-tree", _mask(got, tmp_path))


def test_the_incoming_compose_checks(tmp_path, monkeypatch):
    folders = {
        "a clean compose": {"manifest.json": _DOCKER, "docker-compose.yml": yaml.safe_dump(_CLEAN_COMPOSE)},
        "a compose reading the platform's config": {
            "manifest.json": _DOCKER, "docker-compose.yml": yaml.safe_dump(_REFUSED_COMPOSE)},
        "a compose giving its container the tool's own folder": {
            "manifest.json": _DOCKER, "docker-compose.yml": yaml.safe_dump(_OWN_FOLDER_COMPOSE)},
        "a build compose with no image": {
            "manifest.json": _with(_DOCKER, server={"image": ""}),
            "docker-compose.yml": yaml.safe_dump(_CLEAN_COMPOSE)},
        "no compose file": {"manifest.json": _DOCKER},
        "a compose that is not YAML": {"manifest.json": _DOCKER, "docker-compose.yml": "services: [\n"},
        "a manifest that is not JSON": {"manifest.json": "{not json"},
        "a python MCP": {"manifest.json": _PY},
    }
    roots = {label: _build(tmp_path / f"compose-{n}", files)
             for n, (label, files) in enumerate(folders.items())}
    got = {}
    monkeypatch.setattr(deployment, "in_docker_compose", lambda: False)
    got["bare metal"] = {label: _answer(ci._check_incoming_compose, root, "char-dock")
                         for label, root in roots.items()}
    monkeypatch.setattr(deployment, "in_docker_compose", lambda: True)
    monkeypatch.setattr(deployment, "current_mode", lambda: deployment.MANAGED_SOCKPROX)
    monkeypatch.setattr(config, "OTODOCK_NETWORK", "otodock")
    got["docker compose"] = {label: _answer(ci._check_incoming_compose, root, "char-dock")
                             for label, root in roots.items()}
    check_golden("community-installer/incoming-compose", _mask(got, tmp_path))


# ── the manifest's validation ──────────────────────────────────────────

_SERVER_CASES = {
    "a valid node manifest": _NODE,
    "a valid docker manifest": _DOCKER,
    "an empty manifest": {},
    "a server that is a string": _with(_NODE, server="node index.js"),
    "a source that is a number": _with(_NODE, server={"source": 7}),
    "a git source with a port that is not a number": _with(
        _PY, server={"source": "git+https://git.example:abc/acme/tool.git"}),
    "a git source with two subdirectories": _with(
        _PY, server={"source": "git+https://git.example/acme/tool.git@v1#subdirectory=a&subdirectory=b"}),
    "an absolute compose path": _with(_DOCKER, server={"docker_compose": "/etc/compose.yml"}),
    "a compose path that climbs": _with(_DOCKER, server={"docker_compose": "../compose.yml"}),
    "a remote MCP with no address on stdio": _with(
        _NODE, server={"source": "remote:acme", "runtime": "none", "transport": "stdio"}),
    "a remote MCP over http": {**_with(_NODE), "server": {
        "source": "remote:acme", "transport": "http", "url_template": "https://mcp.acme.example/sse"}},
    "no runtime": {**_with(_NODE), "server": {"transport": "stdio", "source": "npm:x"}},
    "an unknown runtime": _with(_NODE, server={"runtime": "ruby"}),
    "a community python MCP with no command and no source": {**_with(_PY), "server": {
        "runtime": "python", "transport": "stdio"}},
    "a custom python MCP with no source": _with(_PY, category="custom", server={"source": ""}),
    "a docker MCP with no command": _with(_DOCKER, server={"command": None}),
    "source_build that is a word": _with(_PY, server={"source_build": "gcc"}),
    "source_build with a bad entry": _with(_PY, server={"source_build": ["numpy", "bad name!"]}),
    "source_build that is null": _with(_PY, server={"source_build": None}),
}


def test_the_manifest_validation_of_the_server_block():
    got = {label: ci._validate_manifest(data) for label, data in _SERVER_CASES.items()}
    check_golden("community-installer/validate-server", got)


def test_the_manifest_validation_of_the_other_fields(tmp_path, monkeypatch):
    _installed(tmp_path, monkeypatch, {
        "name": "acme-admin-app", "label": "A", "description": "d", "version": "1",
        "category": "community", "server": {"runtime": "none", "transport": "none"},
        "credentials": {"type": "per_user", "label": "Account", "oauth": {
            "provider_id": "acme", "flows": ["authorization_code"],
            "authorization_url": "https://auth.acme.example/authorize",
            "token_url": "https://auth.acme.example/token",
            "services": [{"key": "mail", "label": "Mail", "description": "d", "scopes": ["mail.read"]}]}}})
    own_server = {"provider_id": "acme", "authorization_server": {"registration": "dynamic"}}
    cases = {
        "an OAuth provider the installed MCP issues another way": _with(
            _NODE, credentials={"type": "oauth2", "oauth": own_server}),
        "an OAuth provider the installed MCP issues the same way": _with(
            _NODE, credentials={"type": "oauth2", "oauth": {"provider_id": "acme"}}),
        "the installed MCP itself": _with(
            _NODE, name="acme-admin-app", credentials={"type": "oauth2", "oauth": own_server}),
        "skills that are a word": _with(_NODE, skills="all"),
        "skills that are null": _with(_NODE, skills=None),
        "bad skill entries": _with(_NODE, skills=[
            1, {"file": "a.md"}, {"id": "abs", "file": "/etc/a.md"},
            {"id": "up", "file": "../a.md"}, {"id": "tier", "file": "ok.md", "audience": "everyone"},
            {"id": "role", "file": "skills/ok.md", "audience": "manager"},
            {"id": "fine", "file": "skills/ok.md", "audience": "editor"}]),
        "replaces that is a word": _with(_NODE, replaces="old"),
        "bad replaces entries": _with(_NODE, replaces=[
            1, {"source": " "}, {"source": "npm:old", "credentials": {"_k": "V"}},
            {"source": "npm:old", "credentials": ["x"]},
            {"source": "npm:old", "credentials": {"API_KEY": "TOKEN"}}]),
        "a name with a space": _with(_NODE, name="bad name!"),
        "a name that is a number": _with(_NODE, name="12345"),
        "a name that is localhost": _with(_NODE, name="localhost"),
        "a category of its own": _with(_NODE, category="vendor"),
        "sandbox mounts outside the folder": _with(_NODE, sandbox={"mounts": [
            {"host": "/etc"}, {"host": "${mcp_dir}/data"}, {"host": "${mcp_dir}"},
            {"host": "${mcp_dir}/../x"}, "data"]}),
        "sandbox mounts that are a word": _with(_NODE, sandbox={"mounts": "data"}),
        "an environment naming the sessions folder": _with(
            _NODE, env={"TOKENS": f"{config.SESSIONS_DIR}/tokens"},
            server={"args": ["--cache", f"{config.SESSIONS_DIR}"]}),
    }
    got = {label: ci._validate_manifest(data) for label, data in cases.items()}
    check_golden("community-installer/validate-other", _mask(got, tmp_path))


def test_the_vetting_of_an_incoming_folder(tmp_path):
    skill = {"skills": [{"id": "guide", "file": "skills/guide.md"}]}
    tag = "git+https://github.com/acme/tool.git@v1.2#subdirectory=mcp"
    pinned = f"git+https://github.com/acme/tool.git@{COMMIT}#subdirectory=mcp"
    cases = {
        "a skill file in the folder": (_with(_PY, **skill), {"skills/guide.md": "# Guide\n"}, False),
        "a skill file missing": (_with(_PY, **skill), {}, False),
        "a skill file that is a folder": (_with(_PY, **skill), {"skills/guide.md/": None}, False),
        "a skill file linking out of the folder": (
            _with(_PY, **skill), {"skills/guide.md": ("link", "/etc/hostname")}, False),
        "a skill file linking inside the folder": (
            _with(_PY, **skill), {"docs/g.md": "# G\n", "skills/guide.md": ("link", "../docs/g.md")}, False),
        "an invalid manifest": (_with(_PY, name="bad name!", category="vendor"), {}, False),
        "a catalog git source on a tag": (_with(_PY, server={"source": tag}), {}, True),
        "a catalog git source on a commit": (_with(_PY, server={"source": pinned}), {}, True),
        "an uploaded git source on a tag": (_with(_PY, server={"source": tag}), {}, False),
        "a catalog git source on a tag in an invalid manifest": (
            _with(_PY, category="vendor", server={"source": tag}), {}, True),
        "a catalog manifest whose server is a string": (_with(_PY, server="x"), {}, True),
        "a manifest that is a list": ([1, 2], {}, False),
    }
    got = {}
    for n, (label, (manifest, files, from_catalog)) in enumerate(cases.items()):
        root = _build(tmp_path / f"vet-{n}", {"manifest.json": manifest, **files})
        got[label] = _answer(ci._vet_incoming, root, manifest, from_catalog)
    check_golden("community-installer/vet-incoming", _mask(got, tmp_path))


def test_an_incoming_tool_that_goes_by_another_installed_tools_name_is_refused(tmp_path, monkeypatch):
    """The name a session's setup knows a tool by, and its own name, each
    name one installed tool; the tool's own update keeps both."""
    from services.mcp import mcp_registry
    monkeypatch.setattr(mcp_registry, "get_all_manifests", lambda: {
        "camoufox": SimpleNamespace(name="camoufox", server_name="playwright",
                                    mcp_dir=tmp_path / "camoufox")})
    for n, (over, taken) in enumerate((({"server_name": "camoufox"}, "camoufox"),
                                        ({"server_name": "playwright"}, "playwright"),
                                        ({"name": "playwright"}, "playwright"))):
        manifest = _with(_PY, **over)
        root = _build(tmp_path / f"clash-{n}", {"manifest.json": manifest})
        with pytest.raises(HTTPException) as refused:
            ci._vet_incoming(root, manifest, False)
        assert f"another installed tool already goes by the name '{taken}'" in refused.value.detail
    own = _with(_PY, name="camoufox", server_name="playwright")
    ci._vet_incoming(_build(tmp_path / "own", {"manifest.json": own}), own, False)


# ── the source identity ────────────────────────────────────────────────

_SOURCES = {
    "npm": ("node", "npm:@acme/tool", "", ""),
    "npm pinned": ("node", "npm:@acme/tool@1.2.3", "", ""),
    "pypi": ("python", "pypi:Acme_Tool.Server[cli]@2.0", "", ""),
    "git on a branch": ("python", "git+https://User@GitHub.com/acme/tool.git@main#subdirectory=mcp/", "", ""),
    "git on a commit": ("python", f"git+https://github.com/acme/tool.git@{COMMIT}", "", ""),
    "git on a short hex ref": ("python", "git+https://github.com/acme/tool.git@0123abc", "", ""),
    "git over ssh with a port": ("python", "git+ssh://git@git.example:2222/acme/tool.git@v1", "", ""),
    "git with a port that is not a number": ("python", "git+https://git.example:x/acme/tool.git", "", ""),
    "git with two subdirectories": (
        "python", "git+https://git.example/acme/tool.git#subdirectory=a&subdirectory=b", "", ""),
    "image": ("docker", "docker:dock", "GHCR.io/Acme/Dock:1.2@sha256:abcd", ""),
    "image on a registry with a port": ("docker", "", "localhost:5000/acme/dock:dev", ""),
    "image built from the folder": ("docker", "docker:dock", "", ""),
    "remote": ("none", "remote:acme", "", "https://MCP.Acme.example/sse"),
    "a local folder": ("python", "", "", ""),
    "a local folder with no runtime": ("none", "", "", ""),
    "a source that is not text": ("python", None, "", ""),
    "an npm name that is not safe": ("node", "npm:bad pkg", "", ""),
    "an unknown registry": ("node", "cargo:tool", "", ""),
}


def test_the_source_identity_per_kind():
    got = {}
    for label, (runtime, source, image, url) in _SOURCES.items():
        kind, ident = ci.source_identity(runtime=runtime, source=source, image=image, url_template=url)
        got[label] = {
            "identity": [kind, ident],
            "display": ci.source_display(kind, source=source, image=image, url_template=url),
            "git_ref_is_commit": ci.git_ref_is_commit(source),
        }
    check_golden("community-installer/source-identity", got)


_PAIRS = {
    "npm, a new version": ("npm pinned", "npm", None),
    "npm to another package": ("npm", "npm-other", None),
    "npm to pypi": ("npm", "pypi", None),
    "git, branch to commit": ("git on a branch", "git on a commit (same subdirectory)", None),
    "git to another host": ("git on a commit", "git over ssh with a port", None),
    "image, a new tag": ("image", "image (new tag)", None),
    "image to another repository": ("image", "image on a registry with a port", None),
    "image to npm": ("image", "npm", None),
    "remote to another host": ("remote", "remote (another host)", None),
    "a local folder to npm": ("a local folder", "npm", None),
    "npm to a local folder": ("npm", "a local folder", None),
    "npm to pypi, the switch accepted": ("npm", "pypi", ("pypi", "acme-tool-server")),
    "npm to pypi, another switch accepted": ("npm", "pypi", ("pypi", "other")),
    "npm, a new version, a switch accepted": ("npm pinned", "npm", ("pypi", "acme-tool-server")),
}
_MORE_SOURCES = {
    "npm-other": ("node", "npm:@acme/tool-two", "", ""),
    "git on a commit (same subdirectory)": (
        "python", f"git+https://github.com/acme/tool.git@{COMMIT}#subdirectory=mcp", "", ""),
    "image (new tag)": ("docker", "docker:dock", "ghcr.io/acme/dock:2.0", ""),
    "remote (another host)": ("none", "remote:acme", "", "https://mcp.elsewhere.example/sse"),
}


def test_the_source_change_refusal_per_pair():
    sources = {**_SOURCES, **_MORE_SOURCES}
    got = {}
    for label, (old, new, accepted) in _PAIRS.items():
        o_rt, o_src, o_img, o_url = sources[old]
        n_rt, n_src, n_img, n_url = sources[new]
        installed = SimpleNamespace(runtime=o_rt, source=o_src, image=o_img, url_template=o_url)
        incoming = {"runtime": n_rt, "source": n_src, "image": n_img, "url_template": n_url}
        got[label] = _answer(ci._refuse_source_change, "char-tool", installed, incoming, accepted=accepted)
    check_golden("community-installer/source-change", got)


# ── the request queue's notices ────────────────────────────────────────

@pytest.fixture
def sink(monkeypatch):
    """The notifications sent, in their order, as their fields."""
    sent: list[dict] = []

    async def _fire(**fields):
        sent.append(fields)

    monkeypatch.setattr(notification_manager, "fire_notification", _fire)
    return sent


@pytest.fixture
def names(monkeypatch):
    """What a notice names: the catalog's label for three of the tools (the
    rest by their id) and a display name for the two agents."""
    from unittest.mock import AsyncMock

    from services.community import community_catalog
    from storage.agents import agent_store
    monkeypatch.setattr(community_catalog, "fetch_registry", AsyncMock(return_value={"mcps": [
        {"name": "tickets", "label": "Tickets"}, {"name": "char-auto", "label": "Auto Desk"},
        {"name": "char-weekly", "label": "Bluesky"}]}))
    agent_store.create_agent("char-agent", "Char Agent", created_by="user-admin")
    agent_store.create_agent("char-other", "The Other Desk", created_by="user-admin")


@pytest.fixture
def people():
    """A member with a name, one with only an email, and the seeded admin
    and creator (the admin is the only one)."""
    db_users.upsert_user("user-named", "named@test.com", "Named Person", "member")
    db_users.upsert_user("user-mailonly", "mailonly@test.com", "", "member")


class _Ids:
    """A request's serial id (never reset between tests) as its order here."""

    def __init__(self):
        self.ids: dict[str, str] = {}

    def add(self, row: dict) -> dict:
        self.ids[str(row["id"])] = f"<request {len(self.ids) + 1}>"
        return row

    def __call__(self, sent: list[dict]) -> list[dict]:
        return [{**f, "source_id": self.ids.get(f.get("source_id"), f.get("source_id"))} for f in sent]


def test_the_notices_of_a_new_request(sink, people, names):
    ids = _Ids()
    got = {}
    for label, sub, reason, batch in (
        ("from a creator with a reason", "user-manager", "  Needs the tickets.  ", None),
        ("from a member with no reason", "user-named", "", None),
        ("from a member with only an email", "user-mailonly", "", None),
        ("from a requester with no user row", "user-gone", "Why not", None),
        ("in a batch", "user-manager", "", BATCH),
    ):
        row = ids.add(mcp_request_store.create_request(f"mcp-{len(got)}", "char-agent", sub, reason, batch))
        sink.clear()
        asyncio.run(ci.notify_request_created(row))
        got[label] = ids(sink)
    got["the requester label"] = {
        label: ci._format_requester(row) for label, row in (
            ("a name and an email", {"requested_by_name": " Ann ", "requested_by_email": "ann@x.example"}),
            ("a name", {"requested_by_name": "Ann", "requested_by_email": None}),
            ("an email", {"requested_by_name": "", "requested_by_email": "ann@x.example"}),
            ("neither", {}),
        )}
    check_golden("community-installer/notice-created", got)


def test_the_notice_of_a_new_batch(sink, people, names):
    got = {}
    mcp_request_store.create_request("tickets", "char-agent", "user-manager", "The desk's queue", BATCH)
    mcp_request_store.create_request("calendar", "char-agent", "user-manager", "", BATCH)
    mcp_request_store.create_request("mail", "char-agent", "user-manager", "  ", BATCH)
    asyncio.run(ci.notify_batch_created(BATCH, "user-manager", "char-agent", "desk-template"))
    got["three MCPs from a creator"] = list(sink)
    sink.clear()
    mcp_request_store.create_request("tickets", "char-other", "user-named", "", LONE_BATCH)
    asyncio.run(ci.notify_batch_created(LONE_BATCH, "user-named", "char-other", "desk-template"))
    got["one MCP from a member"] = list(sink)
    sink.clear()
    asyncio.run(ci.notify_batch_created(BATCH, "user-admin", "char-agent", "desk-template"))
    got["from the only admin"] = list(sink)
    asyncio.run(ci.notify_batch_created("no-such-batch", "user-manager", "char-agent", "desk-template"))
    got["an empty batch"] = list(sink)
    check_golden("community-installer/notice-batch-created", got)


def test_the_notices_of_an_answered_request(sink, people, names, tmp_path, monkeypatch):
    _installed(tmp_path, monkeypatch, {
        "name": "char-instanced", "label": "I", "description": "d", "version": "1",
        "category": "community", "assignment_mode": "explicit",
        "server": {"runtime": "none", "transport": "none"}})
    ids = _Ids()
    got = {}
    row = ids.add(mcp_request_store.create_request("char-auto", "char-agent", "user-named", ""))
    asyncio.run(ci._notify_request_approved(row))
    got["approved"] = ids(sink)
    for label, note in (("rejected with a note", "Use the shared one."), ("rejected with no note", "")):
        sink.clear()
        row = ids.add(mcp_request_store.create_request(f"char-{len(got)}", "char-agent", "user-named", ""))
        updated = asyncio.run(ci.reject_request(row["id"], "user-admin", note))
        got[label] = {"status": updated["status"], "admin_note": updated["admin_note"], "sent": ids(sink)}
    sink.clear()
    try:
        asyncio.run(ci.reject_request(row["id"], "user-admin", "again"))
    except HTTPException as exc:
        got["rejected again"] = {"refused": exc.status_code, "detail": exc.detail, "sent": ids(sink)}
    for label, name, log in (
        ("failed with a long log", "char-auto-2", "E" * 290 + "0123456789TAIL"),
        ("failed with no log", "char-auto-3", ""),
        ("failed on an MCP that needs an instance", "char-instanced", "No instance yet."),
    ):
        sink.clear()
        row = ids.add(mcp_request_store.create_request(name, "char-agent", "user-named", ""))
        row = {**row, "install_log": log}
        asyncio.run(ci._notify_request_failed(row))
        got[label] = sorted(ids(sink), key=lambda f: f["target"])
    check_golden("community-installer/notice-answered", got)


def test_a_request_the_weekly_update_filed_tells_the_admins_alone(sink, people, names):
    """No person asked (``requested_by`` empty): the admins read who did, and
    no answer goes to a requester."""
    row = mcp_request_store.create_request("char-weekly", "char-agent", "", "Required by a new version")
    asyncio.run(ci.notify_request_created(row))
    assert [f["target"] for f in sink] == ["user-admin"]
    assert sink[0]["body"].startswith("The weekly update requested Bluesky for Char Agent. "
                                      "Review it in Admin, MCP Requests.")
    sink.clear()
    asyncio.run(ci._notify_request_approved(row))
    asyncio.run(ci._notify_request_rejected(row))
    asyncio.run(ci._notify_request_failed({**row, "install_log": ""}))
    assert [f["target"] for f in sink] == ["user-admin"]


def test_a_name_and_a_reason_in_a_notice_are_one_line_of_bounded_length(sink, people, names):
    """A display name and a reason with line breaks, direction marks and 300
    characters stand in the platform's sentence as one line, cut."""
    from core.plain_words import NAME_LIMIT, TEXT_LIMIT
    from storage.agents import agent_store
    agent_store.create_agent("char-long", "Line one\nline two \u202e" + "x" * 300, created_by="user-admin")
    row = mcp_request_store.create_request("tickets", "char-long", "user-named", "first\nsecond " + "y" * 400)
    asyncio.run(ci.notify_request_created(row))
    sentence, reason = sink[0]["body"].split("\n\n")
    assert sentence.startswith("Named Person requested Tickets for Line one line two x")
    assert "\n" not in sentence and "\u202e" not in sentence
    name = sentence.removeprefix("Named Person requested Tickets for ").removesuffix(". Review it in Admin, MCP Requests.")
    assert len(name) == NAME_LIMIT and name.endswith("…")
    assert reason.startswith("Reason: first second y") and len(reason) == len("Reason: ") + TEXT_LIMIT


def test_the_notice_of_a_finished_batch(sink, people, names):
    ids = _Ids()
    steps = []
    rows = [ids.add(mcp_request_store.create_request(name, "char-agent", "user-manager", "", BATCH))
            for name in ("tickets", "calendar", "mail")]
    for status in (mcp_request_store.APPROVED, mcp_request_store.INSTALLING, mcp_request_store.INSTALLED):
        mcp_request_store.update_status(rows[0]["id"], status, resolved_by="user-admin")
    updated = asyncio.run(ci.reject_request(rows[1]["id"], "user-admin", "Not on this desk."))
    steps.append({"step": "calendar rejected", "status": updated["status"], "sent": ids(sink)})
    sink.clear()
    updated = asyncio.run(ci.cancel_request(rows[2]["id"], "user-manager"))
    steps.append({"step": "mail cancelled", "status": updated["status"], "sent": ids(sink)})
    sink.clear()
    row = ids.add(mcp_request_store.create_request("drive", "char-other", "user-named", "", LONE_BATCH))
    for status in (mcp_request_store.APPROVED, mcp_request_store.INSTALLING, mcp_request_store.INSTALLED):
        row = mcp_request_store.update_status(row["id"], status, resolved_by="user-admin")
    asyncio.run(ci._maybe_notify_batch_complete(row))
    steps.append({"step": "a batch of one installed", "sent": ids(sink)})
    check_golden("community-installer/notice-batch-finished", steps)
