"""Remote Machine Management REST API.

Admin-only endpoints for managing satellite daemon connections:
- Pairing (generate token, exchange for secret)
- CRUD on remote machines
- Agent-to-machine targeting

Also serves the satellite installer payload (install.sh + satellite tarball)
so users can curl-pipe the install command without checking out the repo.
These two routes are intentionally unauthenticated — the pairing token in
the install command is the auth.
"""

import asyncio
import contextlib
import logging
import uuid
from typing import cast

from fastapi import Depends, Header, HTTPException, Request
from fastapi.responses import Response

from api.remote import (
    chat_placement as _chat_placement,
    compute_machines as _compute_machines,
)
from api.remote.machine_removal import (
    _notify_owner_machine_removed,
    _trigger_self_uninstall,
)
from api.remote.machine_requests import (  # noqa: F401
    AssignAgentRequest,
    AutoUpdateToggleRequest,
    ExchangeTokenRequest,
    PairMachineRequest,
    SetAllowFullFsRequest,
    SetAllRolesRequest,
    SetBrowserModeRequest,
    SetBrowserProfileRequest,
    SetBrowserTokenRequest,
    SetBrowserUnattendedRequest,
    SetDeviceGrantsRequest,
    SetMaxSessionsRequest,
    SetUserTargetRequest,
    UpdateNowRequest,
)
from api.remote.machine_rows import (
    _cli_pins_by_binary,
    _merge_live_status,
    _shape_browser_fields,
)
from api.remote.machine_update import (
    ALREADY_WAITING,
    UpdateRefused,
    machine_update_state,
    runs_work,
    update_refusal,
)
from api.remote.machines_router import (
    router,
)
from api.remote.satellite_package import (  # noqa: F401
    _SATELLITE_DIR,
    _TARBALL_CACHE,
    _build_bash_header,
    _build_bootstrap_script,
    _build_install_commands,
    _build_powershell_header,
    _require_satellite_source,
    get_satellite_tarball_with_hash,
)
from auth import lan_check
from auth.providers import (
    UserContext,
    get_current_user,
    require_admin,
    require_human,
)
from core import host_os, placement
from core.background import spawn
from core.config import deployment
from services.remote import machine_away, tools_ahead
from storage import remote_store
from storage.agents import agent_store
from storage.pg import run_db

logger = logging.getLogger("otodock.remote-machines")
# Where a chat runs and its move (api/remote/chat_placement.py).
router.include_router(_chat_placement.router)
# A compute machine, registered with no owner (api/remote/compute_machines.py).
router.include_router(_compute_machines.router)


def _kick_presync(machine_id: str, agent_slug: str) -> None:
    """W3 (sync-performance): fire-and-forget workspace warm for a freshly
    ENABLED (machine, agent) pairing, so the first chat starts against a
    warm (or in-progress) tree instead of paying the whole initial transfer
    inline. Harmless + idempotent (per-(machine, agent) sync lock inside);
    offline machines no-op (the reconnect catch-up covers them)."""

    async def _run() -> None:
        try:
            from core.remote.remote_execution import get_remote_layer
            await get_remote_layer().presync_machine_agent(machine_id, agent_slug)
        except Exception:
            logger.exception(
                "enable pre-sync failed for %s/%s", machine_id[:8], agent_slug,
            )

    spawn(_run(), name="enable_presync", owner="remote_machines")
    tools_ahead.after_assignment(machine_id)  # and the agent's tools, a minute later


