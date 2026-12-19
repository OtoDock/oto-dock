"""Characterization of what a community agent template seeds
(``services/community/community_agent_installer.py``): the tasks with their
pins and modes, the triggers with their paired tasks, the notifications, the
dashboards and checks and the files a fixture template's install writes for its
installer, what a later member gets when they join, and the answers of
``task_pin_problem`` and ``resolve_task_pins`` over a set of pins. A module
split moves these bodies to other modules, and every row and file here stays
the same; a change of an answer records its golden again, with the reason in
the commit. Only the boundaries are faked, where they live: the community
catalog's registry, the installed manifests (the manifest store), the
notification sink and the disk's flush."""
import asyncio
import json
import os
from pathlib import Path

import pytest

import config
from core.session import session_state
from services.community import community_agent_installer as cai, community_catalog
from services.community.community_agent_template_store import load_template_from_dir
from services.mcp import mcp_manifest_store
from services.notifications import notification_manager
from storage import database as db
from storage.agents import agent_store
from storage.billing import subscription_store
from storage.identity import db_users
from storage.pg import get_conn
from tests.fixtures.characterization.golden_master import check_golden

AGENT = "char-desk"
TEMPLATE = "char-desk-tpl"
INSTALLER = "user-admin"
VIEWER = "user-viewer"
EDITOR = "user-viewer2"
RUN_AT = "2031-01-06T09:00:00Z"

_TASKS = [
    {"slug": "digest", "description": "Morning digest", "scope": "agent", "prompt": "Write the digest.",
     "schedule": {"type": "cron", "cron": "0 8 * * 1-5"}, "default_state": "active",
     "notification_mode": "auto", "audience": "viewer", "override_model": "claude-opus-5",
     "layer": "claude-code-cli", "permission_mode": "autoReview", "timeout_seconds": 900},
    {"slug": "sweep", "description": "Hourly sweep", "scope": "agent", "prompt": "Sweep.",
     "schedule": {"type": "interval", "interval_seconds": 3600}, "layer": "direct-llm",
     "permission_mode": "autoReview"},
    {"slug": "kickoff", "scope": "agent", "prompt": "Kick off.",
     "schedule": {"type": "run_at", "run_at": RUN_AT}, "default_state": "active",
     "override_model": "no-such-model", "layer": "claude-code-cli"},
    {"slug": "my-brief", "description": "My brief", "scope": "user", "prompt": "Brief me.",
     "schedule": {"type": "cron", "cron": "30 7 * * *"}, "default_state": "active",
     "override_model": "claude-sonnet-5-5"},
    {"slug": "mgr-review", "description": "Manager review", "scope": "user", "prompt": "Review.",
     "schedule": {"type": "cron", "cron": "0 17 * * 5"}, "roles": ["manager"]},
    {"slug": "editors-weekly", "description": "Editors' weekly", "scope": "user", "prompt": "Weekly.",
     "schedule": {"type": "interval", "interval_seconds": 604800}, "roles": ["editor", "manager"],
     "permission_mode": "autoReview", "audience": "manager"},
    {"slug": "opt-in", "description": "Opt in", "scope": "user", "prompt": "Only when asked.",
     "schedule": {"type": "cron", "cron": "0 12 * * *"}, "auto_create_for_new_users": False},
]
_TRIGGERS = [
    {"slug": "on-deploy", "description": "A deploy landed", "scope": "agent", "prompt": "Check the deploy.",
     "default_state": "active", "audience": "manager"},
    {"slug": "on-mail", "description": "Mail came", "scope": "user", "prompt": "Sort the mail.",
     "auto_create_for_new_users": True},
    {"slug": "mgr-hook", "scope": "user", "prompt": "Manager hook.", "default_state": "active",
     "auto_create_for_new_users": True, "roles": ["manager"]},
    {"slug": "manual-hook", "scope": "user", "prompt": "Only by hand."},
]
_NOTIFICATIONS = [
    {"slug": "weekly", "title": "Weekly review", "body": "Open the desk.", "scope": "agent",
     "schedule": {"type": "cron", "cron": "0 9 * * 1"}},
    {"slug": "launch", "title": "Launch day", "body": "It is launch day.", "scope": "agent",
     "schedule": {"type": "run_at", "run_at": RUN_AT}, "default_state": "paused"},
    {"slug": "nudge", "title": "Daily nudge", "body": "Look at your queue.", "scope": "user",
     "schedule": {"type": "interval", "interval_seconds": 86400}},
    {"slug": "mgr-note", "title": "Manager note", "body": "Approve the week.", "scope": "user",
     "schedule": {"type": "cron", "cron": "0 8 * * 1"}, "roles": ["manager"]},
    {"slug": "off", "title": "Off", "body": "Never seeded.", "scope": "user",
     "schedule": {"type": "cron", "cron": "0 8 * * 1"}, "auto_create_for_new_users": False},
]
_DASHBOARDS = [
    {"slug": "team-board", "title": "Team board", "file": "team.html", "visibility": "agent"},
    {"slug": "my-board", "title": "My board", "file": "my.html", "visibility": "user"},
    {"slug": "mgr-board", "file": "mgr.html", "visibility": "user", "auto_pin_for_new_users": False},
    {"slug": "blank", "file": "blank.html", "visibility": "agent"},
]
_CHECKS = {
    "lint": ({"name": "lint", "description": "Lint the change", "mandatory": True, "applies": ["chats"],
              "script": {"run": "lint.sh", "timeout": 60}}, "#!/bin/sh\nexit 0\n"),
    "tidy": ({"name": "tidy", "description": "Keep it tidy", "mandatory": True,
              "script": {"run": "tidy.sh"}}, "#!/bin/sh\necho tidy\n"),
    "review": ({"name": "review", "judge": {"rubric": "Is it right?", "engine": "claude-code-cli", "model": "gpt-6.2-sol"}}, None),
}


