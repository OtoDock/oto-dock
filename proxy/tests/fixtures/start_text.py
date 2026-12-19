"""What a model reads at a session's start: its text and the start's riding
part (``core/session/start_context.py``), for the tests that read the data
the text no longer carries (memory, notes, the Notebook's entries, the tree)."""

import config as app_config
from core.session import start_context

SESSION = "start-text-session"


def whole_block(session_id: str) -> str:
    """The start's whole riding part for ``session_id``, rendered from the
    arguments its build recorded, as one block after a rule."""
    sections = start_context._sections_sync(session_id, start_context._chat_of(session_id))
    return f"\n\n---\n\n{start_context._block(sections)}" if sections else ""


def prompt_at_start(slug: str, **kwargs) -> str:
    """The text ``build_agent_prompt`` gives, followed by the whole riding
    part rendered from the arguments it recorded."""
    text = app_config.build_agent_prompt(slug, session_id=SESSION, **kwargs) or ""
    return text + whole_block(SESSION) if text else ""