@router.get("/v1/satellite/bootstrap")
async def serve_bootstrap(request: Request):
    """Single-shot satellite bootstrap endpoint.

    Reads ``X-Pairing-Token`` from request headers (not URL path or query —
    headers aren't logged by default nginx config, so the token stays out
    of access logs). Atomically exchanges the token for a machine_secret
    then returns a self-extracting script with everything embedded:

      - The satellite Python package + extras (base64 tarball)
      - The baseline dev-tooling installer (base64 script)
      - The platform-appropriate install template body
      - The machine_id, machine_secret, and platform_url

    The ``?os=`` query param selects the script flavor:
      - ``linux`` / ``macos`` (default): bash + install.sh + .sh baseline
      - ``windows``: PowerShell + install.ps1 + .ps1 baseline

    End-users run one of:

        # Linux/macOS:
        bash <(curl -sL -H "X-Pairing-Token: <tok>" \\
            https://<platform>/v1/satellite/bootstrap?os=linux)

        # Windows (the bootstrap is saved to a file and run as one; see
        # _build_install_commands for the exact command):
        powershell -ExecutionPolicy Bypass -Command "& { iwr \\
            -Headers @{'X-Pairing-Token'='<tok>'} \\
            'https://<platform>/v1/satellite/bootstrap?os=windows' \\
            -OutFile <temp>\\otodock-pair.ps1; & <temp>\\otodock-pair.ps1 }"
    """
    _require_satellite_source()
    token = request.headers.get("X-Pairing-Token", "").strip()
    if not token:
        raise HTTPException(
            status_code=401,
            detail="Missing X-Pairing-Token header",
        )

    # The ``?os=`` word names the install flavour (``core/host_os.py``
    # folds every accepted spelling to a family): ``linux`` and ``macos``
    # both get the bash bootstrap (install.sh detects the host with uname),
    # ``windows`` the PowerShell one.
    os_hint = request.query_params.get("os", "linux").lower()
    family = host_os.bootstrap_family(os_hint)
    if not family:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported os: {os_hint!r}. Expected linux, macos, or windows.",
        )

    # A compute machine's token gets its own install script and nothing is
    # exchanged here: the script exchanges after its checks.
    row = await run_db(remote_store.pairing_row, token)
    if row and row["pairing_scope"] == placement.PAIRING_COMPUTE:
        return await _compute_machines.bootstrap_response(row["id"], token, family, row["expired"])

    # Atomic exchange: validates token, returns machine_secret, clears
    # the pairing token from the DB (one-time use). Failure modes:
    # invalid token, expired token, already-exchanged token.
    if not row:
        raise HTTPException(
            status_code=401,
            detail="Invalid or already-exchanged pairing token",
        )
    try:
        machine_secret = await run_db(remote_store.exchange_pairing_token, machine_id=row["id"], pairing_token=token)
    except ValueError as e:
        raise HTTPException(status_code=401, detail=str(e)) from e
    machine_id = row["id"]

    import config as _cfg
    public_host = _cfg.get_platform_public_url()
    if not public_host:
        raise HTTPException(
            status_code=400,
            detail=(
                "This install has no public address yet. An admin must set "
                "DASHBOARD_PUBLIC_URL before a machine can pair."
            ),
        )
    _, ws_scheme = deployment.link_schemes()
    platform_url = f"{ws_scheme}://{public_host}/v1/satellite"

    body = await __import__("asyncio").to_thread(
        _build_bootstrap_script,
        machine_id, machine_secret, platform_url, family,
    )
    media_type = (
        "text/plain"
        if host_os.ROWS[family].powershell
        else "text/x-shellscript"
    )
    return Response(
        content=body,
        media_type=media_type,
        headers={"Cache-Control": "no-store"},
    )


# --- Pairing endpoints ---


@router.post("/v1/admin/remote-machines/pair")
async def pair_machine(
    body: PairMachineRequest,
    user: UserContext | None = Depends(get_current_user),
):
    """Generate a one-time pairing token for a new remote machine.

    Returns the machine_id, pairing_token, and an install command
    that can be run on the remote machine.
    """
    require_admin(user)
    _require_satellite_source()

    # Admin pairing defaults to home-only (least privilege / opt-in full-FS).
    # Even operational machines start scoped to the agent tree + the OS home;
    # the admin opts into whole-host file access via the pairing toggle when a
    # machine genuinely needs it. Existing machines keep their stored value.
    allow_full_fs = body.allow_full_fs if body.allow_full_fs is not None else False
    machine_id = str(uuid.uuid4())
    try:
        result = await run_db(
            remote_store.create_remote_machine,
            machine_id=machine_id,
            name=body.name.strip(),
            registered_by=cast("UserContext", user).sub,
            pairing_scope="admin",
            allow_full_fs=allow_full_fs,
        )
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e

    # Build the install command using the platform's configured public host.
    # An admin must set DASHBOARD_PUBLIC_URL before pairing: the install
    # command has no other address to embed.
    import config as _cfg
    public_host = _cfg.get_platform_public_url()
    if not public_host:
        raise HTTPException(
            status_code=400,
            detail=(
                "Set DASHBOARD_PUBLIC_URL before you pair a machine. "
                "The pairing command needs the address where the "
                "machine reaches OtoDock."
            ),
        )

    return {
        "machine_id": result["id"],
        "name": result["name"],
        "pairing_token": result["pairing_token"],
        "expires_in_hours": remote_store.PAIRING_TOKEN_EXPIRY_HOURS,
        "install_commands": _build_install_commands(
            public_host, result["pairing_token"],
        ),
    }


# `POST /v1/remote-machines/exchange` was removed — the
# bootstrap endpoint above does the exchange atomically as part of
# serving the install script. No separate exchange request needed.


# --- Machine CRUD ---


