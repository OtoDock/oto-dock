"""The token GitHub narrows for an account of OtoDock's hosted GitHub App.

The relay's two calls the install makes for it (``relay_client``): the
narrowed token's mint and its end, each on the pinned sync client with a
wait of its own. Every relay answer here comes from a stand-in."""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timedelta, timezone

import httpx
import pytest

import config
from auth import github_reach
from services.billing import relay_client
from services.infra import pinned_http
from services.oauth import (
    credential_resolver,
    github_apps,
    github_scoped,
    oauth_account_store,
)
from storage.identity import credential_store, oauth_app_kinds as kinds
from storage.pg import get_conn
from tests.auth.test_github_app_connect import (  # noqa: F401 (fixtures)
    MCP,
    PROVIDER,
    pem,
    person,
    rig as connect_rig,
)

_OWN = "ghu_own"
_NARROWED = "ghu_narrowed"
_SCOPED = "/v1/oauth/app-scoped-token"
_END = "/v1/oauth/app-scoped-end"


@pytest.fixture
def relay(monkeypatch):
    """The relay as a stand-in: ``answers`` maps a path to ``(status,
    body)``, to an exception the transport raises, or to a function of the
    request's body giving either; ``seen`` holds each request with the wait
    its client was built with."""
    seen: list[tuple[str, dict, object]] = []
    answers: dict[str, object] = {}

    def client(base, policy, **kwargs):
        timeout = kwargs.get("timeout")

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            seen.append((request.url.path, body, timeout))
            answer = answers.get(request.url.path, (200, {}))
            if callable(answer):
                answer = answer(body)
            if isinstance(answer, Exception):
                raise answer
            status, body = answer
            return httpx.Response(status, json=body)

        assert policy is pinned_http.control_plane
        return httpx.Client(transport=httpx.MockTransport(handler))

    async def post(path, payload, *, sign_with=""):
        # The relay's async routes (``/refresh``, ``/revoke``): seen, answered as the sync ones.
        seen.append((path, dict(payload), None))
        answer = answers.get(path, (200, {}))
        status, body = answer(payload) if callable(answer) else answer
        if status >= 400:
            raise relay_client.RelayError(str(body.get("detail") or f"http_{status}"))
        return body

    monkeypatch.setattr(pinned_http, "checked_sync_client", client)
    monkeypatch.setattr(relay_client, "_relay_post", post)
    monkeypatch.setattr(config, "OTODOCK_RELAY_BASE", "https://relay.test/")
    monkeypatch.setattr(relay_client, "is_available", lambda: True)
    monkeypatch.setattr(relay_client, "_relay_identity", lambda: {"install_id": "inst-1", "license": ""})
    return seen, answers


def _mint() -> dict:
    return relay_client.oauth_app_scoped_token(
        provider_id="github", access_token=_OWN, target_id=4242,
        repositories=["repo-a", "repo-b"], permissions={"contents": "write", "metadata": "read"})


class TestAskingTheRelay:
    def test_the_mint_sends_the_contracts_body_and_reads_two_keys(self, relay):
        seen, answers = relay
        answers[_SCOPED] = (200, {"access_token": _NARROWED, "expires_at": "2026-01-15T15:50:36.000Z",
                                  "installation": {"id": 1}})
        assert _mint() == {"access_token": _NARROWED, "expires_at": "2026-01-15T15:50:36.000Z"}
        path, body, timeout = seen[-1]
        assert path == _SCOPED
        assert body == {
            "install_id": "inst-1", "license": "", "provider_id": "github", "access_token": _OWN,
            "target_id": 4242, "repositories": ["repo-a", "repo-b"],
            "permissions": {"contents": "write", "metadata": "read"},
        }
        assert timeout == relay_client.SCOPED_TIMEOUT_SECONDS == 5.0

    def test_the_end_sends_the_narrowed_token_and_reads_ended(self, relay):
        seen, answers = relay
        for answer, ended in (({"ok": True, "ended": True}, True), ({"ok": True, "ended": False}, False),
                              ({"ok": True}, False), ({"ok": True, "ended": "true"}, False), ([True], False)):
            answers[_END] = (200, answer)
            assert relay_client.oauth_app_scoped_end(provider_id="github", access_token=_NARROWED) is ended
        path, body, timeout = seen[-1]
        assert path == _END
        assert body == {"install_id": "inst-1", "license": "", "provider_id": "github",
                        "access_token": _NARROWED}
        assert timeout == 5.0

    def test_a_refusal_is_read_by_its_code(self, relay):
        _, answers = relay
        for status, code in ((400, "invalid_grant"), (409, "provider_not_app"), (422, "scope_refused"),
                             (429, "rate_limited")):
            answers[_SCOPED] = (status, {"detail": code})
            answers[_END] = (status, {"detail": code})
            with pytest.raises(relay_client.RelayError) as refused:
                _mint()
            assert refused.value.code == code
            with pytest.raises(relay_client.RelayError) as refused:
                relay_client.oauth_app_scoped_end(provider_id="github", access_token=_NARROWED)
            assert refused.value.code == code

    def test_a_relay_without_the_route_or_not_answering_raises_no_refusal(self, relay):
        _, answers = relay
        answers[_SCOPED] = (404, {"detail": "Not Found"})
        with pytest.raises(relay_client.RelayError) as refused:
            _mint()
        assert refused.value.code == "Not Found"
        answers[_SCOPED] = (502, {"detail": "unreachable"})
        with pytest.raises(httpx.HTTPStatusError):
            _mint()
        answers[_SCOPED] = httpx.ReadTimeout("no answer")
        with pytest.raises(httpx.TimeoutException):
            _mint()

    def test_an_answer_of_another_shape_is_no_token(self, relay):
        _, answers = relay
        for body in ({"access_token": _NARROWED}, {"expires_at": "2026-01-15T15:50:36.000Z"},
                     {"access_token": "", "expires_at": "x"}, {"access_token": 7, "expires_at": "x"}, [1]):
            answers[_SCOPED] = (200, body)
            with pytest.raises(ValueError):
                _mint()

    def test_the_other_sync_calls_keep_the_clients_own_wait(self, relay):
        seen, _ = relay
        relay_client.oauth_app_relist(provider_id="github", access_token=_OWN)
        assert seen[-1][2] == relay_client._RELAY_TIMEOUT_SECONDS == 15.0

    def test_no_call_leaves_without_a_relay(self, relay, monkeypatch):
        seen, _ = relay
        monkeypatch.setattr(relay_client, "is_available", lambda: False)
        with pytest.raises(relay_client.RelayNotConfigured):
            _mint()
        with pytest.raises(relay_client.RelayNotConfigured):
            relay_client.oauth_app_scoped_end(provider_id="github", access_token=_NARROWED)
        assert seen == []


# ---------------------------------------------------------------------------
# The narrowed token (services/oauth/github_scoped.py)
# ---------------------------------------------------------------------------

AGENT = "gh-scoped-agent"
LABEL = "alice"
ORG = "Social-Guru"
ORG_ID = 77
INSIDE = "social-guru/repo-a"
OUTSIDE = "Social-Guru/repo-b"
PUBLIC = "Social-Guru/site"
OTHER = "alice/private-test"
GRANTED = {"contents": "write", "issues": "write", "metadata": "read", "pull_requests": "write",
           "administration": "write", "workflows": "write", "members": "read"}


def _iso(seconds: float) -> str:
    when = datetime.now(timezone.utc) + timedelta(seconds=seconds)
    return when.strftime("%Y-%m-%dT%H:%M:%S.000Z")


