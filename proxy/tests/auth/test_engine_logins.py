"""The engine connect routes.

Each ChatGPT device login runs in a private Codex home that only its own
``status`` and ``finish`` read; a ``start`` touches only the caller's own
earlier login; every connect route takes a dashboard principal; a start
is rate limited per person. Everything is mocked: the spawned ``codex``
is a fake that prints the URL and code when released and writes its
``auth.json`` where the spawn env's ``CODEX_HOME`` says (or at the
module's global path when the env carries none).
"""

import asyncio
import base64
import json
import logging
import os
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import DEFAULT, MagicMock

import pytest
from fastapi import HTTPException

from api.auth import claude_oauth as claude_api, openai_oauth as openai_api
from api.auth.openai_oauth import OAuthFinishRequest, OAuthStartRequest
from auth import rate_limiter

A = SimpleNamespace(sub="user-a", role="member")
B = SimpleNamespace(sub="user-b", role="member")
ADMIN = SimpleNamespace(sub="user-admin", role="admin")
BEARER = SimpleNamespace(sub="user-a", role="admin", is_api_key=True)

_BUCKET = getattr(openai_api, "_START_BUCKET", "oauth_start_openai")


def _blob(who: str) -> dict:
    return {
        "auth_mode": "chatgpt",
        "tokens": {
            "id_token": f"idtok-{who}",
            "access_token": f"ACCESS-{who}",
            "refresh_token": f"REFRESH-{who}",
            "account_id": f"acct-{who}",
        },
        "last_refresh": "2026-09-28T00:00:00Z",
    }


def _jwt(claims: dict) -> str:
    seg = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=").decode()
    return f"hdr.{seg}.sig"


class FakeCodex:
    """A stand-in for the spawned ``codex login --device-auth``."""

    def __init__(self, argv, kwargs, global_path: Path):
        self.argv = argv
        self.kwargs = kwargs
        self.env = kwargs.get("env") or {}
        self.pid = None
        self.returncode = None
        self.signals: list[int] = []
        self.parked = asyncio.Event()
        self._wake = asyncio.Event()
        self._released = False
        self._lines = [b"Open https://auth.openai.com/codex/device\n", b"ABCD-EFGH\n"]
        self.stdout = self
        home = self.env.get("CODEX_HOME")
        self.auth_path = Path(home) / "auth.json" if home else global_path

    async def readline(self) -> bytes:
        if not self._released and self.returncode is None:
            self.parked.set()
            await self._wake.wait()
        if not self._released or not self._lines:
            return b""
        return self._lines.pop(0)

    def release(self) -> None:
        self._released = True
        self._wake.set()

    def exit(self, rc: int = 0) -> None:
        self.returncode = rc
        self._wake.set()

    def send_signal(self, sig) -> None:
        self.signals.append(int(sig))
        self.exit(-int(sig))

    def terminate(self) -> None:
        self.send_signal(15)

    def kill(self) -> None:
        self.send_signal(9)

    async def wait(self) -> int:
        while self.returncode is None:  # noqa: ASYNC110  # a fake process's return code: the fake has no event
            await asyncio.sleep(0.001)
        return self.returncode

    def complete(self, blob: dict) -> None:
        self.auth_path.parent.mkdir(parents=True, exist_ok=True)
        self.auth_path.write_text(json.dumps(blob))
        self.exit(0)


