"""Bearer-allowlist tests — storage + matcher + manifest validator
+ runtime injector.

Storage tests hit the real PG (entries are namespaced by random provider
ids so they don't collide). Matcher + validator + injector are pure
functions exercised with synthetic inputs.
"""

import uuid

import pytest

from services.mcp import mcp_registry
from storage.identity import bearer_allowlist


def _fresh_provider() -> str:
    return f"test-provider-{uuid.uuid4().hex[:8]}"


# ---------------------------------------------------------------------------
# Storage CRUD + matcher
# ---------------------------------------------------------------------------


class TestAllowlistStorage:
    def test_add_and_list(self):
        p = _fresh_provider()
        bearer_allowlist.add_allowed(p, "mcp.example.com", "test")
        entries = bearer_allowlist.list_allowed()
        match = [e for e in entries if e["provider_id"] == p]
        assert len(match) == 1
        assert match[0]["host_pattern"] == "mcp.example.com"
        assert match[0]["added_by"] == "test"
        bearer_allowlist.delete_allowed(match[0]["id"])

    def test_idempotent_add(self):
        p = _fresh_provider()
        id1 = bearer_allowlist.add_allowed(p, "host.example.com")
        id2 = bearer_allowlist.add_allowed(p, "host.example.com")
        assert id1 == id2  # upsert
        entries = [e for e in bearer_allowlist.list_allowed()
                   if e["provider_id"] == p]
        assert len(entries) == 1
        bearer_allowlist.delete_allowed(id1)

    def test_delete_missing_returns_false(self):
        assert bearer_allowlist.delete_allowed(999_999_999) is False

    def test_delete_existing_returns_true(self):
        p = _fresh_provider()
        row_id = bearer_allowlist.add_allowed(p, "host.example.com")
        assert bearer_allowlist.delete_allowed(row_id) is True
        # second delete is a no-op
        assert bearer_allowlist.delete_allowed(row_id) is False


class TestAllowlistMatcher:
    @pytest.fixture
    def seeded_provider(self):
        p = _fresh_provider()
        ids = [
            bearer_allowlist.add_allowed(p, "mcp.example.com"),
            bearer_allowlist.add_allowed(p, "*.linear.app"),
        ]
        yield p
        for i in ids:
            bearer_allowlist.delete_allowed(i)

    def test_exact_host_matches(self, seeded_provider):
        assert bearer_allowlist.is_host_allowed(
            seeded_provider, "mcp.example.com",
        ) is True

    def test_wrong_host_rejected(self, seeded_provider):
        assert bearer_allowlist.is_host_allowed(
            seeded_provider, "evil.example.com",
        ) is False

    def test_wildcard_matches_subdomain(self, seeded_provider):
        assert bearer_allowlist.is_host_allowed(
            seeded_provider, "mcp.linear.app",
        ) is True
        assert bearer_allowlist.is_host_allowed(
            seeded_provider, "api.linear.app",
        ) is True

    def test_only_an_mcps_row_counts_for_mcp_row_allows(self, seeded_provider):
        """What waits for an Allow ignores an admin's rows: only a row an MCP
        owns covers a host there, wildcards and case as the gateway reads them."""
        assert not bearer_allowlist.mcp_row_allows(seeded_provider, "mcp.example.com")
        bearer_allowlist.set_mcp_hosts("matcher-test-mcp", approved={(seeded_provider, "*.vendor.example"): "catalog"},
                                       live={(seeded_provider, "*.vendor.example")}, by="catalog")
        try:
            assert bearer_allowlist.mcp_row_allows(seeded_provider, "API.vendor.example")
            assert not bearer_allowlist.mcp_row_allows(seeded_provider, "vendor.example")
            assert not bearer_allowlist.mcp_row_allows("another-provider", "api.vendor.example")
        finally:
            bearer_allowlist.forget_mcp("matcher-test-mcp")

    def test_wildcard_does_not_match_apex(self, seeded_provider):
        # `*.linear.app` does NOT match `linear.app` itself (fnmatch behavior).
        assert bearer_allowlist.is_host_allowed(
            seeded_provider, "linear.app",
        ) is False

    def test_wildcard_does_not_match_unrelated_domain(self, seeded_provider):
        assert bearer_allowlist.is_host_allowed(
            seeded_provider, "linear.app.evil.com",
        ) is False  # Wait — this actually MATCHES fnmatch "*.linear.app"
        # Confirm fnmatch behavior: `*.linear.app` is ANY characters
        # (including dots) ending in `.linear.app`. So `linear.app.evil.com`
        # does NOT end in `.linear.app` — correctly rejected.

    def test_case_insensitive_host(self, seeded_provider):
        assert bearer_allowlist.is_host_allowed(
            seeded_provider, "MCP.EXAMPLE.COM",
        ) is True

    def test_unknown_provider_rejected(self):
        assert bearer_allowlist.is_host_allowed(
            "ghost-provider-xyz", "mcp.example.com",
        ) is False

    def test_empty_inputs_rejected(self):
        assert bearer_allowlist.is_host_allowed("", "x") is False
        assert bearer_allowlist.is_host_allowed("x", "") is False


