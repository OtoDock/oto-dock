"""Characterization of the agent files API's helpers (``api/agents/files.py``):
the role check of a path for each role and for a no-user session's grant, the
tree each role is shown, the answers a filesystem error turns into, the names
inside a zip download and the names a recover-bin restore writes.

A module split moves these bodies into modules of their own and every answer
stays the same, so each answer is compared with a golden under
``golden/files/``. Driven through the functions themselves and the package's
routes on a small app, over a fixture agent tree in ``tmp_path``; nothing of
the module is patched (only ``config``'s folders). A change of an answer
records the golden again, and the commit says why.
"""
import errno
import io
import re
import shutil
import zipfile

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

import config
from auth.providers import UserContext, get_current_user
from storage.agents import agent_store
from storage.pg import get_conn
from tests.fixtures.characterization.golden_master import check_golden

AGENT = "fx-agent"
SID = "11111111-2222-4333-8444-0000000000f1"

# The paths the role grid asks about, by what they are.
GRID_PATHS = {
    "shared-workspace": "workspace/report.md",
    "workspace-root": "workspace",
    "own-folder": "users/jim/notes.md",
    "other-users-folder": "users/alex/notes.md",
    "users-root": "users",
    "config": "config/agent.md",
    "knowledge": "knowledge/docs/k.md",
    "library-mirror": "knowledge/shared/lib-src/guide.md",
    "platform-only-shares": "shares/users/jim/s1/chat.json",
    "platform-only-app-releases": "app-releases/a1/index.html",
    "credentials-folder": "knowledge/.credentials/left.json",
    "engine-state": "workspace/.claude/settings.json",
}
PERSON_ROLES = ("admin", "manager", "editor", "viewer", "member")


def _answer(call) -> dict:
    """``ok``, or the refusal's status and sentence."""
    try:
        call()
    except HTTPException as exc:
        return {"status": exc.status_code, "detail": exc.detail}
    return {"status": "ok"}


def _grant(**over):
    """A no-user session's grant, built from its live context the way the
    files routes build it."""
    from api.agents.files import _SessionGrant
    from auth import roles
    from auth.path_policy import SecurityContext
    ctx = SecurityContext(**{"role": roles.MANAGER, "username": "", "agent": AGENT,
                             "is_admin_agent": False, "session_scope": "agent",
                             "config_visible": False, **over})
    return _SessionGrant.of(SID, ctx)


def _session_grants() -> dict:
    from auth import roles
    from auth.path_policy import PRESS_NONE
    return {
        "session-task": _grant(),
        "session-config-visible": _grant(config_visible=True),
        "session-editor-config-visible": _grant(role=roles.EDITOR, config_visible=True),
        "session-knowledge-rw": _grant(knowledge_rw=True),
        "session-viewer-tier": _grant(role=roles.VIEWER),
        "session-judge-read-only": _grant(read_only=True),
        "session-press-reaches-none": _grant(press_reach=PRESS_NONE),
    }


def _grid(role, username: str) -> dict:
    from api.agents.files import _check_file_role
    out = {}
    for label, path in GRID_PATHS.items():
        out[label] = {
            "path": path,
            "read": _answer(lambda p=path: _check_file_role(p, role, writing=False, username=username)),
            "write": _answer(lambda p=path: _check_file_role(p, role, writing=True, username=username)),
        }
    return out


def test_check_file_role_for_each_persons_role():
    check_golden("files/check-file-role-persons",
                 {role: _grid(role, "jim") for role in PERSON_ROLES})


def test_check_file_role_for_a_sessions_grant():
    check_golden("files/check-file-role-session-grants",
                 {label: _grid(grant, "") for label, grant in _session_grants().items()})


# --- the tree ------------------------------------------------------------------

def _seed_tree(agent_dir, tmp_path) -> None:
    files = {
        "config/agent.md": "persona",
        "config/context/c.md": "ctx",
        "knowledge/docs/k.md": "knowledge",
        "knowledge/shared/lib-src/guide.md": "mirror",
        "workspace/top.md": "top",
        "workspace/proj/sub/deep.md": "deep",
        "workspace/proj/plan.txt": "plan",
        "workspace/node_modules/x/i.js": "js",
        "workspace/.hidden/h": "h",
        "workspace/.claude/settings.json": "{}",
        "workspace/google-tokens/t.json": "{}",
        "users/jim/workspace/notes/n.md": "jim's",
        "users/alex/workspace/a.md": "alex's",
        "shares/users/jim/s1/chat.json": "{}",
        "app-releases/a1/index.html": "<p>",
        "externals/caller/x.md": "x",
        "stray.md": "stray",
        "other/x.md": "other",
    }
    for rel, text in files.items():
        path = agent_dir / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    ws = agent_dir / "workspace"
    (ws / "alias.md").symlink_to("top.md")                              # readable target
    (ws / "cfg.md").symlink_to("../config/agent.md")                    # owner-only target
    (ws / "alex.md").symlink_to("../users/alex/workspace/a.md")         # another user's file
    (ws / "dirlink").symlink_to("proj")                                 # a directory
    outside = tmp_path / "outside.md"
    outside.write_text("outside")
    (ws / "out.md").symlink_to(outside)                                 # leaves the tree


