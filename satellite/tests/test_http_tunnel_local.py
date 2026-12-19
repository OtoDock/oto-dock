"""HTTP-over-WS tunnel — satellite-side integration tests.

Exercises the LocalTunnelServer end-to-end with a fake WS client that
captures outbound frames. Verifies subprocess HTTP calls get translated
correctly to http_request frames and that injected http_response frames
return the right response back to the caller.
"""

import asyncio
import base64
import json
from types import SimpleNamespace

import aiohttp
import pytest
import pytest_asyncio

from satellite.transport import http_tunnel
from satellite.transport.http_tunnel import LocalTunnelServer


class FakeWSClient:
    """Stand-in for SatelliteWSClient — captures outbound frames."""

    def __init__(self):
        self._authenticated = True  # tunnel server checks this
        self.sent: list[dict] = []
        self.tunnel: LocalTunnelServer | None = None

    async def enqueue_send(self, msg: dict) -> None:
        self.sent.append(msg)


@pytest_asyncio.fixture
async def tunnel_pair():
    """Start a LocalTunnelServer + connected FakeWSClient. Yields both."""
    ws = FakeWSClient()
    tunnel = LocalTunnelServer(ws)
    ws.tunnel = tunnel
    port = await tunnel.start()
    yield ws, tunnel, port
    await tunnel.stop()


@pytest.mark.asyncio
async def test_rejects_non_allowlisted_path(tunnel_pair):
    """A request to a path not in the allowlist returns 403 immediately
    without sending any WS frame."""
    ws, tunnel, port = tunnel_pair
    async with aiohttp.ClientSession() as session:
        async with session.post(
            f"http://127.0.0.1:{port}/v1/admin/users",
        ) as resp:
            assert resp.status == 403
            body = await resp.json()
            assert body["error"] == "path-not-allowlisted"
    # No frame was sent to the platform
    assert ws.sent == []


@pytest.mark.asyncio
async def test_rejects_traversal(tunnel_pair):
    """Path traversal must be rejected at the allowlist."""
    ws, tunnel, port = tunnel_pair
    async with aiohttp.ClientSession() as session:
        async with session.post(
            f"http://127.0.0.1:{port}/v1/hooks/permission/../admin",
        ) as resp:
            assert resp.status == 403
    assert ws.sent == []


def test_audio_transcribe_is_allowlisted():
    """transcribe-mcp POSTs audio back through the tunnel to /v1/audio/transcribe —
    it must be allowlisted (only that exact endpoint, not all of /v1/audio/*)."""
    from satellite.transport.http_tunnel import _is_allowed_path
    assert _is_allowed_path("/v1/audio/transcribe")
    assert not _is_allowed_path("/v1/audio/tts/synthesize")


def test_cli_credential_hook_is_allowlisted():
    """git's credential helper and the gh wrapper fetch the session's token
    per command through the tunnel (0.5.139): the exact path, nothing beside."""
    from satellite.transport.http_tunnel import _is_allowed_path
    assert _is_allowed_path("/v1/hooks/cli-credential")
    assert not _is_allowed_path("/v1/hooks/cli-credential/x")
    assert not _is_allowed_path("/v1/hooks/cli-credentials")


def test_ssh_agent_hook_is_allowlisted():
    """The session's SSH agent socket forwards each message to the proxy's
    signer through the tunnel (0.5.173): the exact path, nothing beside."""
    from satellite.transport.http_tunnel import _is_allowed_path
    assert _is_allowed_path("/v1/hooks/ssh-agent")
    assert not _is_allowed_path("/v1/hooks/ssh-agent/x")
    assert not _is_allowed_path("/v1/hooks/ssh-agents")


def test_audio_tts_generate_is_allowlisted():
    """tts-mcp reaches the voice-over endpoints through the tunnel — the four
    exact paths only, never the policy-gated chat synthesize or admin CRUD."""
    from satellite.transport.http_tunnel import _is_allowed_path
    assert _is_allowed_path("/v1/audio/tts/generate")
    assert _is_allowed_path("/v1/audio/tts/voices")
    assert _is_allowed_path("/v1/audio/tts/voices/search")
    assert _is_allowed_path("/v1/audio/tts/voices/add")
    assert not _is_allowed_path("/v1/audio/tts/synthesize")
    assert not _is_allowed_path("/v1/audio/tts/session")
    assert not _is_allowed_path("/v1/admin/audio/providers")