@pytest.fixture
def rig(tmp_path, monkeypatch):
    base = tmp_path / "logins"
    global_path = tmp_path / "global" / "auth.json"
    procs: list[FakeCodex] = []

    async def spawn(*argv, **kwargs):
        proc = FakeCodex(argv, kwargs, global_path)
        procs.append(proc)
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(openai_api, "_LOGIN_HOME_BASE", base, raising=False)
    monkeypatch.setattr(openai_api, "_AUTH_JSON_PATH", global_path, raising=False)
    monkeypatch.setattr(openai_api, "_END_GRACE_S", 0.01, raising=False)
    monkeypatch.setattr(openai_api, "_FINISH_EXIT_GRACE_S", 0.01, raising=False)
    monkeypatch.setattr(openai_api, "_require_chatgpt_login_engine", lambda layer: None)
    store = MagicMock()
    store.list_subscriptions.return_value = []
    store.add_subscription.return_value = {"id": "new-sub"}
    store.get_subscription.return_value = {"id": "refreshed-sub"}
    monkeypatch.setattr(openai_api, "subscription_store", store)
    monkeypatch.setattr(openai_api, "subscription_pool", MagicMock())
    from services.engines import subscription_windows
    from storage import database
    monkeypatch.setattr(subscription_windows, "schedule_poll", lambda sid: None)
    monkeypatch.setattr(database, "get_user", lambda sub: {"role": "member"})
    openai_api._active_logins.clear()
    claude_api._oauth_states.clear()
    rate_limiter._attempts.clear()
    yield SimpleNamespace(procs=procs, base=base, global_path=global_path, store=store)
    openai_api._active_logins.clear()
    claude_api._oauth_states.clear()
    rate_limiter._attempts.clear()


def _start(user):
    return asyncio.ensure_future(
        openai_api.oauth_start(OAuthStartRequest(owner_type="user"), user=user),
    )


async def _parked(rig, n: int) -> FakeCodex:
    for _ in range(400):
        if len(rig.procs) >= n and rig.procs[n - 1].parked.is_set():
            return rig.procs[n - 1]
        await asyncio.sleep(0.005)
    raise AssertionError("the login did not reach its read window")


async def _connected(rig, user):
    """Start a login for ``user`` and let its fake print the URL and code
    (a start that fails before its read window raises its own error)."""
    task = _start(user)
    parked = asyncio.ensure_future(_parked(rig, len(rig.procs) + 1))
    await asyncio.wait({task, parked}, return_when=asyncio.FIRST_COMPLETED)
    if task.done() and not parked.done():
        parked.cancel()
        await task
    proc = await parked
    proc.release()
    return await task, proc


def _finish(login_id: str, user):
    return openai_api.oauth_finish(OAuthFinishRequest(login_id=login_id), user=user)


def _status(login_id: str, user):
    return openai_api.oauth_status(login_id, user=user)


# ---------------------------------------------------------------------------
# One home per login, read only by its own login
# ---------------------------------------------------------------------------

def test_two_people_never_share_a_login_result(rig):
    async def scenario():
        ta = _start(A)
        pa = await _parked(rig, 1)
        tb = _start(B)                    # inside A's read window
        pb = await _parked(rig, 2)
        pa.release()
        pb.release()
        ra, rb = await ta, await tb

        pa.complete(_blob("A"))
        assert (await _status(rb["login_id"], B))["status"] == "pending"
        with pytest.raises(HTTPException) as exc:
            await _finish(rb["login_id"], B)
        assert exc.value.status_code == 400
        rig.store.add_subscription.assert_not_called()
        rig.store.update_credential_data.assert_not_called()

        assert (await _status(ra["login_id"], A))["status"] == "completed"
        await _finish(ra["login_id"], A)
        kw = rig.store.add_subscription.call_args.kwargs
        assert kw["owner_sub"] == "user-a"
        assert kw["oauth_email"] == "acct-A"
        assert kw["credential_data"]["oauth_token"]["accessToken"] == "ACCESS-A"
        assert kw["credential_data"]["codex_auth_blob"]["tokens"]["id_token"] == "idtok-A"
        homes = {pa.env.get("CODEX_HOME"), pb.env.get("CODEX_HOME")}
        assert None not in homes and len(homes) == 2

    asyncio.run(scenario())


def test_status_waits_for_a_whole_file(rig):
    async def scenario():
        ra, pa = await _connected(rig, A)
        pa.auth_path.parent.mkdir(parents=True, exist_ok=True)
        pa.auth_path.write_text('{"tokens": {"acc')
        assert (await _status(ra["login_id"], A))["status"] == "pending"
        pa.complete(_blob("A"))
        assert (await _status(ra["login_id"], A))["status"] == "completed"

    asyncio.run(scenario())