@router.get("/v1/admin/remote-machines")
async def list_machines(user: UserContext | None = Depends(get_current_user)):
    """List all remote machines with status and assigned agents."""
    require_admin(user)
    machines = await run_db(remote_store.get_all_remote_machines)
    # Parse capabilities JSON + merge live WS status for frontend
    import json

    # Per-machine (not top-level): the dashboard's useRemoteMachines hook
    # returns data.machines and would drop an envelope key. Lets the cards
    # judge capabilities.cli_status against the platform's pinned versions.
    from core import concurrency, drain
    from services.remote import compute_bootstrap, compute_pairing
    from storage import compute_store
    boxes = {b["machine_id"]: b for b in concurrency.compute_stats()}
    holding = drain.holding()
    own = await run_db(compute_bootstrap.own_machine_id)
    pairing = await run_db(compute_store.pairing_states)
    for m in machines:
        try:
            m["capabilities"] = json.loads(m.get("capabilities", "{}") or "{}")
        except (json.JSONDecodeError, TypeError):
            m["capabilities"] = {}
        if placement.machine_is_compute(m):
            # The sessions it holds a slot for, its memory as admission
            # reads it, and whether new work waits (the page's Compute card
            # reads them).
            box = boxes.get(m["id"]) or {}
            m["compute"] = {
                "own": bool(own) and m["id"] == own,
                "sessions": box.get("sessions", 0),
                "memory": ({k: box[k] for k in ("total_mb", "available_mb", "reserved_mb", "capped")}
                           if box.get("reported") else None),
                "holding": holding,
                **pairing.get(m["id"], {"paired": False, "waiting": False}),
                "refused_from": compute_pairing.refused_from(m["id"]),
                # An address a lock cannot hold on; a host that predates this platform's.
                "shared": bool(m.get("compute_address")) and lan_check.address_is_shared(m["compute_address"]),
                "host_behind": compute_pairing.host_behind(m["capabilities"]),
            }
        # device_grants is a TEXT JSON-array column → parse to a list so the
        # dashboard receives string[].
        m["device_grants"] = sorted(placement.parse_device_grants(m.get("device_grants")))
        _shape_browser_fields(m)
        m["cli_pins"] = _cli_pins_by_binary()
        _merge_live_status(m)
    return {"machines": machines}


@router.get("/v1/admin/remote-machines/{machine_id}")
async def get_machine(
    machine_id: str,
    user: UserContext | None = Depends(get_current_user),
):
    """Get a single remote machine with details."""
    require_admin(user)

    def _job() -> tuple[dict | None, list[str]]:
        machine = remote_store.get_remote_machine(machine_id)
        if not machine:
            return None, []
        return machine, remote_store.get_agents_for_machine(machine_id)

    machine, assigned_agents = await run_db(_job)
    if not machine:
        raise HTTPException(status_code=404, detail="Machine not found")
    import json
    try:
        machine["capabilities"] = json.loads(machine.get("capabilities", "{}") or "{}")
    except (json.JSONDecodeError, TypeError):
        machine["capabilities"] = {}
    # device_grants TEXT JSON-array → list for the dashboard.
    machine["device_grants"] = sorted(placement.parse_device_grants(machine.get("device_grants")))
    _shape_browser_fields(machine)
    machine["assigned_agents"] = assigned_agents
    machine["cli_pins"] = _cli_pins_by_binary()
    _merge_live_status(machine)
    return machine


@router.delete("/v1/admin/remote-machines/{machine_id}")
async def delete_machine(
    machine_id: str,
    user: UserContext | None = Depends(get_current_user),
):
    """Delete a remote machine — admin- or user-paired. Resets affected
    agents to local execution.

    Also fires the self-uninstall flow on the satellite — sends
    an ``uninstall`` WS message if connected, then deletes the DB row.
    Offline satellites self-uninstall the next time they try to reconnect
    (auth handler rejects with close code 4006 ``machine_deleted``).
    A user-paired machine's owner (when it is not the caller) is notified.
    """
    u = require_admin(user)
    machine = await run_db(remote_store.get_remote_machine, machine_id)
    if not machine:
        raise HTTPException(status_code=404, detail="Machine not found")
    from services.remote import compute_bootstrap, compute_pairing
    if await run_db(compute_bootstrap.is_own, machine_id):
        raise HTTPException(status_code=400, detail="This machine's sign-in is kept by the install itself.")
    if not placement.machine_is_compute(machine):
        await _trigger_self_uninstall(machine_id)
    else:
        # Its removal empties a server: a person's act. Its sessions close and
        # its link drops (exit 75 there); its next sign-in finds no row, and a
        # machine on another server then has its host remove it. A link that
        # signed in before the delete committed is dropped after it.
        require_human(u)
        await compute_bootstrap.unlink(machine_id)
        from storage import compute_store
        await run_db(compute_store.record_removal, machine_id)
    await run_db(remote_store.delete_remote_machine, machine_id)
    tools_ahead.forget(machine_id)
    machine_away.clear_refused(machine_id)
    if placement.machine_is_compute(machine):
        await compute_bootstrap.unlink(machine_id)
        compute_pairing.forget_refused(machine_id)
        await run_db(compute_bootstrap.load_addresses)
    owner = machine.get("registered_by") or ""
    if machine.get("pairing_scope") == placement.PAIRING_USER and owner and owner != u.sub:
        await _notify_owner_machine_removed(machine, owner)
    return {"ok": True}