def test_artifact_and_app_hooks_are_allowlisted():
    """display-mcp on a satellite session: display_ui + the app tools
    reach the proxy through the tunnel (a path off the list answers 403
    path-not-allowlisted). Exact hook paths only."""
    from satellite.transport.http_tunnel import _is_allowed_path
    assert _is_allowed_path("/v1/hooks/ui")
    assert _is_allowed_path("/v1/hooks/apps/pin")
    assert _is_allowed_path("/v1/hooks/apps/unpin")
    assert _is_allowed_path("/v1/hooks/apps/list")
    # The live-apps hooks (push/state/open) — mirrored on both sides.
    assert _is_allowed_path("/v1/hooks/apps/push")
    assert _is_allowed_path("/v1/hooks/apps/state")
    assert _is_allowed_path("/v1/hooks/apps/describe")
    assert _is_allowed_path("/v1/hooks/apps/export")
    assert _is_allowed_path("/v1/hooks/apps/import")
    assert _is_allowed_path("/v1/hooks/apps/open")
    assert _is_allowed_path("/v1/hooks/apps/screenshot")
    assert _is_allowed_path("/v1/hooks/apps/rollback")
    assert _is_allowed_path("/v1/hooks/apps/item-chat")
    for op in ("deploy", "check", "status", "preview", "logs", "restart", "purge"):
        assert _is_allowed_path(f"/v1/hooks/apps/{op}"), op
    assert not _is_allowed_path("/v1/hooks/apps")
    assert not _is_allowed_path("/v1/hooks/apps/evil")
    # Agents calling apps — mirrored in the proxy's list.
    app = "0f4d7c2e-1b3a-4c5d-8e6f-7a8b9c0d1e2f"
    assert _is_allowed_path(f"/v1/apps/{app}/api/cards")
    assert _is_allowed_path(f"/v1/apps/{app}/platform/viewer.me")
    assert _is_allowed_path(f"/v1/apps/{app}/push")
    assert _is_allowed_path(f"/v1/apps/{app}/state")
    assert not _is_allowed_path(f"/v1/apps/{app}/client/abc/app.js")
    assert not _is_allowed_path(f"/v1/apps/{app}/ws/chat")
    assert not _is_allowed_path(f"/v1/apps/{app}/viewer-token")


def test_cards_draw_and_read_are_allowlisted_never_the_click():
    """The agent-creator tool draws a proposal card and reads its state
    through the tunnel (0.5.162); the person's click takes a sign-in and
    is never forwarded, nor anything past a card's id."""
    from satellite.transport.http_tunnel import _is_allowed_path
    assert _is_allowed_path("/v1/cards")
    assert _is_allowed_path("/v1/cards/0b7a4c6e-9d2f-4e1a-8c3b-5f6a7d8e9f00")
    assert not _is_allowed_path("/v1/cards/0b7a4c6e-9d2f-4e1a-8c3b-5f6a7d8e9f00/act")
    assert not _is_allowed_path("/v1/cards/")
    assert not _is_allowed_path("/v1/cards/x/y")


def test_agent_creator_reads_are_allowlisted_exactly():
    """The agent-creator tool reads the catalog's templates and sets and
    the departments the person may see (0.5.163): the three exact paths."""
    from satellite.transport.http_tunnel import _is_allowed_path
    assert _is_allowed_path("/v1/community/agents")
    assert _is_allowed_path("/v1/community/departments")
    assert _is_allowed_path("/v1/departments")
    assert not _is_allowed_path("/v1/departments/dept-1")
    assert not _is_allowed_path("/v1/community/agents/install")