def test_finish_refuses_a_blob_without_identity(rig):
    async def scenario():
        ra, pa = await _connected(rig, A)
        pa.complete({"tokens": {"access_token": "ACCESS-A", "refresh_token": "R"}})
        with pytest.raises(HTTPException) as exc:
            await _finish(ra["login_id"], A)
        assert exc.value.status_code == 400
        assert "did not identify" in exc.value.detail
        rig.store.add_subscription.assert_not_called()
        rig.store.update_credential_data.assert_not_called()
        assert not Path(pa.env["CODEX_HOME"]).exists()  # noqa: ASYNC240  # a test's own temporary files

    asyncio.run(scenario())


def test_identity_falls_back_to_the_id_token_claims(rig):
    async def scenario():
        ra, pa = await _connected(rig, A)
        pa.complete({"tokens": {
            "access_token": "ACCESS-A",
            "id_token": _jwt({"email": "Person@Example.com"}),
        }})
        await _finish(ra["login_id"], A)
        assert rig.store.add_subscription.call_args.kwargs["oauth_email"] == "Person@Example.com"

    asyncio.run(scenario())


def test_finish_removes_the_login_home(rig):
    async def scenario():
        ra, pa = await _connected(rig, A)
        home = Path(pa.env["CODEX_HOME"])
        assert home.is_dir()  # noqa: ASYNC240  # a test's own temporary files
        pa.complete(_blob("A"))
        await _finish(ra["login_id"], A)
        assert not home.exists()  # noqa: ASYNC240  # a test's own temporary files
        assert ra["login_id"] not in openai_api._active_logins

    asyncio.run(scenario())


def _refused_on_loop(*_a, **_kw):
    """A store mock's side effect: refuse a call made on a thread with a
    running event loop (a worker thread has none)."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return DEFAULT
    raise AssertionError("a store call ran on the event loop")


def test_finish_stores_the_login_off_the_loop(rig, monkeypatch):
    from storage import database
    for name in ("list_subscriptions", "add_subscription", "get_subscription",
                 "update_credential_data", "update_subscription"):
        getattr(rig.store, name).side_effect = _refused_on_loop
    get_user = MagicMock(side_effect=_refused_on_loop, return_value={"role": "member"})
    monkeypatch.setattr(database, "get_user", get_user)

    async def scenario():
        ra, pa = await _connected(rig, A)
        pa.complete(_blob("A"))
        await _finish(ra["login_id"], A)
        rig.store.add_subscription.assert_called_once()
        get_user.assert_called_once_with("user-a")

        # The same account again: the row is matched and re-read.
        rig.store.list_subscriptions.return_value = [{
            "id": "row-a", "auth_type": "oauth", "provider": "openai",
            "oauth_email": "acct-A", "status": "active",
        }]
        ra, pa = await _connected(rig, A)
        pa.complete(_blob("A"))
        assert await _finish(ra["login_id"], A) == {"subscription": {"id": "refreshed-sub"}, "created": False}
        rig.store.get_subscription.assert_called_once_with("row-a")
        rig.store.add_subscription.assert_called_once()

    asyncio.run(scenario())


class _LoopFileGuard:
    """While armed, refuses file work (a directory made, a mode set, a
    directory listed or removed, a file read or tested) on a thread with a
    running event loop; a worker thread has none. Disarmed around the test
    body's own file work (the fake CLI writing its file)."""

    def __init__(self, monkeypatch):
        import shutil
        self.armed = False
        for owner, name in ((os, "mkdir"), (os, "chmod"), (os, "scandir"),
                            (shutil, "rmtree"), (Path, "read_text"), (Path, "exists")):
            monkeypatch.setattr(owner, name, self._guarded(getattr(owner, name), name))

    def _guarded(self, real, name):
        def call(*a, **kw):
            if self.armed:
                try:
                    asyncio.get_running_loop()
                except RuntimeError:
                    pass
                else:
                    raise AssertionError(f"{name} ran on the event loop")
            return real(*a, **kw)
        return call