# ---------------------------------------------------------------------------
# Manifest validator — bearer_required gates
# ---------------------------------------------------------------------------


class TestManifestValidator:
    def test_bearer_required_without_proposed_hosts_rejected(self):
        with pytest.raises(ValueError, match="proposed_hosts"):
            mcp_registry._validate_oauth_services(
                {
                    "provider_id": "slack",
                    "flows": ["authorization_code"],
                    "bearer_required": True,
                },
                "slack-mcp",
            )

    def test_bearer_required_with_stdio_transport_rejected(self):
        with pytest.raises(ValueError, match="HTTP-class"):
            mcp_registry._validate_oauth_services(
                {
                    "provider_id": "slack",
                    "flows": ["authorization_code"],
                    "bearer_required": True,
                    "proposed_hosts": ["mcp.slack.com"],
                },
                "slack-mcp",
                {"transport": "stdio"},
            )

    def test_bearer_required_with_sse_transport_rejected(self):
        # The credential gateway confines every forward to the one declared
        # path; an SSE endpoint event names another one.
        with pytest.raises(ValueError, match="streamable-HTTP") as info:
            mcp_registry._validate_oauth_services(
                {
                    "provider_id": "slack",
                    "flows": ["authorization_code"],
                    "bearer_required": True,
                    "proposed_hosts": ["mcp.slack.com"],
                },
                "slack-mcp",
                {"transport": "sse"},
            )
        assert "declared path" in str(info.value)

    def test_bearer_required_with_http_transport_accepted(self):
        # Should not raise.
        mcp_registry._validate_oauth_services(
            {
                "provider_id": "slack",
                "flows": ["authorization_code"],
                "bearer_required": True,
                "proposed_hosts": ["mcp.slack.com"],
            },
            "slack-mcp",
            {"transport": "streamable_http"},
        )

    def test_invalid_hostname_in_proposed_hosts_rejected(self):
        with pytest.raises(ValueError, match="not a valid hostname"):
            mcp_registry._validate_oauth_services(
                {
                    "provider_id": "slack",
                    "flows": ["authorization_code"],
                    "bearer_required": True,
                    "proposed_hosts": ["https://mcp.slack.com/"],
                },
                "slack-mcp",
                {"transport": "http"},
            )


# The runtime side (the gateway entry a bearer manifest gets, the refusal of
# an unapproved host) is tests/mcp/test_gateway_entry.py.


# ---------------------------------------------------------------------------
# No predefined list, and the removal of an admin's rows
# ---------------------------------------------------------------------------


@pytest.fixture
def _fresh_schema(temp_db):
    """Re-run init_schema AFTER conftest.temp_db's TRUNCATE, as a boot does
    on an existing database. Function-scoped and dependent on temp_db to
    enforce ordering."""
    from storage import schema
    from storage.pg import get_conn
    with get_conn() as conn:
        schema.init_schema(conn)
        conn.commit()
    return temp_db


@pytest.mark.usefixtures("_fresh_schema")
class TestNoPredefinedList:
    """The boot inserts no row: every address belongs to an installed MCP's
    manifest or to an admin, and a boot leaves an existing row alone."""

    def test_a_boot_inserts_no_row(self):
        assert bearer_allowlist.list_allowed() == []

    def test_a_boot_keeps_an_existing_row(self):
        from storage import schema
        from storage.pg import get_conn
        row_id = bearer_allowlist.add_allowed("slack", "mcp.slack.com", "system")
        with get_conn() as conn:
            schema.init_schema(conn)
            conn.commit()
        assert [(r["id"], r["source"]) for r in bearer_allowlist.list_allowed()] == [(row_id, "admin")]

    def test_removing_the_admins_rows_keeps_every_mcp_row(self):
        custom_id = bearer_allowlist.add_allowed("custom-prov", "custom.example.com")
        bearer_allowlist.add_allowed("slack", "mcp.slack.com", "system")
        bearer_allowlist.set_mcp_hosts("restore-test-mcp", approved={("custom-prov", "custom.example.com"): "catalog"},
                                       live={("custom-prov", "custom.example.com")}, by="catalog")
        try:
            g0 = bearer_allowlist.generation()
            rows = bearer_allowlist.remove_admin_rows()
            assert bearer_allowlist.generation() > g0
            assert not any(r["id"] == custom_id for r in rows)
            assert [(r["provider_id"], r["host_pattern"], r["source"]) for r in rows] \
                == [("custom-prov", "custom.example.com", "restore-test-mcp")]
            assert bearer_allowlist.remove_admin_rows() == rows  # twice: nothing more goes
            assert not bearer_allowlist.is_host_allowed("slack", "mcp.slack.com")
        finally:
            bearer_allowlist.forget_mcp("restore-test-mcp")

    def test_every_change_moves_the_generation(self):
        g0 = bearer_allowlist.generation()
        row = bearer_allowlist.add_allowed(f"gen-{uuid.uuid4().hex[:6]}", "h.example.com", "test")
        g1 = bearer_allowlist.generation()
        assert g1 > g0
        bearer_allowlist.delete_allowed(row)
        assert bearer_allowlist.generation() > g1