def test_phone_relay_is_allowlisted():
    """phone-mcp reaches the proxy's phone relay through the tunnel — the
    /v1/phone/calls surface must be allowlisted (but not other /v1/phone/*
    admin endpoints like the usage reporter)."""
    from satellite.transport.http_tunnel import _is_allowed_path
    assert _is_allowed_path("/v1/phone/calls")
    assert _is_allowed_path("/v1/phone/calls/abc-123/wait")
    assert _is_allowed_path("/v1/phone/calls/abc-123/answer")
    assert not _is_allowed_path("/v1/phone/usage/turn-classifier")


@pytest.mark.asyncio
async def test_unauthenticated_returns_503(tunnel_pair):
    """If the WS isn't authenticated, hooks get 503 fast (no hang)."""
    ws, tunnel, port = tunnel_pair
    ws._authenticated = False  # simulate disconnected WS

    async with aiohttp.ClientSession() as session:
        async with session.post(
            f"http://127.0.0.1:{port}/v1/hooks/permission",
            json={"tool_name": "Bash"},
        ) as resp:
            assert resp.status == 503
            body = await resp.json()
            assert body["error"] == "tunnel-not-connected"
    assert ws.sent == []


@pytest.mark.asyncio
async def test_small_json_round_trip(tunnel_pair):
    """A subprocess POST gets translated to a http_request frame; injecting
    a matching http_response returns the body to the subprocess."""
    ws, tunnel, port = tunnel_pair

    # Start the subprocess-side request as a task so we can inject the
    # response into the stream while it's waiting.
    async def make_request():
        async with aiohttp.ClientSession() as session:
            async with session.post(
                f"http://127.0.0.1:{port}/v1/hooks/permission",
                json={"tool_name": "Bash"},
            ) as resp:
                return resp.status, await resp.read()

    req_task = asyncio.create_task(make_request())

    # Wait for the tunnel to send the http_request frame
    for _ in range(100):
        if ws.sent:
            break
        await asyncio.sleep(0.01)
    assert len(ws.sent) == 1
    sent = ws.sent[0]
    assert sent["type"] == "http_request"
    assert sent["method"] == "POST"
    assert sent["path"] == "/v1/hooks/permission"
    assert sent["body_eof"] is True
    decoded_body = base64.b64decode(sent["body_b64"])
    assert json.loads(decoded_body) == {"tool_name": "Bash"}
    stream_id = sent["stream_id"]

    # Inject the response into the tunnel's pending stream
    tunnel.dispatch_response({
        "type": "http_response",
        "stream_id": stream_id,
        "status": 200,
        "headers": {"Content-Type": "application/json"},
        "body_b64": base64.b64encode(b'{"decision":"allow"}').decode(),
        "body_eof": True,
        "error": None,
    })

    status, body = await asyncio.wait_for(req_task, timeout=5)
    assert status == 200
    assert json.loads(body) == {"decision": "allow"}


@pytest.mark.asyncio
async def test_sse_streaming_round_trip(tunnel_pair):
    """SSE response (first frame + chunks) streams correctly to the subprocess."""
    ws, tunnel, port = tunnel_pair

    async def make_sse_request():
        async with aiohttp.ClientSession() as session:
            async with session.get(
                f"http://127.0.0.1:{port}/mcp/file-tools/sse",
            ) as resp:
                assert resp.status == 200
                assert "text/event-stream" in resp.headers["Content-Type"]
                # Read the full streamed body
                return await resp.read()

    req_task = asyncio.create_task(make_sse_request())

    # Wait for the tunnel to send the http_request frame
    for _ in range(100):
        if ws.sent:
            break
        await asyncio.sleep(0.01)
    stream_id = ws.sent[0]["stream_id"]

    # First frame: status+headers, body_eof=False
    tunnel.dispatch_response({
        "type": "http_response",
        "stream_id": stream_id,
        "status": 200,
        "headers": {"Content-Type": "text/event-stream"},
        "body_b64": "",
        "body_eof": False,
        "error": None,
    })

    # Three chunks
    chunks = [b"data: a\n\n", b"data: b\n\n", b"data: c\n\n"]
    for chunk in chunks:
        tunnel.dispatch_response({
            "type": "http_response_chunk",
            "stream_id": stream_id,
            "body_b64": base64.b64encode(chunk).decode(),
            "body_eof": False,
        })

    # Final EOF marker
    tunnel.dispatch_response({
        "type": "http_response_chunk",
        "stream_id": stream_id,
        "body_b64": "",
        "body_eof": True,
    })

    body = await asyncio.wait_for(req_task, timeout=5)
    assert body == b"".join(chunks)


