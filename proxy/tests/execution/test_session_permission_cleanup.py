"""Permission-state lifecycle of the sessions the proxy holds itself (Direct
LLM's).

The mode + security context are registered BEFORE the session's tools start
(so the session JWT minted into their env can carry the external claim),
dropped again when the start fails, and dropped when the session closes — a
session token must not find a live context once its session is gone.

A session on a machine: ``tests/session/test_session_liveness.py``
(registered before the payload, dropped on a failure),
``tests/remote/test_chat_reload.py`` (the remote layer's close takes the
context) and ``tests/remote/test_machine_sessions.py`` (a terminal's close
forgets it).
"""

from __future__ import annotations

import asyncio
import dataclasses
import uuid

import pytest

from auth.path_policy import SecurityContext
from core.execution_layer import AgentConfig
from core.session import session_state


def _ctx() -> SecurityContext:
    return SecurityContext(role="viewer", username="", agent="support",
                           is_admin_agent=False, principal="external",
                           external_claim="phone:+3021")


def _config() -> AgentConfig:
    return AgentConfig(agent_name="support", permission_mode="auto",
                       security_context=_ctx(), sandbox_host_claude_dir="/tmp/x")


def _layer():
    from core.layers.direct.layer import DirectLLMExecutionLayer
    return DirectLLMExecutionLayer()


@pytest.mark.asyncio
async def test_registered_before_the_start_and_kept_on_success(monkeypatch):
    layer = _layer()
    sid = str(uuid.uuid4())
    seen = {}

    async def _impl(session_id, config):
        seen["ctx"] = session_state.get_session_security(session_id)
        seen["mode"] = session_state.get_session_mode(session_id)

    monkeypatch.setattr(layer, "_start_session_impl", _impl)
    try:
        await layer.start_session(sid, _config())
        assert seen["ctx"] is not None and seen["ctx"].external_claim == "phone:+3021"
        assert seen["mode"] == "auto"
        assert session_state.get_session_security(sid) is not None
    finally:
        session_state.cleanup_session_permission_state(sid)


@pytest.mark.asyncio
async def test_a_failed_start_drops_the_registration(monkeypatch):
    layer = _layer()
    sid = str(uuid.uuid4())

    async def _boom(session_id, config):
        raise RuntimeError("start failed")

    monkeypatch.setattr(layer, "_start_session_impl", _boom)
    with pytest.raises(RuntimeError):
        await layer.start_session(sid, _config())
    assert session_state.get_session_security(sid) is None
    assert sid not in session_state._session_modes


@pytest.mark.asyncio
async def test_a_start_that_fails_beside_the_session_an_earlier_start_made(monkeypatch):
    """The earlier start registered first and made its session while the
    later one ran: that session keeps its person, its mode and its life."""
    from types import SimpleNamespace

    from core.layers.direct import session as direct_session
    from core.session import session_closing
    layer, sid = _layer(), str(uuid.uuid4())
    go_first, go_second, in_first, in_second = (asyncio.Event() for _ in range(4))

    async def _impl(session_id, config):
        if config.permission_mode == "auto":
            in_first.set()
            await go_first.wait()
            monkeypatch.setitem(direct_session._direct_sessions, session_id,
                                SimpleNamespace(life=None, mcp_manager=None))
            return
        in_second.set()
        await go_second.wait()
        raise RuntimeError("start failed")

    monkeypatch.setattr(layer, "_start_session_impl", _impl)
    later = AgentConfig(agent_name="support", permission_mode="ask", sandbox_host_claude_dir="/tmp/x",
                        security_context=dataclasses.replace(_ctx(), external_claim="phone:+3099"))
    try:
        first = asyncio.create_task(layer.start_session(sid, _config()))
        await asyncio.wait_for(in_first.wait(), 5)
        second = asyncio.create_task(layer.start_session(sid, later))
        await asyncio.wait_for(in_second.wait(), 5)
        go_first.set()
        await first
        go_second.set()
        with pytest.raises(RuntimeError):
            await second
        assert session_state.get_session_security(sid).external_claim == "phone:+3021"
        assert session_state.get_session_mode(sid) == "auto"
        assert session_closing.owns(sid, direct_session._direct_sessions[sid])
    finally:
        session_state.cleanup_session_permission_state(sid)


