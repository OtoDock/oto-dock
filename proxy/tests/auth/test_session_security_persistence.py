"""SecurityContext persistence + fail-closed permission gate.

The per-session ``SecurityContext`` is persisted to ``sessions/security_index.json``
so a session that SURVIVES a proxy crash on a satellite (and its background
sub-agents) keeps full path-policy enforcement after a restart. The permission
gate now DENIES a context-less session (a dead session, or a closed session whose
self-contained 24h JWT was replayed) instead of failing OPEN. The context carries
no secrets, so persisting it is not a credential leak.

Pure ``session_state`` + gate logic — no live daemon, no satellite.
"""

import asyncio
import dataclasses
import json
import sys
import time

import pytest

from tests._paths import PROXY_DIR

_proxy_root = str(PROXY_DIR)
if _proxy_root not in sys.path:
    sys.path.insert(0, _proxy_root)

from auth.path_policy import SecurityContext
from core import placement
from core.session import session_state
from tests._session_state import set_state

_PLACEMENT = placement.PlacementCapabilities(
    kind=placement.KIND_USER_REMOTE, label="Alice MBP",
    agents_dir="/home/alice/.oto-dock/agents", machine_id="mach-1",
    home_dir="/home/alice", allow_full_fs=False, os_user="alice", os="linux",
    user_dirs={"downloads": "/home/alice/Downloads"},
    device_grants={"computer", "browser"},
)


def _ctx(**over):
    base = dict(
        role="manager", username="alice", agent="demo", is_admin_agent=False,
        display_name="Alice A.", email="alice@example.com",
        placement=_PLACEMENT,
    )
    base.update(over)
    return SecurityContext(**base)


@pytest.fixture
def iso(tmp_path, monkeypatch):
    """Isolate the persistence file + the in-memory dicts for each test."""
    monkeypatch.setattr(session_state, "_SECURITY_INDEX", tmp_path / "security_index.json")
    monkeypatch.setattr(session_state, "_session_security", {})
    monkeypatch.setattr(session_state, "_session_security_ts", {})
    return tmp_path


# ── serialize / deserialize ────────────────────────────────────────────────

def test_serialize_is_json_safe_and_roundtrips(iso):
    ctx = _ctx()
    d = session_state._serialize_security_ctx(ctx)
    # the set field must become a JSON-safe list; the dict field survives
    assert isinstance(d["target_device_grants"], list)
    assert sorted(d["target_device_grants"]) == ["browser", "computer"]
    json.dumps(d)  # must not raise
    assert session_state._deserialize_security_ctx(d) == ctx  # set restored


def test_the_outside_facts_roundtrip(iso):
    """The picks an outside session was built with: the knowledge folders and
    the per-server grants come back as tuples (a pair's None stays None)."""
    ctx = _ctx(role="external", username="", principal="external", external_claim="phone:+1",
               outside_files_write=True, outside_web=False, outside_knowledge=("faq", "shared/lib"),
               outside_grants=(("crm", ("find", "list")), ("call-control-mcp", None), ("bare", ())))
    d = session_state._serialize_security_ctx(ctx)
    json.dumps(d)
    back = session_state._deserialize_security_ctx(json.loads(json.dumps(d)))
    assert back == ctx
    assert back.outside_grants[1] == ("call-control-mcp", None) and back.outside_grants[2] == ("bare", ())


def test_deserialize_tolerates_field_drift(iso):
    d = session_state._serialize_security_ctx(_ctx())
    d["some_future_field"] = "ignored"  # unknown key dropped
    del d["email"]                       # missing key → default ""
    back = session_state._deserialize_security_ctx(d)
    assert back.email == ""
    assert back.username == "alice"


# ── persist on warmup → reload on restart ──────────────────────────────────

def test_set_persists_and_load_repopulates(iso):
    ctx = _ctx()
    session_state.set_session_security("sess-1", ctx)
    assert session_state._SECURITY_INDEX.exists()
    # simulate a restart: drop memory, reload from disk
    session_state._session_security.clear()
    session_state._session_security_ts.clear()
    session_state.load_session_security()
    assert session_state.get_session_security("sess-1") == ctx


def test_one_entry_that_cannot_be_written_never_loses_the_others(iso, caplog):
    """The whole index used to fail on one entry the encoder refused: its
    neighbours on both sides are written, in their order."""
    first, last = _ctx(), _ctx(display_name="Last")
    session_state.set_session_security("sess-first", first)
    session_state._session_security["sess-bad"] = _ctx(display_name=object())
    session_state.set_session_security("sess-last", last)
    with caplog.at_level("WARNING"):
        session_state._save_session_security()
    saved = json.loads(session_state._SECURITY_INDEX.read_text())
    assert list(saved) == ["sess-first", "sess-last"]
    assert "skipped session sess-bad" in caplog.text
    session_state._session_security.clear()
    session_state.load_session_security()
    assert session_state.get_session_security("sess-first") == first
    assert session_state.get_session_security("sess-last") == last


