"""Everything the platform keeps by a session's id, planted and read back.

A close clears by id, so whose entry it clears is told by a mark: ``plant``
puts one entry of each kind under the id, and ``left`` says whose is there.
A kind that lives behind a function (the seat, the slot, a session's files)
is stood in for at that function, with what it was asked in ``steps``::

    kept = Kept(monkeypatch)
    kept.plant("sid-1", "old")
    await layer.close_session("sid-1")
    assert kept.whose("sid-1", "seat") == ""

Two parts, as a close divides them: what the process gathered while it ran,
and what its start registered.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

from core import concurrency
from core.session import interactive_session, key_rows, session_closing, session_state
from core.session.state import engine_dirs, hook_state, pump_bridge, subagents

GATHERED = ("card", "allows", "pre-plan mode", "review marks", "emitter", "hook marks", "sub-agents", "built for",
            "meeting", "session events", "key mark")
STARTED = ("context", "mode", "floor", "start arguments", "open start", "reloaded state", "live word", "accounts",
           "secrets", "engine folders")
#: What its process left on disk for it alone, gathered too.
PULLED = ("host cache", "outputs")
#: A start's, given back by whoever closes.
HELD = ("seat", "slot")
#: A start's files.
FILES = ("prompt file", "home")
#: A terminal's own.
TERMINAL = ("engine text", "listed tools", "cursor")
STATE = (*GATHERED, *STARTED)
EVERY = (*STATE, *PULLED, *HELD, *FILES, *TERMINAL)


def _tables(kind: str) -> list:
    s = session_state
    return {
        "card": [hook_state._session_permission_requests], "allows": [s._session_tool_allows],
        "pre-plan mode": [s._pre_plan_modes], "emitter": [s._permission_emitters],
        "hook marks": [s._session_hook_activity, s._session_terminal_ask, s._session_judged_calls],
        "sub-agents": [subagents._subagent_registries], "built for": [s._built_for],
        "meeting": [s._meeting_session_info], "context": [s._session_security, s._session_security_ts],
        "reloaded state": [s._reloaded_state], "mode": [s._session_modes], "floor": [s._session_token_floor], "start arguments": [s._session_start_args],
        "live word": [s._live_words], "accounts": [s._builds],
        "engine folders": [engine_dirs._session_claude_dirs],
    }.get(kind, [])


class Kept:
    def __init__(self, monkeypatch):
        from core.credentials import mcp_broker
        from core.layers.cli import spawn
        from core.layers.codex import session_text
        from core.remote import remote_file_flow
        from core.sandbox import session_config_dir
        from core.session import session_events, start_context
        from services.containers import door
        from services.engines import subscription_pool
        from services.mcp import mcp_output_relocation, tool_listing
        self.mp = monkeypatch
        self.steps: list[str] = []
        self.ended: list[str] = []      # whose sessions with the Docker tools ended
        self._kept: dict[str, dict[str, str]] = {}    # the stood-in kinds
        self._marks: dict[tuple[str, str], str] = {}  # whose entry was planted last
        self.written: asyncio.Event | None = None     # the index's write waits for it
        self.at_write = lambda: None
        self._on(subscription_pool, "release_subscription", "seat")
        self._on(concurrency, "release_chat_slot", "slot")
        self._on(session_events, "cleanup_session", "session events")
        self._on(mcp_broker, "purge_session", "secrets")
        self._on(start_context, "ended", "open start")
        self._on(key_rows, "forget_session", "key mark")
        self._on(remote_file_flow, "cleanup_session", "host cache")
        self._on(mcp_output_relocation, "cleanup_session", "outputs")
        self._on(session_text, "forget", "engine text")
        self._on(tool_listing, "drop_listed", "listed tools")
        monkeypatch.setattr(session_config_dir, "close_session_home", self._close_home)
        monkeypatch.setattr(spawn, "remove_prompt_file", lambda path: self._drop("prompt file", Path(path).name))
        monkeypatch.setattr(door, "end_session", self.ended.append)
        monkeypatch.setattr(session_state, "_save_session_security", lambda: None)
        monkeypatch.setattr(pump_bridge, "broadcast_chat_frame", lambda *a, **k: None)

        async def _written():
            self.steps.append("removal on disk")
            self.at_write()
            if self.written is not None:
                await self.written.wait()
        monkeypatch.setattr(session_state, "security_index_written", _written)

    def _on(self, module, name: str, kind: str) -> None:
        self.mp.setattr(module, name, lambda sid, *a, **k: self._drop(kind, sid))

    def _close_home(self, sid: str, record=None) -> None:
        if session_closing.free(sid, record):
            self._drop("home", sid)

    def _drop(self, kind: str, sid: str) -> None:
        self.steps.append(kind)
        self._kept.get(kind, {}).pop(sid, None)

    def plant(self, sid: str, mark: str, *kinds: str) -> None:
        """One entry of each kind under ``sid``, all of them by default."""
        for kind in kinds or EVERY:
            self._marks[kind, sid] = mark
            if kind == "card":
                hook_state.open_permission_wait(f"{sid}:{mark}", sid)
            elif kind == "review marks":
                session_state._review_paused.add(sid)
                session_state._review_reentries[sid] = 1
            elif tables := _tables(kind):
                for table in tables:
                    table[sid] = self._entry(kind, mark)
            else:
                self._kept.setdefault(kind, {})[sid] = mark

    @staticmethod
    def _entry(kind: str, mark: str):
        if kind == "accounts":
            # The builds as the registration leaves them: the one the session
            # stands on, here a build that read no row.
            return session_state._Builds(running=session_state._Build("a", ()))
        if kind == "context":
            return SimpleNamespace(mark=mark, agent="a", username="u",
                                   placement=SimpleNamespace(is_remote=True))
        if kind == "sub-agents":
            return subagents.SubagentRegistry()
        return {"allows": {"tool"}, "emitter": None, "hook marks": 1.0, "floor": 1, "start arguments": {},
                "meeting": {}, "reloaded state": ("ask", 1)}.get(kind, mark)

    def whose(self, sid: str, kind: str) -> str:
        """Whose entry of ``kind`` is under ``sid`` now, "" for none."""
        if kind == "card":
            live = [r for r in hook_state._session_permission_requests.get(sid, ())
                    if not hook_state._permission_events[r].is_set()]
            return " ".join(sorted(r.split(":")[1] for r in live))
        if kind == "review marks":
            present = sid in session_state._review_paused and sid in session_state._review_reentries
        elif tables := _tables(kind):
            present = all(sid in table for table in tables)
        else:
            present = sid in self._kept.get(kind, {})
        return self._marks.get((kind, sid), "?") if present else ""

    def left(self, sid: str, mark: str) -> set[str]:
        """The kinds under ``sid`` that are ``mark``'s now."""
        return {k for k in EVERY if mark in self.whose(sid, k).split()}

    def gone(self, sid: str, mark: str, *kinds: str) -> bool:
        return not any(mark in self.whose(sid, k).split() for k in kinds)

    def drop_all(self, *sids: str) -> None:
        for sid in sids:
            session_state.cleanup_session_permission_state(sid)
            session_state.clear_starting(sid)
            interactive_session._sessions.pop(sid, None)
            for rid in [r for r in hook_state._permission_events if r.startswith(f"{sid}:")]:
                hook_state._permission_events.pop(rid)
                hook_state._permission_decisions.pop(rid, None)


class FakeTailer:
    """A terminal's tailer over no transcript. ``held`` (a threading event the
    test sets) keeps a close at its last read."""

    def __init__(self, kept: Kept):
        self.kept, self.held, self.reading, self.loop = kept, None, None, asyncio.get_running_loop()

    def seek_past_existing(self, *_a):
        return None

    def resolve_and_tail(self, _sid, _chat_id):
        self.kept.steps.append("last rows")
        if self.reading is not None:
            self.loop.call_soon_threadsafe(self.reading.set)
        if self.held is not None:
            assert self.held.wait(20)
        return {"persisted": 0}

    def forget(self, sid):
        self.kept._drop("cursor", sid)