def _write(root: Path, rel: str, content) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content if isinstance(content, str) else json.dumps(content))


def _template_dir(tmp_path: Path, slug: str = TEMPLATE, *, tasks=None, extra: dict | None = None) -> Path:
    """A template folder: the full fixture, or only ``tasks`` when given."""
    root = tmp_path / slug
    files = {
        "agent.json": {"schema_version": "1", "slug": slug, "display_name": "Char Desk",
                       "description": "A desk for the characterization.", "color": "#10B981",
                       "version": "1.2.0", "collaborative": True, **(extra or {})},
        "agent.md": "# The desk\n",
        "README.md": "# Char Desk\n",
        "mcps.json": {"required": []},
        "tasks.json": {"tasks": tasks if tasks is not None else _TASKS},
    }
    if tasks is None:
        files.update({
            "triggers.json": {"triggers": _TRIGGERS},
            "notifications.json": {"notifications": _NOTIFICATIONS},
            "dashboards.json": {"dashboards": _DASHBOARDS},
            "dashboards/team.html": "<h1>{agent_slug} team</h1>",
            "dashboards/my.html": "<h1>Mine on {agent_slug}</h1>",
            "dashboards/mgr.html": "<h1>Managers</h1>",
            "dashboards/blank.html": "  \n",
            "setup.md": "Set up {agent_slug} before its first run.\n",
            "user-setup.md": "Welcome to {agent_slug}: tell it your hours.\n",
            "context/notes.md": "Notes for {agent_slug}.\n",
            "context/team/roster.md": "The roster.\n",
        })
        for name, (doc, script) in _CHECKS.items():
            files[f"checks/{name}/check.json"] = doc
            if script is not None:
                files[f"checks/{name}/{doc['script']['run']}"] = script
    for rel, content in files.items():
        _write(root, rel, content)
    return root


