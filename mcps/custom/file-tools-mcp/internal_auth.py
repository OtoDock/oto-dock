"""The bearer of a call the proxy alone makes to the file tools (the document
pane's conversion, ``convert_route.py``): read from the request, and asked of
the proxy once before anything else is read, so a sibling container gains
nothing from the route."""

from __future__ import annotations

import httpx
from starlette.requests import Request

from shared import PROXY_URL


async def verify(bearer: str, path: str) -> bool:
    """The proxy says whether this bearer is a live token of ``path``'s
    kind."""
    if not bearer or not PROXY_URL:
        return False
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            r = await client.get(f"{PROXY_URL}{path}",
                                 headers={"Authorization": f"Bearer {bearer}"})
        return r.status_code == 204
    except httpx.HTTPError:
        return False


def bearer(request: Request) -> str:
    auth = request.headers.get("authorization", "")
    return auth[7:].strip() if auth[:7].lower() == "bearer " else ""