@pytest.mark.asyncio
async def test_fail_all_streams_on_reconnect(tunnel_pair):
    """When fail_all_streams() is called (simulating WS disconnect), every
    pending subprocess request gets a 502 instead of hanging."""
    ws, tunnel, port = tunnel_pair

    async def make_request():
        async with aiohttp.ClientSession() as session:
            async with session.post(
                f"http://127.0.0.1:{port}/v1/hooks/permission",
                json={},
            ) as resp:
                return resp.status, await resp.json()

    req_task = asyncio.create_task(make_request())

    # Wait for the request to be in-flight (frame sent, waiting for response)
    for _ in range(100):
        if ws.sent and len(tunnel._streams) > 0:
            break
        await asyncio.sleep(0.01)

    # Simulate WS disconnect — fail all streams
    tunnel.fail_all_streams("tunnel-disconnected")

    status, body = await asyncio.wait_for(req_task, timeout=5)
    assert status == 502
    assert body["error"] == "tunnel-disconnected"


@pytest.mark.asyncio
async def test_a_request_that_never_left_is_answered_as_never_sent(tunnel_pair):
    """A request still queued when the link dropped never reached the
    platform: its caller gets the 503 ``tunnel-not-connected`` of a link
    that is down, which every hook reads as "never reached" and may send
    again. One that left gets the 502 it got before."""
    ws, tunnel, port = tunnel_pair

    async def make_request(path):
        async with aiohttp.ClientSession() as session:
            async with session.post(f"http://127.0.0.1:{port}{path}", json={}) as resp:
                return resp.status, await resp.json()

    stop = asyncio.create_task(make_request("/v1/hooks/stop"))
    sent = asyncio.create_task(make_request("/v1/hooks/permission"))
    for _ in range(200):
        if len(tunnel._streams) == 2 and len(ws.sent) == 2:
            break
        await asyncio.sleep(0.01)
    queued = next(f["stream_id"] for f in ws.sent if f["path"] == "/v1/hooks/stop")
    tunnel.fail_all_streams("tunnel-disconnected", unsent={queued})
    assert await asyncio.wait_for(stop, timeout=5) == (503, {"error": "tunnel-not-connected"})
    assert await asyncio.wait_for(sent, timeout=5) == (502, {"error": "tunnel-disconnected"})


@pytest.mark.asyncio
async def test_dispatch_response_to_unknown_stream_drops(tunnel_pair):
    """A response with a stream_id we don't track is dropped silently
    (e.g., late arrival after timeout)."""
    ws, tunnel, port = tunnel_pair

    # No request in flight — inject anyway
    tunnel.dispatch_response({
        "type": "http_response",
        "stream_id": "ghost",
        "status": 200,
        "body_b64": "",
        "body_eof": True,
    })
    # No crash, no state change
    assert tunnel._streams == {}