def test_the_mode_and_the_floor_survive_a_restart(iso, monkeypatch):
    """The index keeps a session's permission mode (a change rewrites it) and
    its token floor, read back for its re-adoption (a word from before 1.9
    as its current one); a fresh registration of the id replaces what was
    reloaded."""
    monkeypatch.setattr(session_state, "_session_modes", {})
    set_state(monkeypatch, "_session_token_floor", {})
    monkeypatch.setattr(session_state, "_reloaded_state", {})
    session_state.register_session_state("sess-1", "ask", _ctx(), token_minted_at=1790000000)
    on_disk = json.loads(session_state._SECURITY_INDEX.read_text())["sess-1"]
    assert (on_disk["_mode"], on_disk["_floor"]) == ("ask", 1790000000)
    session_state.set_session_mode("sess-1", "plan")
    assert json.loads(session_state._SECURITY_INDEX.read_text())["sess-1"]["_mode"] == "plan"
    # A restart: memory gone, the index reloaded.
    session_state._session_security.clear()
    session_state._session_modes.clear()
    session_state._session_token_floor.clear()
    session_state.load_session_security()
    assert session_state.reloaded_state("sess-1") == ("plan", 1790000000)
    # The load rewrote the index: a second restart before the machine
    # reports still finds them.
    on_disk = json.loads(session_state._SECURITY_INDEX.read_text())["sess-1"]
    assert (on_disk["_mode"], on_disk["_floor"]) == ("plan", 1790000000)
    # Until re-adopted, the session answers in its kept mode, and a token
    # of an earlier life of its id is refused against the kept floor.
    assert session_state.get_session_mode("sess-1") == "plan"
    monkeypatch.setattr(session_state, "session_is_live", lambda sid: True)
    assert session_state.session_token_refusal({"sid": "sess-1", "iat": 1789999999}) == "stale"
    assert session_state.session_token_refusal({"sid": "sess-1", "iat": 1790000000}) == ""
    session_state.restore_session_state("sess-1", "plan", 1790000000)
    assert session_state.get_session_mode("sess-1") == "plan"
    assert session_state._session_token_floor["sess-1"] == 1790000000
    assert session_state.reloaded_state("sess-1") == ("", 0)


def test_an_older_index_reloads_with_no_mode_and_no_floor(iso, monkeypatch):
    monkeypatch.setattr(session_state, "_reloaded_state", {})
    set_state(monkeypatch, "_session_token_floor", {"sess-1": 5})
    d = {**session_state._serialize_security_ctx(_ctx()), "_saved_at": time.time()}
    session_state._SECURITY_INDEX.write_text(json.dumps({"sess-1": d}))
    session_state.load_session_security()
    assert session_state.reloaded_state("sess-1") == ("", 0)
    session_state.restore_session_state("sess-1", "ask", 0)
    assert "sess-1" not in session_state._session_token_floor  # no floor, as before


def test_close_deletes_from_disk(iso):
    session_state.set_session_security("sess-1", _ctx())
    session_state.set_session_security("sess-2", _ctx())
    session_state.cleanup_session_permission_state("sess-1")
    assert session_state.get_session_security("sess-1") is None
    # on disk, compact, the moment the close returns (even on a loop)
    assert "sess-1" not in json.loads(session_state._SECURITY_INDEX.read_text())
    assert "\n" not in session_state._SECURITY_INDEX.read_text()
    # a replayed JWT after close finds nothing even across a restart
    session_state.load_session_security()
    assert session_state.get_session_security("sess-1") is None


def test_load_prunes_entries_older_than_jwt_ttl(iso):
    session_state.set_session_security("fresh", _ctx())
    session_state.set_session_security("stale", _ctx(username="bob"))
    raw = json.loads(session_state._SECURITY_INDEX.read_text())
    raw["stale"]["_saved_at"] = time.time() - (session_state._SECURITY_TTL_S + 60)
    session_state._SECURITY_INDEX.write_text(json.dumps(raw))
    session_state._session_security.clear()
    session_state._session_security_ts.clear()
    session_state.load_session_security()
    assert session_state.get_session_security("fresh") is not None
    assert session_state.get_session_security("stale") is None
    assert "stale" not in json.loads(session_state._SECURITY_INDEX.read_text())


def test_refresh_allow_full_fs_repersists(iso):
    session_state.set_session_security(
        "sess-1", _ctx(placement=dataclasses.replace(_PLACEMENT, allow_full_fs=False)))
    assert session_state.refresh_target_allow_full_fs("mach-1", True) == 1
    session_state._session_security.clear()
    session_state._session_security_ts.clear()
    session_state.load_session_security()
    assert session_state.get_session_security("sess-1").placement.allow_full_fs is True


