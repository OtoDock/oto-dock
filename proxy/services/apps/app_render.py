"""The rendered check of an app.

A deploy, a check and ``screenshot_app`` look at the page the way a viewer
would: the tree to judge (the release copy that ships, or a scratch copy of
the working tree) runs as the app's ``check`` instance on scratch data, a
render principal (``auth/render_principal.py``) is minted for it, and the
platform's render browser (``render-browser/``, one job a run of its
container) loads the real dashboard page at phone, tablet and desktop widths
plus the other theme. What comes back is the verdict
with its reasons, the page's own errors, what the policy blocked, and the
pictures, which the tools hand to the agent as images. The live database is
never touched: the check instance's data is a copy (when it is small, and
only for the live release or code that would go live on it without a
person's review, ``seeds_live_data``) or empty, and the instance is stopped
when the job ends. Without a renderer
(its container missing or unable to start) the verdict is ``unavailable``
and nothing is refused for it.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import re
import secrets
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

import httpx

from auth import render_principal as rp
from services.apps import app_sandbox, app_supervisor, releases
from services.infra import pinned_http, safe_fs
from storage import database as task_store

if TYPE_CHECKING:
    from services.apps.app_deploy import Manifest

logger = logging.getLogger("otodock.apps")

WIDTHS = [390, 820, 1280]
IMAGE_NAMES = {390: "phone", 820: "tablet", 1280: "desktop"}
DB_SEED_MAX_BYTES = 64 * 1024 * 1024
RENDER_TIMEOUT_S = 20
CALL_TIMEOUT_S = 45.0
PROBE_TTL_S = 60.0
HARD_CSP = frozenset({"script-src", "connect-src", "style-src"})
OVERFLOW_TOLERANCE_PX = 8   # a scrollbar's width, never a layout
CHECKS_DIRNAME = "checks"
STALE_CHECK_S = 3600

_probe: dict[str, float | bool | str] = {"at": 0.0, "ok": False, "reason": "", "base": ""}
_ROUTE_RE = re.compile(r"/v1/apps/[^/?#]+/(api|client)/([^?#]*)")
# The render browser takes one job a run and answers any other with a 503,
# which would read as "no renderer" and let a deploy skip its check: the
# jobs queue here instead, and only a job in this slot starts its container.
_renderer_slot = asyncio.Lock()
# The asks of an agent (``check_app``, ``screenshot_app``) that may wait for
# the one renderer at once; the next is refused, never queued without end.
# A deploy's own check (``render_tree``) waits as before.
RENDER_ASKS_MAX = 8
RENDER_BUSY = "The renderer is busy. Ask again in a minute."
_asks = 0


class RenderBusy(Exception):
    """An ask past ``RENDER_ASKS_MAX``: its sentence is ``RENDER_BUSY``."""


@contextlib.asynccontextmanager
async def _ask_turn():
    global _asks
    if _asks >= RENDER_ASKS_MAX:
        raise RenderBusy(RENDER_BUSY)
    _asks += 1
    try:
        yield
    finally:
        _asks -= 1


@dataclass
class RenderReport:
    status: str = "unavailable"   # ok | soft | hard | partial | unavailable
    reason: str = ""
    ready: bool = False
    banner: str = ""
    console: list = field(default_factory=list)
    errors: list = field(default_factory=list)
    csp: list = field(default_factory=list)
    failed_requests: list = field(default_factory=list)
    responses: list = field(default_factory=list)
    hard: list = field(default_factory=list)
    soft: list = field(default_factory=list)
    images: list = field(default_factory=list)   # {name, width, theme, bytes, jpeg_b64}
    seeded: bool = False
    egress: bool = True
    ms: int = 0
    # What a picture drawn as a person leaves out, each a sentence.
    notes: list = field(default_factory=list)
    # Drawn as a person (decision 56): never the synthetic viewer's words.
    person: bool = False

    def as_dict(self, *, images: bool = True) -> dict:
        out = asdict(self)
        out["summary"] = self.summary()
        if not images:
            out["images"] = [{k: v for k, v in im.items() if k != "jpeg_b64"} for im in self.images]
        return out

    def summary(self) -> str:
        """The verdict in words, for the tool's text."""
        notes = "".join(f" {n}" for n in self.notes)
        return self._verdict() + notes

    def _verdict(self) -> str:
        if self.status == "unavailable":
            return (f"The rendered check was not available ({self.reason}); the page was not "
                    "looked at, the static checks alone decided.")
        pictures = f"{len(self.images)} picture(s) attached" if self.images else "no picture"
        if self.status == "hard":
            return ("The page FAILED when rendered: " + "; ".join(self.hard) + f". ({pictures}.)")
        if self.status == "partial":
            return ("Rendered before approval: the server runs only after the user approves the "
                    f"manifest, so the static page was captured ({pictures})."
                    + (" Worth fixing: " + "; ".join(self.soft) if self.soft else ""))
        viewer = "" if self.person else " " + _VIEWER_NOTE
        if self.status == "soft":
            return f"Rendered with warnings ({pictures}): " + "; ".join(self.soft) + "." + viewer
        return (f"Rendered clean at phone, tablet and desktop widths and in the other theme "
                f"({pictures})." + viewer)


