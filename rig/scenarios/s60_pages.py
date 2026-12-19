"""The one place a browser is used: where the page itself is the thing tested."""
from __future__ import annotations

import json

from lib.scenario import check, scenario

# Each route: where the browser must land and what that page shows. The dashboard
# draws its sign-in form at any address, so a page counts only with no password
# field, at its own address, with its own landmark.
ROUTES = {
    "/": {"url": "/chat/", "selector": "textarea", "what": "the default agent's chat composer"},
    "/admin": {"url": "/admin", "selector": ":is(h1, h2):has-text('Overview')", "what": "the admin overview"},
    "/chat/personal-assistant": {"url": "/chat/personal-assistant", "selector": "textarea", "what": "the chat composer"},
}

# Runs in a container of the render browser's image, the one image with a headless
# browser, in place of its own server: that one draws an app's page alone. The server
# uses that service only while it has one container, so a walk cut off leaves none.
BROWSER = "render-browser"
WALKER = "rig-pages-walk"
PAGE_WALK = r"""
import json, sys
from playwright.sync_api import sync_playwright
base, email, password, routes = sys.argv[1], sys.argv[2], sys.argv[3], json.loads(sys.argv[4])
seen = {"failed": [], "errors": [], "pages": {}, "login": None}
watching = [False]
waiting = set()

def answered(response):
    waiting.discard(response.request)
    path = response.url.split(base, 1)[-1]
    if watching[0] and response.status >= 400 and path.startswith(("/v1/", "/auth/")):
        seen["failed"].append(f"{response.status} {path[:120]}")

# The page loaded, then every request it made answered for half a second, within 30 s.
# The browser's own "networkidle" never comes: it counts a request as open while no
# script reads the body of an answer that no cache may keep.
def visit(url):
    waiting.clear()
    page.goto(url, wait_until="load")
    quiet = 0
    for _ in range(300):
        page.wait_for_timeout(100)
        quiet = 0 if waiting else quiet + 1
        if quiet == 5:
            return
    raise TimeoutError(f"{url} had no answer for 30 s to {[r.url for r in waiting][:5]}")

with sync_playwright() as p:
    browser = p.chromium.launch()
    page = browser.new_page(viewport={"width": 1280, "height": 800})
    page.on("request", lambda r: waiting.add(r))
    page.on("requestfailed", lambda r: waiting.discard(r))
    page.on("response", answered)
    page.on("pageerror", lambda e: seen["errors"].append(str(e)[:200]))
    visit(base + "/")
    page.fill('input[type="email"]', email)
    page.fill('input[type="password"]', password)
    with page.expect_response(lambda r: r.url.endswith("/auth/login/local")) as login:
        page.keyboard.press("Enter")
    seen["login"] = login.value.status
    if seen["login"] == 200:
        page.locator('input[type="password"]').wait_for(state="detached", timeout=30000)
        watching[0] = True
        for route, want in routes.items():
            # An app's frame mints one viewer token per two seconds and person:
            # a person changes pages slower than that, and so does the walk.
            page.wait_for_timeout(2500)
            visit(base + route)
            seen["pages"][route] = {
                "url": page.url.split(base, 1)[-1],
                "password_fields": page.locator('input[type="password"]').count(),
                "landmark": page.locator(want["selector"]).count(),
            }
    browser.close()
print(json.dumps(seen))
"""


@scenario("pages", needs=("sign-in",), needs_rig=True)
def pages(ctx, broken: bool = False):
    """The sign-in form signs in, and the home page, the admin pages and a chat page
    render in a real browser. Broken: the browser signs in with a wrong password, and
    every page draws the sign-in form."""
    # That network has no route to the public address; the proxy's name serves the same pages.
    try:
        done = ctx.compose("run", "--rm", "-T", "--no-deps", "--name", WALKER, "--user", "render",
                           "--entrypoint", "python3", BROWSER, "-c", PAGE_WALK, "http://otodock-proxy:8400",
                           ctx.email("owner"), ("wrong-" if broken else "") + ctx.password("owner"),
                           json.dumps(ROUTES), timeout=180)
    finally:
        ctx.docker("rm", "-f", WALKER)
    check(done.returncode == 0, f"the browser walk exited {done.returncode}: {done.stderr[-900:]}")
    seen = json.loads(done.stdout.strip().splitlines()[-1])
    check(seen["login"] == 200, f"the sign-in form's request answered {seen['login']}")
    for route, want in ROUTES.items():
        page = seen["pages"].get(route, {})
        check(page.get("password_fields") == 0, f"{route} shows the sign-in form: {page}")
        check(page.get("url", "").startswith(want["url"]), f"{route} landed at {page.get('url')}, not {want['url']}")
        check(page.get("landmark", 0) > 0, f"{route} shows no {want['what']}: {page}")
    check(not seen["failed"], f"the pages had answers of 400 and above: {seen['failed'][:6]}")
    check(not seen["errors"], f"the pages threw: {seen['errors'][:5]}")
    return f"{len(seen['pages'])} pages"