def test_refresh_device_grants_repersists(iso):
    session_state.set_session_security(
        "sess-1", _ctx(placement=dataclasses.replace(_PLACEMENT, device_grants={"computer"})))
    assert session_state.refresh_target_device_grants("mach-1", {"computer", "app"}) == 1
    session_state._session_security.clear()
    session_state._session_security_ts.clear()
    session_state.load_session_security()
    assert session_state.get_session_security("sess-1").placement.device_grants == {"computer", "app"}


def test_corrupt_index_does_not_crash_load(iso):
    session_state._SECURITY_INDEX.write_text("{not valid json")
    session_state.load_session_security()  # must not raise
    assert session_state._session_security == {}


# ── fail-closed permission gate ────────────────────────────────────────────

def test_gate_denies_when_no_security_context(iso):
    """No context = dead/replayed session → deny (was fail-open skip → allow)."""
    from api.hooks.hooks import decide_tool_permission
    out = asyncio.run(decide_tool_permission("ghost-sess", "Read", {"file_path": "/etc/passwd"}))
    assert out["decision"] == "deny"


def test_gate_proceeds_when_context_present(iso, monkeypatch):
    """A live (admin/local) context passes Pass-1; dontAsk auto-approves in Pass-2."""
    from api.hooks import hooks
    session_state._sessions["live-sess"] = {"client_type": "dashboard"}
    session_state._session_security["live-sess"] = _ctx(
        role="admin", is_admin_agent=True, placement=placement.LOCAL_PLACEMENT,
    )
    session_state.set_session_mode("live-sess", "dontAsk")
    try:
        out = asyncio.run(
            hooks.decide_tool_permission("live-sess", "mcp__demo__do_thing", {})
        )
        assert out["decision"] == "allow"
    finally:
        session_state._sessions.pop("live-sess", None)
        session_state._session_modes.pop("live-sess", None)


# ── the placement keys ────────────────────────────────

_INDEX_KEYS = {
    "target_kind", "target_label", "target_agents_dir", "target_machine_id", "target_home_dir",
    "target_allow_full_fs", "target_claude_runtime_root", "target_os_user", "target_os",
    "target_user_dirs", "target_device_grants", "target_otodock_dir", "target_mcps_dir",
    "target_unresolved_home_dir", "target_unresolved_otodock_dir", "target_own_copy",
    "target_session_homes", "target_satellite_version", "target_exit_port", "target_exit_ok",
    "target_exit_why", "target_exit_upstream", "target_has_display",
}


def test_the_index_spells_the_placement_under_its_own_keys():
    """The persisted document carries the frozen ``target_*`` keys and no
    ``placement`` object: a pre-upgrade proxy reads it, a pre-upgrade file
    loads."""
    d = session_state._serialize_security_ctx(_ctx())
    assert "placement" not in d
    assert {k for k in d if k.startswith("target_")} == _INDEX_KEYS
    assert d["target_kind"] == placement.KIND_USER_REMOTE and d["target_machine_id"] == "mach-1"
    assert d["target_os"] == "linux" and d["target_allow_full_fs"] is False
    back = session_state._deserialize_security_ctx(json.loads(json.dumps(d)))
    assert back == _ctx() and back.placement == _PLACEMENT


_WHOLE = placement.PlacementCapabilities(
    kind=placement.KIND_COMPUTE, machine_id="mach-2", label="Box", os="linux", satellite_version="0.5.201",
    exit_port=7443, exit_ok=True, exit_why="socks", exit_upstream=True, home_dir="/home/box",
    agents_dir="/srv/agents", os_user="box", allow_full_fs=True, claude_runtime_root="/tmp/claude-1000",
    user_dirs={"desktop": "/home/box/Desktop"}, device_grants={"browser"}, has_display=True,
    reported_otodock_dir="/home/box/.oto-dock", mcps_dir="/home/box/.oto-dock/mcps",
    unresolved_home_dir="/h", unresolved_otodock_dir="/h/.oto-dock", own_copy=True,
    session_homes=frozenset({".codex", ".claude"}))


def test_every_field_a_machine_reports_comes_back():
    """Each with a value of its own, so a field the index does not keep shows."""
    import dataclasses
    default = placement.PlacementCapabilities()
    assert [f.name for f in dataclasses.fields(_WHOLE)
            if getattr(_WHOLE, f.name) == getattr(default, f.name)] == []
    d = json.loads(json.dumps(session_state._serialize_security_ctx(_ctx(placement=_WHOLE))))
    assert session_state._deserialize_security_ctx(d).placement == _WHOLE
    assert d["target_session_homes"] == [".claude", ".codex"]