# The render's viewer is synthetic: its feeds are empty and its buttons are
# answered by the frame ("not available in the rendered check") without a
# call, so the pictures show the page's empty and refused states — which is
# what the author should judge.
_VIEWER_NOTE = ("The render viewer is a synthetic member of the agent: personal feeds are "
                "empty and every button answers 'not available in the rendered check', so "
                "the pictures show the empty and refused states — check they read well.")


# ── the renderer ────────────────────────────────────────────────────────────


def renderer_base_url() -> str:
    """Where the render browser answers on this install."""
    from services.containers import platform_service
    return platform_service.base_url(platform_service.RENDER)


async def renderer_available() -> tuple[bool, str]:
    """Whether the render browser answers now, its container started when
    it does not (``door.ready``): (available, reason). The caller holds the
    renderer's slot and the hold (``_held``). A no is kept for
    ``PROBE_TTL_S``, so an install whose renderer cannot start does not try
    a start for every check; a yes is never kept, since each run takes one
    job."""
    from services.containers import door, platform_service
    now = time.monotonic()
    if not _probe["ok"] and now - float(_probe["at"]) < PROBE_TTL_S:
        return False, str(_probe["reason"])
    sentence = await door.ready(platform_service.RENDER)
    _probe.update({"at": now, "ok": not sentence, "reason": sentence, "base": renderer_base_url()})
    return not sentence, sentence


def _held():
    """The render browser in use for the life of a render job: the idle
    sweep never stops it under one."""
    from services.containers import door, platform_service
    return door.hold(platform_service.RENDER)


async def _call_renderer(base: str, token: str, path: str, *, timeout_s: int) -> dict:
    """One ``POST /render`` on the render browser; raises ``RuntimeError``
    with the reason when it refuses or fails. On a hosted install only inside
    the install's own networks (``pinned_http.docker_tool``)."""
    async with httpx.AsyncClient(**pinned_http.tool_transport(timeout=CALL_TIMEOUT_S)) as client:
        r = await client.post(f"{base}/render", json={
            "path": path, "cookie": token, "widths": WIDTHS, "timeout_s": timeout_s,
            "settle_ms": 1500, "theme": "light", "second_theme": "dark",
        }, headers={"Authorization": f"Bearer {token}"})
    if r.status_code != 200:
        try:
            reason = str(r.json().get("reason") or "")
        except ValueError:
            reason = ""
        raise RuntimeError(reason or f"the renderer answered {r.status_code}")
    return r.json()


# ── the job ─────────────────────────────────────────────────────────────────


def viewer_sub_for(row: dict) -> str:
    """A personal app renders as its owner, a shared app as a synthetic
    viewer of the agent (never a person's inbox in a picture)."""
    if row.get("username"):
        return row.get("owner_sub") or rp.synthetic_sub(row["id"])
    return rp.synthetic_sub(row["id"])


