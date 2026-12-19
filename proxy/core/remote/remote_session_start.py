"""Remote session start: capacity, provisioning, sync, spawn (mixin).

``start_session`` for a satellite target: the capacity pre-check with idle
eviction, the credential broker, the workspace sync and MCP install
lifecycle behind one install-registry bar, the ``start_session`` command (or
the interactive PTY branch), the subscription bind. The pairing-scope
isolation helper (``_machine_sync_role``) lives here with its caller. Mixed into
RemoteExecutionLayer; split out of remote_execution.py.
"""

import asyncio
import logging
import time
from concurrent.futures import Future
from typing import TYPE_CHECKING, cast

from auth.roles import row_role
from core import placement
from core.execution_layer import AgentConfig, LayerCapabilities
from core.remote import tunnel_state
from core.remote.remote_session_info import RemoteSessionInfo
from core.session import session_closing, session_state as _state
from core.session.session_state import (
    _record_session_use,
    clear_starting,
    register_session_state,
    session_is_held,
)
from storage import remote_store
from storage.pg import run_db
from ws import wire_events as wire

logger = logging.getLogger("remote-layer")


def _machine_sync_role(
    machine: dict | None, agent_slug: str, session_role: str,
) -> str:
    """The role the workspace SYNC runs with for this session's machine.

    ADMIN-paired machines sync with the session's own role (the person
    driving the session there gates config/ push per-session). USER-paired
    machines sync with the OWNER's per-agent role — never the session's
    platform-inflated one. A platform admin who is per-agent viewer/editor
    carries role "admin" in the SecurityContext, which used to grant their
    personal machine config/ push + write-back — letting a satellite that
    lost its copy delete-attribute the agent's prompt at session start.
    Machine-scope sync authority comes from the pairing (mirrors
    ``resolve_machine_sync_identity``); the SESSION keeps its full role
    everywhere else. Missing owner / role ⇒ ``""`` (fail-closed: syncs
    like a viewer — personal dirs only).
    """
    from storage import database as _db
    if not machine or placement.machine_is_admin_paired(machine) or placement.machine_is_compute(machine):
        # A compute machine is the platform's: every person's sessions run
        # there, each synced with its own role.
        return session_role
    owner_sub = machine.get("registered_by", "") or ""
    # The owner's row alone — never their platform role (the docstring says why).
    return row_role(_db.get_user_agent_roles(owner_sub) if owner_sub else {}, agent_slug)


def _refuse_a_cli_too_old(cm, machine_id: str, model: str, caps: LayerCapabilities) -> None:
    """A model the engine's CLI on the machine is too old for: its reported
    version (``cli_status``) is older than the model's floor
    (``config.model_cli_floor``), and that CLI refuses the model at every
    message. An unknown version refuses nothing: the pin reconcile may
    install the CLI after the sign-in."""
    import config as app_config
    from storage.schema import parse_version
    floor = parse_version(app_config.model_cli_floor(model))
    if floor is None or not caps.runtime.binary:
        return
    have = parse_version(cm.reported_cli_version(machine_id, caps.runtime.binary))
    if have is not None and have < floor:
        label = (app_config.MODEL_REGISTRY.get(model) or {}).get("label") or model
        raise RuntimeError(
            f"This computer's {caps.display_name} is too old for {label}. "
            "It updates when the computer signs in again. "
            "Pick another model for this chat until then."
        )


if TYPE_CHECKING:
    from auth.path_policy import SecurityContext
    from core.remote.remote_host import RemoteLayerHost as _Host
else:
    _Host = object


def compute_placement_of(config: AgentConfig):
    """The config's placement when it is a compute one (``KIND_COMPUTE`` with
    its machine), else None."""
    pl = getattr(config.security_context, "placement", None)
    if pl is not None and pl.kind == placement.KIND_COMPUTE and pl.machine_id:
        return pl
    return None


def machine_of_config(config: AgentConfig) -> str:
    """The machine a config's session runs on: a compute placement's own
    (the config's target stays ``local``, so no reader of a stored pin
    learns the id), else the config's target."""
    pl = compute_placement_of(config)
    return pl.machine_id if pl is not None else (config.execution_target or "")


def placement_refuses(machine_id: str, config: AgentConfig) -> bool:
    """Whether ``placement.may_run_on`` refuses this session on the machine:
    the config's person (``placement_sub`` when set, else ``user_sub``, ""
    for a run with no person) at its session's role, for the config's agent
    and its default place. A machine row that is gone refuses nothing here
    (the start fails on the missing connection). Synchronous."""
    from auth import roles
    from storage import remote_store
    from storage.agents import agent_store
    machine = remote_store.get_remote_machine(machine_id)
    if machine is None:
        return False
    role = getattr(config.security_context, "role", "") or ""
    person = config.user_sub if config.placement_sub is None else config.placement_sub
    agent_default = (agent_store.get_agent(config.agent_name) or {}).get("execution_target")
    return not placement.may_run_on(machine, run_sub=person or None,
                                    run_can_manage=roles.can_manage(role),
                                    user_paired_allowed=True, agent_default=agent_default)


async def _tools_row(chat_id: str, message: str) -> None:
    """A line in the chat about its machine's tools, persisted so a reload
    shows it where it was written, and sent to the chat's open tabs."""
    import functools
    import json

    from core.events import chat_writer
    from storage import database as task_store
    block = {"type": wire.SYSTEM, "subtype": wire.SUBTYPE_TOOLS_INSTALLING,
             "message": message}
    await chat_writer.submit(chat_id, functools.partial(
        task_store.add_chat_message, chat_id, "event", "",
        event_type=wire.SYSTEM, event_data=json.dumps(block)), label="tools_installing")
    _state.broadcast_chat_frame(chat_id, {**block, "chat_id": chat_id})


