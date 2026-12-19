"""The listen hook: whether a tool may hand the session's model a clip of a
file as sound now (``POST /v1/hooks/listen``). A tool that hands a model
sound asks it before each clip and sends nothing on any answer but a yes.

Body ``{session_id, path, seconds}``: ``path`` the agents-relative name
resolve-path answered, ``seconds`` the clip's length. The same binding and
auth as resolve-path (``verify_session_match_async``, a Docker tool's
callback token included). A call with no credential the hook takes is
refused 401 before its body is read; past that, always HTTP 200, in one of
two shapes:
``{"hear": true, "seconds_left": N, "forward": "..."}`` or ``{"hear": false,
"sentence": "..."}``, the sentence for the agent to read. A body it cannot
read is a no with its sentence, as is every refusal and an error inside.

Yes only when all of these hold, each asked of its owner, and no engine is
named here:

- the session runs headless, not in a terminal;
- its engine hands a tool's audio block to the model as sound
  (``BehaviourProfile.tool_sound_forward``, whose line is the ``forward``);
- the session may send sound now (``ExecutionLayer.sound_refusal``, the
  verdict the send of a person's recording asks too: the current model, no
  local model server, the account read at this call);
- the file is one the session may read, never under an engine's own folder,
  a regular file (``paths.heard_file``);
- the conversation holds at most ``sound_count.LIMIT_S`` seconds of sound
  with the clip, by both roads, checked and counted in one step
  (``sound_count.charge``); ``seconds_left`` is what remains after it.
"""

import asyncio
import logging
import math

from fastapi import APIRouter, Header, HTTPException, Request

from api.sessions.sessions import verify_api_key_async, verify_session_match_async
from auth import check_call
from core.execution_layer import SOUND_ACCOUNT, SOUND_ENDPOINT, SOUND_MODEL
from core.session import sound_count
from core.session.session_state import get_session_security

logger = logging.getLogger("otodock")
router = APIRouter()

#: The longest clip one call may ask for, in seconds.
CLIP_MAX_S = 60.0

UNREADABLE = "The request needs session_id and path as text and seconds as a number."
SECONDS = "A clip lasts more than 0 seconds and at most 60 seconds."
NO_SESSION = "The server knows no live session by that session_id."
TERMINAL = "A tool's sound goes to the model only in a chat that runs without a terminal."
ENGINE = "This chat's engine does not pass a tool's sound on to its model as sound."
MODEL = "This chat's model takes in no sound."
ENDPOINT = "This chat runs on a local model server, which takes in no sound."
ACCOUNT = ("Sound goes only on an account signed in to the vendor's plan. "
           "This chat runs on another, such as an API key.")
UNREAD = "This session may not read that file."
ENGINE_FOLDER = "That file lies in an engine's own folder, which holds conversations and sign-ins."
NO_FILE = "That path names no regular file: it is a folder, or nothing is there."
FULL = ("With this clip the conversation would hold more than 900 seconds of sound. "
        "A compaction or a new chat clears the count.")
FAILED = "The server could not judge this clip. Try again in a moment."

_VERDICTS = {SOUND_MODEL: MODEL, SOUND_ENDPOINT: ENDPOINT, SOUND_ACCOUNT: ACCOUNT}


def _no(sentence: str) -> dict:
    return {"hear": False, "sentence": sentence}


def _clip_length(seconds: object) -> float | None:
    """The clip's length as a number above 0 and at most ``CLIP_MAX_S``,
    else None: a text, a truth value, an endless number, and a whole number
    too large for a float alike."""
    if isinstance(seconds, bool) or not isinstance(seconds, (int, float)):
        return None
    try:
        length = float(seconds)
    except OverflowError:
        return None
    return length if math.isfinite(length) and 0 < length <= CLIP_MAX_S else None


@router.post("/v1/hooks/listen")
async def hook_listen(request: Request, authorization: str | None = Header(None)) -> dict:
    """The hook's door: a credential it takes, else 401 before the body is
    read; then the body as JSON, else a no."""
    await verify_api_key_async(authorization, accept_callback=True)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001  # not JSON, not text, a body cut short: all one answer
        return _no(UNREADABLE)
    return await answer(body, authorization)


async def answer(body: object, authorization: str | None) -> dict:
    """The answer to one ask, whatever the body holds."""
    try:
        return await _answer(body, authorization)
    except Exception:
        logger.exception("listen: an ask was not judged")
        return _no(FAILED)


async def _answer(body: object, authorization: str | None) -> dict:
    from api.hooks import paths
    from core.session import interactive_session
    from core.session.session_manager import (
        engine_layer_for_session,
        find_layer_for_session,
    )
    if not isinstance(body, dict):
        return _no(UNREADABLE)
    sid, path = body.get("session_id"), body.get("path")
    if not (isinstance(sid, str) and sid and isinstance(path, str) and path and "\x00" not in path
            and len(path) <= check_call.PATH_FIELD_MAX_CHARS):
        return _no(UNREADABLE)
    seconds = _clip_length(body.get("seconds"))
    if seconds is None:
        return _no(SECONDS)
    try:
        await verify_session_match_async(authorization, sid, accept_callback=True)
    except HTTPException:
        return _no(NO_SESSION)
    ctx = get_session_security(sid)
    if ctx is None:
        return _no(NO_SESSION)
    if interactive_session.get(sid) is not None:
        return _no(TERMINAL)
    holder, engine = find_layer_for_session(sid), engine_layer_for_session(sid)
    if holder is None or engine is None:
        return _no(NO_SESSION)
    forward = engine.capabilities.behaviour.tool_sound_forward
    if not forward:
        return _no(ENGINE)
    refusal = await holder.sound_refusal(sid)
    if refusal:
        return _no(_VERDICTS.get(refusal, ENGINE))
    _file, why = await asyncio.to_thread(paths.heard_file, sid, ctx, path)
    if why:
        return _no({paths.PLACE_ENGINE: ENGINE_FOLDER, paths.PLACE_NO_FILE: NO_FILE}.get(why, UNREAD))
    left = sound_count.charge(sid, seconds)
    if left is None:
        return _no(FULL)
    logger.info("listen: session %s may hand on %.1f s of sound, %.1f s left", sid[:8], seconds, left)
    return {"hear": True, "seconds_left": left, "forward": forward}