def copy_working_tree(row: dict, source_dir: Path) -> Path:
    """A scratch copy of a working tree under the row's release root
    (``check-<nonce>``, with a manifest so the client routes find it by its
    hash); stale ones from a crashed job are swept first."""
    from services.apps.app_deploy import confine_to_scope
    confine_to_scope(row["agent"], row.get("username") or "", source_dir)
    base = releases.app_release_dir(row)
    safe_fs.mkdirs_beneath(*releases.agents_rel(base))
    releases.sweep_stale(base, releases.CHECK_DIR_PREFIX, STALE_CHECK_S)
    dest = base / f"{releases.CHECK_DIR_PREFIX}{secrets.token_hex(4)}"
    try:
        releases.copy_tree(source_dir, dest)
    except BaseException:
        releases.remove_tree(dest)
        raise
    return dest


def seeds_live_data(row: dict, manifest: Manifest | None, adds_server: bool) -> bool:
    """Whether code that is not live yet (a working tree's copy, a release
    before it goes live, the preview) may run on a copy of the live
    database: not when its manifest, its program or the app's approval
    switch waits for a person. ``manifest`` is that code's own (``app_deploy.working_manifest``;
    None when it would not deploy): its actions and blocks must be approved
    as the row stands, and the per-app approval switch must be off on the
    row and in its app.json. ``adds_server`` (``releases.held_for_a_person``
    on that code) waits for a person too. Else the code runs on empty data."""
    if manifest is None or manifest.requires_approval or adds_server:
        return False
    deployed = {**row, "actions": manifest.actions_json, **manifest.blocks()}
    return task_store.app_actions_approved(deployed) and not row.get("deploy_requires_approval")


def _seed(row: dict, scratch: Path) -> bool:
    """The live database copied into the scratch data directory when it is
    small enough; False when there is none or it is too big to copy."""
    from services.apps import app_db
    try:
        return app_db.snapshot_db(row, scratch / app_db.DB_NAME, max_size=DB_SEED_MAX_BYTES)
    except Exception:  # noqa: BLE001  # a seed is a nicety
        return False


def judge(raw: dict, report: RenderReport, *, approved: bool) -> RenderReport:
    """The verdict from the renderer's answer."""
    report.ready = bool(raw.get("ready"))
    report.banner = str(raw.get("banner") or "")
    report.console = list(raw.get("console") or [])
    report.errors = list(raw.get("errors") or [])
    report.csp = list(raw.get("csp") or [])
    report.failed_requests = list(raw.get("failed_requests") or [])
    report.responses = list(raw.get("responses") or [])
    report.ms = int(raw.get("ms") or 0)
    hard: list[str] = []
    soft: list[str] = []
    unapproved = not approved
    if not report.ready:
        if unapproved or "approval" in report.banner.lower():
            pass  # the server cannot run yet; the static page is what there is
        elif not raw.get("frame"):
            hard.append("the app's frame never loaded")
        else:
            hard.append("the page never became ready" + (f" ({report.banner})" if report.banner else ""))
    for e in report.errors:
        hard.append(f"an uncaught error at load: {str(e)[:200]}")
    for v in report.csp:
        d = str(v.get("directive") or "")
        text = str(v.get("text") or "")[:200]
        (hard if d in HARD_CSP else soft).append(f"the policy blocked {d}: {text}")
    for r in report.responses:
        url, status = str(r.get("url") or ""), int(r.get("status") or 0)
        # The route is the segment after the app id: the app's own API may
        # have a /client/ path of its own, which is no asset of the page.
        m = _ROUTE_RE.search(url)
        route, rest = (m.group(1), m.group(2)) if m else ("", "")
        if route == "client" and status >= 400:
            hard.append(f"an asset of the page answered {status}: {rest[:120]}")
        elif route == "api" and status >= 500 and not r.get("server"):
            hard.append(f"the app's API answered {status} on {rest[:120]}")
        elif route == "api" and status >= 400 and not r.get("server"):
            soft.append(f"the app's API answered {status} on {rest[:120]}")
    for p in raw.get("pages") or []:
        if p.get("omitted"):
            w, theme = int(p.get("width") or 0), str(p.get("theme") or "light")
            soft.append(f"the picture at {IMAGE_NAMES.get(w, str(w))} width ({theme}) is larger than 2 MB, "
                        "so it is not attached")
    for c in report.console:
        soft.append(f"console.{c.get('level', 'error')}: {str(c.get('text') or '')[:200]}")
    for f in report.failed_requests:
        soft.append(f"a request failed: {str(f.get('url') or '')[:120]} ({f.get('reason', '')})")
    # A page wider than its viewport scrolls sideways on a phone — a table
    # or a long line that does not fit. The picture is the visible slice
    # and cannot show it; the renderer measures it per width (found on the
    # developer dashboard's tasks table on a phone, 2026-09-15).
    for p in raw.get("pages") or []:
        over = int(p.get("overflow") or 0)
        if over > OVERFLOW_TOLERANCE_PX:
            w = int(p.get("width") or 0)
            soft.append(f"the page runs {over} px past the edge at {IMAGE_NAMES.get(w, str(w))} width "
                        f"({w} px): something does not fit — let it wrap, or scroll it inside its own box")
    report.hard, report.soft = hard, soft
    if hard:
        report.status = "hard"
    elif not report.ready and (unapproved or "approval" in report.banner.lower()):
        report.status = "partial"
    elif soft:
        report.status = "soft"
    else:
        report.status = "ok"
    return report


