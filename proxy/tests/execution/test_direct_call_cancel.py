"""A call the platform's own client stops waiting for is told to stop
(``core/layers/direct/mcp.TellingSession``): at the cap and at a Stop, the
tool's server gets ``notifications/cancelled`` and its handler is cancelled,
so a vendor's work is not left running for nobody."""

from __future__ import annotations

import asyncio

import anyio
import pytest
from mcp import types
from mcp.server.lowlevel import Server
from mcp.shared.memory import create_client_server_memory_streams

from core.layers.direct.mcp import TellingSession


def _server(started: asyncio.Event, stopped: asyncio.Event) -> Server:
    server = Server("stub")

    @server.list_tools()
    async def _tools():
        return [types.Tool(name="long", inputSchema={"type": "object"})]

    @server.call_tool()
    async def _call(name, arguments):
        started.set()
        try:
            await anyio.sleep_forever()
        except anyio.get_cancelled_exc_class():
            stopped.set()
            raise
    return server


async def _with_session(fn):
    started, stopped = asyncio.Event(), asyncio.Event()
    server = _server(started, stopped)
    async with create_client_server_memory_streams() as (client_streams, server_streams):
        async with anyio.create_task_group() as tg:
            tg.start_soon(lambda: server.run(server_streams[0], server_streams[1],
                                             server.create_initialization_options(), raise_exceptions=True))
            async with TellingSession(*client_streams) as session:
                await session.initialize()
                await fn(session, started)
                await asyncio.wait_for(stopped.wait(), 5)
            tg.cancel_scope.cancel()
    return stopped.is_set()


@pytest.mark.asyncio
async def test_a_call_the_platform_stops_waiting_for_is_told_to_stop():
    async def at_the_cap(session, started):
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(session.call_tool("long", {}), 0.3)
    assert await _with_session(at_the_cap)


@pytest.mark.asyncio
async def test_a_stopped_call_is_told_to_stop():
    async def at_a_stop(session, started):
        call = asyncio.ensure_future(session.call_tool("long", {}))
        await asyncio.wait_for(started.wait(), 5)
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call
    assert await _with_session(at_a_stop)


@pytest.mark.asyncio
async def test_a_press_nobody_follows_is_not_told_at_its_cap():
    """Today's silent cap for a press nobody follows: a media tool that holds
    one paid request open saves what it made, as it does today."""
    from core.layers.direct import mcp as direct_mcp
    started, stopped = asyncio.Event(), asyncio.Event()
    server = _server(started, stopped)
    async with create_client_server_memory_streams() as (client_streams, server_streams):
        async with anyio.create_task_group() as tg:
            tg.start_soon(lambda: server.run(server_streams[0], server_streams[1],
                                             server.create_initialization_options(), raise_exceptions=True))
            async with TellingSession(*client_streams) as session:
                await session.initialize()
                direct_mcp._tell_at_cap.set(False)
                with pytest.raises(asyncio.TimeoutError):
                    await asyncio.wait_for(session.call_tool("long", {}), 0.3)
                await asyncio.sleep(0.5)
                assert started.is_set() and not stopped.is_set()
            tg.cancel_scope.cancel()