async def _tell_tools_installing(chat_id: str, place: str, installing: list[str],
                                 watch) -> None:
    """The chat's line when its session starts with tools still installing on
    its machine, naming them, and a second one when the same plan's listener
    learns how they ended, unless the chat no longer runs there. Once per
    chat per plan: a restart, a resume or a warm-up during the same plan adds
    nothing. The running session is never restarted for them: a new chat on
    the machine has them."""
    from services.mcp import mcp_sync
    if watch is not None:
        if chat_id in watch.told:
            return
        watch.told.add(chat_id)
    try:
        await _tools_row(chat_id, mcp_sync.installing_sentence(
            mcp_sync.tool_labels(installing), place))
    except Exception:  # noqa: BLE001  # the line spans the writer and the db: the session starts anyway
        logger.warning("chat %s: the still-installing line was not written", chat_id[:8],
                       exc_info=True)
        return
    if watch is None:
        return

    async def _settled(w) -> None:
        ok, failed, unknown = w.outcome(installing)
        if unknown:
            logger.info("chat %s: no line for the tools whose install never ended: %s",
                        chat_id[:8], unknown)
            return
        try:
            from storage import database as task_store
            chat = await run_db(task_store.get_chat, chat_id)
            pin = (chat or {}).get("execution_target")
            if chat is None or (pin and placement.machine_of(pin) != w.machine_id):
                logger.info("chat %s: moved off %s, no line for its tools", chat_id[:8],
                            placement.log_id(w.machine_id))
                return
            await _tools_row(chat_id, mcp_sync.finished_sentence(
                mcp_sync.tool_labels(ok), mcp_sync.tool_labels(failed), place))
        except Exception:  # noqa: BLE001  # the chat may be gone by then
            logger.warning("chat %s: the tools line was not written", chat_id[:8], exc_info=True)

    watch.when_settled(_settled)


def provision_secrets(session_id: str, bundles: dict) -> None:
    """The session's secrets in the broker, and on the start that puts them
    there what they replaced (``session_state.put_back_registration``): the
    secrets before the first start a failed one handed on to it
    (``session_closing.hand_on``), else those before its own."""
    from core.credentials import mcp_broker
    before = mcp_broker.installed(session_id)
    mcp_broker.provision(session_id, bundles)
    start = session_closing.current_start(session_id)
    if start is not None and start.replaced is not None:
        start.replaced["secrets"] = session_closing.secrets_replaced(start, before, mcp_broker.installed(session_id))