#: The sixteen placement keys 2.0.0's codec wrote (``3f8e088bc``), by the names it wrote.
_KEYS_2_0_0 = ("target_kind", "target_label", "target_agents_dir", "target_machine_id", "target_home_dir",
               "target_allow_full_fs", "target_claude_runtime_root", "target_os_user", "target_os",
               "target_user_dirs", "target_device_grants", "target_otodock_dir", "target_mcps_dir",
               "target_unresolved_home_dir", "target_unresolved_otodock_dir", "target_own_copy")


@pytest.mark.parametrize("kind, machine_id", [(placement.KIND_COMPUTE, "mach-2"),
                                              (placement.KIND_ADMIN_REMOTE, "mach-3")],
                         ids=("compute", "paired"))
def test_a_record_of_before_the_machines_homes_and_exit_reads_their_defaults(kind, machine_id):
    """A record 2.0.0 wrote (its sixteen ``target_*`` keys, by their own
    names) is placed where it was, a compute session's and a paired
    computer's alike; and one whose keys are there with no value, as the
    rest are read."""
    import dataclasses
    d = session_state._serialize_security_ctx(_ctx(placement=dataclasses.replace(
        _WHOLE, kind=kind, machine_id=machine_id)))
    record = {k: v for k, v in d.items() if not k.startswith("target_")}
    record.update({k: d[k] for k in _KEYS_2_0_0})
    older = session_state._deserialize_security_ctx(record).placement
    assert (older.session_homes, older.satellite_version, older.exit_port, older.exit_ok, older.exit_why,
            older.exit_upstream, older.has_display) == (frozenset(), "", 0, False, "", False, None)
    assert older.kind == kind and older.machine_id == machine_id and older.own_copy is True
    empty = session_state._deserialize_security_ctx(
        {**d, "target_session_homes": None, "target_satellite_version": None, "target_exit_why": None}).placement
    assert (empty.session_homes, empty.satellite_version, empty.exit_why) == (frozenset(), "", "")


def test_a_session_taken_back_has_the_home_its_start_had(tmp_path):
    """Named by the machine's report, which the record keeps."""
    from core.sandbox.session_config_dir import session_home_for
    sid = "11111111-2222-3333-4444-555555555555"
    ctx = _ctx(placement=_WHOLE)
    home = session_home_for(tmp_path / ".claude", sid, execution_path="claude-code-cli", ctx=ctx)
    back = session_state._deserialize_security_ctx(json.loads(json.dumps(session_state._serialize_security_ctx(ctx))))
    assert home and session_home_for(tmp_path / ".claude", sid, execution_path="claude-code-cli", ctx=back) == home


def test_a_pre_upgrade_document_loads_with_its_placement_intact():
    """A file written before the descriptor: the ten keys, no ``target_os``
    (the family is inferred from the paths, as it always was), no
    ``placement`` key."""
    doc = {
        "role": "manager", "username": "alice", "agent": "demo", "is_admin_agent": False,
        "target_kind": "user_remote", "target_label": "Alice MBP", "target_machine_id": "mach-1",
        "target_agents_dir": "/Users/alice/.oto-dock/agents", "target_home_dir": "/Users/alice",
        "target_allow_full_fs": True, "target_os_user": "alice", "target_claude_runtime_root": "",
        "target_user_dirs": None, "target_device_grants": ["computer"],
    }
    ctx = session_state._deserialize_security_ctx(doc)
    p = ctx.placement
    assert p.user_paired and p.machine_id == "mach-1" and p.label == "Alice MBP"
    assert p.allow_full_fs is True and p.device_grants == {"computer"} and p.user_dirs == {}
    assert p.os == "" and p.os_family == "darwin"
    # a document with none of the keys is a local session
    assert session_state._deserialize_security_ctx(
        {"role": "viewer", "username": "", "agent": "a", "is_admin_agent": False}).placement.kind == placement.KIND_LOCAL



def test_an_expired_context_is_reported_expired(iso, monkeypatch):
    session_state.set_session_security("sess-1", _ctx())
    assert session_state.security_context_expired("sess-1") is False
    session_state._session_security_ts["sess-1"] = time.time() - session_state._SECURITY_TTL_S - 1
    assert session_state.security_context_expired("sess-1") is True
    assert session_state.security_context_expired("sess-none") is False


def test_a_replay_mark_ages_out_and_a_new_life_voids_it(iso, monkeypatch):
    monkeypatch.setattr(session_state, "_sessions", {})
    monkeypatch.setattr(session_state, "_save_sessions", lambda: None)
    session_state.mark_recover_pending("sess-9")
    assert session_state._sessions["sess-9"]["last_active"]  # pruned with its entry
    set_state(monkeypatch, "session_is_held", lambda sid: False)
    session_state.register_session_state("sess-9", "ask", None)
    assert session_state.take_recover_pending("sess-9") is False