# ---------------------------------------------------------------------------
# A row names one address, or addresses inside one domain
# ---------------------------------------------------------------------------

# No wild letter: one address, kept whatever its letters.
_ONE_ADDRESS = ["mcp.example.com", "MCP.Example.COM", "localhost", "printer", "10.0.0.5", "fe80::1", "::1"]
# A wild letter, and what follows the last one ends in a domain of two
# labels or a name of the local network.
_INSIDE_ONE_DOMAIN = [
    "*.example.com", "*.EXAMPLE.com", "api-*.example.com", "mcp?.example.com", "mcp[0-9].example.com",
    "*-my.sharepoint.com", "a.*.example.com", "*.example.com.", "*.fal.run", "*.co.uk",
    "*.0xcafe.example.com", "*.example.0xbeefs",
    "*.lan", "*.local", "*.internal", "*.home.arpa", "*.home", "*.corp", "*.intranet", "*.localdomain", "*.test",
]
_BROADER = [
    "*", "*.", "?", "*.com", "*com", "*example.com", "*.arpa", "*.localhost", "10.*", "192.168.1.*", "[::1]",
    "*.example.*", "mcp.example.co?", "*.example[.]com", "*[.a]com.net", "*.lan*", "*..com",
    # A star before the numbers of an address, or a colon after the star.
    "*.0.0.1", "*.1.1", "*:10.0.0.1", "*.example.com:8443",
    # A last label the URL standard reads as a number in another spelling.
    "*.0.0.0x1", "*.example.0x10", "*.EXAMPLE.0X7F", "*.a.0x", "*.0.0.0x1.",
]
_HOSTS = [
    "mcp.example.com", "api-1.example.com", "mcp1.example.com", "a.b.example.com", "x.example.com.",
    "x-my.sharepoint.com", "queue.fal.run", "a.co.uk", "nas.lan", "printer.local", "svc.internal",
    "box.home.arpa", "box.home", "srv.corp", "wiki.intranet", "pc.localdomain", "app.test", "evil.com",
    "example.com", "evilexample.com", "x.example.net", "examplexcom", "x.example.org", "evilacom.net",
    "10.0.0.5", "192.168.1.7", "10.evil.com", "::1", "fe80::1", "localhost", "printer", "nas.lan.evil.com",
    "127.0.0.1", "192.168.1.1", "8.1.1.1", "::ffff:10.0.0.1", "1.0.0.0x1", "x.example.0x10", "x.a.0x",
]


class TestPatternBreadth:
    """``pattern_refusal`` owns a row's breadth: every row it keeps answers
    as ``fnmatch`` did, and a row it refuses applies to nothing."""

    @pytest.mark.parametrize("pattern", _ONE_ADDRESS + _INSIDE_ONE_DOMAIN)
    def test_a_kept_row_answers_as_fnmatch_did(self, pattern):
        import fnmatch
        assert bearer_allowlist.pattern_refusal(pattern) == ""
        for host in _HOSTS:
            assert bearer_allowlist._matches([pattern], host) == fnmatch.fnmatchcase(host.lower(), pattern.lower())

    @pytest.mark.parametrize("pattern", _BROADER)
    def test_a_row_broader_than_one_domain_is_refused_and_applies_to_nothing(self, pattern):
        assert bearer_allowlist.pattern_refusal(pattern) == bearer_allowlist.PATTERN_REFUSED
        assert not any(bearer_allowlist._matches([pattern], host) for host in _HOSTS)

    def test_the_credential_exits_own_question_with_a_declared_pattern_stays_true(self):
        p = _fresh_provider()
        bearer_allowlist.add_allowed(p, "*.fal.run")
        assert bearer_allowlist.is_host_allowed(p, "*.fal.run")
        assert bearer_allowlist.is_host_allowed(p, "queue.fal.run")