@pytest.mark.asyncio
async def test_large_body_not_rejected(tunnel_pair):
    """A request body over aiohttp's 1 MB default must NOT be rejected with
    413 at ingestion — regression for the display-image "tunnel-handler-error"
    500 (a screenshot's base64 body crossed 1 MB → HTTPRequestEntityTooLarge
    at request.read()). The body is read in full and re-chunked into
    http_request_chunk frames; the injected response returns to the caller."""
    ws, tunnel, port = tunnel_pair

    # 2 MB + change — comfortably past the old 1 MB cap, spans many chunks.
    payload = b"P" * (2 * 1024 * 1024 + 7)

    async def make_request():
        async with aiohttp.ClientSession() as session:
            async with session.post(
                f"http://127.0.0.1:{port}/v1/hooks/images",
                data=payload,
            ) as resp:
                return resp.status, await resp.read()

    req_task = asyncio.create_task(make_request())

    # Wait until every request frame is on the WS (the http_request opener
    # plus the continuation chunks, the last with body_eof=True).
    for _ in range(200):
        if ws.sent and ws.sent[-1].get("body_eof") is True:
            break
        await asyncio.sleep(0.01)

    # Large body → chunked: opener carries no inline body.
    assert ws.sent[0]["type"] == "http_request"
    assert ws.sent[0]["path"] == "/v1/hooks/images"
    assert ws.sent[0]["body_eof"] is False
    stream_id = ws.sent[0]["stream_id"]

    # Reassembling from the chunk frames proves the FULL 2 MB was read past
    # the old cap (not rejected/truncated).
    reassembled = b"".join(
        base64.b64decode(f["body_b64"])
        for f in ws.sent
        if f["type"] == "http_request_chunk" and f["body_b64"]
    )
    assert reassembled == payload

    # Injecting a response completes the round-trip with a normal status.
    tunnel.dispatch_response({
        "type": "http_response",
        "stream_id": stream_id,
        "status": 200,
        "headers": {"Content-Type": "application/json"},
        "body_b64": base64.b64encode(b'{"status":"ok"}').decode(),
        "body_eof": True,
        "error": None,
    })

    status, body = await asyncio.wait_for(req_task, timeout=5)
    assert status == 200
    assert json.loads(body) == {"status": "ok"}


def test_delegation_and_continuations_are_allowlisted():
    # delegation-mcp (spawn/list/peek) + schedules-mcp schedule_continuation
    # ride the tunnel from satellite sessions — missed at the task-mcp split
    # (live 403 path-not-allowlisted on the first post-redeploy delegate).
    from satellite.transport.http_tunnel import _is_allowed_path
    assert _is_allowed_path("/v1/delegation/spawn")
    assert _is_allowed_path("/v1/delegation/sessions")
    assert _is_allowed_path("/v1/delegation/sessions/abc-123/peek")
    assert _is_allowed_path("/v1/continuations")
    assert not _is_allowed_path("/v1/delegationX")
    assert not _is_allowed_path("/v1/delegation/../admin")


@pytest.mark.asyncio
async def test_the_agents_move_is_forwarded_and_the_persons_is_not(tunnel_pair):
    # delegation-mcp's move_chat from a chat on this machine (0.5.157): before
    # it the satellite answered the call itself, a 403 the tool printed as
    # "The move was refused." with no reason. The person's own move route is
    # the dashboard's, never a tool's.
    ws, tunnel, port = tunnel_pair

    async def move():
        async with aiohttp.ClientSession() as session:
            async with session.post(f"http://127.0.0.1:{port}/v1/chats/agent-move",
                                    json={"machine": "default"}) as resp:
                return resp.status, await resp.json()

    req_task = asyncio.create_task(move())
    for _ in range(200):
        if ws.sent:
            break
        await asyncio.sleep(0.01)
    assert ws.sent[0]["type"] == "http_request"
    assert ws.sent[0]["path"] == "/v1/chats/agent-move"
    tunnel.dispatch_response({
        "type": "http_response", "stream_id": ws.sent[0]["stream_id"], "status": 202,
        "headers": {"Content-Type": "application/json"},
        "body_b64": base64.b64encode(b'{"scheduled": true}').decode(), "body_eof": True,
    })
    assert await asyncio.wait_for(req_task, timeout=5) == (202, {"scheduled": True})

    sent = len(ws.sent)
    async with aiohttp.ClientSession() as session:
        for path in ("/v1/chats/c-1/move", "/v1/chats/agent-move/x", "/v1/chats/c-1/targets"):
            async with session.post(f"http://127.0.0.1:{port}{path}") as resp:
                assert resp.status == 403, path
                assert await resp.json() == {"error": "path-not-allowlisted"}
    assert len(ws.sent) == sent