@pytest.fixture
def world(monkeypatch):
    """The people (with their usernames), the models the engines offer, an
    empty catalog and no installed MCP; the notifications sent."""
    for sub, email, name, role in ((INSTALLER, "admin@test.com", "Admin User", "admin"),
                                   (VIEWER, "viewer@test.com", "Viewer User", "member"),
                                   (EDITOR, "viewer2@test.com", "Viewer Two", "member")):
        db_users.upsert_user(sub, email, name, role)
    subscription_store.add_model("claude-code-cli", "claude-opus-5-5", "Opus 5.5")
    subscription_store.add_model("claude-code-cli", "claude-sonnet-5-5", "Sonnet 5.5")
    subscription_store.add_model("codex-cli", "gpt-6.2-sol", "GPT 6.2 Sol")
    sent: list[dict] = []

    async def _fire(**fields):
        sent.append(fields)

    async def _registry():
        return {"mcps": []}

    monkeypatch.setattr(notification_manager, "fire_notification", _fire)
    monkeypatch.setattr(community_catalog, "fetch_registry", _registry)
    monkeypatch.setattr(mcp_manifest_store, "_manifests", {})
    # The disk's flush: every file is written the same without it, and on a
    # busy disk it is most of an install's time.
    monkeypatch.setattr(os, "fsync", lambda fd: None)
    return sent


@pytest.fixture
def installed(world, tmp_path):
    """The fixture template installed by an admin, who consented to one check."""
    template = load_template_from_dir(_template_dir(tmp_path))
    lint = next(c for c in template.checks if c.name == "lint")
    envelope = asyncio.run(cai.install_from_extracted_template(
        template=template, target_slug=AGENT, installer_user_sub=INSTALLER,
        installer_role="admin", source_label=TEMPLATE,
        check_consent={"lint": lint.sig}, consent_by=INSTALLER))
    return envelope


def _rows(sql: str, *args, key=("id",)) -> list[dict]:
    """The rows, sorted here by ``key`` (never by the database's collation)."""
    with get_conn() as conn:
        rows = [dict(r) for r in conn.execute(sql, args).fetchall()]
    return sorted(rows, key=lambda r: tuple(str(r[k]) for k in key))


def _tasks(created_by: str | None = None) -> list[dict]:
    rows = _rows(
        "SELECT id, name, prompt, llm_mode, task_type, schedule, run_at, interval_seconds,"
        " timeout_seconds, enabled, created_by, scope, user_tz, notification_mode, notify_severity,"
        " notify_audience, community_template, community_template_item_slug, override_model,"
        " override_execution_path, permission_mode FROM dynamic_tasks WHERE agent = %s",
        AGENT)
    return [r for r in rows if created_by is None or r["created_by"] == created_by]


def _triggers(created_by: str | None = None) -> list[dict]:
    rows = _rows(
        "SELECT id, slug, name, scope, created_by, task_id, enabled, notify_enabled, notify_audience,"
        " community_template, community_template_item_slug FROM triggers WHERE agent = %s",
        AGENT)
    return [r for r in rows if created_by is None or r["created_by"] == created_by]


def _notifications(created_by: str | None = None) -> list[dict]:
    rows = _rows(
        "SELECT id, title, body, severity, scope, target, source, source_id, notification_type,"
        " schedule, run_at, interval_seconds, created_by, enabled, agent_slug, audience,"
        " community_template, community_template_item_slug FROM notifications"
        " WHERE agent_slug = %s", AGENT)
    return [r for r in rows if created_by is None or r["created_by"] == created_by]


def _pins(owner: str | None = None) -> list[dict]:
    rows = _rows(
        "SELECT owner_sub, username, slug, title, rel_path, actions, kind, hidden FROM pinned_apps"
        " WHERE agent = %s", AGENT, key=("username", "slug"))
    return [r for r in rows if owner is None or r["owner_sub"] == owner]


def _files(under: str = "") -> dict[str, str]:
    """The agent's files (under ``under``) with their text."""
    root = config.AGENTS_DIR / AGENT
    base = root / under if under else root
    if not base.exists():
        return {}
    return {str(p.relative_to(root)): p.read_text() for p in sorted(base.rglob("*")) if p.is_file()}


# ── the install ────────────────────────────────────────────────────────