class RemoteSessionStartMixin(_Host):
    # --- ExecutionLayer interface: start ---

    @staticmethod
    async def _provision_gateway(session_id: str, config: AgentConfig, payload: dict,
                                 machine_id: str) -> None:
        """The session's gateway descriptor, and its vendor tokens and
        credential exit values pushed to the machine before the spawn frame.
        A compute machine holds no gateway lease (its sessions' gateway
        requests ride the tunnel to the platform's gateway) and takes the
        exit's values alone: ``push_session`` makes that cut."""
        from auth.session_token import validate_session_token
        from core.credentials import mcp_gateway
        from core.credentials.credential_files import session_account_choices
        from core.remote import mcp_gateway_push
        from services.oauth.credential_resolver import choice_kw
        creds = mcp_gateway.credentials_of(session_id)
        cli = mcp_gateway.cli_credentials_of(session_id)
        token_creds = mcp_gateway.token_credentials_of(session_id)
        exits = mcp_gateway.exit_credentials_of(session_id)
        envs = mcp_gateway.env_names_of(session_id)
        accounts = mcp_gateway.accounts_of(session_id)
        if not creds and not cli and not token_creds and not exits and not envs:
            # What an earlier session of the id had pushed is not this one's.
            await asyncio.to_thread(mcp_gateway.remove_descriptor, session_id)
            mcp_gateway_push.on_purge(session_id)
            return
        token = str((payload.get("env") or {}).get("PROXY_API_KEY") or "")
        claims = validate_session_token(token) or {}
        token_hash = mcp_gateway_push.token_hash_of(token) if token else ""
        sec = getattr(config, "security_context", None)

        def _write() -> None:
            # A session taken back after a restart re-resolves its static
            # values for the identity its credentials resolve in (the agent's
            # on a chat that runs on the agent's accounts, whatever person the
            # token names: ``account_context.credential_identity``, the session
            # build's own answer), for the account the chat chose and only on
            # the account each tool was built on: the descriptor records all
            # three.
            from services.mcp import account_context
            ident = account_context.credential_identity(
                config.agent_name, str(claims.get("user_sub") or "") or None,
                mount_scope=str(getattr(sec, "session_scope", "") or "") if sec else "",
                role=str(getattr(sec, "role", "") or "") if sec else "")
            mcp_gateway.write_descriptor(
                session_id, creds, cli=cli, tokens=token_creds, exits=exits,
                machine_id=machine_id, token_hash=token_hash, agent=config.agent_name,
                user_sub=ident.sub or "", task_scope=ident.scope,
                person_sub=str(claims.get("user_sub") or ""), envs=envs, accounts=accounts,
                **choice_kw(session_account_choices(config)),
            )

        try:
            await asyncio.to_thread(_write)
        except Exception:
            logger.exception("gateway descriptor of %s not written", session_id[:8])
        if token_hash and (creds or exits):
            try:
                await mcp_gateway_push.push_session(session_id, machine_id, token_hash)
            except Exception:
                logger.exception("gateway push for %s failed", session_id[:8])

    async def start_session(self, session_id: str, config: AgentConfig) -> None:
        """Start a session on the satellite.

        The session is marked starting for the whole start (the workspace
        sync, the MCP installs, the satellite's ack) and its permission mode
        + security context are registered BEFORE the payload is built, as the
        local layers register before the spawn: a hook fired during the ack
        window resolves, and the session's token floor exists. A failed start
        gives up what it registered, unless another start of the id is in
        flight or a record owns it (``session_closing``); a start refused
        before it registered, or a failed re-warm of a session the layer still
        holds, leaves that session's state alone.
        """
        beside_a_close = await session_closing.wait_closed(session_id)
        try:
            await self._start(session_id, config, beside_a_close)
        finally:
            if not session_closing.start_in_flight(session_id):
                self._spawning.discard(session_id)

    async def _start(self, session_id: str, config: AgentConfig, beside_a_close: bool) -> None:
        with session_closing.starting(session_id) as start:
            held = session_is_held(session_id)
            if not held:
                # A new life of the id (a dead record dropped with no close) is
                # nobody's key turn.
                from core.session import key_rows
                key_rows.forget_session(session_id)
            if beside_a_close and session_closing.alone(session_id):
                # The close that still runs leaves this to its successor, and
                # the new process must not find it.
                _state.forget_gathered(session_id)
            prior = session_closing.life_of(session_id)
            registered: list = []
            self._spawning.add(session_id)
            # On its way to the machine: a waiting update is not pushed under it.
            machine = machine_of_config(config)
            machine = "" if placement.is_local(machine) else machine
            if machine:
                self._cm.links.start_begins(machine)
            try:
                await self._start_session_impl(session_id, config, registered)
            except BaseException as exc:
                if registered:
                    session_closing.registered(start, prior)
                await self._give_up(session_id, config, start, held=held,
                                    cancelled=isinstance(exc, asyncio.CancelledError))
                raise
            finally:
                if machine:
                    self._cm.links.start_ends(machine)
                clear_starting(session_id)

    def _undo_start(self, machine_id: str, session_id: str, ack: object, queue: object) -> None:
        """A start that failed after its ``queue`` was made and before its
        insert: the queue goes, and the process the machine answered for ends
        by its own name, since no record holds it. A record of the id on that
        machine gets its own queue back, which this start's replaced. A queue
        a later start of the id made since is that start's and stays."""
        later = self._sessions.get(session_id)
        if self._cm.session_queue(machine_id, session_id) is not queue:
            pass
        elif later is None or later.machine_id != machine_id:
            self._cm.remove_session_queue(machine_id, session_id)
        elif (conn := self._cm.get_connection(machine_id)) is not None:
            conn.session_queues[session_id] = later.event_queue
            conn.session_execution_paths[session_id] = later.execution_path
        incarnation = str(ack.get("incarnation") or "") if isinstance(ack, dict) else ""
        if incarnation:
            from core.background import spawn
            spawn(self.close_unadopted(machine_id, session_id, incarnation),
                  name="close_unstarted", owner="remote_session_start")

    @staticmethod
    def _release_left_binding(session_id: str, config: AgentConfig, credential_file_delivered: bool) -> None:
        """A start that binds no account, or delivers no sign-in file, under
        an id that had one: the account it left (its home first, which the
        binding names) and the file's renewal target are no longer this
        session's."""
        from core import file_commit
        from core.sandbox.session_config_dir import drop_left_home
        from services.engines import pool_bindings, subscription_pool, token_fanout
        if config.subscription_id:
            if not credential_file_delivered:
                token_fanout.unregister_session_target(session_id)
            return
        if not subscription_pool.session_bound(session_id):
            return
        home = pool_bindings.bound_folder(session_id)
        if home and home != config.session_home:
            file_commit.behind(drop_left_home, session_id, home, name="left_home_removal", key=session_id)
        subscription_pool.release_subscription(session_id)

    @staticmethod
    async def _give_up(session_id: str, config: AgentConfig, start: session_closing.Start, *,
                       held: bool, cancelled: bool) -> None:
        """A start that failed: its registration goes when nobody else owns
        it, its removal on disk before the failure is told (the machine may
        run the process already), never awaited by a cancel. The home the
        platform made for it, with the sign-in in it, goes too: nothing is bound
        to it, so no close would find it."""
        if _state.forget_failed_start(start, held=held) and not cancelled:
            await _state.security_index_written()
        if held or not config.session_home or compute_placement_of(config) is None:
            return
        from core import file_commit
        from core.background import spawn
        from core.sandbox.session_config_dir import drop_unstarted_home
        drop = file_commit.run_in("session-homes", drop_unstarted_home, session_id, config.session_home, start)
        if cancelled:
            spawn(drop, name="drop_unstarted_home", owner="remote_session_start")
        else:
            await drop

    def _refuse_unready_machine(self, machine_id: str) -> None:
        """A start needs the machine connected and its local link answering:
        a machine whose link is down (satellite 0.5.168 reports it) would
        spawn a session whose every hook and MCP call fails, so it is refused
        with the reason, before anything is evicted for it. A machine still
        in its update is away with the update's sentence: its build waited
        for it before (``machine_away.settled_placement``), so only a start
        built before the update was sent meets it here."""
        from services.remote import machine_away
        if machine_away.finishing_update(machine_id):
            raise machine_away.MachineAway(machine_away.away_sentence(
                machine_id, self._cm.satellite_name(machine_id), ""))
        if not self._cm.is_connected(machine_id):
            raise RuntimeError(
                f"Satellite {placement.log_id(machine_id)} is not connected"
            )
        if self._cm.tunnel_ok(machine_id) is False:
            raise tunnel_state.TunnelDown(tunnel_state.refusal(
                self._cm.satellite_name(machine_id) or f"The machine {placement.log_id(machine_id)}"))

    async def _start_session_impl(self, session_id: str, config: AgentConfig,
                                  registered: list) -> None:
        compute = compute_placement_of(config)
        machine_id = machine_of_config(config)
        if placement.is_local(machine_id):
            raise RuntimeError("RemoteExecutionLayer called with local target")
        # A machine has no mount to mask the agent's CLI state with: below
        # the editor tier the session is refused as it is locally.
        from core.sandbox.session_config_dir import refuse_session_on_agent_state
        refuse_session_on_agent_state(config.security_context)
        # The placement guard: never a session on a place its person may not
        # use (a shared chat another person placed on their computer, a task's
        # stale machine, an admin machine below the owner tier unless its
        # every-role switch admits the agent's chats). The chat builder names
        # the place first; this holds every other spawn. A compute machine
        # serves the platform's place, which every session may use.
        if compute is None and await asyncio.to_thread(placement_refuses, machine_id, config):
            raise placement.PlacementRefused(placement.REFUSED_SENTENCE)

        self._refuse_unready_machine(machine_id)

        # Per-satellite soft pre-check: reject early when the satellite
        # reports it's at its session ceiling (admin override or its own physical
        # recommendation). Best-effort + fail-open; the satellite's hard reject in
        # session_manager._check_capacity is the authoritative backstop.
        # At the ceiling, first try the LOCAL admit path's move: evict the
        # most-idle idle sessions this proxy tracks on the machine (never a
        # turn in flight) — an evicted session resumes with full context via
        # --resume exactly like an idle-reaped one, so a new session beats a
        # hard refusal (parity with local eviction). A compute machine's
        # sessions are admitted by the platform's memory gates
        # (``core/concurrency``), never by a session count.
        if compute is None and self._cm.machine_at_capacity(machine_id):
            await self._evict_idle_on_machine(machine_id)
        if compute is None and self._cm.machine_at_capacity(machine_id):
            raise RuntimeError(
                f"Remote machine {placement.log_id(machine_id)} is at capacity — too many active sessions"
            )

        # The engine this session runs: the config's (set by the builders from
        # the chat / dashboard selection), else the agent's default — the same
        # resolution every other spawn path uses.
        from core.session.session_manager import (
            capabilities_for_path,
            get_layer_by_path,
            resolve_execution_path,
        )
        execution_path = resolve_execution_path(config.agent_name, config.execution_path)
        _rcaps = capabilities_for_path(execution_path)
        if not _rcaps.runtime.supports_remote_execution:
            raise RuntimeError(f"{_rcaps.display_name} cannot run remotely")
        # The satellite must have said it can run this engine: no frame
        # reaches a machine whose code cannot dispatch it.
        engines = self._cm.satellite_engines(machine_id)
        if execution_path not in engines:
            raise RuntimeError(
                f"{_rcaps.display_name} is not available on "
                f"{self._cm.satellite_name(machine_id) or placement.log_id(machine_id)}. Its satellite, "
                f"{self._cm.satellite_version(machine_id) or 'unknown version'}, runs "
                f"{', '.join(sorted(engines)) or 'no engine'}. Update the satellite, or "
                "run this agent on the server."
            )
        _refuse_a_cli_too_old(self._cm, machine_id, config.model or "", _rcaps)
        adapter = get_layer_by_path(execution_path).remote_adapter()
        if adapter is None:
            raise RuntimeError(f"{_rcaps.display_name} has no remote adapter")

        _state.refuse_stale(session_id, config.client_type)
        register_session_state(session_id, config.permission_mode, config.security_context,
                               token_minted_at=config.token_minted_at)
        registered.append(session_closing.life_of(session_id))

        # A compute machine reads the platform's folder itself: the engine's
        # own layer readies the session's files there (the resolve, the
        # credential file, the MCP copy, the prompt or ``config.toml``) and
        # plans the spawn the machine renders in its own sandbox.
        spawn = None
        if compute is not None:
            # A tool the session's build left out because this machine has
            # not built it yet: its install is asked for, never waited for.
            from services.remote import machine_tools
            machine_tools.ask(machine_id)
            spawn = await get_layer_by_path(execution_path).prepare_spawn(session_id, config)

        # Build layer-specific config payload for satellite
        plan = await self._build_start_payload(session_id, config, execution_path, spawn=spawn)
        payload = plan.payload

        # Credential broker: provision THIS session's per-MCP secrets so
        # the satellite's stdio interceptor can fetch them over the tunnel at MCP
        # spawn (the cap-token was injected into each stdio server's env by
        # _build_start_payload's rewrite). The store is in-memory on the proxy —
        # never sent to the satellite as a file. Idempotent — a no-op for
        # sessions with no secret bundles.
        provision_secrets(session_id, config.mcp_secret_bundles or {})

        # The MCPs the engine launches: what the machine's MCP sync
        # reconciles against (a paired computer) and the record's set. A
        # compute machine reads the platform's config, so the plan names
        # them.
        assigned_mcps = set(spawn.mcp_names) if spawn is not None else adapter.mcp_names(payload)
        own_copy = compute is not None and compute.own_copy
        if spawn is None or own_copy:
            payload, assigned_mcps = await self._sync_machine_files(
                session_id, config, machine_id, payload, adapter, assigned_mcps, own_copy=own_copy)
        if spawn is not None and own_copy:
            # A compute machine on another host has its own copy: what the
            # platform prepared for the session goes through the broker
            # after the tools' sync (``compute_files``).
            await self._send_prepared_files(session_id, config, spawn, payload)


        # Remote interactive: instead of the -p pump (event queue +
        # start_session + RemoteSessionInfo), register an InteractiveSession
        # backed by a RemotePtyProcess — it opens a PTY on the satellite
        # (pty_open) with the SAME `payload` and streams bytes both ways. ALL the
        # interactive intelligence stays on the proxy (dumb-pipe satellite). The
        # payload build + MCP/workspace sync above are shared with the -p path.

        # The credential gateway: the session's descriptor records its
        # credentialed HTTP MCPs by reference (a re-adoption after a proxy
        # restart re-provisions exactly that set), and the vendor tokens and
        # the exit's values are pushed to the machine before the spawn frame
        # so the first request finds them. A sidecar's token stays here (the
        # tunnel's forward adds it).
        await self._provision_gateway(session_id, config, payload, machine_id)

        if config.interactive:
            await self._start_interactive_remote(
                session_id, config, execution_path, payload, machine_id,
                first_prompt_via_argv=_rcaps.runtime.interactive_first_prompt_via_argv,
                credential_file_delivered=plan.credential_file_delivered,
                local_file=spawn is not None and not own_copy, life=registered[-1],
            )
            if config.chat_id:
                await run_db(remote_store.set_chat_compute_machine, config.chat_id,
                             machine_id if own_copy else "")
            return

        # Create event queue
        queue = self._cm.create_session_queue(
            machine_id, session_id, execution_path
        )
        session_closing.queue_made(session_id)

        # Send start_session command to satellite. The satellite acks AFTER the
        # session started; the engine's plan says how long that may take (a
        # Codex session on a local model waits out its MCP warm gate first).
        ack: object = None
        try:
            ack = await self._cm.send_command(machine_id, {
                "type": "start_session",
                "session_id": session_id,
                "agent_slug": config.agent_name,
                "execution_path": execution_path,
                "config": payload,
            }, timeout=plan.start_timeout_s)
            if isinstance(ack, dict) and ack.get("resume_refused"):
                # The engine refused the session the chat names (a Codex thread,
                # satellite 0.5.156): a new conversation holds none of the start's
                # data, and its first turn restores the history.
                from core.session import start_context
                start_context.reset(session_id)
                if config.chat_id:
                    from core.session.history_seed import mark_resume_refused
                    await run_db(mark_resume_refused, config.chat_id)

            # Register session info
            info = RemoteSessionInfo(
                session_id=session_id,
                machine_id=machine_id,
                agent_name=config.agent_name,
                execution_path=execution_path,
                event_queue=queue,
                use_native_permissions=config.use_native_permissions,
                allow_full_fs=bool(
                    config.security_context is not None
                    and cast("SecurityContext", config.security_context).placement.allow_full_fs
                ),
                model=config.model,
                mode=config.permission_mode,
                used_mcps=set(assigned_mcps),
                fallback_reason=getattr(config, "fallback_reason", None),
                resume_handle=config.resume_handle,
                tunnel_port=tunnel_state.payload_port(payload),
                files_synced=spawn is None or own_copy,
                compute=spawn is not None,
                prompt_file=spawn.prompt_file if spawn is not None else "",
                incarnation=str(ack.get("incarnation") or "") if isinstance(ack, dict) else "",
                life=registered[-1],
            )
            # The engine's own per-session state (a translator, a router that
            # consumes the event queue — whatever the engine keeps across turns).
            adapter.init_session(info, config, self._cm)

            # No await between the look and the insert's start.
            _state.refuse_stale(session_id, config.client_type)
            await self._insert_session(info, token_minted_at=config.token_minted_at)
        except BaseException:
            self._undo_start(machine_id, session_id, ack, queue)
            raise

        _record_session_use(session_id, client_type=config.client_type, agent=config.agent_name)
        self._release_left_binding(session_id, config, plan.credential_file_delivered)
        bound = self._bind_subscription(
            session_id, config, execution_path, plan.credential_file_delivered,
            renews=await self._sign_in_renews(config, plan.credential_file_delivered),
            local_file=spawn is not None and not own_copy,
        )
        if bound is not None:
            await asyncio.wrap_future(bound)
        if config.chat_id:
            # The chat stays where its engine record lives: this machine when
            # it keeps its own copy, else not a machine on another host.
            await run_db(remote_store.set_chat_compute_machine, config.chat_id,
                         machine_id if own_copy else "")

        logger.info(
            "Remote session %s started on %s %s (path=%s)",
            session_id[:8], "compute machine" if spawn is not None else "satellite",
            placement.log_id(machine_id), execution_path,
        )

    async def _sync_machine_files(self, session_id: str, config: AgentConfig, machine_id: str,
                                  payload: dict, adapter, assigned_mcps: set[str], *,
                                  own_copy: bool = False) -> tuple[dict, set[str]]:
        """What a paired computer is sent before its session starts: the
        workspace sync and the MCP install behind one install-registry bar. The payload comes back
        without the MCPs that failed to install, with the set it launches.
        A compute machine beside the platform reads its folder itself and
        gets none of this. One on another host (``own_copy``) gets the sync
        with the session's own identity and waits for every install: its
        tool config is the platform's prepared file, which no payload
        trimming reaches."""
        # Initial workspace sync: push platform-side files (workspace,
        # config/, .claude/, .codex/, users/) to the satellite before the
        # CLI starts so the agent on the satellite sees the same workspace
        # the user sees in the dashboard. Best-effort — log and continue
        # on failure (CLI start still proceeds; missing files surface as
        # MCP errors).
        #
        # Per-user satellite isolation: user-paired satellites (pairing_scope
        # != 'admin') must never receive OTHER users' data or agent-scope
        # credentials. Compute the target username once and pass it down;
        # admin-shared machines pass None and see everything. Keyed on the
        # stable pairing_scope, NOT the owner's mutable platform role.
        from storage import database as _db, remote_store as _rs
        target_username: str | None = None
        machine = await run_db(_rs.get_remote_machine, machine_id)
        if own_copy:
            # Any person's session may run on a compute machine: this merge
            # carries this session's person's folder alone and leaves the
            # other people's there to theirs (``shared_by_many``).
            target_username = (getattr(config.security_context, "mount_username", "") or "")
        elif machine and not placement.machine_is_admin_paired(machine):
            # User-paired (or orphaned-owner) machine. Resolve the owner's
            # username so the sync filter scopes data to that one user;
            # coerce to empty string when the user record has been deleted
            # so all users/<u>/* paths get filtered (fail-safe — never
            # silently leak orphaned tokens by falling back to admin
            # behavior).
            owner_sub = machine.get("registered_by", "")
            target_username = (
                await run_db(_db.get_username_by_sub, owner_sub) if owner_sub else None
            ) or ""

        # Per-agent role drives the config/ filter — editor and
        # viewer satellite sessions never receive the agent's prompt /
        # context files on disk. The session's authenticated human
        # (SecurityContext slug; "" for service sessions) rides along as the
        # write-back identity for ADMIN-SHARED machines, where
        # target_username is None by design — the sync's owner-tier config/
        # write-back must key on the person driving the session there,
        # mirroring the live-path file_changed applier.
        target_role = _machine_sync_role(
            machine, config.agent_name,
            getattr(config.security_context, "role", "") or "",
        )
        session_username = getattr(config.security_context, "username", "") or ""

        # Workspace sync + MCP install share ONE install-registry lifecycle,
        # keyed by (machine_id, agent_slug) — NOT chat_id: both are
        # satellite-level operations shared across chats. Registered BEFORE
        # the workspace sync (it used to cover only the MCP install) so the
        # sync's progress events ride the same dashboard bar — the initial
        # sync of a big workspace used to be pure dead air. Any failed MCP
        # install soft-fails and removes that MCP from the session's config
        # so the CLI doesn't try to spawn a broken stdio server. Phone +
        # scheduler paths drive the same lifecycle with no dashboard WS
        # listener; events accumulate in the registry's bounded history and
        # the sweeper drops the entry after 600s ("fire and drop").
        from core.remote import install_registry
        from services.mcp import mcp_sync

        await install_registry.register(
            machine_id, config.agent_name, getattr(config, "user_sub", "") or "",
        )
        heartbeat_stop = asyncio.Event()
        # Defer install_started until there's REAL work (the first plan/progress
        # event). On an already-synced satellite the diff is empty and we emit
        # nothing at all — so the dashboard shows no bar instead of a 100%-flash.
        install_started_flag = {"v": False}

        async def _emit_install_started_once() -> None:
            if install_started_flag["v"]:
                return
            install_started_flag["v"] = True
            await install_registry.emit(machine_id, config.agent_name, {
                "type": wire.INSTALL_STARTED,
                "machine_id": machine_id,
                "agent": config.agent_name,
            })

        async def _install_heartbeat_loop() -> None:
            try:
                while not heartbeat_stop.is_set():
                    try:
                        await asyncio.wait_for(heartbeat_stop.wait(), timeout=15)
                        return
                    except asyncio.TimeoutError:
                        if not install_started_flag["v"]:
                            continue  # no real work yet — don't heartbeat into the void
                        rec = install_registry.get(machine_id, config.agent_name)
                        if rec is None:
                            return
                        if time.monotonic() - rec.last_emit_ts >= 15:
                            await install_registry.emit(
                                machine_id, config.agent_name, {
                                    "type": wire.INSTALL_HEARTBEAT,
                                    "machine_id": machine_id,
                                    "agent": config.agent_name,
                                },
                            )
            except Exception:
                logger.exception("install heartbeat loop crashed")

        hb_task = asyncio.create_task(_install_heartbeat_loop())

        async def _on_plan(ev: dict) -> None:
            await _emit_install_started_once()
            await install_registry.emit(machine_id, config.agent_name, {
                "type": wire.INSTALL_MCP_PLAN,
                "machine_id": machine_id,
                "agent": config.agent_name,
                "mcps_to_install": ev.get("mcps_to_install", []),
                "mcps_to_update": ev.get("mcps_to_update", []),
            })

        async def _on_progress(ev: dict) -> None:
            await _emit_install_started_once()
            # The satellite emits one aggregate phase="verifying" event (no
            # mcp) when it begins the post-install pre-warm boot check. Map
            # it to a distinct install_verifying so the dashboard can show
            # "Checking MCPs…" without polluting per-MCP progress rows.
            if ev.get("phase") == "verifying":
                await install_registry.emit(machine_id, config.agent_name, {
                    "type": wire.INSTALL_VERIFYING,
                    "machine_id": machine_id,
                    "agent": config.agent_name,
                    "message": ev.get("message", "Checking MCPs…"),
                })
                return
            await install_registry.emit(machine_id, config.agent_name, {
                "type": wire.INSTALL_PROGRESS,
                "machine_id": machine_id,
                "agent": config.agent_name,
                "mcp": ev.get("mcp", ""),
                "phase": ev.get("phase", ""),
                "pct": int(ev.get("pct", 0) or 0),
                "message": ev.get("message", ""),
            })

        async def _sync_progress(done: float, total: int) -> None:
            # Live workspace-sync progress in the SAME install bar ("Syncing
            # workspace files…", its own row). Throttling lives in
            # _initial_workspace_sync; the started-once defer keeps an
            # already-synced tree bar-free (no 100% flash). ``done`` counts
            # the share of a push still moving, so a large file moves the
            # row.
            await _emit_install_started_once()
            await install_registry.emit(machine_id, config.agent_name, {
                "type": wire.INSTALL_PROGRESS,
                "machine_id": machine_id,
                "agent": config.agent_name,
                "mcp": "workspace files",
                "phase": "syncing",
                "pct": int(done * 100 / max(total, 1)),
                "message": f"{int(done)}/{total} files",
                # The size of the copy, for the bar's hint.
                "files_total": total,
            })

        try:
            try:
                await self._initial_workspace_sync(
                    machine_id, config.agent_name,
                    target_username=target_username,
                    target_role=target_role,
                    session_username=session_username,
                    session_knowledge_rw=bool(getattr(
                        config.security_context, "knowledge_rw", False)),
                    progress_cb=_sync_progress,
                    shared_by_many=own_copy,
                )
            except Exception as e:  # noqa: BLE001  # workspace sync spans disk, db and satellite: the session starts anyway
                logger.warning(
                    "Initial workspace sync failed for session %s: %s",
                    session_id[:8], e,
                )
            try:
                # The MCPs this session leaves out by its context alone stay
                # wanted: a task start never makes the next chat rebuild them.
                lifted = await mcp_sync.lifted_by_context(config, set(assigned_mcps))
                # A person's chat (and sooner, a phone call) waits a short
                # while for its installs, then starts with the tools that are
                # ready while the rest go on installing; a run nobody watches
                # waits for its plan.
                from core.session import session_kind
                sync_result = await mcp_sync.sync_mcps_for_session(
                    machine_id, session_id, list(assigned_mcps), also_wanted=lifted,
                    plan_cb=_on_plan, progress_cb=_on_progress,
                    early_start_s=None if own_copy else mcp_sync.early_start_for(config.client_type),
                )
                installing = sorted(sync_result.still_installing & set(assigned_mcps))
                not_failed = sync_result.still_installing | sync_result.not_installed
                lifted_failed = (sync_result.excluded_names - not_failed - set(assigned_mcps))
                lifted_cold = set(sync_result.warmup_failed) - set(assigned_mcps)
                if lifted_failed or lifted_cold:
                    logger.info(
                        "sync_mcps: MCP(s) this session does not launch failed on %s: "
                        "install %s, warm-up %s", placement.log_id(machine_id),
                        {n: sync_result.failed.get(n, "install failed") for n in sorted(lifted_failed)},
                        {n: sync_result.warmup_failed[n] for n in sorted(lifted_cold)},
                    )
                excluded = sync_result.excluded_names & set(assigned_mcps)
                if excluded:
                    # Filter out failed MCPs from the config the CLI will read,
                    # and tell the prompt (rendered before the sync) the same.
                    payload = adapter.without_mcps(payload, excluded)
                    payload = adapter.with_unavailable_mcps(
                        payload, mcp_sync.unavailable_reasons(sync_result, assigned_mcps))
                    assigned_mcps -= excluded
                    logger.warning(
                        "sync_mcps excluded %d MCP(s) from session %s: %s",
                        len(excluded),
                        session_id[:8],
                        {
                            n: sync_result.failed.get(n, "install failed")
                            for n in sorted(excluded) if n not in not_failed
                        } | {n: "still installing" for n in sorted(excluded & sync_result.still_installing)}
                        | {n: "not installed yet" for n in sorted(excluded & sync_result.not_installed)},
                    )
                    for failed_name in sorted(excluded):
                        # Memoized skips attempted nothing this session — a
                        # lone failure frame outside a started/done lifecycle
                        # would seed a ghost "installing" bar client-side.
                        # The exclusion itself (config strip) still applies.
                        # One still installing (or left for the next start
                        # beside another plan) has not failed.
                        if failed_name in sync_result.memoized or failed_name in not_failed:
                            continue
                        await install_registry.emit(machine_id, config.agent_name, {
                            "type": wire.MCP_INSTALL_FAILED,
                            "machine_id": machine_id,
                            "agent": config.agent_name,
                            "mcp": failed_name,
                            "error": sync_result.failed.get(failed_name, "install failed"),
                        })
                # A person reads the line; a call's prompt names them alone.
                if installing and config.chat_id and session_kind.attended(config.client_type):
                    sc = config.security_context
                    place = (getattr(getattr(sc, "placement", None), "label", "")
                             or "this machine")
                    await _tell_tools_installing(config.chat_id, place, installing,
                                                 sync_result.watch)
                # A lifted MCP this session does not launch never shows on
                # its card (logged with the lifted install failures above).
                warmup_failures = sorted(n for n in sync_result.warmup_failed if n in assigned_mcps)
                if warmup_failures:
                    logger.warning(
                        "session %s: %d MCP(s) failed the pre-warm boot check "
                        "(installed but didn't answer initialize): %s",
                        session_id[:8], len(warmup_failures),
                        {k: sync_result.warmup_failed[k] for k in warmup_failures},
                    )
                # Only close the lifecycle if we actually opened it (real work).
                # An empty diff emits nothing — no bar, no 100%-flicker. A
                # session that starts with tools still installing names them,
                # so the bar goes without "Install complete".
                if install_started_flag["v"]:
                    await install_registry.emit(machine_id, config.agent_name, {
                        "type": wire.INSTALL_DONE,
                        "machine_id": machine_id,
                        "agent": config.agent_name,
                        "warmup_failures": warmup_failures,
                        "still_installing": sorted(sync_result.still_installing),
                    })
            except Exception as e:  # noqa: BLE001  # mcp sync spans registry, db and satellite: the ui gets install_failed
                # Missing MCP sync shouldn't block session start entirely — the
                # CLI will simply fail to launch those MCPs. Log and surface
                # as install_failed so the UI can show the error.
                logger.warning("mcp_sync_for_session failed: %s", e)
                await _emit_install_started_once()
                await install_registry.emit(machine_id, config.agent_name, {
                    "type": wire.INSTALL_FAILED,
                    "machine_id": machine_id,
                    "agent": config.agent_name,
                    "error": str(e),
                })
        finally:
            heartbeat_stop.set()
            try:
                await asyncio.wait_for(hb_task, timeout=1.0)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                hb_task.cancel()
            await install_registry.unregister(machine_id, config.agent_name)
        return payload, assigned_mcps

    @staticmethod
    async def _send_prepared_files(session_id: str, config: AgentConfig, spawn, payload: dict) -> None:
        """A session on a compute machine on another host: the files the
        platform prepared for it (``compute_files``) ride its start frame,
        as a paired machine's prompt, login file and tool config do; the
        machine writes them under its agent folder before the render. The SSH
        agent's public halves ride the payload, as a paired machine's do."""
        from core.agent_folder import agent_root
        from core.remote import compute_files
        agent_dir = agent_root(config.agent_name)
        try:
            payload["host_files"] = await asyncio.to_thread(
                compute_files.collect, agent_dir, spawn.config_dir, spawn.prompt_file, session_id,
                spawn.sandbox)
            payload["host_folders"] = await asyncio.to_thread(compute_files.folders, agent_dir, spawn.sandbox)
        except compute_files.TooMuchToSend as e:
            raise RuntimeError(f"The session's files are too large to send to the compute machine: {e}") from e
        if payload.get("ssh_agent") is not None:
            from core.remote.remote_start_payload import ssh_agent_payload
            halves = await ssh_agent_payload(config)
            if halves:
                payload["ssh_agent"] = halves

    @staticmethod
    async def _sign_in_renews(config: AgentConfig, credential_file_delivered: bool) -> bool:
        """Whether the sign-in file a start delivered is one the platform
        renews, read off the loop (``token_fanout.renews``)."""
        if not (credential_file_delivered and config.subscription_id):
            return False
        from services.engines import token_fanout
        return await run_db(token_fanout.renews, config.subscription_id)

    @staticmethod
    def _bind_subscription(
        session_id: str, config: AgentConfig, execution_path: str,
        credential_file_delivered: bool, *, renews: bool, local_file: bool = False,
    ) -> "Future | None":
        """Bind the acquired subscription + register the session's satellite
        credential file for rotation fan-out. Mirrors the local layers' bind at
        the end of ``start_session`` — without it a remote session leaked its
        pool seat (acquire incremented ``active_sessions``; release found no
        binding to decrement) and was invisible to the turn-start guard and
        the freshness fan-out. ``credential_file_delivered`` is the payload
        builder's word (``RemoteStartPlan``) that the engine wrote its login
        into the start payload — the file the satellite now holds. A compute
    session's file (``local_file``) is the platform's own, in the engine's
    host config dir, rewritten as a local session's is."""
        if not config.subscription_id:
            return None
        from services.engines.subscription_pool import bind_session, scope_key_for
        # The binding writer's future: the start awaits it so the row is
        # durable before the session runs.
        bound = bind_session(
            session_id, config.subscription_id,
            layer=execution_path, user_sub=config.subscription_user_sub,
            scope_key=scope_key_for(config.execution_target or placement.LOCAL,
                                    config.sandbox_host_claude_dir, config.session_home),
            model=config.model or "",
        )
        # The engine's credential-file declaration says where the file lives
        # on the satellite — the scope root the payload builder used + the
        # declared dirname, the same tree the satellite clamps the file to;
        # the builder said whether this session has one to rewrite.
        if not (credential_file_delivered and renews):
            return bound  # credentials in its environment, or a key's file: nothing renews them
        from core.session.session_manager import capabilities_for_path
        spec = capabilities_for_path(execution_path).auth.credential_file
        if spec is None:
            return bound
        from core import layout
        from core.sandbox import session_home
        from services.engines import token_fanout
        if local_file:
            token_fanout.register_session_target(
                session_id,
                token_fanout.CredentialFileTarget(
                    layer=execution_path, host_dir=config.session_home or config.sandbox_host_claude_dir,
                ),
            )
            return bound
        mount_username = (
            getattr(config.security_context, "mount_username", "")
            if config.security_context else ""
        )
        # A session in a home of its own reads the sign-in file there, and
        # the machine accepts a write to that one folder (``own/<id>``).
        own = f"/{session_home.relative(session_id)}" if config.session_home else ""
        token_fanout.register_session_target(
            session_id,
            token_fanout.CredentialFileTarget(
                layer=execution_path,
                machine_id=machine_of_config(config),
                agent_name=config.agent_name,
                dir_relative=f"{layout.scope_root(mount_username)}/{spec.dirname}{own}",
            ),
        )
        return bound

    def idle_count_on_machine(self, machine_id: str) -> int:
        """How many sessions this proxy holds idle on the machine past the
        eviction floor's shortest bound (never a turn in flight)."""
        import config as app_config
        now = time.monotonic()
        return sum(1 for i in list(self._sessions.values())
                   if i.machine_id == machine_id and i.alive and not i.turn_active
                   and now - i.last_activity >= app_config.SESSION_EVICT_FLOOR_S)

    async def _evict_idle_on_machine(self, machine_id: str, *, short=None, on_close=None) -> int:
        """Capacity twin of the local ``_admit_with_eviction``: a satellite at
        its session ceiling closes its most-idle idle sessions (this proxy's
        view; never a turn in flight) until the cached count shows headroom
        or nothing evictable remains. ``short`` replaces the count as the
        condition (admission's memory test for a paired machine) and
        ``on_close`` runs after each close (its credit until the next report). Same floor as local —
        ``min(SESSION_EVICT_FLOOR_S, idle_timeout)`` — so a *just*-parked
        session isn't sacrificed. A terminal goes only after every headless
        session, when nobody has it open and only its background report keeps
        it (``interactive_session.held_on_machine``); any other may be one
        someone is looking at. Best-effort: the satellite's hard capacity
        check remains the authoritative backstop."""
        import config as app_config
        idle_timeout = await _state.cached_idle_timeout()
        floor_age = min(app_config.SESSION_EVICT_FLOOR_S, idle_timeout)
        evicted = 0
        if short is None:
            def short() -> bool:
                return self._cm.machine_at_capacity(machine_id)
        while short():
            now = time.monotonic()
            candidates = [
                (now - i.last_activity, sid)
                for sid, i in list(self._sessions.items())
                if i.machine_id == machine_id and i.alive
                and not i.turn_active
                and (now - i.last_activity) >= floor_age
            ]
            if not candidates:
                from core.session import interactive_session
                held = interactive_session.held_on_machine(machine_id, idle_timeout)
                if held is None:
                    break
                logger.info(
                    "Remote eviction: closing terminal %s on %s (idle %.0fs, only its "
                    "background report keeps it) to make room for a new spawn",
                    held.session_id[:8], placement.log_id(machine_id), held.idle_seconds,
                )
                # A terminal's close does not debit the cached count. Debited
                # before the close's awaits: a spawn asking meanwhile sees the
                # room and ends no second terminal's work.
                self._cm.debit_reported_session(machine_id)
                await held.close(reason="evicted_for_capacity")
                evicted += 1
                if on_close is not None:
                    on_close()
                continue
            idle_s, victim = max(candidates)
            logger.info(
                "Remote eviction: closing idle session %s on %s (idle %.0fs) "
                "to make room for a new spawn", victim[:8], placement.log_id(machine_id),
                idle_s,
            )
            # close_session debits the cached heartbeat count, so the loop
            # condition observes the reclaimed headroom immediately.
            await self.close_session(victim)
            evicted += 1
            if on_close is not None:
                on_close()
        return evicted

    async def _start_interactive_remote(
        self,
        session_id: str,
        config: AgentConfig,
        execution_path: str,
        payload: dict,
        machine_id: str,
        *,
        first_prompt_via_argv: bool,
        credential_file_delivered: bool,
        local_file: bool = False,
        life: object | None = None,
    ) -> None:
        """Remote interactive spawn: register an InteractiveSession whose
        PTY runs on the satellite (``pty_open``), reusing the already-built
        ``payload`` + the workspace/MCP sync from ``start_session``. The proxy
        keeps all interactive intelligence; the satellite is a dumb PTY pipe.
        No -p pump, no ``RemoteSessionInfo`` / event queue.
        ``first_prompt_via_argv`` is the engine's
        ``runtime.interactive_first_prompt_via_argv`` and
        ``credential_file_delivered`` the payload plan's word (both resolved
        by the caller).
        """
        from core.session import interactive_session
        # The permission mode + security context were registered by
        # start_session before the payload build, so the PreToolUse hook
        # resolves the moment the CLI launches (as the -p path and the local
        # CLI layer).
        _record_session_use(
            session_id, client_type=config.client_type, agent=config.agent_name,
        )
        ctx = config.security_context
        # Codex fresh delivers the first prompt via the launch argv (the satellite
        # appends it; the TUI auto-runs it after MCP warm), so there is NO cold
        # prompt to gate — start the session READY so the viewer's xterm bytes pass
        # straight through instead of being buffered + flushed late into the
        # composer (the remote "cursor bouncing" bug). Claude (+ Codex resume)
        # keep the readiness gate (their first prompt rides a PTY flush).
        prompt_in_argv = (
            first_prompt_via_argv
            and bool((getattr(config, "interactive_first_prompt", "") or "").strip())
        )
        await interactive_session.register_remote(
            session_id=session_id,
            chat_id=config.chat_id,
            agent_name=config.agent_name,
            machine_id=machine_id,
            execution_path=execution_path,
            config_payload=payload,
            user_sub=getattr(config, "user_sub", "") or "",
            role=(getattr(ctx, "role", "") or ""),
            username=(getattr(ctx, "username", "") or ""),
            prompt_in_argv=prompt_in_argv,
            tui_theme=getattr(config, "interactive_theme", "") or "dark",
            life=life, permission_mode=config.permission_mode, token_minted_at=config.token_minted_at,
            client_type=config.client_type,
            payer=getattr(config, "subscription_user_sub", "") or "",
        )
        # Subscription binding + fan-out target (InteractiveSession.close()
        # releases the seat, mirroring the local interactive branches).
        bound = self._bind_subscription(
            session_id, config, execution_path, credential_file_delivered,
            renews=await self._sign_in_renews(config, credential_file_delivered),
            local_file=local_file,
        )
        if bound is not None:
            await asyncio.wrap_future(bound)
        logger.info(
            "Remote INTERACTIVE session %s started on satellite %s (path=%s)",
            session_id[:8], placement.log_id(machine_id), execution_path,
        )

