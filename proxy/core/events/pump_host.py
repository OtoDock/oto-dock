"""What the stream pump's event handlers and its ``pump_*`` mixins read off ``self``.

``ChatStreamPump`` (``stream_pump.py``) takes its per-event handlers from
``PumpEventHandlers`` (``pump_event_handlers.py``), which reads the pump's
state and calls its helpers through ``self``. A type checker sees the mixin
alone, so the mixin names this Protocol as its base for the type checker
only (``if TYPE_CHECKING``); at run time the base is ``object``, so nothing
about the class changes.

A new attribute the pump sets, or a pump helper a handler calls, is declared
here.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from core.events.common_events import TurnInput
    from core.events.input_queue import QueuedInput
    from core.events.pump_viewers import _ViewerQueue
    from core.events.replay_overlap import ReplayOverlap
    from core.events.turn_ending import TurnEnding


class PumpHost(Protocol):
    _active_tools: dict[str, dict[Any, Any]]
    _answered_calls: set[str]
    _binding_read: Any
    _presses_unread: list[dict]
    _checkpoint_fut: asyncio.Future | None
    _checkpoint_trims: set[int]
    _cost_saved: Any
    _cut_calls: list[str]
    _db_msg_cutoff_id: int | None
    _done: Any
    _ended: Any
    _last_save_at: float | None
    _leftover_messages: list[TurnInput]
    _live_twins: dict[int, tuple[dict[Any, Any], dict[Any, Any]]]
    _llm_cost_delta: float
    _mcp_cost_by_key: dict[tuple[str, str, str, str], float]
    _meeting_cost_by_account: dict[tuple[str, str | None], float]
    _open_calls: dict[str, str]
    _pending_previews: dict[str, dict]
    _preview_rows: dict[str, tuple[Any, dict]]
    _pending_text: list[str]
    _permission_buffer: list[dict]
    _pinged: dict[str, str]
    _recovery_eligible: bool | None
    _retried: dict[str, float]
    _return_upto: int | None
    _search_owed: Any
    _spawns_done: set[str]
    _steer_saved_ranges: list[tuple[int, int]]
    _steers_lost: list[QueuedInput]
    _steers_unread: list[QueuedInput]
    _stored_binding: dict | None
    _task: asyncio.Task | None
    _todo_ref: Any
    _tool_seen: int
    _total_cost_delta: float
    _turn_blocks: list[dict[Any, Any]]
    _turn_token: Any
    _wf_last_forward: dict[str, float]
    _ws_queues: list[_ViewerQueue]
    accepts_in_flight: Any
    artifact_leftover: list[dict]
    artifact_queue: list[dict]
    chat_id: str
    cut_by_platform: Any
    driver_tells_parked: Any
    event_queue: Any
    fee_person: str
    identity: str
    last_ending: TurnEnding | None
    message_queue: list[TurnInput]
    perm_queue: Any
    press_steers: int
    replay_overlap: ReplayOverlap | None
    run_id: Any
    scope: Any
    session_id: str
    stopped: bool
    source_type: Any
    system_queue: list[str]
    sending: Any
    typed_by: str
    _prompt_turn: Any
    _prompt_answered: bool
    limit_continues: bool
    wake_person: str

    async def _clear_orphan_thinking(self, live: dict | None): ...
    def _deliver(self, item: dict) -> None: ...
    def _flush_deltas(self) -> None: ...
    def _end_open_steps(self) -> None: ...
    def _engine_turn_ended(self, *, noted: bool = False) -> None: ...
    async def _cost_billed_for(self, session_id: str) -> bool: ...
    async def _flush_pending_previews(self): ...
    def _flush_pending_text(self): ...
    async def _forward(self, item: dict): ...
    async def _forward_delta(self, event_type: str, payload: dict): ...
    async def _forward_event(self, event_type: str, payload: dict): ...
    def _live_append_text(self, live: dict, text: str, note: bool | None = None): ...
    async def _queue_or_show_permission(self, perm_data: dict): ...
    def _rewrite_row(self, ref: Any, block: dict) -> None: ...
    def _save_turn_blocks(self, *, note_range: bool = False, early: bool = False,
                          upto: int | None = None,
                          engine_done: bool = False) -> asyncio.Future | None: ...
    @classmethod
    def _skips_tool_persist(cls, name: str) -> bool: ...
    def _stamp_speaker(self, block: dict) -> dict: ...
    def _submit_chat_update(self, label: str, **fields) -> None: ...