def test_the_install_answer_and_its_notice(installed, world):
    """The answer (the agent's own row is the agent store's), the task pins
    the record keeps for every later seed, and the setup notice."""
    record = agent_store.get_community_template_data(AGENT)
    check_golden("community-agent-installer/install-answer", {
        "envelope": {k: v for k, v in installed.items() if k != "agent"},
        "record_task_pins": [{k: t[k] for k in ("slug", "override_model", "layer", "permission_mode")}
                             for t in record["tasks"]],
        "record_core_mcps": record["core_mcps"],
        "sent": world,
    })


def test_a_second_agent_from_the_same_template(installed, tmp_path):
    """The same person installs the template again as another agent: what
    that second install answers and the trigger rows it holds."""
    second = "char-desk-two"
    envelope = asyncio.run(cai.install_from_extracted_template(
        template=load_template_from_dir(_template_dir(tmp_path / "again")), target_slug=second,
        installer_user_sub=INSTALLER, installer_role="admin", source_label=TEMPLATE))
    check_golden("community-agent-installer/install-second-agent", {
        "counts": {k: envelope[k] for k in ("seeded_tasks", "seeded_triggers", "seeded_notifications",
                                            "seeded_dashboards")},
        "triggers": _rows("SELECT id, task_id FROM triggers WHERE agent = %s", second),
        "trigger_tasks": _rows("SELECT id FROM dynamic_tasks WHERE agent = %s AND task_type = 'trigger'",
                               second),
    })


def test_the_rows_an_install_seeds(installed):
    """The tasks (with their pins and modes), the triggers with their paired
    tasks, and the notifications: the agent's and the installer's own."""
    check_golden("community-agent-installer/install-rows", {
        "tasks": [t for t in _tasks() if t["task_type"] != "trigger"],
        "triggers": _triggers(),
        "paired_tasks": [t for t in _tasks() if t["task_type"] == "trigger"],
        "notifications": _notifications(),
    })


def test_the_dashboards_checks_and_files_an_install_writes(installed):
    files = _files()
    check_golden("community-agent-installer/install-files", {
        "pins": _pins(),
        "checks": _rows("SELECT owner, name, doc, doc_sha256, script_sha256, mandatory, applies, updated_by"
                        " FROM agent_checks WHERE agent = %s", AGENT, key=("owner", "name")),
        "files": files,
    })


# ── a later member ─────────────────────────────────────────────────────

def _join(sub: str, role: str) -> dict:
    db.add_user_agent(sub, AGENT, role, INSTALLER)
    return {
        "counts": cai.on_user_added_to_agent(AGENT, sub, role),
        "again": cai.on_user_added_to_agent(AGENT, sub, role),
        "tasks": _tasks(sub),
        "triggers": _triggers(sub),
        "notifications": _notifications(sub),
        "pins": _pins(sub),
        "user_files": _files(f"users/{db_users.get_username_by_sub(sub)}"),
    }


def test_what_later_members_get(installed, monkeypatch):
    """A viewer, and an editor whose dashboard reported a zone (their own
    tasks take it); each joined twice."""
    monkeypatch.setitem(session_state._user_tz, EDITOR, "Europe/Athens")
    check_golden("community-agent-installer/join", {
        "viewer": _join(VIEWER, "viewer"), "editor": _join(EDITOR, "editor")})


def test_the_user_setup_file_on_attach(world, tmp_path):
    """An agent made by hand with the canonical file: the join seeds the
    person's copy once, a person with no username gets none, and the opt-out
    seeds nothing; the agent's template items stay out of it."""
    agent_store.create_agent(AGENT, "Char Desk", created_by=INSTALLER)
    root = config.AGENTS_DIR / AGENT
    _write(root, "config/user-setup.md", "Hand-written welcome.\n")
    db_users.upsert_user("user-nameless", "nameless@test.com", "", "member")
    with get_conn() as conn:
        conn.execute("UPDATE users SET username = NULL WHERE sub = %s", ("user-nameless",))
        conn.commit()
    got = {
        "a viewer": cai.on_user_added_to_agent(AGENT, VIEWER, "viewer"),
        "the viewer again": cai.on_user_added_to_agent(AGENT, VIEWER, "viewer"),
        "an editor who opted out": cai.on_user_added_to_agent(AGENT, EDITOR, "editor", seed_user_setup=False),
        "a person with no username": cai.on_user_added_to_agent(AGENT, "user-nameless", "viewer"),
    }
    (root / "config" / "user-setup.md").unlink()
    got["a manager when the canonical file is gone"] = cai.on_user_added_to_agent(AGENT, INSTALLER, "manager")
    check_golden("community-agent-installer/user-setup", {"answers": got, "files": _files("users")})