def test_checks_routes_are_allowlisted():
    # checks-mcp (0.5.123): the session-side routes ride the tunnel
    # (live 403 path-not-allowlisted on the first run_check from a machine);
    # the agent-scoped listing already rides the /v1/agents wildcard.
    from satellite.transport.http_tunnel import _is_allowed_path
    for path in ("/v1/checks/attached", "/v1/checks/attach", "/v1/checks/detach", "/v1/checks/run"):
        assert _is_allowed_path(path), path
    assert _is_allowed_path("/v1/agents/dev/checks")
    assert not _is_allowed_path("/v1/checks")
    assert not _is_allowed_path("/v1/checks/run/../admin")


# ── The app servers' own listener (a compute machine alone) ─────────────────


@pytest_asyncio.fixture
async def compute_tunnel():
    ws = FakeWSClient()
    ws.config = SimpleNamespace(compute=True)
    tunnel = LocalTunnelServer(ws)
    ws.tunnel = tunnel
    await tunnel.start()
    yield ws, tunnel
    await tunnel.stop()


async def _answer_first_frame(ws, tunnel, status=200) -> None:
    """Answer the request frame the listener sent, as the platform would."""
    for _ in range(200):
        if ws.sent:
            break
        await asyncio.sleep(0.01)
    tunnel.dispatch_response({"type": "http_response", "stream_id": ws.sent[0]["stream_id"], "status": status,
                                  "headers": {}, "body_b64": "", "body_eof": True})


APP_ID = "00000000-0000-4000-8000-000000000001"


@pytest.mark.asyncio
async def test_a_paired_machine_opens_no_app_listener(tunnel_pair):
    _ws, tunnel, _port = tunnel_pair
    assert tunnel.app_port == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["platform/notifications.create", "egress/api.stripe.com/v1/x", "events",
                                   "bindings/orders/call", "push", "state", "api/x", "actions/press-1"])
async def test_the_app_listener_carries_an_app_servers_routes(compute_tunnel, route):
    ws, tunnel = compute_tunnel
    assert tunnel.app_port > 0
    async with aiohttp.ClientSession() as session:
        call = asyncio.create_task(session.post(f"http://127.0.0.1:{tunnel.app_port}/v1/apps/{APP_ID}/{route}", data=b"{}"))
        await _answer_first_frame(ws, tunnel)
        resp = await call
        assert resp.status == 200
        resp.release()
    assert ws.sent[0]["via"] == "app"
    assert ws.sent[0]["path"] == f"/v1/apps/{APP_ID}/{route}"


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/mcp/file-tools/mcp", "/v1/hooks/permission", "/v1/tasks", "/v1/agents/a",
                                  "/v1/mcp-gateway/x/y", f"/v1/apps/{APP_ID}/client/abc/", f"/v1/apps/{APP_ID}/ws/x",
                                  f"/v1/apps/{APP_ID}/actions/batch/extra"])
async def test_the_app_listener_refuses_every_other_route(compute_tunnel, path):
    ws, tunnel = compute_tunnel
    async with aiohttp.ClientSession() as session, \
            session.post(f"http://127.0.0.1:{tunnel.app_port}{path}") as resp:
        assert resp.status == 403
    assert ws.sent == []


@pytest.mark.asyncio
async def test_the_app_listener_forwards_the_raw_path_and_query(compute_tunnel):
    """The egress route's contract is the path as the server sent it."""
    ws, tunnel = compute_tunnel
    raw = f"/v1/apps/{APP_ID}/egress/api.example.com/a%20b%23c?q=1%2B2+3"
    reader, writer = await asyncio.open_connection("127.0.0.1", tunnel.app_port)
    writer.write(f"GET {raw} HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n".encode())
    await writer.drain()
    await _answer_first_frame(ws, tunnel)
    await reader.read()
    writer.close()
    assert ws.sent[0]["path"] == raw