@router.delete("/v1/satellite/{machine_id}/self-uninstall")
async def self_uninstall_notify(
    machine_id: str,
    x_machine_secret: str = Header(..., alias="X-Machine-Secret"),
):
    """Satellite-initiated dashboard cleanup.

    Called by the satellite's ``uninstall.sh`` / ``uninstall.ps1`` BEFORE
    wiping the local install dir (so the conf file with ``machine_secret``
    is still readable). Authenticated by the same ``machine_secret`` the
    WS auth handler validates — see ``remote_store.verify_machine_secret``.

    Closes the manual-uninstall orphan loop: previously, only
    dashboard-initiated deletes auto-removed both sides. Now manual
    uninstalls on the machine also auto-clean the dashboard entry.

    Idempotent: returns 200 whether the record existed or was already
    deleted. The satellite's local cleanup must succeed regardless of
    this endpoint's outcome (network down, already deleted, etc).

    Skips ``_trigger_self_uninstall`` — the satellite IS uninstalling
    by definition when it calls this; no need to send it a WS message
    telling it to do so.
    """
    def _job() -> str:
        row = remote_store.get_remote_machine(machine_id)
        if row is None:
            return "missing"
        if placement.machine_is_compute(row):
            return "platform_machine"
        if not remote_store.verify_machine_secret(machine_id, x_machine_secret):
            return "bad_secret"
        remote_store.delete_remote_machine(machine_id)
        return "deleted"

    outcome = await run_db(_job)
    if outcome == "deleted":
        tools_ahead.forget(machine_id)
        machine_away.clear_refused(machine_id)
    if outcome == "missing":
        # Already deleted (or never existed). Return success — the
        # satellite's local cleanup already proceeded; we just confirm
        # there's no dashboard record to clean.
        return {"ok": True, "deleted": False}
    if outcome == "bad_secret":
        raise HTTPException(status_code=401, detail="Invalid machine secret")
    if outcome == "platform_machine":
        raise HTTPException(status_code=403, detail="A compute machine is removed by an admin.")
    return {"ok": True, "deleted": True}


@router.post("/v1/admin/remote-machines/{machine_id}/sync-mcps")
async def sync_mcps_now(
    machine_id: str,
    user: UserContext | None = Depends(get_current_user),
):
    """Force an MCP sync pass on a satellite — installs anything missing,
    updates anything version-drifted, removes anything no agent targets.

    Desired set = union of assigned MCPs across every agent whose default
    target is this machine. Progress is logged to proxy.log; the admin can
    watch there while the request runs (may take 30-60s on a cold machine).
    """
    require_admin(user)

    from services.mcp import mcp_registry, mcp_sync

    # Satellite sync uses the VISIBILITY set (admin-authorized), not the
    # manager-enabled set. Rationale: pre-install on authorization so that the
    # manager's enable-toggle is instant — otherwise, the first session start
    # after a manager flips an explicit MCP on would fail because the satellite
    # hadn't installed it yet. Cost: the satellite installs MCPs that may
    # never be enabled. Acceptable for v1.
    def _job() -> set[str] | None:
        machine = remote_store.get_remote_machine(machine_id)
        if not machine:
            return None
        if placement.machine_is_compute(machine):
            raise HTTPException(status_code=400, detail=remote_store.COMPUTE_SETTING_REFUSED)
        union: set[str] = set(tools_ahead.desired_for(machine_id, row=machine))  # never what ahead installed
        for slug in remote_store.get_agents_for_machine(machine_id):
            for manifest in mcp_registry.get_visible_mcps_for_agent(slug):
                union.add(manifest.name)
        return union

    assigned_union = await run_db(_job)
    if assigned_union is None:
        raise HTTPException(status_code=404, detail="Machine not found")

    result = await mcp_sync.sync_mcps_for_session(
        machine_id, session_id="", agent_assigned_mcps=list(assigned_union),
        force=False, remove_unwanted=True,
    )
    return {
        "ok": result.ok,
        "installed": result.installed,
        "updated": result.updated,
        "removed": result.removed,
        "failed": result.failed,
    }


