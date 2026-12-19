"""The credential gateway route: a local session's HTTP MCP traffic, with
the credential added on the way out.

``/v1/mcp-gateway/{mcp}/{rest}`` takes the session token as the bearer and
nothing else (a cookie, the master key and every other principal are
refused), binds the token's session to the MCP the path names through the
broker store, confines the forward to the MCP's declared endpoint, resolves
the credential per request and streams the answer back without holding a
body on the loop. It answers on the internal listener only (the sandbox
splice and the Direct layer land there) when the app bound one. A refusal
is a JSON-RPC error the MCP client reads, never a 401.
The server's own 401 and its 2xx answers to a POST are
told to ``services/oauth/token_refusals``, which marks an account its server
keeps refusing for a reconnect.
"""

from __future__ import annotations

import asyncio
import logging
from typing import cast

import httpx
from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import StreamingResponse
from starlette.background import BackgroundTask

import config
from auth import lan_check, token_holder
from auth.request_path import has_traversal
from auth.session_token import validate_session_token
from core.credentials import mcp_gateway
from core.session.session_state import session_token_refusal
from services.mcp import tool_listing
from services.oauth import token_refusals

logger = logging.getLogger("otodock.mcp-gateway")
router = APIRouter()

_DISCONNECT_POLL_S = 5.0


def _refuse(method: str, body: bytes, message: str) -> Response:
    status, headers, payload = mcp_gateway.refusal_shape(method, body, message)
    return Response(content=payload, status_code=status, headers=headers)


def _session_of(request: Request) -> dict:
    """The validated session token's payload, or the 401 it earns: exactly
    one bearer, a session token, a live session, a current holder."""
    auths = request.headers.getlist("authorization")
    if len(auths) != 1:
        raise HTTPException(status_code=401, detail="A session token is required")
    scheme, _, token = auths[0].strip().partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise HTTPException(status_code=401, detail="A session token is required")
    payload = validate_session_token(token.strip())
    if payload is None:
        raise HTTPException(status_code=401, detail="A session token is required")
    if session_token_refusal(payload):
        raise HTTPException(status_code=401, detail="Session is no longer active")
    return payload


async def _read_body(request: Request) -> bytes | None:
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > mcp_gateway.MAX_BODY_BYTES:
            return None
        chunks.append(chunk)
    return b"".join(chunks)


@router.api_route("/v1/mcp-gateway/{mcp}/{rest:path}", methods=["POST", "GET", "DELETE"],
                  include_in_schema=False)
async def gateway(mcp: str, rest: str, request: Request):
    if config.INTERNAL_LISTENER_PORT and not lan_check.resolve(request.scope).internal:
        raise HTTPException(status_code=404, detail="Not found")
    payload = _session_of(request)
    if not await token_holder.holder_ok(payload):
        raise HTTPException(status_code=401, detail="Session is no longer active")
    session_id = str(payload.get("sid") or "")
    method = request.method
    rest = "/" + rest
    if has_traversal(rest):
        raise HTTPException(status_code=404, detail="Not found")
    body = await _read_body(request)
    if body is None:
        raise HTTPException(status_code=413, detail="Request body too large")
    prepared = await mcp_gateway.prepare_forward(
        session_id, mcp, method, rest, request.scope.get("query_string") or b"",
        request.headers.items(), body,
    )
    if isinstance(prepared, mcp_gateway.Refusal):
        logger.info("mcp-gateway: %s refused for session %s mcp %r", prepared.reason,
                    session_id[:8], mcp)
        return _refuse(method, body, prepared.detail)
    if isinstance(prepared, mcp_gateway.Answered):
        # A Docker tool's door answered (``services/containers/door.py``).
        return StreamingResponse(prepared.aiter_raw(), status_code=prepared.status_code,
                                 headers=prepared.headers, background=BackgroundTask(prepared.aclose))
    client = cast("httpx.AsyncClient", prepared.client)  # mcp_gateway.client() built it
    req = client.build_request(method, cast("httpx.URL", prepared.url), headers=prepared.headers,
                               content=body if prepared.content is None else prepared.content)
    send = asyncio.ensure_future(client.send(req, stream=True))
    try:
        while True:
            done, _ = await asyncio.wait({send}, timeout=_DISCONNECT_POLL_S)
            if done:
                break
            if await request.is_disconnected():
                send.cancel()
                return Response(status_code=499)
        upstream = send.result()
    except httpx.HTTPError as e:
        # The text names a refused address when the dial refused one.
        logger.warning("mcp-gateway: upstream error for mcp %r: %s: %s", mcp, type(e).__name__, e)
        return _refuse(method, body, "The MCP server did not answer.")
    if 300 <= upstream.status_code < 400:
        await upstream.aclose()
        return _refuse(method, body, mcp_gateway._REFUSAL_REDIRECT)
    if upstream.status_code == 401:
        challenge = upstream.headers.get("www-authenticate", "")
        await upstream.aclose()
        logger.info("mcp-gateway: the server refused the credential for session %s mcp %r",
                    session_id[:8], mcp)
        token_refusals.refused(prepared, session_id=session_id, method=method, body=body,
                               challenge=challenge)
        return _refuse(method, body, token_refusals.answer(prepared, challenge))
    if 200 <= upstream.status_code < 300 and method == "POST":
        token_refusals.served(prepared, body)
        if b"initialize" in body and "initialize" in mcp_gateway.request_methods(body):
            tool_listing.session_served(session_id, mcp)
    headers = dict(mcp_gateway.forward_response_headers(upstream.headers.multi_items()))
    return StreamingResponse(
        upstream.aiter_raw(), status_code=upstream.status_code, headers=headers,
        background=BackgroundTask(upstream.aclose),
    )