def _masked_tree(nodes: list[dict]) -> list[dict]:
    return [{**n, "modified": "<mtime>", "children": _masked_tree(n["children"])} for n in nodes]


TREE_CALLERS = {
    "admin": ("admin", "jim", False),
    "manager": ("manager", "jim", False),
    "editor": ("editor", "jim", False),
    "viewer": ("viewer", "jim", False),
    "member": ("member", "jim", False),
    "session-task": ("<grant>", "", False),
    "api-key-full": ("admin", "", True),
}


@pytest.mark.parametrize("caller", list(TREE_CALLERS))
def test_build_tree_scoped_for_each_role(caller, tmp_path, monkeypatch):
    from api.agents.files import _build_tree_scoped
    agents_dir = tmp_path / "agents"
    _seed_tree(agents_dir / AGENT, tmp_path)
    monkeypatch.setattr(config, "AGENTS_DIR", agents_dir)
    role, username, full = TREE_CALLERS[caller]
    if role == "<grant>":
        role = _grant()
    tree = _build_tree_scoped(AGENT, role, username, full=full)
    check_golden(f"files/tree-{caller}", _masked_tree(tree))


# --- the filesystem errors -----------------------------------------------------

ERRNOS = ("ENOENT", "EEXIST", "ENOTDIR", "EISDIR", "EACCES", "EPERM", "EROFS", "EDQUOT",
          "ENOSPC", "ENAMETOOLONG", "ENOTEMPTY", "EBUSY", "ETXTBSY", "EMFILE", "ENFILE",
          "EIO", "EXDEV", "ELOOP", "EINVAL")


def _errors() -> dict:
    from services.infra import safe_fs
    out = {name: OSError(getattr(errno, name), "the OS's own text") for name in ERRNOS}
    out["no-errno"] = OSError("no errno at all")
    out["SafeFsError-ELOOP"] = safe_fs.SafeFsError(errno.ELOOP, "a link on the way")
    out["SymlinkRefused-ELOOP"] = safe_fs.SymlinkRefused(errno.ELOOP, "a link on the way")
    return out


def test_fs_refusal_and_fs_error_reason_per_errno():
    from api.agents.files import _fs_error_reason, _fs_refusal
    out = {}
    for label, exc in _errors().items():
        refusal = _fs_refusal(exc, AGENT, "save")
        out[label] = {
            "exception": type(exc).__name__,
            "fs_refusal": {"status": refusal.status_code, "detail": refusal.detail},
            "fs_error_reason": _fs_error_reason(exc),
        }
    out["shutil.Error"] = {"exception": "Error",
                           "fs_error_reason": _fs_error_reason(shutil.Error([("a", "b", "c")]))}
    check_golden("files/fs-errors", out)


# --- the routes: a zip and a recover-bin restore --------------------------------

def _set_username(sub: str, username: str) -> None:
    with get_conn() as conn:
        conn.execute("UPDATE users SET username=%s WHERE sub=%s", (username, sub))
        conn.commit()


def _person(sub: str, role: str) -> UserContext:
    return UserContext(sub=sub, email=f"{sub}@test.com", name=sub,
                       role="admin" if role == "admin" else "member",
                       agents=[AGENT], agent_roles={} if role == "admin" else {AGENT: role})


@pytest.fixture
def files_app(tmp_path, monkeypatch):
    """The agents package router with the caller a test names, over an agent
    row (written before the agents root moves, so the folders its creation
    makes stay in the suite's own root) and an empty agent folder in
    ``tmp_path``."""
    from api.agents import agents
    agent_store.create_agent(AGENT, "Fixture Agent", created_by="user-admin")
    _set_username("user-viewer2", "jim")
    _set_username("user-viewer", "alex")
    _set_username("user-admin", "root")
    agents_dir = tmp_path / "agents"
    (agents_dir / AGENT).mkdir(parents=True)
    monkeypatch.setattr(config, "AGENTS_DIR", agents_dir)
    monkeypatch.setattr(config, "RECOVER_BIN_DIR", tmp_path / "recover-bin")
    app = FastAPI()
    app.include_router(agents.router)
    caller: dict = {}

    async def _user():
        return caller["user"]

    app.dependency_overrides[get_current_user] = _user

    def _as(user: UserContext) -> TestClient:
        caller["user"] = user
        return TestClient(app)
    return _as, agents_dir / AGENT