def test_start_poll_and_finish_do_their_file_work_off_the_loop(rig, monkeypatch):
    guard = _LoopFileGuard(monkeypatch)

    async def scenario():
        guard.armed = True
        ra, pa = await _connected(rig, A)          # the sweep, the home
        assert (await _status(ra["login_id"], A))["status"] == "pending"
        guard.armed = False
        pa.complete(_blob("A"))
        guard.armed = True
        assert (await _status(ra["login_id"], A))["status"] == "completed"
        await _finish(ra["login_id"], A)           # the read, the removal
        guard.armed = False
        assert not Path(pa.env["CODEX_HOME"]).exists()  # noqa: ASYNC240  # a test's own temporary files
        rig.store.add_subscription.assert_called_once()

    asyncio.run(scenario())


def test_an_ended_login_and_the_sweep_remove_homes_off_the_loop(rig, monkeypatch):
    guard = _LoopFileGuard(monkeypatch)

    async def scenario():
        ra, pa = await _connected(rig, A)
        pa.exit(1)
        guard.armed = True
        assert (await _status(ra["login_id"], A))["status"] == "failed"
        guard.armed = False
        assert not Path(pa.env["CODEX_HOME"]).exists()  # noqa: ASYNC240  # a test's own temporary files

        rb, pb = await _connected(rig, B)
        openai_api._active_logins[rb["login_id"]]["started_at"] -= 1201
        old = rig.base / "orphan-old"
        old.mkdir()
        stale = time.time() - 1300
        os.utime(old, (stale, stale))
        guard.armed = True
        await _connected(rig, A)                   # the sweep ends B's, removes the orphan
        guard.armed = False
        assert rb["login_id"] not in openai_api._active_logins
        assert not old.exists() and not Path(pb.env["CODEX_HOME"]).exists()  # noqa: ASYNC240  # a test's own temporary files

    asyncio.run(scenario())


def _poll_read_hook(monkeypatch, during_read, *, first: bool = False):
    """Run ``during_read`` while the poll's file read is in flight (before
    the read itself when ``first``) when the read runs in a worker thread.
    A read on the loop cannot overlap anything: ``during_read`` then runs
    after the poll's loop slice, or not at all when ``first``."""
    real = openai_api._whole_login_file

    def read(home):
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            if first:
                during_read()
                return real(home)
            out = real(home)
            during_read()
            return out
        out = real(home)
        if not first:
            asyncio.get_running_loop().call_soon(during_read)
        return out

    monkeypatch.setattr(openai_api, "_whole_login_file", read)


def test_a_cli_that_exits_during_the_poll_read_is_not_failed(rig, monkeypatch):
    """The CLI writes its file, then exits: an exit seen only after a read
    that found no file is no failure, and the home stays for the finish."""
    async def scenario():
        ra, pa = await _connected(rig, A)
        loop = asyncio.get_running_loop()

        def write_and_exit():
            pa.auth_path.write_text(json.dumps(_blob("A")))
            if threading.get_ident() == loop_thread:
                pa.returncode = 0
                return
            done = threading.Event()
            loop.call_soon_threadsafe(lambda: (setattr(pa, "returncode", 0), done.set()))
            done.wait(5)

        loop_thread = threading.get_ident()
        _poll_read_hook(monkeypatch, write_and_exit)
        assert (await _status(ra["login_id"], A))["status"] in ("pending", "completed")
        assert Path(pa.env["CODEX_HOME"]).is_dir()  # noqa: ASYNC240  # a test's own temporary files
        assert ra["login_id"] in openai_api._active_logins

    asyncio.run(scenario())