def _pictures(report: RenderReport, raw: dict) -> None:
    """The renderer's pictures into the report, a left-out one skipped
    (``judge`` names it)."""
    for p in raw.get("pages") or []:
        w, theme = int(p.get("width") or 0), str(p.get("theme") or "light")
        b64 = str(p.get("jpeg_b64") or "")
        if not b64:
            continue
        try:
            base64.b64decode(b64, validate=True)
        except ValueError:
            continue
        report.images.append({"name": IMAGE_NAMES.get(w, str(w)) + ("" if theme == "light" else f"-{theme}"),
                              "width": w, "theme": theme, "bytes": int(p.get("bytes") or 0), "jpeg_b64": b64,
                              "overflow": int(p.get("overflow") or 0)})


def _keep(row: dict, report: RenderReport) -> None:
    """The report's pictures and the report beside the releases, for the
    record (``deploy_status`` reads them). Never for a picture drawn as a
    person: those go to the session that asked alone."""
    root, d = releases.agents_rel(releases.app_release_dir(row) / CHECKS_DIRNAME)
    for im in report.images:
        with contextlib.suppress(OSError, ValueError):
            safe_fs.atomic_write_beneath(root, f"{d}/{im['name']}.jpg", base64.b64decode(im["jpeg_b64"]),
                                         mkdirs=True, fsync=False)
    with contextlib.suppress(OSError):
        safe_fs.atomic_write_beneath(root, f"{d}/report.json",
                                     json.dumps(report.as_dict(images=False), indent=1).encode("utf-8"),
                                     mkdirs=True, fsync=False)


DATA_TOO_LARGE = "The app's data is too large to copy, so its own data shows empty."
NO_MEDIA = "Media files of the agent do not load in a picture drawn as a person."


async def render_tree(row: dict, tree_dir: Path, *, approved: bool, seed: bool,
                      person: str = "") -> RenderReport:
    """Render ``tree_dir`` (a release copy or a scratch copy under the row's
    release root) as the row's check instance, on a copy of the live
    database when ``seed`` (``seeds_live_data`` decides for code not live
    yet) and on empty data otherwise. ``person`` draws it as that person
    (decision 56, ``person_render``): with no egress, no line in the app's
    log, the person's own access, and nothing kept. The caller holds the
    deploy lock."""
    report = RenderReport()
    sha = await asyncio.to_thread(releases.tree_sha, tree_dir)
    if not sha:
        report.reason = "the tree has no manifest"
        return report
    async with _renderer_slot:
        with _held():
            return await _render_held(row, tree_dir, sha, report, approved=approved, seed=seed, person=person)


