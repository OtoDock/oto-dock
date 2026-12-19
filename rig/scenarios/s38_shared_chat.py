"""In a chat several people use, the agent works for one person at a time: the
others see who it works for, cannot send or stop it, a manager of the agent can
stop it, and then anyone may write again."""
from __future__ import annotations

import time

from lib.chat import ChatSession, TurnFailed, script
from lib.scenario import CheckFailed, check, scenario
from run import ENGINES

CLAUDE, CLAUDE_MODEL = ENGINES["claude"]
# The agent's mode for the row's window: every chat is the agent's, its people share them.
SHARED_ONLY = {"collaborative": False, "default_scope": "agent"}
# The creator's long step. Every step before the admin's Stop must land while it runs,
# and on a rig under its disk cap one socket's step can take tens of seconds.
LONG_STEP_S = 90
# A turn's end lets the member write: how long the row waits for the chat to say so.
FREE_WAIT_S = 30
# The product's words (``proxy/core/session/turn_holder.py``), each a literal there.
WORKING = "is working in this chat."
WAIT = "Please wait until"
FINISHED = "the agent has finished"
STOP = "or a manager of this agent can stop"


def send_refused(name: str) -> str:
    """What everyone but the turn's person reads when they send."""
    return f"{name} {WORKING} {WAIT} {FINISHED}."


def stop_refused(name: str) -> str:
    """What a person who is neither the turn's nor a manager reads at their Stop."""
    return f"{name} {WORKING} Only {name} {STOP} the agent."


def _roles(owner, subs) -> dict[str, dict[str, str]]:
    """Each person's agents and roles, as the admin's users page reads them."""
    users = {u["sub"]: u for u in owner.ok("GET", "/v1/admin/users")["users"]}
    return {sub: dict(users[sub].get("agent_roles") or {}) for sub in subs}


def _set_roles(owner, sub: str, roles: dict[str, str]) -> None:
    owner.ok("PUT", f"/v1/admin/users/{sub}/agents", {"agents": sorted(roles), "agent_roles": roles})


def _lent(owner, subs) -> dict[str, bool]:
    """Whether each person may run on the install's own engine, as the admin's users
    page reads it. A new account may not."""
    users = {u["sub"]: u for u in owner.ok("GET", "/v1/admin/users")["users"]}
    return {sub: bool(users[sub].get("allow_platform_auth")) for sub in subs}


def _lend(owner, sub: str, allowed: bool) -> None:
    owner.ok("PUT", f"/v1/admin/users/{sub}/platform-auth", {"allowed": allowed})


def _member_writes(ctx, cid: str, text: str) -> list[dict]:
    """The member's message after the turn ended, as the chat page sends it, and the
    rows after its answer. A refusal while the ended turn lets go is tried again."""
    member = ctx.person("member")
    deadline = time.monotonic() + FREE_WAIT_S
    while True:
        try:
            chat = member.chat(ctx.agent, engine=CLAUDE, model=CLAUDE_MODEL, text=text, chat_id=cid)
            break
        except TurnFailed as failed:
            if WORKING not in str(failed.frame.get("message") or "") or time.monotonic() >= deadline:
                raise CheckFailed(f"the member's message after the Stop: {failed.frame}") from None
            time.sleep(2)
    try:
        chat.wait_done(timeout=180)
        return chat.rows()
    finally:
        chat.close()


@scenario("shared-chat-one-turn", needs=("sign-in", "turn-claude"),
          about="In a chat several people use, the agent works for one person at a time.")