def test_a_poll_that_overlaps_the_finish_never_ends_the_login(rig, monkeypatch):
    """A poll whose read is in flight while the same login is finished
    answers as the finish left it (completed, or 404 once it is gone) and
    never reports it failed."""
    async def scenario():
        ra, pa = await _connected(rig, A)
        pa.complete(_blob("A"))
        finished = asyncio.Event()

        async def finish_now():
            await _finish(ra["login_id"], A)
            finished.set()

        loop = asyncio.get_running_loop()

        def finish_during_read():
            done = threading.Event()
            loop.call_soon_threadsafe(
                lambda: asyncio.ensure_future(finish_now()).add_done_callback(lambda _f: done.set()))
            done.wait(5)

        _poll_read_hook(monkeypatch, finish_during_read, first=True)
        try:
            answer = (await _status(ra["login_id"], A))["status"]
        except HTTPException as exc:
            answer = exc.status_code
        if not finished.is_set():
            await finish_now()
        assert answer in ("completed", 404)
        rig.store.add_subscription.assert_called_once()

    asyncio.run(scenario())


def test_a_failed_login_is_ended_when_reported(rig):
    async def scenario():
        ra, pa = await _connected(rig, A)
        home = Path(pa.env["CODEX_HOME"])
        pa.exit(1)
        assert (await _status(ra["login_id"], A))["status"] == "failed"
        assert ra["login_id"] not in openai_api._active_logins
        assert not home.exists()  # noqa: ASYNC240  # a test's own temporary files

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# A start touches only the caller's own login
# ---------------------------------------------------------------------------

def test_a_start_leaves_another_persons_login_alive(rig):
    async def scenario():
        ra, pa = await _connected(rig, A)
        pa.complete(_blob("A"))            # A's file is on disk, unfinished
        rb, pb = await _connected(rig, B)
        assert pa.signals == []
        assert ra["login_id"] in openai_api._active_logins
        assert pa.auth_path.is_file()
        assert (await _status(ra["login_id"], A))["status"] == "completed"

        ra2, pa2 = await _connected(rig, A)  # A's own next start ends A's earlier login
        assert ra["login_id"] not in openai_api._active_logins
        assert not pa.auth_path.exists()
        assert pb.signals == [] and rb["login_id"] in openai_api._active_logins
        assert ra2["login_id"] in openai_api._active_logins

    asyncio.run(scenario())


def test_a_login_is_registered_before_its_output_is_read(rig):
    async def scenario():
        ta = _start(A)
        pa = await _parked(rig, 1)
        registered = [m for m in openai_api._active_logins.values() if m["user_sub"] == "user-a"]
        assert len(registered) == 1 and registered[0]["proc"] is pa
        pa.release()
        await ta

    asyncio.run(scenario())


def test_the_log_says_a_line_came_and_never_holds_the_code(rig, caplog):
    caplog.set_level(logging.DEBUG, logger=openai_api.logger.name)

    async def scenario():
        task = _start(A)
        proc = await _parked(rig, 1)
        # The link carries the code too: no line of either reaches the log.
        proc._lines = [b"Open https://auth.openai.com/codex/device?user_code=ABCD-EFGH\n", b"ABCD-EFGH\n"]
        proc.release()
        started = await task
        assert started["user_code"] == "ABCD-EFGH"
        assert "ABCD-EFGH" in started["url"]

    asyncio.run(scenario())
    said = [r.getMessage() for r in caplog.records]
    assert not any("ABCD-EFGH" in m for m in said)
    assert any("output line 2 read" in m for m in said)


def test_a_start_that_reads_no_code_ends_its_sign_in(rig):
    async def scenario():
        task = _start(A)
        proc = await _parked(rig, 1)
        # The code comes before the link, so the start never reads it as one.
        proc._lines = [b"ABCD-EFGH\n", b"Open https://auth.openai.com/codex/device\n"]
        proc.release()
        exc = await _refusal(task)
        assert exc.status_code == 500
        assert "could not start" in exc.detail
        assert openai_api._active_logins == {}
        assert proc.signals
        assert not rig.base.exists() or list(rig.base.iterdir()) == []

    asyncio.run(scenario())


def test_a_start_replaced_by_a_newer_one_answers_409(rig):
    async def scenario():
        ta = _start(A)
        pa = await _parked(rig, 1)
        ta2 = _start(A)
        pa2 = await _parked(rig, 2)
        with pytest.raises(HTTPException) as exc:
            await ta
        assert exc.value.status_code == 409
        assert 15 in pa.signals
        pa2.release()
        ra2 = await ta2
        assert list(openai_api._active_logins) == [ra2["login_id"]]
        assert not Path(pa.env["CODEX_HOME"]).exists()  # noqa: ASYNC240  # a test's own temporary files

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# Whose account a sign-in is stored for, and on which row
# ---------------------------------------------------------------------------

