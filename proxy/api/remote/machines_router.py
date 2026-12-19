"""The router of the remote machines API. ``remote_machines`` includes the chat placement
and compute machine routers into it first, then the machine routes register on it in their
order (``remote_machines``, then ``machine_settings`` where its import stands, then the
rest of ``remote_machines``)."""

from fastapi import APIRouter

router = APIRouter()