@pytest.fixture
def admin_client():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from api.mcp import bearer_allowlist as allowlist_api
    from auth.providers import UserContext, get_current_user
    admin = UserContext(sub="admin-sub", email="a@x", name="A", role="admin", agents=[], agent_roles={})

    async def _stub():
        return admin
    app = FastAPI()
    app.include_router(allowlist_api.router)
    app.dependency_overrides[get_current_user] = _stub
    return TestClient(app)


# (pattern, the admin's add, a manifest's host, an exit host): the breadth
# is one rule; a manifest and an exit keep their own narrower shapes.
_THREE_DOORS = [
    ("mcp.example.com", True, True, True),
    ("*.example.com", True, True, True),
    ("*.co.uk", True, True, True),
    ("*.lan", True, True, True),
    ("*.home.arpa", True, True, True),
    ("*.test", True, True, True),
    ("api-*.example.com", True, False, False),
    ("*", False, False, False),
    ("*.", False, False, False),
    ("*.com", False, False, False),
    ("*example.com", False, False, False),
    ("10.*", False, False, False),
    ("*.0.0.1", False, False, False),
    ("*.1.1", False, False, False),
    ("*:10.0.0.1", False, False, False),
    ("*.example.com:8443", False, False, False),
    ("*.example.0x10", False, False, False),
]


@pytest.mark.parametrize(("pattern", "admin_ok", "manifest_ok", "exit_ok"), _THREE_DOORS)
def test_the_admins_add_a_manifests_host_and_an_exit_host_share_one_breadth(
        admin_client, pattern, admin_ok, manifest_ok, exit_ok):
    from services.community import manifest_hosts
    from services.mcp import mcp_manifest_blocks
    p = _fresh_provider()
    resp = admin_client.post("/v1/admin/oauth-bearer-allowlist", json={"provider_id": p, "host_pattern": pattern})
    if admin_ok:
        assert resp.status_code == 200
        assert [r["host_pattern"] for r in bearer_allowlist.list_allowed() if r["provider_id"] == p] == [pattern]
    else:
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Enter one address, or a star and a dot before a domain, like *.example.com."
        assert [r for r in bearer_allowlist.list_allowed() if r["provider_id"] == p] == []
    assert manifest_hosts._never(pattern) is (not manifest_ok)
    try:
        mcp_manifest_blocks._check_exit_host(pattern, "exit[0].hosts[0]")
        exit_taken = True
    except ValueError:
        exit_taken = False
    assert exit_taken is exit_ok


# ---------------------------------------------------------------------------
# The one step: the rows broader than one domain go at the first start
# ---------------------------------------------------------------------------

def _all_pairs() -> set[tuple[str, str, str]]:
    return {(r["provider_id"], r["host_pattern"], r["source"]) for r in bearer_allowlist.list_allowed()}


def _ledger() -> set[tuple[str, str, str]]:
    from storage.pg import get_conn
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT mcp_name, provider_id, host_pattern FROM oauth_bearer_allowlist_mcp_approved").fetchall()
    return {(r["mcp_name"], r["provider_id"], r["host_pattern"]) for r in rows}


def _start() -> None:
    from storage.identity import schema as identity_schema
    from storage.pg import get_conn
    with get_conn() as conn:
        identity_schema.migrate_identity(conn)
        conn.commit()


def test_the_start_removes_each_broad_row_and_keeps_the_rest_then_finds_nothing():
    for host in ("*", "*.com", "10.*", "[::1]", "*.0.0.1", "*:10.0.0.1", "*.lan", "api-*.acme.example",
                 "mcp.slack.com", "localhost"):
        bearer_allowlist.add_allowed("slack", host)
    bearer_allowlist.add_allowed("linear", "*")
    # An exit's hosts under a tool's name: live, and a turned-off tool's ledger.
    bearer_allowlist.set_mcp_hosts("exit-tool", approved={
        ("exit-tool", "api.vendor.example"): "catalog", ("exit-tool", "*.vendor.example"): "confirmed",
        ("exit-tool", "*.org"): "confirmed"},
        live={("exit-tool", "api.vendor.example"), ("exit-tool", "*.vendor.example"), ("exit-tool", "*.org")},
        by="a")
    bearer_allowlist.set_mcp_hosts("off-tool", approved={
        ("off-tool", "*.off.example"): "confirmed", ("off-tool", "*"): "confirmed",
        ("off-tool", "*.1.1"): "confirmed"}, live=set(), by="a")
    _start()
    kept = {("slack", "*.lan", "admin"), ("slack", "api-*.acme.example", "admin"),
            ("slack", "mcp.slack.com", "admin"), ("slack", "localhost", "admin"),
            ("exit-tool", "api.vendor.example", "exit-tool"), ("exit-tool", "*.vendor.example", "exit-tool")}
    assert _all_pairs() == kept
    assert _ledger() == {("exit-tool", "exit-tool", "api.vendor.example"),
                         ("exit-tool", "exit-tool", "*.vendor.example"),
                         ("off-tool", "off-tool", "*.off.example")}
    before = bearer_allowlist.list_allowed()
    _start()
    assert bearer_allowlist.list_allowed() == before
    assert len(_ledger()) == 3