async def _signed_in(rig, user, owner_type: str, blob: dict):
    """A login started by ``user`` for ``owner_type`` whose CLI wrote ``blob``."""
    task = asyncio.ensure_future(openai_api.oauth_start(OAuthStartRequest(owner_type=owner_type), user=user))
    proc = await _parked(rig, len(rig.procs) + 1)
    proc.release()
    started = await task
    proc.complete(blob)
    return started["login_id"]


def _row(owner: str, identity: str, **over) -> dict:
    return {"id": f"row-{owner}", "auth_type": "oauth", "provider": "openai", "oauth_email": identity,
            "status": "active", "contribute_platform": False, "label": "ChatGPT (subscription)",
            "owner_sub": owner, **over}


def test_an_admins_platform_sign_in_is_a_new_row_of_theirs_in_the_pool(rig):
    async def scenario():
        login = await _signed_in(rig, ADMIN, "platform", _blob("A"))
        done = await _finish(login, ADMIN)
        kw = rig.store.add_subscription.call_args.kwargs
        assert (kw["owner_sub"], kw["layer"], kw["oauth_email"]) == ("user-admin", "codex-cli", "acct-A")
        assert kw["use_personal"] is True and kw["contribute_platform"] is True
        assert done == {"subscription": {"id": "new-sub"}, "created": True}

    asyncio.run(scenario())


def test_a_members_own_sign_in_is_theirs_and_out_of_the_pool(rig):
    async def scenario():
        login = await _signed_in(rig, A, "user", _blob("A"))
        await _finish(login, A)
        kw = rig.store.add_subscription.call_args.kwargs
        assert kw["owner_sub"] == "user-a"
        assert kw["use_personal"] is True and kw["contribute_platform"] is False

    asyncio.run(scenario())


def _roles(monkeypatch, **by_sub: str) -> None:
    """The role the database holds for each person, read when the finish stores."""
    from storage import database
    monkeypatch.setattr(database, "get_user", lambda sub: {"role": by_sub.get(sub, "member")})


def test_an_admins_own_sign_in_from_settings_is_theirs_and_shared_with_the_agents(rig, monkeypatch):
    _roles(monkeypatch, **{"user-admin": "admin"})

    async def scenario():
        login = await _signed_in(rig, ADMIN, "user", _blob("A"))
        await _finish(login, ADMIN)
        kw = rig.store.add_subscription.call_args.kwargs
        assert kw["owner_sub"] == "user-admin"
        assert kw["use_personal"] is True and kw["contribute_platform"] is True

    asyncio.run(scenario())


def test_an_own_sign_in_is_shared_by_the_role_the_person_holds_at_the_finish(rig, monkeypatch):
    raised = SimpleNamespace(sub="user-a", role="admin")
    lowered = SimpleNamespace(sub="user-admin", role="member")

    async def scenario():
        # Made an admin after the start: the new row is shared with the agents.
        _roles(monkeypatch, **{"user-admin": "admin"})
        login = await _signed_in(rig, A, "user", _blob("A"))
        _roles(monkeypatch, **{"user-a": "admin", "user-admin": "admin"})
        await _finish(login, raised)
        kw = rig.store.add_subscription.call_args.kwargs
        assert kw["owner_sub"] == "user-a" and kw["contribute_platform"] is True

        # An admin lowered after the start: the new row is not shared.
        _roles(monkeypatch, **{"user-a": "admin", "user-admin": "admin"})
        login = await _signed_in(rig, ADMIN, "user", _blob("B"))
        _roles(monkeypatch, **{"user-a": "admin"})
        await _finish(login, lowered)
        kw = rig.store.add_subscription.call_args.kwargs
        assert kw["owner_sub"] == "user-admin" and kw["contribute_platform"] is False

    asyncio.run(scenario())