# The settings routes register here, where they stood among this router's routes: the
# table matches in registration order (the route table's golden), so this import stays
# below the routes above and above the ones below.
from api.remote.machine_settings import (  # noqa: F401
    _validate_device_grants,
    admin_clear_browser_token,
    admin_set_all_roles,
    admin_set_allow_full_fs,
    admin_set_browser_mode,
    admin_set_browser_profile,
    admin_set_browser_token,
    admin_set_browser_unattended,
    admin_set_device_grants,
    admin_set_max_sessions,
    own_machine,
    set_machine_auto_update,
    user_clear_browser_token,
    user_set_allow_full_fs,
    user_set_browser_mode,
    user_set_browser_profile,
    user_set_browser_token,
    user_set_browser_unattended,
    user_set_device_grants,
)


async def _note_online_push(machine_id: str, machine: dict, conn, ack) -> None:
    """Count an online push for the rollback check: when the satellite's
    acknowledgement comes, or after ``_UPDATE_ACK_WAIT_S`` if the connection
    it went out on is still the machine's (a push whose connection died
    first never reached it: offered again, nothing counted). Every program
    at the floor acknowledges."""
    from core.remote.satellite_connection import get_connection_manager
    from ws.satellite import (
        _UPDATE_ACK_WAIT_S,
        SATELLITE_VERSION_LATEST,
        _broadcast_satellite_updating,
        note_update_pushed,
    )
    try:
        await asyncio.wait_for(ack, _UPDATE_ACK_WAIT_S)
    except (asyncio.TimeoutError, asyncio.CancelledError):
        if get_connection_manager().get_connection(machine_id) is not conn:
            logger.warning(
                "update-now push to %s was not acknowledged before its connection "
                "ended; no rollback counted", machine_id[:8],
            )
            return
    note_update_pushed(machine_id, cast("str", SATELLITE_VERSION_LATEST))
    with contextlib.suppress(Exception):
        await _broadcast_satellite_updating(
            machine_id, machine, machine.get("satellite_version") or "",
            cast("str", SATELLITE_VERSION_LATEST),
        )


async def push_update_online(machine_id: str, machine: dict) -> bool:
    """The update pushed to a connected machine over its socket: the tarball,
    then the rollback bookkeeping. Same rollback detection and budget as the
    push at the sign-in: a satellite that comes back below the target is
    recorded and announced at its next reconnect (``ws/satellite.py``); one
    that acknowledges is counted once it read the push (in the background:
    the caller answers now). False when the machine is not connected;
    ``UpdateRefused`` when it runs the newest version or an update runs."""
    import base64 as _b64

    from core.remote.satellite_connection import get_connection_manager
    from ws.satellite import SATELLITE_VERSION_LATEST

    cm = get_connection_manager()
    conn = cm.get_connection(machine_id) if cm.is_connected(machine_id) else None
    if conn is None or placement.machine_is_compute(machine):
        # A compute machine's version is its image's: nothing is pushed to it.
        return False
    refused = update_refusal(machine_update_state(machine_id, machine, conn))
    if refused:
        raise UpdateRefused(refused)
    tarball_bytes, expected_sha256 = get_satellite_tarball_with_hash()
    ack = cm.expect_update_ack(machine_id)
    # Marked before the first await, so a second press finds it running; the
    # update no longer waits for an idle moment.
    cm.links.update_waits(machine_id, "")
    cm.links.update_sent(machine_id, cast("str", SATELLITE_VERSION_LATEST), conn)
    try:
        await conn.enqueue_send({
            "type": "update_required",
            "target_version": SATELLITE_VERSION_LATEST,
            "tarball_b64": _b64.b64encode(tarball_bytes).decode(),
            "expected_sha256": expected_sha256,
            "previous_version": machine.get("satellite_version") or "",
        })
    except Exception:
        cm.links.update_sent(machine_id, "")
        raise
    spawn(_note_online_push(machine_id, machine, conn, ack),
          name="note_online_push", owner="remote_machines")
    return True