_STAMP = re.compile(r"\d{8}-\d{4}")


def _zip(client: TestClient, paths: list[str]) -> dict:
    r = client.post(f"/v1/agents/{AGENT}/zip", json={"paths": paths})
    if r.status_code != 200:
        return {"status": r.status_code, "detail": r.json().get("detail")}
    zf = zipfile.ZipFile(io.BytesIO(r.content))
    return {
        "status": 200,
        "content_disposition": _STAMP.sub("<YYYYMMDD-HHMM>", r.headers.get("content-disposition", "")),
        "entries": [[i.filename, i.file_size] for i in zf.infolist()],
    }


def test_zip_names_and_order_for_a_selection(files_app, tmp_path):
    as_, agent_dir = files_app
    _seed_tree(agent_dir, tmp_path)
    (agent_dir / "workspace" / "notes").mkdir()
    (agent_dir / "workspace" / "notes" / "w.md").write_text("shared notes")
    (agent_dir / "knowledge" / "a.md").write_text("ka")
    (agent_dir / "workspace" / "a.md").write_text("wa")
    (agent_dir / "workspace" / "proj" / ".env").write_text("K=V")
    editor = as_(_person("user-viewer2", "editor"))
    out = {
        # Nested and repeated paths drop out; equal base names get _1.
        "selection": _zip(editor, [
            "workspace/proj", "users/jim/workspace/notes", "workspace/notes", "knowledge/a.md",
            "workspace/a.md", "workspace/proj/sub/deep.md", "workspace/proj",
        ]),
        # One folder: its own name; links, engine state and token folders stay out.
        "whole-workspace": _zip(editor, ["workspace"]),
        "one-file": _zip(editor, ["workspace/top.md"]),
        "refused-config": _zip(editor, ["config/agent.md"]),
        "refused-other-user": _zip(editor, ["users/alex/workspace/a.md"]),
        "missing": _zip(editor, ["workspace/missing.md"]),
        "empty": _zip(editor, []),
    }
    check_golden("files/zip", out)


def _listing(root, under: str) -> list[str]:
    base = root / under
    return sorted(p.relative_to(root).as_posix() for p in base.rglob("*") if p.is_file())


def test_recover_bin_restore_names(files_app):
    from storage.files import recover_bin_store
    as_, agent_dir = files_app
    (agent_dir / "workspace").mkdir()
    (agent_dir / "config").mkdir()
    (agent_dir / "config" / "agent.md").write_text("persona")
    (agent_dir / "workspace" / "doc.txt").write_text("current")
    (agent_dir / "workspace" / "README").write_text("current")
    (agent_dir / "workspace" / "a" / "b").mkdir(parents=True)
    (agent_dir / "workspace" / "a" / "b" / "report.tar.gz").write_bytes(b"current")
    captures = [
        ("workspace/doc.txt", b"v1"),
        ("workspace/doc.txt", b"v2"),
        ("workspace/doc.txt", b"v3"),
        ("workspace/README", b"r1"),
        ("workspace/a/b/report.tar.gz", b"g1"),
        ("workspace/gone/new.md", b"n1"),
        ("config/prompt.md", b"p1"),
        ("users/alex/private.md", b"x1"),
    ]
    ids = [recover_bin_store.capture(AGENT, rel, data, "deleted")["entry_id"] for rel, data in captures]
    names = {eid: f"<entry-{i + 1}>" for i, eid in enumerate(ids)}
    admin = as_(_person("user-admin", "admin"))
    r = admin.post(f"/v1/agents/{AGENT}/recover-bin/restore",
                   json={"entry_ids": [*ids, "no-such-entry"]})
    body = r.json()
    masked = {
        "restored": [{**e, "entry_id": names[e["entry_id"]]} for e in body["restored"]],
        "renamed": [{**e, "entry_id": names[e["entry_id"]]} for e in body["renamed"]],
        "denied": [names.get(e, e) for e in body["denied"]],
    }
    check_golden("files/recover-bin-restore", {
        "status": r.status_code,
        "answer": masked,
        "workspace_after": _listing(agent_dir, "workspace"),
        "config_after": _listing(agent_dir, "config"),
    })