def test_a_members_platform_start_is_refused(rig):
    async def scenario():
        exc = await _refusal(openai_api.oauth_start(OAuthStartRequest(owner_type="platform"), user=A))
        assert exc.status_code == 403
        assert rig.procs == []

    asyncio.run(scenario())


def test_a_platform_finish_by_someone_no_longer_an_admin_stores_nothing(rig):
    async def scenario():
        login = await _signed_in(rig, ADMIN, "platform", _blob("A"))
        exc = await _refusal(_finish(login, SimpleNamespace(sub="user-admin", role="member")))
        assert exc.status_code == 403
        rig.store.add_subscription.assert_not_called()
        rig.store.update_credential_data.assert_not_called()

    asyncio.run(scenario())


def test_the_match_reads_the_signing_persons_rows_alone(rig):
    # B already holds the account A signs in as: A gets a row of their own.
    b_row = _row("user-b", "acct-A")
    rig.store.list_subscriptions.side_effect = (
        lambda layer=None, owner_sub=None, include_disabled=False: [b_row] if owner_sub in (None, "user-b") else [])

    async def scenario():
        login = await _signed_in(rig, A, "user", _blob("A"))
        await _finish(login, A)
        assert rig.store.list_subscriptions.call_args.kwargs["owner_sub"] == "user-a"
        assert rig.store.add_subscription.call_args.kwargs["owner_sub"] == "user-a"
        rig.store.update_credential_data.assert_not_called()

    asyncio.run(scenario())


def test_a_renewed_row_keeps_its_pool_flag_its_turned_off_status_and_its_name(rig):
    mine = _row("user-a", "acct-A", status="disabled", contribute_platform=False, label="Our Plus seat")
    rig.store.list_subscriptions.return_value = [mine]

    async def scenario():
        login = await _signed_in(rig, A, "user", _blob("A"))
        done = await _finish(login, A)
        # Turned-off rows are read too: the match finds this one, never a second row.
        assert rig.store.list_subscriptions.call_args.kwargs["include_disabled"] is True
        rig.store.add_subscription.assert_not_called()
        rig.store.update_credential_data.assert_called_once()
        kw = rig.store.update_subscription.call_args.kwargs
        assert kw["status"] == "disabled"
        assert "label" not in kw and "contribute_platform" not in kw and "use_personal" not in kw
        assert done == {"subscription": {"id": "refreshed-sub"}, "created": False}

    asyncio.run(scenario())


def test_a_row_with_no_identity_is_never_adopted(rig):
    rig.store.list_subscriptions.return_value = [_row("user-a", "")]

    async def scenario():
        login = await _signed_in(rig, A, "user", _blob("A"))
        await _finish(login, A)
        rig.store.update_credential_data.assert_not_called()
        assert rig.store.add_subscription.call_args.kwargs["oauth_email"] == "acct-A"

    asyncio.run(scenario())


def test_a_finish_naming_another_engine_stores_on_the_logins_own(rig):
    async def scenario():
        login = await _signed_in(rig, A, "user", _blob("A"))
        await openai_api.oauth_finish(OAuthFinishRequest(login_id=login, layer="claude-code-cli"), user=A)
        assert rig.store.add_subscription.call_args.kwargs["layer"] == "codex-cli"

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# A login the server no longer holds says it ended, never that it was stored
# ---------------------------------------------------------------------------

_ENDED = "This sign-in has ended. Start it again."


async def _refusal(call) -> HTTPException:
    with pytest.raises(HTTPException) as exc:
        await call
    return exc.value


def test_a_login_replaced_by_a_newer_start_says_it_ended(rig):
    async def scenario():
        ra, _ = await _connected(rig, A)
        await _connected(rig, A)
        for call in (_status(ra["login_id"], A), _finish(ra["login_id"], A)):
            exc = await _refusal(call)
            assert (exc.status_code, exc.detail) == (404, _ENDED)
        rig.store.add_subscription.assert_not_called()

    asyncio.run(scenario())


