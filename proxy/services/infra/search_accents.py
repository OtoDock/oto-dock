"""The admins are told once when chat search cannot ignore accents because
the database user may not add the ``unaccent`` extension (a managed Postgres),
so the start went on with search as before (``storage.chat.schema``). The
notice says what a database administrator runs; the first start after it
finishes the job on its own. A start that finds the extension clears the
mark, so an install that loses the extension later (a restore)
is told again."""

from __future__ import annotations

import asyncio

from storage import database as task_store
from storage.chat import schema as chat_schema
from storage.pg import get_conn

#: The platform setting that says the admins were told.
FLAG = "chat_search_accents_told"
NOTICE_TITLE = "Search does not ignore accents yet"
NOTICE_BODY = (
    "OtoDock's database user may not add the unaccent extension. So a search for \"cafe\" does not "
    f"find \"Café\". A database administrator runs {chat_schema.UNACCENT_LINE} in OtoDock's database, "
    "then restarts OtoDock. The next start rebuilds the search index. On a large install this takes some "
    "minutes. Until then, search works as before.")


def _unaccent_installed() -> bool:
    # The extension, not the mapping: after a rebuild that failed for another
    # reason the extension is there, and the error is in the log.
    with get_conn() as conn:
        return chat_schema.unaccent_installed(conn)


async def tell_admins() -> str | None:
    """At a start (``startup_jobs._boot_continue``): every admin is told, once,
    when the extension is missing. None when it is there, or once told."""
    told = await asyncio.to_thread(task_store.get_platform_setting, FLAG)
    if await asyncio.to_thread(_unaccent_installed):
        if told:
            await asyncio.to_thread(task_store.set_platform_setting, FLAG, "")
        return None
    if told:
        return None
    from services.notifications import notification_manager
    await notification_manager.fire_notification(
        title=NOTICE_TITLE, body=NOTICE_BODY, severity="warning", scope="admin",
        source="platform", source_id="chat-search/accents",
    )
    await asyncio.to_thread(task_store.set_platform_setting, FLAG, "1")
    return "the admins told that search does not ignore accents"