async def _render_held(row: dict, tree_dir: Path, sha: str, report: RenderReport, *,
                       approved: bool, seed: bool, person: str) -> RenderReport:
    """``render_tree`` inside the renderer's slot and its hold: the render
    browser made to answer first, then the check instance, then one token a
    call, each minted after the instance started."""
    ok, reason = await renderer_available()
    if not ok:
        report.reason = reason
        return report
    scratch = await asyncio.to_thread(releases.scratch_data_dir, row)
    report.seeded = seed and await asyncio.to_thread(_seed, row, scratch)
    report.egress = approved and not person
    report.person = bool(person)
    if person:
        report.notes.append(NO_MEDIA)
        if seed and not report.seeded and await asyncio.to_thread(_has_data, row):
            report.notes.insert(0, DATA_TOO_LARGE)
    started = False
    try:
        if app_sandbox.server_entry(tree_dir):
            try:
                await app_supervisor.start(row, app_supervisor.CHECK, release_dir=tree_dir,
                                           data_dir=scratch, allow_hosts=None if report.egress else [],
                                           log=not person)
                started = True
            except (app_sandbox.AppStartError, app_supervisor.AppUnavailable) as e:
                report.status = "hard"
                report.hard = [f"the server did not start: {e}"]
                return report
        else:
            await app_supervisor.start(row, app_supervisor.CHECK, release_dir=tree_dir,
                                       data_dir=scratch, log=not person)
            started = True
        path = f"/apps/{row['id']}?render={sha}"
        raw: dict | None = None
        last = ""
        for attempt in range(2):
            if attempt:
                # The run that drew the first load has ended.
                ok, last = await renderer_available()
                if not ok:
                    raw = None
                    break
            token, jti = (rp.mint(row["id"], person, row.get("agent") or "", person=True) if person
                          else rp.mint(row["id"], viewer_sub_for(row), row.get("agent") or ""))
            try:
                raw = await _call_renderer(renderer_base_url(), token, path, timeout_s=RENDER_TIMEOUT_S)
            except (httpx.HTTPError, RuntimeError, ValueError) as e:
                last = str(e) or type(e).__name__
                raw = None
                break
            finally:
                rp.release(jti)
            if raw.get("ready") or attempt == 1:
                break
            # One retry of the whole load before "never ready" counts.
        if raw is None:
            report.status = "unavailable"
            report.reason = f"the renderer failed: {last}"
            _probe["at"] = 0.0
            return report
        judge(raw, report, approved=approved)
        _pictures(report, raw)
        if not person:
            await asyncio.to_thread(_keep, row, report)
        logger.info("App render: app=%s status=%s ready=%s ms=%d", row.get("slug"), report.status,
                    report.ready, report.ms)
        return report
    finally:
        if started:
            await app_supervisor.stop(row["id"], app_supervisor.CHECK)
        await asyncio.to_thread(releases.remove_tree, scratch)


async def render_working_tree(row: dict, source_dir: Path, *, approved: bool) -> RenderReport:
    """``check_app`` and ``screenshot_app(source="working")``: a scratch copy
    of the working tree, rendered and removed, on live data only by
    ``seeds_live_data`` on the copy's own manifest (the code that runs, so
    an edit after the copy buys nothing). Takes the deploy lock."""
    from services.apps.app_deploy import working_manifest
    from services.apps.releases import _deploy_lock
    async with _ask_turn(), _deploy_lock(row["id"]):
        fresh = await asyncio.to_thread(task_store.get_app, row["id"])
        row = fresh or row
        tree = await asyncio.to_thread(copy_working_tree, row, source_dir)
        try:
            manifest, gains = await asyncio.to_thread(
                lambda: (working_manifest(row, tree), releases.held_for_a_person(row, tree)))
            # Code that waits for a person for its server (a new one, or a
            # changed one that holds secrets) runs as an unapproved manifest's
            # would: none of the approved sites.
            return await render_tree(row, tree, approved=approved and not gains,
                                     seed=seeds_live_data(row, manifest, gains))
        finally:
            await asyncio.to_thread(releases.remove_tree, tree)


def _has_data(row: dict) -> bool:
    """The app keeps a database of its own."""
    from services.apps import app_db
    return (releases.app_data_dir(row) / app_db.DB_NAME).is_file()


async def render_live(row: dict, *, approved: bool, person: str = "") -> RenderReport:
    """``screenshot_app(source="live")``: the live release, as a check
    instance on a copy of the live database; ``person`` draws it as that
    person (``render_tree``). Takes the deploy lock."""
    from services.apps.releases import _deploy_lock
    async with _ask_turn(), _deploy_lock(row["id"]):
        try:
            live = await asyncio.to_thread(releases.live_release_dir, row)
        except releases.ReleaseDamaged:
            live = None
        if live is None:
            report = RenderReport()
            report.reason = "the app has no release yet"
            return report
        return await render_tree(row, live, approved=approved, seed=True, person=person)