def test_the_start_removes_a_row_that_ends_in_a_number_of_another_spelling(caplog):
    """A row an earlier version stored, whose last label the URL standard
    reads as a number written in hexadecimal, goes at the first start, and
    the log line names it. A last label that is a word stays."""
    for host in ("*.0.0.0x1", "*.example.0x10", "*.0xcafe.example.com"):
        bearer_allowlist.add_allowed("slack", host)
    with caplog.at_level("INFO", logger="storage.identity.schema"):
        _start()
    assert _all_pairs() == {("slack", "*.0xcafe.example.com", "admin")}
    lines = [r.getMessage() for r in caplog.records if "reaching past one domain removed" in r.getMessage()]
    assert lines == ["Sign-in allowlist: 2 pattern(s) reaching past one domain removed: *.0.0.0x1, *.example.0x10"]


class _RemovalFailsInTheDatabase:
    """The caller's connection, with the step's removal from the list
    failing in the database (a missing table), so the transaction is
    aborted unless the step rolls back to its savepoint."""

    def __init__(self, conn):
        self._conn = conn

    def execute(self, sql, *args, **kwargs):
        if sql.startswith("DELETE FROM oauth_bearer_allowlist WHERE host_pattern"):
            sql = sql.replace("oauth_bearer_allowlist ", "oauth_bearer_allowlist_absent ", 1)
        return self._conn.execute(sql, *args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._conn, name)


@pytest.mark.parametrize("failure", ["the predicate raises", "the removal fails in the database"])
def test_a_failed_removal_leaves_the_start_whole_and_the_next_start_removes(monkeypatch, failure):
    """The step fails: what the start wrote before it is committed with the
    rest, the broad row stays (it applies to nothing), and the next start
    removes it."""
    from storage.identity import schema as identity_schema
    from storage.pg import get_conn
    bearer_allowlist.add_allowed("slack", "*")
    mark = f"step-probe-{uuid.uuid4().hex[:8]}"
    if failure == "the predicate raises":
        def refusal(pattern):
            raise RuntimeError("the predicate failed")
        monkeypatch.setattr(bearer_allowlist, "pattern_refusal", refusal)
    with get_conn() as conn:
        conn.execute("INSERT INTO platform_settings (key, value) VALUES (%s, '1')", (mark,))
        identity_schema.migrate_identity(conn if failure == "the predicate raises" else _RemovalFailsInTheDatabase(conn))
        conn.execute("SELECT 1")
        conn.commit()
    monkeypatch.undo()
    with get_conn() as conn:
        written = conn.execute("SELECT 1 FROM platform_settings WHERE key = %s", (mark,)).fetchone()
        conn.execute("DELETE FROM platform_settings WHERE key = %s", (mark,))
        conn.commit()
    assert written
    assert ("slack", "*", "admin") in _all_pairs()
    _start()
    assert ("slack", "*", "admin") not in _all_pairs()


def test_may_send_applies_no_refused_pattern():
    """A broad pattern an older version stored, on the list or in a tool's
    approved ledger, lets no stored sign-in out; a row inside one domain
    does."""
    p = _fresh_provider()
    for pattern in ("*", "*.com", "*.0.0.1"):
        bearer_allowlist.add_allowed(p, pattern, "test")
    bearer_allowlist.set_mcp_hosts(f"{p}-mcp", approved={(p, "*.example"): "confirmed"}, live=set(), by="a")
    try:
        for resource in ("https://mcp.example.com/mcp", "https://10.0.0.1/mcp", "https://box.example/mcp"):
            assert not bearer_allowlist.may_send(p, resource), resource
        bearer_allowlist.add_allowed(p, "*.example.com", "test")
        assert bearer_allowlist.may_send(p, "https://mcp.example.com/mcp")
    finally:
        bearer_allowlist.forget_mcp(f"{p}-mcp")
