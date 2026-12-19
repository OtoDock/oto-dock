"""External links: the confirm, the
token that is never stored, the one 404 for unknown, expired and revoked,
the password cookie bound to the share and its password, the failure
buckets, what a link may and may not do, the daily cap, the creator
re-check, and the routes that never read the dashboard session.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

import config
from api.apps import apps as apps_api
from app import app
from auth.password import hash_password
from auth.providers import UserContext, get_current_user
from services.apps import manifest as _mf
from storage import database as task_store
from storage.sharing import share_store

client = TestClient(app)

AGENT = "link-agent"
OWNER = "link-owner"
VIEWER = "link-viewer"
ACCOUNT_PW = "owner-pass-123"
ORIGIN = {"Origin": "http://testserver"}


def _user(sub: str = OWNER, role: str = "member", agent_roles: dict[str, str] | None = None,
          is_api_key: bool = False) -> UserContext:
    return UserContext(sub=sub, email=f"{sub}@test.com", name=sub, role=role, agents=[AGENT],
                       agent_roles={AGENT: "manager"} if agent_roles is None else agent_roles,
                       is_api_key=is_api_key)


def _as(user: UserContext | None) -> None:
    app.dependency_overrides[get_current_user] = lambda: user


@pytest.fixture(autouse=True)
def _people(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "AGENTS_DIR", tmp_path)
    for sub, name in ((OWNER, "Owner"), (VIEWER, "Viewer")):
        task_store.upsert_user(sub, f"{sub}@test.com", name, "member")
    from storage.pg import get_conn
    with get_conn() as conn:
        conn.execute("UPDATE users SET password_hash=%s, username=%s WHERE sub=%s",
                     (hash_password(ACCOUNT_PW), "owner", OWNER))
        conn.commit()
    task_store.add_user_agent(OWNER, AGENT, "manager", "test")
    task_store.add_user_agent(VIEWER, AGENT, "viewer", "test")
    from auth import rate_limiter
    rate_limiter._attempts.clear()
    apps_api._fire_rate.clear()
    client.cookies.clear()
    _as(_user())
    yield
    app.dependency_overrides.pop(get_current_user, None)


def _app(html: str = "<p>hello link</p>", actions_json: str | None = None,
         shared: bool = False) -> dict:
    row = task_store.upsert_app(AGENT, "" if shared else "owner", None if shared else OWNER,
                                "sched", title="Schedule",
                                rel_path=("workspace/apps/sched.html" if shared
                                          else "users/owner/workspace/apps/sched.html"),
                                actions_json=actions_json)
    path = config.AGENTS_DIR / AGENT / row["rel_path"]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(html)
    return row


def _link(app_id: str, **extra) -> dict:
    body = {"target_kind": "app", "target_id": app_id, "scope": "external",
            "password": ACCOUNT_PW, **extra}
    r = client.post("/v1/shares", json=body)
    assert r.status_code == 200, r.text
    return r.json()


def _token(link: str) -> str:
    return link.rsplit("/s/", 1)[1]


def _unlock(token: str, password: str, **headers):
    return client.post(f"/s/{token}/unlock", json={"password": password},
                       headers={**ORIGIN, **headers})


# ───────────────────────── making a link ────────────────────────────────────


def test_link_needs_the_confirm_and_is_human_only():
    row = _app()
    r = client.post("/v1/shares", json={"target_kind": "app", "target_id": row["id"],
                                        "scope": "external"})
    assert r.status_code == 428 and r.json()["detail"]["method"] == "password"
    r = client.post("/v1/shares", json={"target_kind": "app", "target_id": row["id"],
                                        "scope": "external", "password": "wrong"})
    assert r.status_code == 401
    _as(_user(is_api_key=True))
    r = client.post("/v1/shares", json={"target_kind": "app", "target_id": row["id"],
                                        "scope": "external", "password": ACCOUNT_PW})
    assert r.status_code == 403


def test_password_link_returns_the_secret_once_and_stores_only_hashes():
    row = _app()
    out = _link(row["id"])
    token = _token(out["link"])
    assert len(out["password"]) == 8 and out["share"]["scope"] == "external"
    share = share_store.get_share(out["share"]["id"])
    assert token not in str(share) and share["token_hash"] != token
    assert share["password_hash"] and out["password"] not in share["password_hash"]
    # The default expiry is 30 days; the list never repeats the secrets.
    until = datetime.fromisoformat(share["expires_at"])
    assert timedelta(days=29) < until - datetime.now(timezone.utc) <= timedelta(days=30)
    listed = client.get(f"/v1/shares?target_kind=app&target={row['id']}").json()["shares"]
    assert listed[0]["scope"] == "external" and "token" not in listed[0]


def test_a_link_never_expires_only_while_no_admin_cap_is_set():
    """``"never"`` is the explicit no-expiry value; an empty expiry keeps
    the 30-day link default, so a client that omits it gets no forever link."""
    row = _app()
    forever = _link(row["id"], expires_in="never", public=True)
    assert share_store.get_share(forever["share"]["id"])["expires_at"] is None
    assert forever["share"]["expires_at"] is None
    assert client.get(f"/s/{_token(forever['link'])}").status_code == 200
    default = share_store.get_share(_link(row["id"], expires_in="")["share"]["id"])
    until = datetime.fromisoformat(default["expires_at"])
    assert timedelta(days=29) < until - datetime.now(timezone.utc) <= timedelta(days=30)
    # A dated link may be turned into a forever one later, under the same guard.
    dated = _link(row["id"], expires_in="7d")["share"]["id"]
    r = client.patch(f"/v1/shares/{dated}", json={"expires_in": "never"})
    assert r.status_code == 200 and r.json()["expires_at"] is None
    # An admin cap refuses never on every write path, like an over-cap duration.
    task_store.set_platform_setting("sharing_max_expiry_days", "30")
    r = client.post("/v1/shares", json={"target_kind": "app", "target_id": row["id"],
                                        "scope": "external", "password": ACCOUNT_PW,
                                        "expires_in": "never"})
    assert r.status_code == 400 and r.json()["detail"] == "an admin capped share expiry at 30 days"
    capped = _link(row["id"], expires_in="7d")["share"]["id"]
    r = client.patch(f"/v1/shares/{capped}", json={"expires_in": "never"})
    assert r.status_code == 400 and r.json()["detail"] == "an admin capped share expiry at 30 days"
    assert share_store.get_share(capped)["expires_at"] is not None
    # A cap shorter than the 30-day default: a link with no expiry gets the cap.
    task_store.set_platform_setting("sharing_max_expiry_days", "7")
    short = share_store.get_share(_link(row["id"], expires_in="")["share"]["id"])
    left = datetime.fromisoformat(short["expires_at"]) - datetime.now(timezone.utc)
    assert timedelta(days=6) < left <= timedelta(days=7)


def test_platform_switches_gate_links_and_public_links():
    """Each switch refuses new links of its kind and stops the existing
    ones from serving (the same 404 as an unknown token)."""
    row = _app()
    locked = _token(_link(row["id"])["link"])
    public = _token(_link(row["id"], public=True)["link"])
    assert client.get(f"/s/{locked}").status_code == 200
    assert client.get(f"/s/{public}").status_code == 200
    task_store.set_platform_setting("sharing_public_links_enabled", "0")
    r = client.post("/v1/shares", json={"target_kind": "app", "target_id": row["id"],
                                        "scope": "external", "public": True, "password": ACCOUNT_PW})
    assert r.status_code == 403
    assert client.get(f"/s/{public}").status_code == 404
    assert client.get(f"/s/{locked}").status_code == 200
    task_store.set_platform_setting("sharing_external_enabled", "0")
    r = client.post("/v1/shares", json={"target_kind": "app", "target_id": row["id"],
                                        "scope": "external", "password": ACCOUNT_PW})
    assert r.status_code == 403
    assert client.get(f"/s/{locked}").status_code == 404
    assert client.get(f"/s/{locked}").text == client.get("/s/nope").text


# ───────────────────────── the link's pages ─────────────────────────────────


def test_unknown_expired_and_revoked_links_render_the_same_404():
    row = _app()
    out = _link(row["id"])
    token = _token(out["link"])
    unknown = client.get("/s/not-a-token")
    assert unknown.status_code == 404
    live = client.get(f"/s/{token}")
    assert live.status_code == 200 and '"needs_password": true' in live.text
    assert "/ui-kit/share-host.js" in live.text and "Schedule" in live.text
    # The zoom cap that keeps iOS out of a framed app's field (the host
    # script drops it on other devices).
    assert 'content="width=device-width, initial-scale=1, maximum-scale=1"' in live.text
    client.patch(f"/v1/shares/{out['share']['id']}", json={"revoke": True})
    revoked = client.get(f"/s/{token}")
    assert revoked.status_code == 404 and revoked.text == unknown.text
    out2 = _link(row["id"])
    share_store.set_share_expiry(out2["share"]["id"],
                                 (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat())
    expired = client.get(f"/s/{_token(out2['link'])}")
    assert expired.status_code == 404 and expired.text == unknown.text
    # Nothing under a link is the dashboard shell.
    assert client.get(f"/s/{token}/anything/else").status_code == 404
    assert client.get("/s/").status_code == 404


def test_password_cookie_is_bound_to_the_share_and_its_password():
    row = _app()
    out = _link(row["id"])
    token, pw = _token(out["link"]), out["password"]
    # Locked: the app is not served, the dashboard session is not consulted.
    r = client.get(f"/s/{token}/html", cookies={"session": "whatever"})
    assert r.status_code == 401 and "password first" in r.text
    assert client.get(f"/s/{token}/state").status_code == 401
    # A wrong password, then the right one; the cookie is scoped to the link.
    assert _unlock(token, "nope").status_code == 403
    ok = _unlock(token, pw)
    assert ok.status_code == 200
    cookie = ok.headers["set-cookie"]
    assert f"share_{out['share']['id']}=" in cookie and f"Path=/s/{token}" in cookie
    assert "HttpOnly" in cookie and "SameSite=lax" in cookie.lower().replace("samesite=lax", "SameSite=lax")
    served = client.get(f"/s/{token}/html")
    assert served.status_code == 200 and "<p>hello link</p>" in served.text
    assert "sandbox allow-scripts" in served.headers["content-security-policy"]
    assert client.get(f"/s/{token}/state").json() == {"doc": {}, "rev": 0}
    # Counted once per document fetch.
    assert share_store.get_share(out["share"]["id"])["access_count"] == 1
    # The same cookie does not open another link of the same app.
    other = _link(row["id"])
    assert client.get(f"/s/{_token(other['link'])}/html").status_code == 401
    # A password change logs everyone out.
    client.patch(f"/v1/shares/{out['share']['id']}", json={"link_password": "brand-new-1"})
    assert client.get(f"/s/{token}/html").status_code == 401
    assert _unlock(token, "brand-new-1").status_code == 200
    assert client.get(f"/s/{token}/html").status_code == 200


def test_public_link_serves_without_a_password():
    row = _app()
    out = _link(row["id"], public=True)
    assert "password" not in out
    token = _token(out["link"])
    page = client.get(f"/s/{token}")
    assert '"needs_password": false' in page.text
    assert client.get(f"/s/{token}/html").status_code == 200
    assert _unlock(token, "").json()["status"] == "ok"


def test_unlock_refuses_cross_site_posts_and_counts_failures():
    row = _app()
    out = _link(row["id"])
    token = _token(out["link"])
    # No Origin and no Sec-Fetch-Site: a third-party form post.
    r = client.post(f"/s/{token}/unlock", json={"password": out["password"]})
    assert r.status_code == 403 and "set-cookie" not in r.headers
    r = client.post(f"/s/{token}/unlock", data={"password": out["password"]}, headers=ORIGIN)
    assert r.status_code in (403, 422)
    with patch.dict("config.RATE_LIMIT_RULES", {
        "share_unlock_share": {"max": 2, "window": 300, "base_block": 60, "max_block": 60}}):
        assert _unlock(token, "bad-1").status_code == 403
        assert _unlock(token, "bad-2").status_code == 403
        assert _unlock(token, out["password"]).status_code == 429
    # Successful unlocks are never counted: the bucket sees failures only.


def test_a_right_password_gives_back_only_its_own_links_failures():
    """The client's count is per address across every link; a right
    password on one link gives back that link's wrong attempts only, so the
    ones on another link stay counted until their window lapses."""
    from auth import rate_limiter
    row = _app()
    a, b = _link(row["id"]), _link(row["id"])
    ta, tb = _token(a["link"]), _token(b["link"])
    for pw in ("bad-b1", "bad-b2"):
        assert _unlock(tb, pw).status_code == 403
    assert _unlock(ta, "bad-a1").status_code == 403

    def client_count() -> int:
        (entry,) = [d for (bucket, _), d in rate_limiter._attempts.items()
                    if bucket == "share_unlock_ip"]
        return entry["count"]
    assert client_count() == 3
    assert _unlock(ta, a["password"]).status_code == 200
    assert client_count() == 2
    # Again on the same link gives back nothing more.
    assert _unlock(ta, a["password"]).status_code == 200
    assert client_count() == 2
    assert _unlock(tb, b["password"]).status_code == 200
    assert client_count() == 0


def test_the_page_pins_its_frames_and_its_config_carries_no_markup():
    """The page's frames stay on this origin (an artifact navigating its own
    frame away would carry the link token in its URL) and its scripts are
    its own; the config block holds no `<` a title could use."""
    row = task_store.upsert_app(AGENT, "owner", OWNER, "tricky",
                                title="a<!--<script>b</script>",
                                rel_path="users/owner/workspace/apps/tricky.html")
    path = config.AGENTS_DIR / AGENT / row["rel_path"]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("<p>x</p>")
    token = _token(_link(row["id"], public=True)["link"])
    page = client.get(f"/s/{token}")
    csp = page.headers["content-security-policy"]
    assert "frame-ancestors 'none'" in csp
    assert "frame-src 'self' https://challenges.cloudflare.com" in csp
    assert "script-src 'self' https://challenges.cloudflare.com" in csp
    block = page.text.split('id="share-config">', 1)[1].split("</script>", 1)[0]
    assert "<" not in block
    import json
    assert json.loads(block)["title"] == "a<!--<script>b</script>"


def test_the_link_pages_paint_with_the_kits_page_and_text_colours():
    """Both link pages load the UI kit's sheet and, until the host script
    sets the person's theme, paint the kit's page and text colours of the
    device's theme in the kit body's text step: a token change that left the
    shell behind fails here."""
    import re

    from api.sharing import external
    from tests._paths import REPO_ROOT

    kit = REPO_ROOT / "dashboard" / "ui-kit" / "otodock-tokens.css"
    if not kit.exists():
        pytest.skip("the UI kit's sheet is not in this tree")
    text = kit.read_text()
    light = text.split(":root {", 1)[1].split("}", 1)[0]
    dark = text.split(".dark {", 1)[1].split("}", 1)[0]

    def value(block: str, name: str) -> str:
        return re.search(rf"--p-{name}:\s*([^;]+);", block).group(1).strip()

    shell = external._SHELL_HEAD
    assert '<link rel="stylesheet" href="/ui-kit/otodock-tokens.css">' in shell
    assert f"var(--p-bg,{value(light, 'bg')})" in shell
    assert f"var(--p-text,{value(light, 'text')})" in shell
    assert (f"--p-bg:{value(dark, 'bg')};--p-text:{value(dark, 'text')};"
            f"--p-text-secondary:{value(dark, 'text-secondary')};color-scheme:dark") in shell
    # The text is the kit body's step: its size and its line over that size.
    size = int(value(light, "font-size-sm").removesuffix("px"))
    line = int(value(light, "line-height-sm").removesuffix("px"))
    assert f"font:{size}px/{round(line / size, 4):g} var(--p-font," in shell

    row = _app()
    page = client.get(f"/s/{_token(_link(row['id'])['link'])}")
    gone = client.get("/s/not-a-token")
    assert f"var(--p-text-secondary,{value(light, 'text-secondary')})" in gone.text
    for html in (page.text, gone.text):
        assert shell in html
        # The kit's sheet comes before the page's own rules, which sit on it.
        assert html.index("otodock-tokens.css") < html.index("<style>")


def test_a_burst_of_wrong_passwords_is_counted_before_any_passes():
    """Parallel attempts on one link run one at a time: a burst larger than
    the cap never gets more guesses than the cap."""
    import asyncio

    import httpx
    row = _app()
    out = _link(row["id"])
    token = _token(out["link"])

    async def burst():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
            return await asyncio.gather(*[
                ac.post(f"/s/{token}/unlock", json={"password": f"bad-{i}"}, headers=ORIGIN)
                for i in range(6)])

    with patch.dict("config.RATE_LIMIT_RULES", {
        "share_unlock_share": {"max": 2, "window": 300, "base_block": 60, "max_block": 60}}):
        codes = sorted(r.status_code for r in asyncio.run(burst()))
    assert codes.count(403) == 2 and codes.count(429) == 4, codes


def test_a_demoted_creator_kills_the_link_at_click_time():
    row = _app(shared=True)
    out = _link(row["id"], public=True)
    token = _token(out["link"])
    assert client.get(f"/s/{token}/html").status_code == 200
    task_store.set_user_agents(OWNER, [], "test")
    assert client.get(f"/s/{token}").status_code == 404
    assert client.get(f"/s/{token}/html").status_code == 404


# ───────────────────────── what a link may do ───────────────────────────────


def _mk_task() -> str:
    tid = str(uuid.uuid4())
    task_store.create_dynamic_task(
        tid, AGENT, "task-trigger", "do the thing", "auto", "trigger", None,
        None, None, 300, OWNER, scope="agent", notification_mode="none",
    )
    return tid


def _approved_shared_app(go_floor: str | None = "external") -> dict:
    tid = _mk_task()
    go = {"id": "go", "label": "Go", "type": "fire_task", "task_id": tid}
    if go_floor:
        go["min_role"] = go_floor
    canonical, err = _mf.validate_actions([
        go, {"id": "ask", "label": "Ask", "type": "send_prompt", "prompt": "hi"},
    ], AGENT, True)
    assert err == "", err
    row = _app(actions_json=canonical, shared=True)
    assert task_store.approve_app_actions(row["id"], task_store.manifest_sig(row), OWNER)
    return task_store.get_app(row["id"])


def _batch(token: str, calls: list[dict]) -> dict:
    r = client.post(f"/s/{token}/actions/batch", json={"calls": calls}, headers=ORIGIN)
    assert r.status_code == 200, r.text
    import json
    return {json.loads(line)["call_id"]: json.loads(line) for line in r.text.strip().splitlines()}


def test_actions_are_off_until_the_switch_and_never_prompts(monkeypatch):
    row = _approved_shared_app()
    out = _link(row["id"], public=True)
    token = _token(out["link"])
    res = _batch(token, [{"call_id": "1", "action_id": "go"}])
    assert res["1"]["status"] == "denied" and "shared links" in res["1"]["reason"]
    r = client.post(f"/s/{token}/actions/go", json={}, headers=ORIGIN)
    assert r.status_code == 403
    # Turning Buttons on needs the confirm; then fire_task runs on the app's
    # identity with the share as its trigger source, send_prompt never.
    r = client.patch(f"/v1/shares/{out['share']['id']}", json={"allow_actions": True})
    assert r.status_code == 428
    r = client.patch(f"/v1/shares/{out['share']['id']}",
                     json={"allow_actions": True, "password": ACCOUNT_PW})
    assert r.status_code == 200 and r.json()["allow_actions"] is True
    fired: dict = {}

    async def _fake_trigger(task_def, **kw):
        fired.update(kw)
        return "run-1"
    from services.scheduler import scheduler
    monkeypatch.setattr(scheduler, "trigger_task_now", _fake_trigger)
    apps_api._fire_rate.clear()  # the batch pace, one per second per link
    res = _batch(token, [{"call_id": "1", "action_id": "go"}, {"call_id": "2", "action_id": "ask"}])
    assert res["1"]["status"] == "ok" and res["1"]["run_id"] == "run-1"
    assert fired["trigger_source"] == f"share:{out['share']['id']}:go"
    assert res["2"]["status"] == "denied" and "shared links" in res["2"]["reason"]
    # A link's visitor is an outside person: an editor floor refuses it.
    canonical, _ = _mf.validate_actions([
        {"id": "go", "label": "Go", "type": "fire_task", "task_id": _mk_task(), "min_role": "editor"},
    ], AGENT, True)
    task_store.upsert_app(AGENT, "", None, "sched", actions_json=canonical)
    fresh = task_store.get_app(row["id"])
    task_store.approve_app_actions(row["id"], task_store.manifest_sig(fresh), OWNER)
    apps_api._fire_rate.clear()
    res = _batch(token, [{"call_id": "1", "action_id": "go"}])
    assert res["1"]["status"] == "denied" and res["1"]["code"] == 403


def test_a_link_presses_only_a_button_open_to_outside_people(monkeypatch):
    """Every visitor of a link is an outside person (2.0): a button with no
    floor, or a member's floor, answers them with a plain refusal, and the
    page is told its Buttons are off; one floored ``external`` works."""
    row = _approved_shared_app(go_floor=None)
    out = _link(row["id"], public=True, allow_actions=True)
    token = _token(out["link"])
    res = _batch(token, [{"call_id": "1", "action_id": "go"}])
    assert res["1"]["status"] == "denied" and res["1"]["code"] == 403
    assert res["1"]["reason"] == "This button does not work on a shared link."
    assert '"actions": false' in client.get(f"/s/{token}").text
    open_row = _approved_shared_app()
    out = _link(open_row["id"], public=True, allow_actions=True)
    token = _token(out["link"])
    assert '"actions": true' in client.get(f"/s/{token}").text

    async def _fake_trigger(task_def, **kw):
        return "run-open"
    from services.scheduler import scheduler
    monkeypatch.setattr(scheduler, "trigger_task_now", _fake_trigger)
    apps_api._fire_rate.clear()
    assert _batch(token, [{"call_id": "1", "action_id": "go"}])["1"]["status"] == "ok"


def test_a_link_batch_inside_its_second_names_the_wait_and_a_task_gap_none(monkeypatch):
    """The link's batch gap (one a second for the link) names the rest of
    its second, so the host sends the batch again; a task pressed twice
    inside its own gap names no wait."""
    row = _approved_shared_app()
    out = _link(row["id"], public=True, allow_actions=True)
    token = _token(out["link"])

    async def _fake_trigger(task_def, **kw):
        return "run-1"
    from services.scheduler import scheduler
    monkeypatch.setattr(scheduler, "trigger_task_now", _fake_trigger)
    apps_api._fire_rate.clear()
    assert _batch(token, [{"call_id": "1", "action_id": "go"}])["1"]["status"] == "ok"
    r = client.post(f"/s/{token}/actions/batch", json={"calls": [{"call_id": "2", "action_id": "go"}]},
                    headers=ORIGIN)
    assert r.status_code == 429 and r.headers["retry-after"] == "1"
    assert 0 < r.json()["retry_after_ms"] <= 1000
    apps_api._fire_rate.pop((row["id"], "\x00batch", f"share:{out['share']['id']}"))
    res = _batch(token, [{"call_id": "3", "action_id": "go"}])
    assert res["3"]["code"] == 429 and "retry_after_ms" not in res["3"]


def test_the_outside_floor_opens_only_a_tool_or_a_task_button():
    """``min_role: external`` is stored on a tool or a task button and
    refused on any other kind, where no outsider can press."""
    canonical, err = _mf.validate_actions([
        {"id": "go", "label": "Go", "type": "fire_task", "task_id": _mk_task(), "min_role": "external"},
    ], AGENT, True)
    assert err == "" and '"min_role":"external"' in canonical
    _, err = _mf.validate_actions([
        {"id": "ask", "label": "Ask", "type": "send_prompt", "prompt": "hi", "min_role": "external"},
    ], AGENT, True)
    assert "only a tool or a task button" in err


def test_daily_cap_and_cross_site_actions(monkeypatch):
    row = _approved_shared_app()
    out = _link(row["id"], public=True, allow_actions=True)
    token = _token(out["link"])
    from api.sharing import external
    monkeypatch.setattr(external, "ACTIONS_PER_DAY", 1)

    async def _fake_trigger(task_def, **kw):
        return "run-x"
    from services.scheduler import scheduler
    monkeypatch.setattr(scheduler, "trigger_task_now", _fake_trigger)
    assert _batch(token, [{"call_id": "1", "action_id": "go"}])["1"]["status"] == "ok"
    apps_api._fire_rate.clear()
    res = _batch(token, [{"call_id": "1", "action_id": "go"}])
    assert res["1"]["status"] == "denied" and "daily limit" in res["1"]["reason"]
    assert share_store.get_share(out["share"]["id"])["actions_today"] == 1
    # Cross-site: no Origin header.
    r = client.post(f"/s/{token}/actions/batch", json={"calls": [{"call_id": "1", "action_id": "go"}]})
    assert r.status_code == 403


def test_soft_unpin_and_hard_unpin_close_the_link():
    row = _app()
    out = _link(row["id"], public=True)
    token = _token(out["link"])
    assert client.get(f"/s/{token}").status_code == 200
    assert task_store.set_app_hidden(row["id"], True)
    assert client.get(f"/s/{token}").status_code == 404
    assert task_store.delete_app(row["id"])
    assert share_store.get_share(out["share"]["id"]) is None


# ───────────────────── the password gate, the share side ──────────────


def test_a_full_hash_gate_answers_the_unlock_with_503():
    from api.sharing import external
    from auth.password import HashBusy

    async def busy(*_a, **_k):
        raise HashBusy()

    row = _app()
    out = _link(row["id"])
    with patch.object(external, "verify_password_async", busy):
        r = _unlock(_token(out["link"]), out["password"])
    assert r.status_code == 503 and r.headers.get("Retry-After")


def test_a_link_password_over_72_bytes_is_refused_with_400():
    """bcrypt hashes at most 72 bytes; 40 two-byte characters pass the
    character bounds and must never reach the hasher as an unhandled error."""
    row = _app()
    long_pw = "\u00ff" * 40
    body = {"target_kind": "app", "target_id": row["id"], "scope": "external",
            "password": ACCOUNT_PW, "link_password": long_pw}
    r = client.post("/v1/shares", json=body)
    assert r.status_code == 400 and "72 bytes" in r.json()["detail"]
    out = _link(row["id"])
    r = client.patch(f"/v1/shares/{out['share']['id']}", json={"link_password": long_pw})
    assert r.status_code == 400 and "72 bytes" in r.json()["detail"]
    assert _unlock(_token(out["link"]), out["password"]).status_code == 200


def test_wrong_passwords_over_the_internal_listener_count_under_its_own_key(monkeypatch):
    """Sandboxes and the satellite tunnel reach the proxy on the internal
    listener from 127.0.0.1: their failures count under that listener's own
    key, never against a person on the host's loopback."""
    from auth import rate_limiter
    from auth.lan_check import INTERNAL_LISTENER_KEY
    monkeypatch.setattr(config, "INTERNAL_LISTENER_PORT", 45123)
    token = _token(_link(_app()["id"])["link"])
    inner = TestClient(app, base_url="http://127.0.0.1:45123", client=("127.0.0.1", 40000))
    r = inner.post(f"/s/{token}/unlock", json={"password": "bad-1"},
                   headers={"Sec-Fetch-Site": "same-origin"})
    assert r.status_code == 403
    assert rate_limiter._attempts[("share_unlock_ip", INTERNAL_LISTENER_KEY)]["count"] == 1
    assert ("share_unlock_ip", "127.0.0.1") not in rate_limiter._attempts