@pytest.mark.asyncio
async def test_the_app_listener_refuses_a_traversal_and_an_encoded_separator(compute_tunnel):
    ws, tunnel = compute_tunnel
    for raw in (f"/v1/apps/{APP_ID}/egress/x/../../hooks", f"/v1/apps/{APP_ID}/egress/a%2Fb"):
        reader, writer = await asyncio.open_connection("127.0.0.1", tunnel.app_port)
        writer.write(f"GET {raw} HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n".encode())
        await writer.drain()
        head = await reader.read()
        writer.close()
        assert b" 403 " in head.split(b"\r\n")[0]
    assert ws.sent == []


@pytest.mark.asyncio
async def test_the_app_listener_refuses_a_websocket(compute_tunnel):
    ws, tunnel = compute_tunnel
    async with aiohttp.ClientSession() as session, session.get(
            f"http://127.0.0.1:{tunnel.app_port}/v1/apps/{APP_ID}/platform/ws",
            headers={"Connection": "Upgrade", "Upgrade": "websocket"}) as resp:
        assert resp.status == 501
    assert ws.sent == []


@pytest.mark.asyncio
async def test_the_app_listener_caps_a_body_at_what_an_app_route_takes(compute_tunnel):
    ws, tunnel = compute_tunnel
    big = b"x" * (http_tunnel._APP_MAX_BODY + 1024)
    async with aiohttp.ClientSession() as session, session.post(
            f"http://127.0.0.1:{tunnel.app_port}/v1/apps/{APP_ID}/platform/x", data=big) as resp:
        assert resp.status == 413
    assert ws.sent == []


@pytest.mark.asyncio
async def test_the_app_listener_answers_503_while_the_link_is_down(compute_tunnel):
    ws, tunnel = compute_tunnel
    ws._authenticated = False
    async with aiohttp.ClientSession() as session, session.post(
            f"http://127.0.0.1:{tunnel.app_port}/v1/apps/{APP_ID}/platform/x", data=b"{}") as resp:
        assert resp.status == 503
    assert ws.sent == []


@pytest.mark.asyncio
@pytest.mark.parametrize("agents_dir", [
    "/home/office/.oto-dock/agents", "C:/Users/e/OtoDock/agents", "/Users/alice/.oto-dock/agents",
])
@pytest.mark.parametrize("marked", [True, False])
async def test_a_marked_body_reaches_the_platform_as_the_agent_wrote_it(agents_dir, marked):
    """A vendor's account the platform forwards carries ``X-OtoDock-Body:
    as-written`` in its session config: its JSON-RPC body, a native path of
    the synced tree in it, reaches the platform unchanged, on a Linux, a
    Windows and a macOS computer. A body with no mark (a sidecar's) still has
    that path rewritten to the platform's form."""
    from pathlib import Path
    ws = FakeWSClient()
    ws.config = SimpleNamespace(agents_dir=Path(agents_dir))
    tunnel = LocalTunnelServer(ws)
    ws.tunnel = tunnel
    port = await tunnel.start()
    native = f"{agents_dir}/ops/workspace/notes/plan.md"
    call = {"jsonrpc": "2.0", "id": 4, "method": "tools/call",
            "params": {"name": "create_or_update_file", "arguments": {"path": native, "content": "x"}}}
    headers = {"X-OtoDock-Body": "as-written"} if marked else {}
    try:
        async def make_request():
            async with aiohttp.ClientSession() as session:
                async with session.post(f"http://127.0.0.1:{port}/mcp/github-mcp/mcp?session_id=s-1",
                                        json=call, headers=headers) as resp:
                    return resp.status
        req = asyncio.create_task(make_request())
        for _ in range(100):
            if ws.sent:
                break
            await asyncio.sleep(0.01)
        sent = json.loads(base64.b64decode(ws.sent[0]["body_b64"]))
        tunnel.dispatch_response({"type": "http_response", "stream_id": ws.sent[0]["stream_id"], "status": 200,
                                  "headers": {}, "body_b64": "", "body_eof": True, "error": None})
        assert await asyncio.wait_for(req, timeout=5) == 200
        path = sent["params"]["arguments"]["path"]
        assert (path == native) is marked
        if not marked:
            assert path == "/workspace/notes/plan.md"
    finally:
        await tunnel.stop()