async def _do_trigger_update_now(machine_id: str, machine: dict, *, anyway: bool = False) -> dict:
    """Shared logic for the admin and user "Update now" endpoints.
    Pushes the tarball if connected (``push_update_online``), else sets
    pending_update for next reconnect. A connected machine that runs work
    (``runs_work``) is not pushed unless ``anyway``: the update waits for the
    work to end (the mark ``push_update_online``'s idle hook pushes at the
    first report of none, and ``pending_update``, which keeps the press across
    a restart). A press the machine's update state refuses answers 409 with
    nothing sent, queued or announced: a machine on the newest version, one an
    update already runs on or is queued for, one whose update already waits
    (unless ``anyway``), and one on a plaintext link it opted into (the
    satellite refuses ``update_required``, and the auth path never pushes to
    it). Caller is responsible for authorization."""
    _require_satellite_source()
    from core.remote.satellite_connection import get_connection_manager

    if placement.machine_is_compute(machine):
        # Its version is its image's: the one sentence every compute refusal of
        # a setting or an update carries.
        raise HTTPException(status_code=400, detail=remote_store.COMPUTE_SETTING_REFUSED)
    cm = get_connection_manager()
    connected = cm.is_connected(machine_id)
    live = cm.get_connection(machine_id) if connected else None
    state = machine_update_state(machine_id, machine, live)
    refused = update_refusal(state) or (ALREADY_WAITING if state == "waiting" and not anyway else "")
    if refused:
        raise HTTPException(status_code=409, detail=refused)
    if connected and not anyway and runs_work(machine_id, live):
        from ws.satellite import SATELLITE_VERSION_LATEST
        cm.links.update_waits(machine_id, cast("str", SATELLITE_VERSION_LATEST))
        await run_db(remote_store.set_pending_update, machine_id, True)
        return {"ok": True, "queued": False, "pushed_now": False, "waiting": True}
    if connected:
        try:
            pushed = await push_update_online(machine_id, machine)
        except UpdateRefused as e:
            raise HTTPException(status_code=409, detail=str(e)) from e
        except Exception as e:
            logger.exception("update-now push failed for %s", machine_id[:8])
            raise HTTPException(status_code=500, detail=str(e)) from e
        if pushed:
            return {"ok": True, "queued": False, "pushed_now": True}

    # Offline: set pending_update so the next reconnect triggers the
    # push even if auto_update_enabled is False.
    await run_db(remote_store.set_pending_update, machine_id, True)
    return {"ok": True, "queued": True, "pushed_now": False}


@router.post("/v1/admin/remote-machines/{machine_id}/update-now")
async def trigger_machine_update_now(
    machine_id: str,
    body: UpdateNowRequest | None = None,
    user: UserContext | None = Depends(get_current_user),
):
    """Force a satellite update even when auto-update is disabled. If the
    satellite is currently connected, sends an update_required immediately
    and closes the WS with code 4007. If offline, sets pending_update so
    the next reconnect triggers the push (bypassing the auto_update gate).
    A connected machine that runs work waits for it to end unless the body
    says ``anyway`` (``_do_trigger_update_now``).
    """
    require_admin(user)
    machine = await run_db(remote_store.get_remote_machine, machine_id)
    if not machine:
        raise HTTPException(status_code=404, detail="Machine not found")
    return await _do_trigger_update_now(machine_id, machine, anyway=bool(body and body.anyway))


# --- Agent-machine targeting ---


@router.post("/v1/admin/remote-machines/{machine_id}/agents")
async def assign_agent(
    machine_id: str,
    body: AssignAgentRequest,
    user: UserContext | None = Depends(get_current_user),
):
    """Assign an agent to run on a remote machine."""
    require_admin(user)

    def _job() -> None:
        machine = remote_store.get_remote_machine(machine_id)
        if not machine:
            raise HTTPException(status_code=404, detail="Machine not found")
        if placement.machine_is_compute(machine):
            raise remote_store.ComputeMachineRefused(remote_store.COMPUTE_PLACE_REFUSED)

        # Per-user satellite isolation: agent default execution targets must
        # point at admin-paired machines. User-paired machines belong to one
        # user's personal sessions only; allowing them as an agent default
        # would let any session on that agent expose data to a user-owned
        # satellite the rest of the agent's users can't see.
        if not placement.machine_is_admin_paired(machine):
            raise HTTPException(
                status_code=403,
                detail=(
                    "Pick a machine an admin paired as the agent's default. "
                    f"A person paired {machine.get('name', machine_id)} in User "
                    "Settings, and they can pick it for their own chats there."
                ),
            )

        if not agent_store.agent_exists(body.agent_slug):
            raise HTTPException(status_code=404, detail="Agent not found")

        # An engine that cannot run on a satellite cannot be assigned one
        agent = agent_store.get_agent(body.agent_slug)
        from core.session.session_manager import get_layer_capabilities
        _ac = get_layer_capabilities((agent or {}).get("execution_path") or "") if agent else None
        if _ac is not None and not _ac.runtime.supports_remote_execution:
            raise HTTPException(
                status_code=400,
                detail=f"Agents on {_ac.display_name} always run on the platform itself, so they take no machine.",
            )

        remote_store.set_agent_remote_target(
            agent_slug=body.agent_slug,
            machine_id=machine_id,
            added_by=cast("UserContext", user).sub,
        )

    await run_db(_job)
    _kick_presync(machine_id, body.agent_slug)
    return {"ok": True}


@router.delete("/v1/admin/remote-machines/{machine_id}/agents/{agent_slug}")
async def unassign_agent(
    machine_id: str,
    agent_slug: str,
    user: UserContext | None = Depends(get_current_user),
):
    """Remove an agent's remote target, resetting it to local execution."""
    require_admin(user)
    await run_db(remote_store.remove_agent_remote_target, agent_slug)
    return {"ok": True}