def test_a_swept_login_and_an_unknown_one_say_they_ended(rig):
    async def scenario():
        ra, _ = await _connected(rig, A)
        openai_api._active_logins[ra["login_id"]]["started_at"] -= 1201
        await _connected(rig, B)
        for login_id in (ra["login_id"], "never-started"):
            for call in (_status(login_id, A), _finish(login_id, A)):
                exc = await _refusal(call)
                assert (exc.status_code, exc.detail) == (404, _ENDED)
        rig.store.add_subscription.assert_not_called()

    asyncio.run(scenario())


def test_another_persons_login_is_refused_and_stays_theirs(rig):
    async def scenario():
        ra, _ = await _connected(rig, A)
        for call in (_status(ra["login_id"], B), _finish(ra["login_id"], B)):
            exc = await _refusal(call)
            assert exc.status_code == 403
        assert ra["login_id"] in openai_api._active_logins

    asyncio.run(scenario())


def test_the_sweep_removes_stale_logins_and_orphan_homes(rig):
    async def scenario():
        ra, pa = await _connected(rig, A)
        openai_api._active_logins[ra["login_id"]]["started_at"] -= 1201
        old = rig.base / "orphan-old"
        young = rig.base / "orphan-young"
        old.mkdir()
        young.mkdir()
        stale = time.time() - 1300
        os.utime(old, (stale, stale))
        await _connected(rig, B)
        assert ra["login_id"] not in openai_api._active_logins
        assert 15 in pa.signals
        assert not Path(pa.env["CODEX_HOME"]).exists()  # noqa: ASYNC240  # a test's own temporary files
        assert not old.exists()
        assert young.is_dir()

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# Human only, rate limited
# ---------------------------------------------------------------------------

def test_bearer_principals_are_refused_on_every_connect_route(rig):
    calls = [
        lambda: openai_api.oauth_start(OAuthStartRequest(owner_type="user"), user=BEARER),
        lambda: openai_api.oauth_status("some-login", user=BEARER),
        lambda: openai_api.oauth_finish(OAuthFinishRequest(login_id="some-login"), user=BEARER),
        lambda: claude_api.oauth_start(claude_api.OAuthStartRequest(owner_type="user"), user=BEARER),
        lambda: claude_api.oauth_exchange(
            claude_api.OAuthExchangeRequest(code="code", state="state"), user=BEARER,
        ),
    ]
    for call in calls:
        with pytest.raises(HTTPException) as exc:
            asyncio.run(call())
        assert exc.value.status_code == 403
        assert "not an API key" in exc.value.detail
    assert rig.procs == []
    assert openai_api._active_logins == {}
    assert claude_api._oauth_states == {}
    assert rate_limiter._attempts == {}
    assert not rig.base.exists()


def test_starts_over_the_limit_are_refused(rig):
    cap = rate_limiter._rule(_BUCKET)["max"]

    async def scenario():
        for _ in range(cap):
            await _connected(rig, A)
        with pytest.raises(HTTPException) as exc:
            await openai_api.oauth_start(OAuthStartRequest(owner_type="user"), user=A)
        assert exc.value.status_code == 429
        assert exc.value.detail.startswith("Too many connect attempts: try again in ")
        assert int(exc.value.headers["Retry-After"]) >= 1
        assert len(rig.procs) == cap
        # Another person is unaffected, and the Claude start draws on its own bucket.
        await _connected(rig, B)
        out = await claude_api.oauth_start(claude_api.OAuthStartRequest(owner_type="user"), user=A)
        assert out["state"] in claude_api._oauth_states

    asyncio.run(scenario())


def test_the_connect_buckets_have_their_own_rows():
    """Each start draws on its own bucket with its own env knobs, not on the
    limiter's fallback to the login rule."""
    import config

    openai_rule = config.RATE_LIMIT_RULES["oauth_start_openai"]
    claude_rule = config.RATE_LIMIT_RULES["oauth_start_claude"]
    assert (openai_rule["max"], openai_rule["window"]) == (10, 900)
    assert (claude_rule["max"], claude_rule["window"]) == (20, 900)
    assert openai_rule["max_block"] == claude_rule["max_block"] == 3600