class Hub:
    """GitHub's answers to a token: the installations it names, each one's
    repositories (``full_name`` → private), what GraphQL answers each name
    (``found``, ``FORBIDDEN``, ``NOT_FOUND``, or None for a null with no
    refusal), and a count GitHub adds to a listing's ``total_count``. By
    default it holds the reach: the reach's names are found, every other
    private repository refused."""

    def __init__(self, fake) -> None:
        self.installations = [
            {"id": 10, "app_id": 4242, "account": {"login": ORG, "id": ORG_ID}, "target_type": "Organization"},
            {"id": 11, "app_id": 4242, "account": {"login": "alice", "id": 1}, "target_type": "User"},
        ]
        self.repositories = {10: {"Social-Guru/repo-a": True, OUTSIDE: True, PUBLIC: False},
                             11: {OTHER: True}}
        self.reads: dict[str, object] = {}
        self.extra_count: dict[int, int] = {}
        self.installations_total_extra = 0
        self.graphql_status = 200
        self.asked: list[str] = []
        fake.routes[("GET", "/user/installations")] = self._installations
        for iid in (10, 11):
            fake.routes[("GET", f"/user/installations/{iid}/repositories")] = self._listing(iid)
        fake.routes[("POST", "/graphql")] = self._graphql

    def _installations(self, request):
        return httpx.Response(200, json={"total_count": len(self.installations) + self.installations_total_extra,
                                         "installations": self.installations})

    def _listing(self, iid: int):
        def route(request):
            rows = [{"full_name": n, **({} if p is None else {"private": p})}
                    for n, p in self.repositories.get(iid, {}).items()]
            size, page = int(request.url.params["per_page"]), int(request.url.params["page"])
            return httpx.Response(200, json={"total_count": len(rows) + self.extra_count.get(iid, 0),
                                             "repository_selection": "all",
                                             "repositories": rows[(page - 1) * size:page * size]})
        return route

    def _graphql(self, request):
        if self.graphql_status != 200:
            return httpx.Response(self.graphql_status, json={"message": "no"})
        variables = json.loads(request.content)["variables"]
        data, errors = {}, []
        for i in range(len(variables) // 2):
            name = f"{variables[f'o{i}']}/{variables[f'n{i}']}"
            self.asked.append(name)
            answer = self.reads.get(name.lower(), "found" if name.lower() == INSIDE else
                                    "FORBIDDEN" if name.lower().startswith("social-guru/") else "NOT_FOUND")
            data[f"r{i}"] = {"id": f"R_{i}"} if answer == "found" else None
            if answer in ("FORBIDDEN", "NOT_FOUND"):
                errors.append({"type": answer, "path": [f"r{i}"], "message": "no"})
        return httpx.Response(200, json={"data": data, **({"errors": errors} if errors else {})})


class Mints:
    """The relay's mint as GitHub makes it: a fresh token each time, or the
    answer a test sets (``(status, body)``, an exception, or a function)."""

    def __init__(self) -> None:
        self.made: list[str] = []
        self.answer: object = None

    def __call__(self, body: dict):
        if self.answer is not None:
            return self.answer(body) if callable(self.answer) else self.answer
        token = f"ghu_narrowed_{len(self.made) + 1}"
        self.made.append(token)
        return 200, {"access_token": token, "expires_at": _iso(8 * 3600)}


def _installation_meta(**over) -> dict:
    org = {"id": 10, "account": ORG, "account_id": ORG_ID, "target_type": "Organization",
           "repository_selection": "all", "repositories": [], "repositories_truncated": False,
           "permissions": dict(GRANTED), "suspended_at": None, "admin": True}
    mine = {"id": 11, "account": "alice", "account_id": 1, "target_type": "User",
            "repository_selection": "all", "repositories": [], "repositories_truncated": False,
            "permissions": {"contents": "write", "metadata": "read"}, "suspended_at": None, "admin": True}
    return {**org, **over}, mine


class Clock:
    """``github_scoped``'s own clock, moved by a test: the keeps of a minute
    and of an hour read it."""

    def __init__(self) -> None:
        self.offset = 0.0

    def monotonic(self) -> float:
        return time.monotonic() + self.offset

    def move(self, seconds: float) -> None:
        self.offset += seconds


@pytest.fixture
def clock(monkeypatch):
    c = Clock()
    monkeypatch.setattr(github_scoped, "time", c)
    return c


@pytest.fixture
def held_rig(connect_rig, relay, monkeypatch):  # noqa: F811
    """The rig's person holds ``alice``, an account of OtoDock's hosted
    GitHub App whose own token the relay issued, with the App installed on
    the organization and on the account; the relay and GitHub are
    stand-ins that hold the list."""
    rig = connect_rig
    seen, answers = relay
    monkeypatch.setattr(relay_client, "hosted_oauth_active", lambda *a, **k: True)
    monkeypatch.setattr(github_scoped, "_silent_until", 0.0)
    monkeypatch.setattr(github_scoped, "_unheld", {})
    monkeypatch.setattr(github_scoped, "_left_out_logged", set())
    credential_store.set_user_credentials(rig.sub, MCP, {"GITHUB_EMAIL": "alice"}, account_label=LABEL)
    org, mine = _installation_meta()
    credential_store.set_account_meta(rig.sub, MCP, LABEL, {
        "kind": kinds.KIND_GITHUB_APP, "login": "alice", "user_id": 1, "hosted": True,
        "installations": [org, mine]})
    _write_own(rig)
    mints = Mints()
    answers[_SCOPED] = mints
    answers[_END] = (200, {"ok": True, "ended": True})
    rig.hub = Hub(rig.fake)
    rig.mints, rig.seen, rig.answers = mints, seen, answers
    yield rig
    with get_conn() as conn:
        for table in ("agent_account_bindings", "user_credentials", "user_credential_accounts"):
            conn.execute(f"DELETE FROM {table} WHERE user_sub=%s", (rig.sub,))
        conn.execute("DELETE FROM service_agent_bindings WHERE account_owner_sub=%s", (rig.sub,))
        conn.commit()


def _write_own(rig, *, token: str = _OWN, account_id: str = "1", via_relay: bool = True, **extra) -> None:
    payload = oauth_account_store.render_generic_oauth_v1_token(
        provider_id=PROVIDER, account_id=account_id, access_token=token, refresh_token="ghr_own",
        expires_in=8 * 3600, scopes=[], client_id="", client_secret="", token_url="",
        extra={**({"via_relay": True} if via_relay else {}), **extra})
    oauth_account_store.write_token_payload(rig.token_dir() / f"{LABEL}.json", payload)


def _choose(rig, repositories=(INSIDE,), read_only=False) -> github_reach.Reach:
    """The person's own choice of ``alice`` for the agent, with its reach."""
    assert credential_store.set_account_agent_binding(
        rig.sub, MCP, AGENT, LABEL, repositories=list(repositories), read_only=read_only)
    return github_reach.reach_of(repositories, read_only, personal=True)


def _ensure(rig, reach, **kw):
    return github_scoped.ensure_held_token(MCP, rig.sub, LABEL, reach, may_mint=True, **kw)


def _files(rig) -> list:
    return sorted(github_apps.app_token_dir(PROVIDER).glob("s-*.json"))


def _ended_tokens(rig) -> list[str]:
    return [body["access_token"] for path, body, _t in rig.seen if path == _END]


class TestHeld:
    def test_the_checks_relax_only_on_githubs_own_list(self, held_rig):
        rig = held_rig
        reach = _choose(rig)
        path = _ensure(rig, reach)
        raw = oauth_account_store.read_account_token(path.parent, path.stem)
        extra = raw["extra"]
        assert raw["access_token"] == "ghu_narrowed_1" and extra["flow"] == github_scoped.FLOW
        assert extra["held"]["installations"] == ["10", "11"] and extra["held"]["found"] == [INSIDE]
        # The organization's other private repository and the account's own
        # are refused; the public one reads and is not counted.
        assert extra["held"]["refused"] == 2 and PUBLIC not in rig.hub.asked
        assert raw["expires_at"].endswith(".000Z") and github_scoped.dead_reason(raw) == ""
        assert _ensure(rig, reach) == path and len(rig.mints.made) == 1

    @pytest.mark.parametrize("case", [
        "reach_not_found", "other_found_in_target", "other_found_elsewhere", "private_unmarked_reads",
        "count_differs", "installations_cut", "over_the_bound", "error", "own_token_back", "two_owners",
        "no_permissions", "target_not_named", "target_on_another_account", "relay_404", "relay_silent",
        "own_names_no_account", "own_not_a_user_token",
    ])
    def test_any_other_answer_writes_no_file(self, held_rig, case):
        rig = held_rig
        hub = rig.hub
        repositories = (INSIDE,)
        if case == "reach_not_found":
            hub.reads[INSIDE] = "NOT_FOUND"
        elif case == "other_found_in_target":
            hub.reads[OUTSIDE.lower()] = "found"
        elif case == "other_found_elsewhere":
            hub.reads[OTHER] = "found"
        elif case == "private_unmarked_reads":
            hub.repositories[10]["Social-Guru/no-flag"] = None
            hub.reads["social-guru/no-flag"] = "found"
        elif case == "count_differs":
            hub.extra_count[11] = 1
        elif case == "installations_cut":
            hub.installations_total_extra = 1
        elif case == "over_the_bound":
            hub.repositories[11] = {f"alice/r{i}": True for i in range(github_scoped.MAX_REPOSITORIES)}
        elif case == "error":
            hub.graphql_status = 502
        elif case == "own_token_back":
            rig.mints.answer = (200, {"access_token": _OWN, "expires_at": _iso(8 * 3600)})
        elif case == "two_owners":
            repositories = (INSIDE, OTHER)
        elif case == "no_permissions":
            org, mine = _installation_meta(permissions={"administration": "write"})
            credential_store.set_account_meta(rig.sub, MCP, LABEL, {
                "kind": kinds.KIND_GITHUB_APP, "login": "alice", "user_id": 1, "hosted": True,
                "installations": [org, mine]})
        elif case == "target_not_named":
            hub.installations = hub.installations[1:]
        elif case == "target_on_another_account":
            hub.installations[0]["account"] = {"login": ORG, "id": ORG_ID + 1}
        elif case == "own_names_no_account":
            _write_own(rig, account_id="")
        elif case == "own_not_a_user_token":
            _write_own(rig, token="gho_oauth_app")
        elif case == "relay_404":
            rig.answers[_SCOPED] = (404, {"detail": "Not Found"})
        elif case == "relay_silent":
            rig.answers[_SCOPED] = httpx.ReadTimeout("no answer")
        reach = _choose(rig, repositories)
        with pytest.raises(github_scoped.NotHeld):
            _ensure(rig, reach)
        if case in ("no_permissions", "two_owners", "own_names_no_account", "own_not_a_user_token"):
            assert not [p for p, _b, _t in rig.seen if p == _SCOPED], "nothing is asked of the relay"
        assert not [p for p in _files(rig)
                    if github_scoped.dead_reason(oauth_account_store.read_account_token(p.parent, p.stem)) == ""]
        # A token made and not held is ended at once; the account's own never.
        assert _ended_tokens(rig) == list(rig.mints.made)
        assert _OWN not in _ended_tokens(rig)

    def test_a_relay_that_does_not_serve_is_asked_again_after_a_minute(self, held_rig, clock):
        rig = held_rig
        reach = _choose(rig)
        for answer in ((404, {"detail": "Not Found"}), (502, {"detail": "unreachable"}),
                       (409, {"detail": "provider_not_app"}), httpx.ConnectTimeout("no")):
            rig.answers[_SCOPED] = answer
            asked = len(rig.seen)
            for _ in range(2):
                with pytest.raises(github_scoped.NotHeld):
                    _ensure(rig, reach)
            assert len(rig.seen) == asked + 1, answer
            clock.move(59)
            with pytest.raises(github_scoped.NotHeld):
                _ensure(rig, reach)
            assert len(rig.seen) == asked + 1, answer
            clock.move(2)
        # A refusal of one account silences nothing: its own list waits a
        # minute after the relay's limit, an hour after GitHub's "no", and
        # asks again at once after a dead token.
        for code, status, kept in (("rate_limited", 429, 60), ("scope_refused", 422, 3600), ("invalid_grant", 400, 0)):
            rig.answers[_SCOPED] = (status, {"detail": code})
            asked = len(rig.seen)
            for _ in range(2):
                with pytest.raises(github_scoped.NotHeld):
                    _ensure(rig, reach)
            assert len(rig.seen) == asked + (1 if kept else 2), code
            assert not github_scoped.relay_silent()
            clock.move(kept + 1)
        rig.answers[_SCOPED] = rig.mints
        assert _ensure(rig, reach).exists()

    def test_a_list_github_did_not_hold_is_not_minted_again_within_the_hour(self, held_rig, clock):
        rig = held_rig
        rig.hub.repositories[11] = {f"alice/r{i}": True for i in range(github_scoped.MAX_REPOSITORIES)}
        reach = _choose(rig)
        for _ in range(3):
            with pytest.raises(github_scoped.NotHeld):
                _ensure(rig, reach)
        assert len(rig.mints.made) == 1 and _ended_tokens(rig) == rig.mints.made
        clock.move(github_scoped._UNHELD_S - 5)
        with pytest.raises(github_scoped.NotHeld):
            _ensure(rig, reach)
        assert len(rig.mints.made) == 1
        clock.move(10)
        with pytest.raises(github_scoped.NotHeld):
            _ensure(rig, reach)
        assert len(rig.mints.made) == 2

    def test_a_change_of_the_reach_asks_again_at_once(self, held_rig):
        rig = held_rig
        rig.hub.reads[OUTSIDE.lower()] = "found"
        reach = _choose(rig)
        with pytest.raises(github_scoped.NotHeld):
            _ensure(rig, reach)
        github_scoped.end_unused(MCP, rig.sub, LABEL)
        rig.hub.reads.clear()
        assert _ensure(rig, reach).exists() and len(rig.mints.made) == 2

    def test_a_start_past_its_budget_leaves_the_token_for_the_sweep(self, held_rig, clock):
        rig = held_rig
        reach = _choose(rig)
        real = rig.fake.routes[("GET", "/user/installations")]

        def slow(request):
            clock.move(github_scoped._BUILD_BUDGET_S + 1)
            return real(request)
        rig.fake.routes[("GET", "/user/installations")] = slow
        with pytest.raises(github_scoped.NotHeld) as late:
            _ensure(rig, reach)
        assert late.value.code == github_scoped._UNREACHED
        assert len(rig.mints.made) == 1 and _ended_tokens(rig) == []
        (path,) = _files(rig)
        raw = oauth_account_store.read_account_token(path.parent, path.stem)
        assert raw["access_token"] == rig.mints.made[0] and github_scoped.dead_reason(raw)
        assert not github_scoped._kept_unheld(path)
        github_scoped.sweep([(path, PROVIDER)])
        assert not path.exists() and _ended_tokens(rig) == rig.mints.made

    def test_a_start_with_no_budget_left_asks_the_relay_nothing(self, held_rig, monkeypatch):
        rig = held_rig
        reach = _choose(rig)
        monkeypatch.setattr(github_scoped, "_BUILD_BUDGET_S", 0.0)
        with pytest.raises(github_scoped.NotHeld) as late:
            _ensure(rig, reach)
        assert late.value.code == github_scoped._UNREACHED and rig.mints.made == []
        monkeypatch.setattr(github_scoped, "_BUILD_BUDGET_S", 20.0)
        path = _ensure(rig, reach)
        github_scoped.end_file(path)
        monkeypatch.setattr(github_scoped, "_BUILD_BUDGET_S", 0.0)
        with pytest.raises(github_scoped.NotHeld) as late:
            _ensure(rig, reach)
        assert late.value.code == github_scoped._UNREACHED
        assert _ended_tokens(rig) == [] and len(rig.mints.made) == 1

    def test_a_kept_list_still_serves_a_file_with_life_left(self, held_rig):
        rig = held_rig
        reach = _choose(rig)
        path = _ensure(rig, reach)
        raw = oauth_account_store.read_account_token(path.parent, path.stem)
        near = {**raw, "expires_at": _iso(120)}
        oauth_account_store.write_token_payload(path, near)
        rig.mints.answer = (429, {"detail": "rate_limited"})
        with pytest.raises(github_scoped.RenewalFailed):
            github_scoped.remint_file(path, near, provider_id=PROVIDER, min_remaining_s=300)
        assert github_scoped._kept_unheld(path)
        assert _ensure(rig, reach) == path

    def test_a_second_start_waits_for_the_file_within_the_budget(self, held_rig, monkeypatch):
        rig = held_rig
        reach = _choose(rig)
        path = _ensure(rig, reach)
        monkeypatch.setattr(github_scoped, "_BUILD_BUDGET_S", 0.3)
        lock = github_scoped._lock_for(path)
        assert lock.acquire()
        try:
            # A file with life left serves at once; with none, a start waits
            # the budget and keeps today's checks.
            assert _ensure(rig, reach, min_remaining_s=9 * 3600) == path
            raw = oauth_account_store.read_account_token(path.parent, path.stem)
            oauth_account_store.write_token_payload(path, {**raw, "expires_at": _iso(-1)})
            started = time.monotonic()
            with pytest.raises(github_scoped.NotHeld) as waited:
                _ensure(rig, reach)
            assert waited.value.code == github_scoped._UNREACHED
            assert time.monotonic() - started < 2
        finally:
            lock.release()

    def test_each_read_of_github_waits_five_seconds_a_step(self, held_rig):
        rig = held_rig
        waits: list[object] = []
        for key in (("GET", "/user/installations"), ("GET", "/user/installations/10/repositories"),
                    ("POST", "/graphql")):
            real = rig.fake.routes[key]

            def timed(request, real=real):
                waits.append(request.extensions["timeout"]["read"])
                return real(request)
            rig.fake.routes[key] = timed
        _ensure(rig, _choose(rig))
        assert waits and set(waits) == {github_scoped._READ_TIMEOUT_S} == {5.0}

    def test_a_narrowed_token_is_asked_with_the_tables_permissions_only(self, held_rig):
        rig = held_rig
        _ensure(rig, _choose(rig))
        _ensure(rig, _choose(rig, read_only=True))
        bodies = [body for path, body, _t in rig.seen if path == _SCOPED]
        assert bodies[0]["permissions"] == {"contents": "write", "issues": "write", "metadata": "read",
                                            "pull_requests": "write", "workflows": "write", "members": "read"}
        assert bodies[1]["permissions"] == {"contents": "read", "issues": "read", "metadata": "read",
                                            "pull_requests": "read", "members": "read"}
        assert bodies[0]["target_id"] == ORG_ID and bodies[0]["repositories"] == ["repo-a"]
        assert bodies[0]["access_token"] == _OWN

    def test_nothing_is_minted_on_the_loop_or_by_a_caller_that_does_not_mint(self, held_rig):
        rig = held_rig
        reach = _choose(rig)

        async def on_loop():
            return github_scoped.ensure_held_token(MCP, rig.sub, LABEL, reach, may_mint=True)
        with pytest.raises(github_scoped.NotHeld):
            asyncio.run(on_loop())
        with pytest.raises(github_scoped.NotHeld):
            github_scoped.ensure_held_token(MCP, rig.sub, LABEL, reach)
        assert not [p for p, _b, _t in rig.seen if p == _SCOPED]
        path = _ensure(rig, reach)
        assert asyncio.run(on_loop()) == path
        assert github_scoped.ensure_held_token(MCP, rig.sub, LABEL, reach) == path

    def test_a_reach_saved_while_a_session_builds_leaves_no_serving_file_of_the_old_list(self, held_rig):
        rig = held_rig
        reach = _choose(rig)

        def mint_then_save(body):
            answer = Mints.__call__(rig.mints, body)
            credential_store.set_account_agent_binding(rig.sub, MCP, AGENT, LABEL, repositories=[OUTSIDE])
            return answer
        rig.answers[_SCOPED] = mint_then_save
        with pytest.raises(github_scoped.NotHeld):
            _ensure(rig, reach)
        (path,) = _files(rig)
        raw = oauth_account_store.read_account_token(path.parent, path.stem)
        assert github_scoped.dead_reason(raw) == credential_resolver.SCOPED_CHANGED

    def test_a_narrowed_token_is_handed_out_only_while_its_account_serves(self, held_rig):
        rig = held_rig
        path = _ensure(rig, _choose(rig))

        def reason():
            return github_scoped.dead_reason(oauth_account_store.read_account_token(path.parent, path.stem))
        assert reason() == "" and github_scoped.serves(oauth_account_store.read_account_token(path.parent, path.stem))
        _write_own(rig, refresh_failed="invalid_grant")
        assert reason() == "revoked"
        _write_own(rig, account_id="2")
        assert reason() == credential_resolver.SCOPED_CHANGED
        _write_own(rig, via_relay=False)
        assert reason() == credential_resolver.SCOPED_CHANGED
        (rig.token_dir() / f"{LABEL}.json").unlink()
        assert reason() == credential_resolver.SCOPED_CHANGED
        _write_own(rig)
        assert reason() == ""
        github_scoped.end_file(path, credential_resolver.SCOPED_NOT_HELD)
        assert reason() == credential_resolver.SCOPED_NOT_HELD

    def test_a_held_record_is_never_made_of_the_accounts_own_token_or_no_permissions(self, held_rig):
        # GitHub's stand-in holds the list for any token: only the two checks refuse.
        reach = github_reach.reach_of([INSIDE], False)
        assert github_scoped.held("ghu_x", own_token=_OWN, installation_id="10", account_id=ORG_ID,
                                  reach=reach, permissions={"contents": "read"})["found"] == [INSIDE]
        with pytest.raises(github_scoped.NotHeld):
            github_scoped.held(_OWN, own_token=_OWN, installation_id="10", account_id=ORG_ID,
                               reach=reach, permissions={"contents": "read"})
        with pytest.raises(github_scoped.NotHeld):
            github_scoped.held("ghu_x", own_token=_OWN, installation_id="10", account_id=ORG_ID,
                               reach=reach, permissions={})


class TestTheWorker:
    def test_an_ended_list_is_ended_at_github_until_github_says_so(self, held_rig):
        rig = held_rig
        path = _ensure(rig, _choose(rig))
        token = oauth_account_store.read_account_token(path.parent, path.stem)["access_token"]
        files = [(path, PROVIDER)]
        github_scoped.sweep(files)
        assert path.exists() and _ended_tokens(rig) == []
        # The row goes: the sweep marks the file dead and asks the relay.
        credential_store.remove_account_agent_binding(rig.sub, MCP, AGENT, LABEL)
        rig.answers[_END] = (200, {"ok": True, "ended": False})
        github_scoped.sweep(files)
        raw = oauth_account_store.read_account_token(path.parent, path.stem)
        assert github_scoped.dead_reason(raw) == credential_resolver.SCOPED_CHANGED
        assert _ended_tokens(rig) == [token] and path.exists()
        for answer in ((429, {"detail": "rate_limited"}), (502, {"detail": "unreachable"})):
            github_scoped._silent_until = 0.0
            rig.answers[_END] = answer
            github_scoped.sweep(files)
            assert path.exists()
        github_scoped._silent_until = 0.0
        rig.answers[_END] = (200, {"ok": True, "ended": True})
        github_scoped.sweep(files)
        assert not path.exists() and _ended_tokens(rig)[-1] == token
        assert _OWN not in _ended_tokens(rig)

    def test_a_dead_file_past_its_life_goes_without_an_end_call(self, held_rig):
        rig = held_rig
        path = _ensure(rig, _choose(rig))
        raw = oauth_account_store.read_account_token(path.parent, path.stem)
        oauth_account_store.write_token_payload(path, {**raw, "expires_at": _iso(-60)})
        github_scoped.end_file(path)
        github_scoped.sweep([(path, PROVIDER)])
        assert not path.exists() and _ended_tokens(rig) == []

    def test_the_accounts_own_token_never_reaches_the_end_route(self, held_rig):
        rig = held_rig
        path = _ensure(rig, _choose(rig))
        raw = oauth_account_store.read_account_token(path.parent, path.stem)
        oauth_account_store.write_token_payload(path, {**raw, "access_token": _OWN})
        github_scoped.end_file(path)
        github_scoped.sweep([(path, PROVIDER)])
        assert not path.exists() and _ended_tokens(rig) == []

    def test_a_sessions_start_never_sends_the_accounts_own_token_to_the_end_route(self, held_rig):
        rig = held_rig
        reach = _choose(rig)
        path = _ensure(rig, reach)
        raw = oauth_account_store.read_account_token(path.parent, path.stem)
        oauth_account_store.write_token_payload(path, {**raw, "access_token": _OWN})
        github_scoped.end_file(path)
        assert _ensure(rig, reach) == path
        assert _OWN not in _ended_tokens(rig) and len(rig.mints.made) == 2

    @pytest.mark.parametrize("change", ["permissions", "github_account"])
    def test_a_file_whose_facts_changed_has_its_token_ended_first(self, held_rig, change):
        rig = held_rig
        reach = _choose(rig)
        path = _ensure(rig, reach)
        first = oauth_account_store.read_account_token(path.parent, path.stem)["access_token"]
        if change == "permissions":
            org, mine = _installation_meta(permissions={**GRANTED, "actions": "write"})
            credential_store.set_account_meta(rig.sub, MCP, LABEL, {
                "kind": kinds.KIND_GITHUB_APP, "login": "alice", "user_id": 1, "hosted": True,
                "installations": [org, mine]})
        else:
            _write_own(rig, token="ghu_own_other", account_id="2")
        assert _ensure(rig, reach) == path
        assert _ended_tokens(rig) == [first]
        assert oauth_account_store.read_account_token(path.parent, path.stem)["access_token"] == "ghu_narrowed_2"

    def test_a_file_whose_facts_changed_stays_dead_when_its_end_fails(self, held_rig):
        rig = held_rig
        reach = _choose(rig)
        path = _ensure(rig, reach)
        _write_own(rig, token="ghu_own_other", account_id="2")
        rig.answers[_END] = (200, {"ok": True, "ended": False})
        with pytest.raises(github_scoped.NotHeld):
            _ensure(rig, reach)
        assert len(rig.mints.made) == 1
        assert github_scoped.dead_reason(oauth_account_store.read_account_token(path.parent, path.stem))

    def test_a_token_made_after_an_earlier_file_ended_is_left_for_the_sweep(self, held_rig):
        rig = held_rig
        reach = _choose(rig)
        path = _ensure(rig, reach)
        github_scoped.end_file(path)
        answers = iter([True, False])
        rig.answers[_END] = lambda body: (200, {"ok": True, "ended": next(answers)})
        rig.hub.reads[OUTSIDE.lower()] = "found"
        with pytest.raises(github_scoped.NotHeld):
            _ensure(rig, reach)
        raw = oauth_account_store.read_account_token(path.parent, path.stem)
        assert raw["access_token"] == "ghu_narrowed_2"
        assert github_scoped.dead_reason(raw) == credential_resolver.SCOPED_NOT_HELD

    def test_a_refused_renewal_serves_to_its_end(self, held_rig, monkeypatch):
        rig = held_rig
        path = _ensure(rig, _choose(rig))
        raw = oauth_account_store.read_account_token(path.parent, path.stem)
        near = {**raw, "expires_at": _iso(120)}
        oauth_account_store.write_token_payload(path, near)
        for answer in ((429, {"detail": "rate_limited"}), (502, {"detail": "unreachable"}),
                       httpx.ReadTimeout("no answer"), (404, {"detail": "Not Found"}),
                       (400, {"detail": "invalid_grant"})):
            monkeypatch.setattr(github_scoped, "_silent_until", 0.0)
            rig.mints.answer = answer
            with pytest.raises(github_scoped.RenewalFailed):
                github_scoped.remint_file(path, near, provider_id=PROVIDER, min_remaining_s=300)
            now = oauth_account_store.read_account_token(path.parent, path.stem)
            assert now["access_token"] == raw["access_token"] and github_scoped.dead_reason(now) == ""
        oauth_account_store.write_token_payload(path, {**raw, "expires_at": _iso(-1)})
        assert github_scoped.dead_reason(oauth_account_store.read_account_token(path.parent, path.stem)) == \
            credential_resolver.SCOPED_RENEWING
        monkeypatch.setattr(github_scoped, "_silent_until", 0.0)
        rig.mints.answer = None
        assert github_scoped.remint_file(path, near, provider_id=PROVIDER, min_remaining_s=300) is True
        renewed = oauth_account_store.read_account_token(path.parent, path.stem)
        assert renewed["access_token"] == "ghu_narrowed_2" and github_scoped.dead_reason(renewed) == ""
        # It asked with the account's current token, never the file's.
        assert [b["access_token"] for p, b, _t in rig.seen if p == _SCOPED] == [_OWN] * 7
        # A dead account is caught by its own file, not by the relay's word:
        # the file refuses at once, and the sweep ends its token.
        _write_own(rig, refresh_failed="invalid_grant")
        assert github_scoped.dead_reason(oauth_account_store.read_account_token(path.parent, path.stem)) == "revoked"
        github_scoped.sweep([(path, PROVIDER)])
        assert not path.exists() and _ended_tokens(rig) == ["ghu_narrowed_2"]

    @pytest.mark.parametrize("answer", [
        (429, {"message": "too many"}, {}),
        (403, {"message": "no"}, {"x-ratelimit-remaining": "0"}),
        (403, {"message": "no"}, {"retry-after": "60"}),
        (403, {"message": "You have exceeded a secondary rate limit."}, {}),
        (200, {"data": None, "errors": [{"type": "RATE_LIMITED", "message": "API rate limit exceeded"}]}, {}),
        (200, {"data": {"r0": None}, "errors": [{"type": "RATE_LIMITED", "path": ["r0"], "message": "slow"}]}, {}),
    ])
    def test_githubs_not_now_at_a_renewal_serves_to_its_end(self, held_rig, answer):
        rig = held_rig
        path = _ensure(rig, _choose(rig))
        raw = oauth_account_store.read_account_token(path.parent, path.stem)
        near = {**raw, "expires_at": _iso(120)}
        oauth_account_store.write_token_payload(path, near)
        status, body, headers = answer
        route = ("POST", "/graphql") if status == 200 else ("GET", "/user/installations/10/repositories")
        rig.fake.routes[route] = lambda request: httpx.Response(status, json=body, headers=headers)
        with pytest.raises(github_scoped.RenewalFailed):
            github_scoped.remint_file(path, near, provider_id=PROVIDER, min_remaining_s=300)
        now = oauth_account_store.read_account_token(path.parent, path.stem)
        assert now["access_token"] == raw["access_token"] and github_scoped.dead_reason(now) == ""
        assert not github_scoped._kept_unheld(path)

    @pytest.mark.parametrize("answer, why", [
        ((422, {"detail": "scope_refused"}), "github_scoped_not_held"),
        ("answers_differ", "github_scoped_not_held"),
        ("forbidden_listing", "github_scoped_not_held"),
        ("new_token_refused", "github_scoped_not_held"),
    ])
    def test_a_renewal_github_refuses_ends_the_file(self, held_rig, answer, why):
        rig = held_rig
        path = _ensure(rig, _choose(rig))
        raw = oauth_account_store.read_account_token(path.parent, path.stem)
        near = {**raw, "expires_at": _iso(120)}
        oauth_account_store.write_token_payload(path, near)
        if answer == "answers_differ":
            rig.hub.reads[OUTSIDE.lower()] = "found"
        elif answer == "forbidden_listing":
            rig.fake.routes[("GET", "/user/installations/10/repositories")] = (403, {"message": "no"})
        elif answer == "new_token_refused":
            rig.fake.routes[("GET", "/user/installations")] = (401, {"message": "Bad credentials"})
        else:
            rig.mints.answer = answer
        assert github_scoped.remint_file(path, near, provider_id=PROVIDER, min_remaining_s=300) is False
        assert github_scoped.dead_reason(oauth_account_store.read_account_token(path.parent, path.stem)) == why
        # A list a renewal lost to GitHub's "no" is not asked for again at the next start.
        assert github_scoped._kept_unheld(path) is (why == "github_scoped_not_held")


class TestTheRefreshWorker:
    @pytest.fixture(autouse=True)
    def _worker_state(self):
        from services.oauth import oauth_refresh_worker
        oauth_refresh_worker._failure_state.clear()
        oauth_refresh_worker._pending_writes.clear()
        yield
        oauth_refresh_worker._failure_state.clear()
        oauth_refresh_worker._pending_writes.clear()

    def test_the_tick_renews_a_file_a_row_uses_and_ends_one_no_row_uses(self, held_rig):
        from services.oauth import oauth_refresh_worker
        rig = held_rig
        path = _ensure(rig, _choose(rig))
        raw = oauth_account_store.read_account_token(path.parent, path.stem)
        assert oauth_refresh_worker.renewable(raw)
        oauth_account_store.write_token_payload(path, {**raw, "expires_at": _iso(120)})
        asyncio.run(oauth_refresh_worker._refresh_tick())
        renewed = oauth_account_store.read_account_token(path.parent, path.stem)
        assert renewed["access_token"] == "ghu_narrowed_2" and github_scoped.dead_reason(renewed) == ""
        credential_store.remove_account_agent_binding(rig.sub, MCP, AGENT, LABEL)
        asyncio.run(oauth_refresh_worker._refresh_tick())
        assert not path.exists() and _ended_tokens(rig) == ["ghu_narrowed_2"]

    def test_a_renewal_that_may_work_later_backs_off(self, held_rig, monkeypatch):
        from services.oauth import oauth_refresh_worker
        rig = held_rig
        path = _ensure(rig, _choose(rig))
        raw = oauth_account_store.read_account_token(path.parent, path.stem)
        oauth_account_store.write_token_payload(path, {**raw, "expires_at": _iso(120)})
        rig.mints.answer = (429, {"detail": "rate_limited"})
        asyncio.run(oauth_refresh_worker._refresh_tick())
        assert str(path) in oauth_refresh_worker._failure_state
        asked = len(rig.seen)
        asyncio.run(oauth_refresh_worker._refresh_tick())
        assert len(rig.seen) == asked
        assert github_scoped.dead_reason(oauth_account_store.read_account_token(path.parent, path.stem)) == ""

    def test_a_narrowed_token_goes_to_no_other_relay_route(self, held_rig, monkeypatch):
        from services.oauth import oauth_refresh_worker
        rig = held_rig
        path = _ensure(rig, _choose(rig))
        raw = oauth_account_store.read_account_token(path.parent, path.stem)
        oauth_account_store.write_token_payload(path, {**raw, "expires_at": _iso(120)})
        asyncio.run(oauth_refresh_worker._refresh_tick())
        rig.hub.reads[OUTSIDE.lower()] = "found"
        with pytest.raises(github_scoped.NotHeld):
            _ensure(rig, _choose(rig, read_only=True))
        rig.hub.reads.clear()
        credential_store.remove_account_agent_binding(rig.sub, MCP, AGENT, LABEL)
        # The account's own token comes due too: its refresh takes the relay's async road.
        own = oauth_account_store.read_account_token(rig.token_dir(), LABEL)
        oauth_account_store.write_token_payload(rig.token_dir() / f"{LABEL}.json", {**own, "expires_at": _iso(120)})
        rig.answers["/v1/oauth/refresh"] = (200, {"access_token": "ghu_own_2", "refresh_token": "ghr_own_2",
                                                  "expires_in": 28800, "raw": {"via_relay": True}})
        asyncio.run(oauth_refresh_worker._refresh_tick())
        assert "/v1/oauth/refresh" in [route for route, _b, _t in rig.seen]
        assert len(rig.mints.made) == 3
        for route, body, _t in rig.seen:
            text = json.dumps(body)
            if any(token in text for token in rig.mints.made):
                assert route == _END, route
        assert sorted(_ended_tokens(rig)) == sorted(rig.mints.made[1:])


class TestAChangedReach:
    def test_a_changed_reach_ends_the_rows_files_no_row_uses(self, held_rig, monkeypatch):
        from services.apps import headless_exec
        rig = held_rig
        path = _ensure(rig, _choose(rig))
        dropped: list[str] = []

        async def drop(agent):
            dropped.append(agent)

        async def close(found, agent, mcp_name):
            return set()
        monkeypatch.setattr(headless_exec, "drop_idle", drop)
        monkeypatch.setattr(github_apps, "_close_on_reach", close)
        asyncio.run(github_apps.reach_changed(MCP, AGENT, rig.sub, LABEL, personal=True))
        assert github_scoped.dead_reason(oauth_account_store.read_account_token(path.parent, path.stem)) == ""
        _choose(rig, [INSIDE, OUTSIDE])
        asyncio.run(github_apps.reach_changed(MCP, AGENT, rig.sub, LABEL, personal=True))
        assert github_scoped.dead_reason(oauth_account_store.read_account_token(path.parent, path.stem)) == \
            credential_resolver.SCOPED_CHANGED
        assert dropped == [AGENT, AGENT]

    def test_the_app_pool_is_dropped_whatever_the_closes_do(self, held_rig, monkeypatch):
        from services.apps import headless_exec
        dropped: list[str] = []

        async def drop(agent):
            dropped.append(agent)

        async def close(found, agent, mcp_name):
            raise RuntimeError("a close failed")
        monkeypatch.setattr(headless_exec, "drop_idle", drop)
        monkeypatch.setattr(github_apps, "_close_on_reach", close)
        with pytest.raises(RuntimeError):
            asyncio.run(github_apps.reach_changed(MCP, AGENT, held_rig.sub, LABEL, personal=False))
        assert dropped == [AGENT]


# ---------------------------------------------------------------------------
# When the checks relax (credential_resolver, the command check)
# ---------------------------------------------------------------------------

@pytest.fixture
def agent_rig(held_rig, monkeypatch):
    """The held rig with the GitHub tool enabled on the agent."""
    from services.mcp import mcp_registry
    manifest = mcp_registry.get_manifest(MCP)
    monkeypatch.setattr(mcp_registry, "get_agent_mcps_all_placements", lambda agent: [manifest])
    return held_rig


def _build(rig, **kw):
    return credential_resolver.resolve_credentials(AGENT, rig.sub, task_scope="user", **kw)


def _gh(cred, *argv: str) -> str:
    from api.hooks import credentials as hooks
    return hooks._reach_refusal(cred, hooks.HookCliCredentialRequest(
        session_id="s", host="github.com", command=list(argv)))


def _git_pairs(result) -> list[tuple[str, str]]:
    env = result.env_by_mcp[MCP]
    return [(env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"]) for i in range(int(env["GIT_CONFIG_COUNT"]))]


class TestTheChecksRelax:
    def test_a_narrowed_token_lets_gh_pass_for_the_list(self, agent_rig):
        from core.credentials import mcp_gateway
        rig = agent_rig
        _choose(rig)
        result = _build(rig, may_mint=True)
        cred = result.cli_credentials[MCP]
        (path,) = _files(rig)
        assert (cred.token_ref.token_dir, cred.token_ref.account_label) == (str(path.parent), path.stem)
        assert cred.reach == {"repositories": [], "read_only": False, "personal": True, "held": True}
        got = mcp_gateway.resolve_cli_credential(cred)
        assert got.secret == rig.mints.made[0]
        # gh commands the list refuses today run, GitHub answers each one.
        for argv in (("search", "code", "word", "--owner", ORG), ("api", "graphql", "-f", "query=x"),
                     ("issue", "create", "-R", OUTSIDE, "-t", "x"), ("gist", "list")):
            assert _gh(cred, *argv) == "", argv
        assert _gh(cred, "auth", "token") == github_reach.GH_SHOWS_TOKEN
        assert not any(k.endswith("useHttpPath") for k, _v in _git_pairs(result))
        # The GitHub tool keeps the account's own token and the list.
        assert result.accounts[MCP].label == LABEL

    def test_under_read_only_a_held_list_still_refuses_every_change(self, agent_rig):
        rig = agent_rig
        _choose(rig, read_only=True)
        result = _build(rig, may_mint=True)
        cred = result.cli_credentials[MCP]
        assert cred.reach["held"] is True and cred.reach["read_only"] is True
        assert _gh(cred, "issue", "create", "-R", INSIDE, "-t", "x")
        assert _gh(cred, "issue", "list", "-R", OUTSIDE) == ""
        pairs = dict(_git_pairs(result))
        assert pairs.get("credential.https://github.com.useHttpPath") == "true"
        assert any(k.endswith(".pushInsteadOf") for k in pairs)

    def test_a_relay_without_the_route_keeps_todays_checks(self, agent_rig):
        rig = agent_rig
        _choose(rig)
        rig.answers[_SCOPED] = (404, {"detail": "Not Found"})
        for _ in range(2):
            result = _build(rig, may_mint=True)
            cred = result.cli_credentials[MCP]
            assert (cred.token_ref.token_dir, cred.token_ref.account_label) == (str(rig.token_dir()), LABEL)
            assert cred.reach == {"repositories": [INSIDE], "read_only": False, "personal": True}
            assert _gh(cred, "search", "code", "word", "--owner", ORG)
            assert _gh(cred, "issue", "create", "-R", OUTSIDE, "-t", "x")
            assert dict(_git_pairs(result)).get("credential.https://github.com.useHttpPath") == "true"
        assert [p for p, _b, _t in rig.seen if p == _SCOPED] == [_SCOPED]
        assert _files(rig) == []

    @pytest.mark.parametrize("fault", ["installation_id_not_a_number", "file_not_written", "read_back_fault",
                                       "fault_before_the_mint"])
    def test_an_error_of_another_kind_keeps_todays_checks_and_ends_the_token(self, agent_rig, monkeypatch, fault):
        rig = agent_rig
        _choose(rig)
        if fault == "installation_id_not_a_number":
            rig.hub.installations.append({"id": "eleven", "app_id": 4242, "account": {"login": "x", "id": 5}})
        elif fault == "file_not_written":
            real = oauth_account_store.write_token_payload

            def full_disk(path, payload):
                if path.name.startswith("s-"):
                    raise OSError(28, "No space left on device")
                return real(path, payload)
            monkeypatch.setattr(oauth_account_store, "write_token_payload", full_disk)
        elif fault == "read_back_fault":
            monkeypatch.setattr(github_scoped.github_app, "read_repositories",
                                lambda token, names, **_kw: (_ for _ in ()).throw(KeyError("r0")))
        else:
            monkeypatch.setattr(github_scoped, "_target", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")))
        result = _build(rig, may_mint=True)
        cred = result.cli_credentials[MCP]
        assert (cred.token_ref.token_dir, cred.token_ref.account_label) == (str(rig.token_dir()), LABEL)
        assert cred.reach == {"repositories": [INSIDE], "read_only": False, "personal": True}
        assert dict(_git_pairs(result)).get("credential.https://github.com.useHttpPath") == "true"
        assert _ended_tokens(rig) == rig.mints.made
        assert not [p for p in _files(rig)
                    if github_scoped.dead_reason(oauth_account_store.read_account_token(p.parent, p.stem)) == ""]

    def test_a_relay_without_the_route_writes_one_line_a_minute(self, agent_rig, caplog):
        rig = agent_rig
        _choose(rig)
        rig.answers[_SCOPED] = (404, {"detail": "Not Found"})
        caplog.set_level("DEBUG")
        for _ in range(3):
            _build(rig, may_mint=True)
            _build(rig)
        lines = [r for r in caplog.records if r.levelno >= 20 and r.name.startswith(("otodock",))
                 and ("github scoped" in r.getMessage() or "credentials:" in r.getMessage())]
        assert [r.getMessage() for r in lines] == [
            "github scoped: permissions no narrowed token asks for: administration",
            "github scoped: the relay does not serve the narrowed-token routes now (Not Found): "
            "OtoDock checks the lists for a minute"]

    def test_nothing_ticked_and_a_caller_that_does_not_mint_change_nothing(self, agent_rig):
        rig = agent_rig
        _choose(rig, repositories=())
        result = _build(rig, may_mint=True)
        assert result.cli_credentials[MCP].reach is None
        _choose(rig)
        result = _build(rig)
        assert result.cli_credentials[MCP].reach == {"repositories": [INSIDE], "read_only": False,
                                                     "personal": True}
        assert rig.seen == []

    def test_a_dead_narrowed_file_refuses_with_its_sentence(self, agent_rig):
        from core.credentials import mcp_gateway
        rig = agent_rig
        _choose(rig)
        cred = _build(rig, may_mint=True).cli_credentials[MCP]
        (path,) = _files(rig)
        github_scoped.end_file(path, credential_resolver.SCOPED_NOT_HELD)
        refused = mcp_gateway.resolve_cli_credential(cred)
        assert isinstance(refused, mcp_gateway.Refusal)
        assert refused.detail == credential_resolver.reconnect_wording(credential_resolver.SCOPED_NOT_HELD)
        assert refused.detail.startswith("GitHub no longer lists the repositories this agent may reach")
        for reason in (credential_resolver.SCOPED_RENEWING, credential_resolver.SCOPED_CHANGED):
            assert "reconnect" not in credential_resolver.reconnect_wording(reason)

    def test_a_session_taken_back_keeps_its_own_reach_and_token(self, agent_rig):
        import uuid

        from core.credentials import mcp_gateway
        from core.session.visibility import SCOPE_USER
        rig = agent_rig
        _choose(rig)
        rig.answers[_SCOPED] = (404, {"detail": "Not Found"})
        checked = _build(rig, may_mint=True)
        github_scoped._silent_until = 0.0
        rig.answers[_SCOPED] = rig.mints
        held = _build(rig, may_mint=True)
        sessions = {}
        for name, result in (("checked", checked), ("held", held)):
            sid = str(uuid.uuid4())
            mcp_gateway.write_descriptor(
                sid, {}, cli=result.cli_credentials, agent=AGENT, user_sub=rig.sub, task_scope=SCOPE_USER,
                accounts={MCP: mcp_gateway.account_text(result.accounts[MCP])})
            sessions[name] = sid
        doc = mcp_gateway.read_descriptor(sessions["checked"])
        cli = doc["cli"][MCP]
        # The session built on the list's checks keeps them after a file was
        # made since: its own reach, its own token, git's settings for them.
        assert cli.reach == {"repositories": [INSIDE], "read_only": False, "personal": True}
        assert cli.token_ref.account_label == LABEL and _gh(cli, "search", "code", "word")
        assert mcp_gateway.read_descriptor(sessions["held"])["cli"][MCP].reach["held"] is True
        assert not github_apps.reach_moved(sessions["checked"])
        assert not github_apps.reach_moved(sessions["held"])
        _choose(rig, [INSIDE, OUTSIDE])
        assert github_apps.reach_moved(sessions["checked"])
        assert github_apps.reach_moved(sessions["held"])
        for sid in sessions.values():
            mcp_gateway.remove_descriptor(sid)


def test_no_test_reaches_github_or_the_hosted_relay(_no_github_or_hosted_relay, monkeypatch):
    """The suite's guard: GitHub's own client with no stand-in, and the
    relay's pinned client toward the hosted address, are refused before
    any packet leaves, and the test that asked fails."""
    monkeypatch.setattr(config, "OTODOCK_RELAY_BASE", "https://api.otodock.io")
    monkeypatch.setattr(relay_client, "is_available", lambda: True)
    monkeypatch.setattr(relay_client, "_relay_identity", lambda: {"install_id": "inst-1", "license": ""})
    with pytest.raises(github_scoped.NotHeld):
        github_scoped.held("ghu_x", own_token=_OWN, installation_id="10", account_id=ORG_ID,
                           reach=github_reach.reach_of([INSIDE], False), permissions={"contents": "read"})
    with pytest.raises(httpx.HTTPError):
        relay_client.oauth_app_scoped_end(provider_id="github", access_token="ghu_x")
    assert sorted(set(_no_github_or_hosted_relay)) == ["api.github.com", "api.otodock.io"]
    _no_github_or_hosted_relay.clear()


class TestARemovedRow:
    def test_a_persons_choice_taken_out_ends_its_narrowed_file_at_once(self, held_rig, monkeypatch):
        from api.mcp import account_sets, credentials as credentials_api
        from auth.providers import UserContext
        rig = held_rig
        path = _ensure(rig, _choose(rig))

        async def allowed(user, agent):
            return None
        monkeypatch.setattr(credentials_api, "_assigned_gate", allowed)
        user = UserContext(sub=rig.sub, email="a@test.example", name="A", role="creator", agents=[], agent_roles={})
        asyncio.run(account_sets.delete_agent_account(MCP, AGENT, account_label=LABEL, user=user))
        assert github_scoped.dead_reason(oauth_account_store.read_account_token(path.parent, path.stem)) == \
            credential_resolver.SCOPED_CHANGED

    def test_a_persons_whole_set_emptied_ends_its_narrowed_file_at_once(self, held_rig, monkeypatch):
        from api.mcp import credentials as credentials_api
        from auth.providers import UserContext
        rig = held_rig
        path = _ensure(rig, _choose(rig))

        async def allowed(user, agent):
            return None
        monkeypatch.setattr(credentials_api, "_assigned_gate", allowed)
        user = UserContext(sub=rig.sub, email="a@test.example", name="A", role="creator", agents=[], agent_roles={})
        asyncio.run(credentials_api.remove_agent_binding(MCP, AGENT, user=user))
        assert github_scoped.dead_reason(oauth_account_store.read_account_token(path.parent, path.stem)) == \
            credential_resolver.SCOPED_CHANGED

    def test_the_app_removed_at_github_ends_the_accounts_narrowed_file_at_once(self, held_rig, monkeypatch):
        from types import SimpleNamespace

        from core.remote import mcp_gateway_push
        from services.notifications import notification_manager
        from services.webhooks import relay_notices, subscription_manager
        rig = held_rig
        path = _ensure(rig, _choose(rig))
        credential_store.remove_account_agent_binding(rig.sub, MCP, AGENT, LABEL)

        async def quiet(*a, **k):
            return None
        monkeypatch.setattr(subscription_manager, "cleanup_account_subscriptions", quiet)
        monkeypatch.setattr(notification_manager, "fire_notification", quiet)
        monkeypatch.setattr(mcp_gateway_push, "tick_soon", lambda: None)
        match = relay_notices._Match(rig.token_dir() / f"{LABEL}.json", rig.sub, LABEL)
        notice = SimpleNamespace(notice_id="n-1234567890", provider_id=PROVIDER)
        asyncio.run(relay_notices._after(notice, [(match, [MCP])]))
        assert github_scoped.dead_reason(oauth_account_store.read_account_token(path.parent, path.stem)) == \
            credential_resolver.SCOPED_CHANGED

    def test_a_row_of_the_agents_own_set_taken_out_ends_its_narrowed_file_at_once(self, held_rig):
        from services.remote import chat_reload
        from storage import database as task_store
        from storage.identity import service_account_set
        rig = held_rig
        task_store.add_user_agent(rig.sub, AGENT, "manager", "test")
        assert service_account_set.add_service_account_to_agent(
            MCP, AGENT, account_label=LABEL, owner_sub=rig.sub, repositories=[INSIDE]) == ""
        reach = github_reach.reach_of([INSIDE], False)
        path = _ensure(rig, reach)
        assert asyncio.run(chat_reload.remove_service_account(MCP, AGENT, owner_sub=rig.sub, account_label=LABEL))
        assert github_scoped.dead_reason(oauth_account_store.read_account_token(path.parent, path.stem)) == \
            credential_resolver.SCOPED_CHANGED

    def test_a_fault_while_marking_never_stops_a_change_of_the_reach(self, held_rig, monkeypatch):
        from services.apps import headless_exec
        dropped: list[str] = []
        closed: list[str] = []

        async def drop(agent):
            dropped.append(agent)

        async def close(found, agent, mcp_name):
            closed.append(agent)
            return set()
        monkeypatch.setattr(headless_exec, "drop_idle", drop)
        monkeypatch.setattr(github_apps, "_close_on_reach", close)
        monkeypatch.setattr(github_scoped, "end_unused",
                            lambda *a: (_ for _ in ()).throw(RuntimeError("a fault")))
        asyncio.run(github_apps.reach_changed(MCP, AGENT, held_rig.sub, LABEL, personal=True))
        assert closed == [AGENT] and dropped == [AGENT]