@pytest.mark.asyncio
@pytest.mark.parametrize("ends", ["it fails", "it is cancelled"])
async def test_direct_llms_failed_start_puts_back_the_secrets(monkeypatch, ends):
    """A start over a held session that comes to nothing, its secrets put on
    the tools' own loop: the held session's own are there again."""
    from types import SimpleNamespace

    from core.credentials import mcp_broker
    from core.layers.direct import session as direct_session
    layer, sid = _layer(), str(uuid.uuid4())
    provisioned, go = asyncio.Event(), asyncio.Event()

    async def _impl(session_id, config):
        mcp_broker.provision(session_id, {"mail": SimpleNamespace(env={"who": "second"}, token=None)})
        provisioned.set()
        await go.wait()
        raise RuntimeError("start failed")
    monkeypatch.setattr(layer, "_start_session_impl", _impl)
    try:
        session_state.register_session_state(sid, "auto", _ctx(), token_minted_at=100)
        mcp_broker.provision(sid, {"mail": SimpleNamespace(env={"who": "first"}, token=None)})
        monkeypatch.setitem(direct_session._direct_sessions, sid, SimpleNamespace(life=None, mcp_manager=None))
        start = asyncio.create_task(layer.start_session(sid, _config()))
        await asyncio.wait_for(provisioned.wait(), 5)
        if ends == "it is cancelled":
            start.cancel()
        else:
            go.set()
        with pytest.raises((RuntimeError, asyncio.CancelledError)):
            await start
        assert mcp_broker.get(sid, "mail").env == {"who": "first"}
    finally:
        mcp_broker.purge_session(sid)
        session_state.cleanup_session_permission_state(sid)


@pytest.mark.asyncio
async def test_direct_llms_third_start_puts_back_the_held_sessions_secrets(monkeypatch):
    """Two starts over a held session: the second put its secrets in and the
    third registered, the second failed, then the third put its own in and
    failed too: the held session's own secrets are there again."""
    from types import SimpleNamespace

    from core.credentials import mcp_broker
    from core.layers.direct import session as direct_session
    layer, sid = _layer(), str(uuid.uuid4())
    began = {who: asyncio.Event() for who in ("second", "third")}
    gate = {who: asyncio.Event() for who in ("second", "third", "provide")}
    order: list[str] = []

    async def _impl(session_id, config):
        who = "second" if not order else "third"
        order.append(who)
        if who == "second":
            mcp_broker.provision(session_id, {"mail": SimpleNamespace(env={"who": who}, token=None)})
        began[who].set()
        if who == "third":
            await gate["provide"].wait()
            mcp_broker.provision(session_id, {"mail": SimpleNamespace(env={"who": who}, token=None)})
        await gate[who].wait()
        raise RuntimeError("start failed")
    monkeypatch.setattr(layer, "_start_session_impl", _impl)
    try:
        session_state.register_session_state(sid, "auto", _ctx(), token_minted_at=100)
        mcp_broker.provision(sid, {"mail": SimpleNamespace(env={"who": "first"}, token=None)})
        monkeypatch.setitem(direct_session._direct_sessions, sid, SimpleNamespace(life=None, mcp_manager=None))
        second = asyncio.create_task(layer.start_session(sid, _config()))
        await asyncio.wait_for(began["second"].wait(), 5)
        third = asyncio.create_task(layer.start_session(sid, _config()))
        await asyncio.wait_for(began["third"].wait(), 5)
        gate["second"].set()
        with pytest.raises(RuntimeError):
            await second
        gate["provide"].set()
        gate["third"].set()
        with pytest.raises(RuntimeError):
            await third
        assert mcp_broker.get(sid, "mail").env == {"who": "first"}
    finally:
        mcp_broker.purge_session(sid)
        session_state.cleanup_session_permission_state(sid)


@pytest.mark.asyncio
async def test_a_start_over_a_held_session_voids_the_old_token(monkeypatch):
    """The new session replaced the held one: from its start on, only a token
    minted for it passes."""
    from types import SimpleNamespace

    from core.layers.direct import session as direct_session
    layer, sid = _layer(), str(uuid.uuid4())

    async def _impl(session_id, config):
        monkeypatch.setitem(direct_session._direct_sessions, session_id,
                            SimpleNamespace(life=None, mcp_manager=None))
    monkeypatch.setattr(layer, "_start_session_impl", _impl)
    try:
        session_state.register_session_state(sid, "auto", _ctx(), token_minted_at=100)
        monkeypatch.setitem(direct_session._direct_sessions, sid, SimpleNamespace(life=None, mcp_manager=None))
        await layer.start_session(sid, dataclasses.replace(_config(), token_minted_at=200))
        assert session_state._session_token_floor[sid] == 200
    finally:
        session_state.cleanup_session_permission_state(sid)


@pytest.mark.asyncio
async def test_close_drops_the_registration():
    layer = _layer()
    sid = str(uuid.uuid4())
    session_state.register_session_state(sid, "auto", _ctx())
    assert session_state.get_session_security(sid) is not None
    # No session exists for this id — every close step is a no-op except the
    # permission-state cleanup, which is what this pins.
    await layer.close_session(sid)
    assert session_state.get_session_security(sid) is None
    assert sid not in session_state._session_modes


def test_session_is_live_reads_the_layer_registries():
    from core.layers.direct.session import _direct_sessions
    sid = str(uuid.uuid4())
    assert not session_state.session_is_live(sid)
    assert not session_state.session_is_live("")
    _direct_sessions[sid] = object()
    try:
        assert session_state.session_is_live(sid)
    finally:
        _direct_sessions.pop(sid, None)