def shared_chat_one_turn(ctx, broken: bool = False):
    """In a chat several people use, the agent works for one person at a time. On a
    Shared only agent whose creator and member are editors, while the creator's turn
    runs the member sees it is the creator's, their message is refused and saves no
    row, their Stop is refused, the admin's Stop ends the turn, and then the member's
    message is theirs. Broken: the member manages the agent, so their Stop is not
    refused."""
    owner = ctx.owner
    creator_sub, member_sub = ctx.state["creator_sub"], ctx.state["member_sub"]
    info = owner.ok("GET", f"/v1/agents/{ctx.agent}/info")
    mode = {"collaborative": bool(info.get("collaborative")), "default_scope": info.get("default_scope") or "user"}
    before = _roles(owner, (creator_sub, member_sub))
    lent = _lent(owner, (creator_sub, member_sub))
    sockets: list[ChatSession] = []
    try:
        # A person's turn in a shared chat runs on their own engine, or on the install's
        # when an admin lets them: neither has one of their own here.
        for sub in lent:
            _lend(owner, sub, True)
        # The roles first: a switch to Shared only refuses anyone below editor.
        for sub in (creator_sub, member_sub):
            role = "manager" if broken and sub == member_sub else "editor"
            _set_roles(owner, sub, {**before[sub], ctx.agent: role})
        status, body = owner.call("PATCH", f"/v1/agents/{ctx.agent}", SHARED_ONLY)
        check(status < 300, f"the switch to Shared only answered {status}: {str(body)[:300]}")
        creator, member = ctx.person("creator").sign_in(), ctx.person("member").sign_in()
        name = creator.me.get("display_name") or creator.me.get("name") or creator.username

        running = creator.chat(ctx.agent, engine=CLAUDE, model=CLAUDE_MODEL, text="Wait a while. " + script(
            {"tool": "shell", "input": {"command": f"sleep {LONG_STEP_S}"}}, {"text": "Waited."}))
        sockets.append(running)
        running.wait_for("tool_start", timeout=120)
        cid = running.chat_id

        watcher = ChatSession(member, agent=ctx.agent)
        sockets.append(watcher)
        watcher.resume(cid)
        shown = watcher.wait_for("chat_status", where=lambda f: bool(f.get("turn_for")), timeout=60)["turn_for"]
        check(shown.get("sub") == creator_sub and shown.get("name") == name and shown.get("line") == send_refused(name),
              f"the member's page shows whose turn runs as {shown}")

        refused_text = "rig: the member writes while the creator's turn runs."
        watcher.send(f"{refused_text} {script({'text': 'Never.'})}")
        try:
            said = watcher.wait_for("error", timeout=60)
        except TimeoutError:
            raise CheckFailed("the member's message was not refused within 60 s") from None
        check(said.get("message") == send_refused(name) and (said.get("turn_for") or {}).get("sub") == creator_sub,
              f"the member's message was answered {said}")
        check(not [r for r in member.rows(cid) if refused_text in (r.get("content") or "")],
              "the member's refused message is a row of the chat")

        watcher.stop()
        try:
            said = watcher.wait_for("turn_refused", timeout=60)
        except TimeoutError:
            raise CheckFailed("the member's Stop was not refused within 60 s") from None
        check(said.get("message") == stop_refused(name), f"the member's Stop was answered {said}")

        stopper = ChatSession(owner, agent=ctx.agent)
        sockets.append(stopper)
        stopper.resume(cid)
        stopper.wait_for("chat_status", timeout=60, where=lambda f: (f.get("turn_for") or {}).get("sub") == creator_sub)
        stopper.stop()
        running.wait_done(timeout=LONG_STEP_S + 60)
        stopped = owner.ok("GET", f"/v1/chats/{cid}?limit=1")["chat"]
        check(stopped.get("last_turn_aborted"), "the creator's turn ran to its end: the admin's Stop did not end it")
        for socket in sockets:
            socket.close()

        mine = "rig: the member writes after the Stop."
        rows = _member_writes(ctx, cid, f"{mine} {script({'text': 'Yours.'})}")
        sent = [r for r in rows if r.get("role") == "user" and mine in (r.get("content") or "")]
        check(sent and sent[-1].get("author_sub") == member_sub,
              f"the member's message after the Stop: {sent[-1] if sent else 'no row'}")
    finally:
        for socket in sockets:
            socket.close()
        owner.ok("PATCH", f"/v1/agents/{ctx.agent}", mode)
        for sub, roles in before.items():
            _set_roles(owner, sub, roles)
        for sub, allowed in lent.items():
            _lend(owner, sub, allowed)
    return f"{name}'s turn: the member's message and Stop refused, the admin's Stop ended it, the member wrote next"
