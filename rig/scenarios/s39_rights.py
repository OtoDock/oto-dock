"""A person's own task and trigger are run and changed by that person alone, and a new
delegation connection needs the editor role on the agent it goes to."""
from __future__ import annotations

from lib.scenario import check, scenario

from scenarios.s38_shared_chat import _roles, _set_roles

SECOND = "rig-rights"
# The product's words (``proxy/auth/automations.py``, ``proxy/api/agents/discovery.py``).
THEIRS = "is another person's own. Only they can do this."
NEEDS_EDITOR = "you need the editor role or above on"


def _refused(person, words: str, method: str, path: str, body=None) -> None:
    status, answer = person.call(method, path, body)
    check(status == 403 and words in str(answer), f"{method} {path} answered {status}: {str(answer)[:200]}")


@scenario("own-rows-stay-theirs", needs=("sign-in",),
          about="A person's own task and trigger are run and changed by that person alone.")
def own_rows_stay_theirs(ctx, broken: bool = False):
    """The member makes a personal task and a personal trigger. The admin's pages offer no
    Run and no Test on them, the admin's run, edit and test fire are refused with one
    sentence, and an admin may pause both. The member changes both. Broken: the
    rows are the admin's own, so nothing is refused."""
    owner, sub = ctx.owner, ctx.state["member_sub"]
    before = _roles(owner, (sub,))[sub]
    made: list[tuple[object, str]] = []
    try:
        _set_roles(owner, sub, {**before, ctx.agent: "editor"})
        maker = owner if broken else ctx.person("member").sign_in()
        task = maker.ok("POST", "/v1/tasks/one-time", {
            "name": "Rig own task", "agent": ctx.agent, "prompt": "Say hello.", "scope": "user",
            "notification_mode": "none", "task_type": "trigger"})["task_id"]
        made.append((maker, f"/v1/tasks/{task}"))
        trigger = maker.ok("POST", "/v1/triggers", {
            "name": "Rig own trigger", "agent": ctx.agent, "scope": "user",
            "notify": {"enabled": True, "title": "Rig", "body": "Rig."}})["trigger"]["id"]
        made.append((maker, f"/v1/triggers/{trigger}"))
        for path, key, flag, row in (("/v1/tasks?audit=true", "tasks", "can_run", task),
                                     ("/v1/triggers?audit=true", "triggers", "can_fire", trigger)):
            listed = next((r for r in owner.ok("GET", path)[key] if r["id"] == row), None)
            check(listed is not None and not listed[flag], f"the admin's list offers {flag}: {listed}")
        _refused(owner, THEIRS, "POST", f"/v1/tasks/{task}/run")
        _refused(owner, THEIRS, "PATCH", f"/v1/tasks/{task}", {"name": "Rig"})
        _refused(owner, THEIRS, "POST", f"/v1/triggers/{trigger}/fire", {})
        owner.ok("POST", f"/v1/triggers/{trigger}/pause")
        owner.ok("POST", f"/v1/tasks/{task}/pause")
        maker.ok("PATCH", f"/v1/tasks/{task}", {"name": "Rig own task 2"})
        maker.ok("POST", f"/v1/triggers/{trigger}/resume")
    finally:
        for person, path in made:
            person.call("DELETE", path)
        _set_roles(owner, sub, before)
    return "the admin paused the task and the trigger and ran, changed and fired nothing"


@scenario("connection-needs-editor", needs=("sign-in",),
          about="A new delegation connection needs the editor role on the agent it goes to.")
def connection_needs_editor(ctx, broken: bool = False):
    """The creator manages the first agent and views a second one. Connecting the first to
    the second is refused with the sentence that names the role, and is not offered. With
    the editor role there it is offered and saved. Broken: the creator is an editor there
    from the start, so nothing is refused."""
    owner, sub = ctx.owner, ctx.state["creator_sub"]
    before = _roles(owner, (sub,))[sub]
    targets = f"/v1/agents/{ctx.agent}/delegation-targets"
    there = owner.ok("GET", targets)["targets"]
    status, body = owner.call("POST", "/v1/agents", {"display_name": "Rig Rights", "slug": SECOND})
    check(status < 300, f"the second agent answered {status}: {str(body)[:200]}")

    def offered(person) -> bool:
        return any(a["name"] == SECOND for a in person.ok("GET", targets)["available"])
    try:
        _set_roles(owner, sub, {**before, ctx.agent: "manager", SECOND: "editor" if broken else "viewer"})
        creator = ctx.person("creator").sign_in()
        check(not offered(creator), "a viewer is offered the connection")
        _refused(creator, NEEDS_EDITOR, "PUT", targets, {"targets": [*there, SECOND]})
        check(owner.ok("GET", targets)["targets"] == there, "a refused save changed the list")
        _set_roles(owner, sub, {**before, ctx.agent: "manager", SECOND: "editor"})
        creator = ctx.person("creator").sign_in()
        check(offered(creator), "an editor is not offered the connection")
        creator.ok("PUT", targets, {"targets": [*there, SECOND]})
        check(SECOND in owner.ok("GET", targets)["targets"], "the connection was not saved")
    finally:
        owner.call("PUT", targets, {"targets": there})
        _set_roles(owner, sub, before)
        status, body = owner.call("DELETE", f"/v1/agents/{SECOND}", {"confirm_slug": SECOND})
    check(status < 300, f"removing {SECOND} answered {status}: {str(body)[:200]}")
    return "refused as a viewer, saved as an editor"