# ───────────────────────── a hosted install's link cookies ──────────────────


def test_a_hosted_links_cookies_have_names_another_site_cannot_set(monkeypatch):
    """On a hosted install the unlock cookie is ``__Host-``, Secure, on the
    root; it still opens its own link alone."""
    monkeypatch.setattr(config, "OTODOCK_CLOUD", True)
    monkeypatch.setattr(config, "COOKIE_SECURE", True)
    hosted = TestClient(app, base_url="https://testserver")
    row = _app()
    out = _link(row["id"])
    token, pw = _token(out["link"]), out["password"]
    ok = hosted.post(f"/s/{token}/unlock", json={"password": pw}, headers={"Origin": "https://testserver"})
    assert ok.status_code == 200
    cookie = ok.headers["set-cookie"]
    assert cookie.startswith(f"__Host-share_{out['share']['id']}=")
    assert "Path=/;" in cookie + ";" and "Secure" in cookie and "HttpOnly" in cookie
    assert hosted.get(f"/s/{token}/html").status_code == 200
    other = _link(row["id"])
    assert hosted.get(f"/s/{_token(other['link'])}/html").status_code == 401


@pytest.mark.parametrize("cloud", [True, False])
def test_a_links_session_cookie_follows_the_install(monkeypatch, cloud):
    from starlette.requests import Request

    from api.sharing import external
    monkeypatch.setattr(config, "OTODOCK_CLOUD", cloud)
    share = {"id": "s1"}
    name = external._session_cookie_name(share)
    assert name == ("__Host-share_session_s1" if cloud else "share_session_s1")
    assert external._cookie_path("tok") == ("/" if cloud else "/s/tok")
    cookie = f"{name}={external._mint_session(share, 'app-sess', 1)}"
    request = Request({"type": "http", "method": "GET", "path": "/s/tok/api/x", "query_string": b"",
                       "headers": [(b"cookie", cookie.encode())]})
    assert external.session_of(request, share) == "app-sess"
