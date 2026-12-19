"""The chat store's modules: ``storage.chat.db_chats`` and the pieces it re-exports from.

Each piece reads ``get_conn`` from its own module, so a test that swaps the connection factory
swaps it on every module of the store, as it once swapped it on the one module.
"""

from storage.chat import (
    db_chat_inputs,
    db_chat_lists,
    db_chat_plans,
    db_chat_retention,
    db_chat_wakes,
    db_chats,
    db_media_tokens,
)

CHAT_STORE = (db_chats, db_chat_lists, db_chat_wakes, db_chat_inputs, db_chat_retention, db_media_tokens,
              db_chat_plans)


def set_get_conn(monkeypatch, get_conn) -> None:
    """``get_conn`` for every module of the chat store, undone at the test's end."""
    for module in CHAT_STORE:
        monkeypatch.setattr(module, "get_conn", get_conn)