# The user-level routes take any person at the keyboard, viewers included
# (``require_human``): a viewer's own override reaches only their own
# user-scoped sessions on their own hardware, which keeps the sandbox model,
# and the per-agent gate in ``set_user_remote_target`` refuses an override on
# an agent they are not assigned to.
@router.get("/v1/users/me/remote-machines")
async def list_my_machines(user: UserContext | None = Depends(get_current_user)):
    """List machines visible in the user's personal "Remote Machines" view.

    Always includes the caller's user-paired machines. Admins additionally
    see every admin-paired (platform) machine so they can attach personal
    user-scope agent targets to those too (dual-scope flow: same physical
    host runs both the agent's default sessions and the admin's personal
    user-scope sessions, with disjoint workspace dirs on the satellite).

    The ``pairing_scope`` field on each row lets the UI badge admin-paired
    machines and hide the "Remove" button for them (deletion of admin
    infrastructure stays in the admin dashboard).
    """
    u = require_human(user)

    def _job() -> tuple[list[dict], list[dict]]:
        return (
            remote_store.get_visible_machines_for_user(
                u.sub, include_admin_paired=u.is_admin,
            ),
            remote_store.get_user_remote_targets(u.sub),
        )

    machines, targets = await run_db(_job)
    import json
    for m in machines:
        try:
            m["capabilities"] = json.loads(m.get("capabilities", "{}") or "{}")
        except (json.JSONDecodeError, TypeError):
            m["capabilities"] = {}
        # device_grants is a TEXT JSON-array column → parse to a list so the
        # dashboard receives string[].
        m["device_grants"] = sorted(placement.parse_device_grants(m.get("device_grants")))
        _shape_browser_fields(m)
        _merge_live_status(m)
    return {
        "machines": machines,
        "targets": targets,
    }


@router.post("/v1/users/me/remote-machines/pair")
async def pair_my_machine(
    body: PairMachineRequest,
    user: UserContext | None = Depends(get_current_user),
):
    """Pair a new machine (any authenticated user). Same flow as admin but user-owned."""
    u = require_human(user)
    _require_satellite_source()

    from storage import database as _db

    # User pairing defaults to home-only (the safer baseline for
    # personal laptops). The user can flip the toggle in the pairing
    # modal to opt into full-FS access.
    allow_full_fs = body.allow_full_fs if body.allow_full_fs is not None else False
    machine_id = str(uuid.uuid4())

    def _job() -> dict | None:
        # Admin kill-switch. When off, user pairing is refused outright.
        if _db.get_platform_setting("allow_user_paired_machines") == "0":
            return None
        return remote_store.create_remote_machine(
            machine_id=machine_id,
            name=body.name.strip(),
            registered_by=u.sub,
            pairing_scope="user",
            allow_full_fs=allow_full_fs,
        )

    try:
        result = await run_db(_job)
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    if result is None:
        raise HTTPException(
            status_code=403,
            detail="User-paired machines are disabled by your administrator.",
        )

    import config as _cfg
    public_host = _cfg.get_platform_public_url()
    if not public_host:
        raise HTTPException(
            status_code=400,
            detail=(
                "This install has no public address yet. Ask your admin "
                "to set DASHBOARD_PUBLIC_URL."
            ),
        )

    return {
        "machine_id": result["id"],
        "name": result["name"],
        "pairing_token": result["pairing_token"],
        "expires_in_hours": remote_store.PAIRING_TOKEN_EXPIRY_HOURS,
        "install_commands": _build_install_commands(
            public_host, result["pairing_token"],
        ),
    }


@router.delete("/v1/users/me/remote-machines/{machine_id}")
async def delete_my_machine(
    machine_id: str,
    user: UserContext | None = Depends(get_current_user),
):
    """Delete a user-paired machine (the caller's own).

    Admin-paired (platform) machines can NOT be deleted here even by an
    admin — that flow stays in the admin dashboard to keep the mental
    model clean (deletion of infrastructure is an admin operation, not
    a personal-machine operation).

    Triggers self-uninstall on the satellite before removing the row.
    """
    u = require_human(user)
    machine = await run_db(remote_store.get_remote_machine, machine_id)
    if machine and placement.machine_is_compute(machine):
        raise HTTPException(status_code=403, detail=(
            "A compute machine is removed in Admin, Remote Machines."))
    await run_db(own_machine, machine_id, u, platform=(
        "An admin paired this machine for the platform. Remove it in Admin, Remote Machines instead."))
    await _trigger_self_uninstall(machine_id)
    await run_db(remote_store.delete_remote_machine, machine_id)
    machine_away.clear_refused(machine_id)
    tools_ahead.forget(machine_id)
    return {"ok": True}