# ── the task pins ──────────────────────────────────────────────────────

@pytest.fixture
def pin_agents(world):
    """An agent on Claude Code with Codex beside it, and one on the Direct
    engine alone; Sonnet 5.5 turned off for Claude Code."""
    agent_store.create_agent("char-pins", "Pins", execution_path="claude-code-cli",
                             execution_paths=["codex-cli"])
    agent_store.create_agent("char-direct", "Direct", execution_path="direct-llm")
    sonnet = next(m for m in subscription_store.list_models("claude-code-cli")
                  if m["model_id"] == "claude-sonnet-5-5")
    subscription_store.update_model(sonnet["id"], enabled=False)


_PINS = [
    (None, None), ("", ""),
    (None, "claude-code-cli"), (None, "codex-cli"), (None, "direct-llm"), (None, "no-such-engine"),
    ("claude-opus-5-5", "claude-code-cli"), ("claude-opus-5", "claude-code-cli"),
    ("claude-sonnet-5-5", "claude-code-cli"), ("gpt-6.2-sol", "claude-code-cli"),
    ("gpt-6.2-sol", None), ("claude-opus-5", None), ("no-such-model", None),
    ("claude-opus-5-5", "direct-llm"), ("claude-opus-5-5", "no-such-engine"),
]


@pytest.mark.parametrize("agent", ["char-pins", "char-direct"])
def test_the_task_pin_problem_per_pin(pin_agents, agent):
    """Each pin (model, engine) on the agent."""
    got = {f"model {model!r}, engine {layer!r}": cai.task_pin_problem(agent, model, layer)
           for model, layer in _PINS}
    check_golden(f"community-agent-installer/task-pin-problem-{agent}", got)


@pytest.mark.parametrize("agent", ["char-pins", "char-direct"])
def test_the_resolved_task_pins(pin_agents, tmp_path, agent):
    """A template whose pins all hold, and one with every kind of problem."""
    def _task(slug, **over):
        return {"slug": slug, "scope": "agent", "prompt": "p",
                "schedule": {"type": "cron", "cron": "0 8 * * *"}, **over}

    clean = [_task("plain"), _task("pinned", override_model="claude-opus-5-5", layer="claude-code-cli"),
             _task("auto", permission_mode="autoReview")]
    mixed = [
        _task("plain"),
        _task("retired", override_model="claude-opus-5", layer="claude-code-cli"),
        _task("model-only", override_model="gpt-6.2-sol"),
        _task("turned-off", override_model="claude-sonnet-5-5", layer="claude-code-cli"),
        _task("no-engine", layer="direct-llm"),
        _task("auto-on-codex", layer="codex-cli", permission_mode="autoReview"),
        _task("auto-unpinned", permission_mode="autoReview"),
        _task("bad-pin-and-auto", override_model="no-such-model", layer="claude-code-cli",
              permission_mode="autoReview"),
    ]
    got = {}
    for label, tasks in (("a clean template", clean), ("a mixed template", mixed)):
        template = load_template_from_dir(_template_dir(tmp_path / label.replace(" ", "-"), tasks=tasks))
        resolved, notes = cai.resolve_task_pins(agent, template)
        got[label] = {
            "unchanged": resolved is template,
            "tasks": [{"slug": t.slug, "override_model": t.override_model, "layer": t.layer,
                       "permission_mode": t.permission_mode} for t in resolved.tasks],
            "notes": notes,
        }
    check_golden(f"community-agent-installer/resolve-task-pins-{agent}", got)
