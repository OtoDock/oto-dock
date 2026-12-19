"""The session hub's per-session state: ``core.session.session_state`` and the pieces it re-exports from.

A piece reads its own binding of a name, and other modules read the name through ``session_state``.
So a test that swaps one of these names sets the same object on every module that reads it, as it
once set it on the one module.
"""

from contextlib import ExitStack, contextmanager
from unittest.mock import patch

from core.session import session_state
from core.session.state import engine_dirs, hook_state, liveness, pump_bridge, subagents

READERS = {
    "_live_words": (session_state, hook_state),
    "_meeting_session_info": (session_state, hook_state),
    "_session_permission_requests": (session_state, hook_state),
    "_session_token_floor": (session_state, liveness),
    "_subagent_registries": (session_state, pump_bridge, subagents),
    "broadcast_chat_frame": (session_state, pump_bridge),
    "get_subagent_registry": (session_state, pump_bridge),
    "push_pump_event": (session_state, pump_bridge),
    "session_is_held": (session_state, liveness),
    "time": (session_state, engine_dirs, hook_state, liveness, subagents),
}


def set_state(monkeypatch, name: str, value):
    """``name`` set to ``value`` on every module that reads it, undone at the test's end."""
    for module in READERS[name]:
        monkeypatch.setattr(module, name, value)
    return value


@contextmanager
def patched_state(name: str, value):
    """``name`` set to ``value`` on every module that reads it while the block runs."""
    with ExitStack() as stack:
        for module in READERS[name]:
            stack.enter_context(patch.object(module, name, value))
        yield value