@router.put("/v1/users/me/remote-machines/{machine_id}/auto-update")
async def set_my_machine_auto_update(
    machine_id: str,
    body: AutoUpdateToggleRequest,
    user: UserContext | None = Depends(get_current_user),
):
    """Mirror of the admin auto-update toggle for the owner of a person's
    own machine (``own_machine``): sensitive servers can be pinned by their
    owner without an admin."""
    u = require_human(user)

    def _job() -> None:
        own_machine(machine_id, u, platform=(
            "An admin paired this machine for the platform. Ask an admin to change its automatic updates "
            "in Admin, Remote Machines."))
        remote_store.set_auto_update_enabled(machine_id, body.enabled)

    await run_db(_job)
    return {"ok": True, "auto_update_enabled": body.enabled}


@router.post("/v1/users/me/remote-machines/{machine_id}/update-now")
async def trigger_my_machine_update_now(
    machine_id: str,
    body: UpdateNowRequest | None = None,
    user: UserContext | None = Depends(get_current_user),
):
    """Mirror of the admin update-now trigger for the owner of a person's own
    machine (``own_machine``)."""
    u = require_human(user)
    machine = await run_db(own_machine, machine_id, u, platform=(
        "An admin paired this machine for the platform. Ask an admin to update it "
        "in Admin, Remote Machines."))
    return await _do_trigger_update_now(machine_id, machine, anyway=bool(body and body.anyway))


@router.get("/v1/users/me/remote-targets")
async def list_my_remote_targets(
    user: UserContext | None = Depends(get_current_user),
):
    """List the user's per-agent remote-target rows.

    The legacy ``agent_slug=''`` global override mode is gone —
    users select per-agent in the dashboard UI.
    """
    u = require_human(user)
    targets = await run_db(remote_store.get_user_remote_targets, u.sub)
    return {"targets": targets}


@router.put("/v1/users/me/remote-targets/{agent_slug}")
async def set_my_per_agent_target(
    agent_slug: str,
    body: SetUserTargetRequest,
    user: UserContext | None = Depends(get_current_user),
):
    """Pin one agent to one of the user's paired machines.

    Validation chain (admins bypass roles/access checks):
      1. The user must have access to ``agent_slug`` (intersect ``user_agents``).
      2. The target machine must exist.
      3. The machine must be owned by THIS user (registered_by == sub) OR
         be an admin-shared machine — but non-admin users
         cannot target admin-shared machines anyway. Enforce ownership.
    """
    u = require_human(user)
    if not agent_slug:
        raise HTTPException(status_code=400, detail="Name the agent.")

    from storage import database as _db

    def _job() -> None:
        # Access gate: user must be assigned to the agent.
        if not u.is_admin:
            roles = _db.get_user_agent_roles(u.sub)
            if agent_slug not in roles:
                raise HTTPException(
                    status_code=403,
                    detail="Not assigned to this agent",
                )

        machine = remote_store.get_remote_machine(body.machine_id)
        if not machine:
            raise HTTPException(status_code=404, detail="Machine not found")
        # Ownership gate: non-admins can only target machines they paired.
        if not u.is_admin and machine.get("registered_by") != u.sub:
            raise HTTPException(status_code=403, detail="Not your machine")

        # Shared-only (agent-scoped) agents have ONE shared chat history across ALL
        # users — they may not be pinned to a personal (user-paired) machine, which
        # must hold only that user's own scoped chats. They run on admin machines
        # only. (If the agent later leaves shared-only mode, personal overrides are
        # allowed again; switching INTO shared-only purges existing ones.)
        if (machine.get("pairing_scope") or "") == placement.PAIRING_USER:
            from core.session import visibility
            if visibility.is_shared_only(agent_slug):
                raise HTTPException(
                    status_code=400,
                    detail=("This agent is Shared only, so its chats belong to everyone "
                            "on it. It runs only on machines an admin paired, never "
                            "on a personal one."),
                )

        try:
            remote_store.set_user_remote_target(u.sub, body.machine_id, agent_slug)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e

    await run_db(_job)
    _kick_presync(body.machine_id, agent_slug)
    return {"ok": True}


@router.delete("/v1/users/me/remote-targets/{agent_slug}")
async def remove_my_per_agent_target(
    agent_slug: str,
    user: UserContext | None = Depends(get_current_user),
):
    """Remove the user's target row for one agent. Idempotent (200 even if
    no row exists)."""
    u = require_human(user)
    if not agent_slug:
        raise HTTPException(status_code=400, detail="Name the agent.")
    await run_db(remote_store.remove_user_remote_target, u.sub, agent_slug)
    return {"ok": True}
