"""The MCP sync on this machine: a ``sync_mcps`` frame installs, updates and removes the
platform's MCPs (one frame at a time, its egress forgotten when it ends), and
``sync_mcps_verify`` checks what is installed against its source."""

import asyncio
import contextlib
import functools
import logging
import re
import shutil
import sys
import uuid
from typing import TYPE_CHECKING

from ..config import atomic_replace, force_rmtree
from .mcp_install_support import (
    COMMUNITY_ALONE,
    PRESERVED_SUBDIRS,
    InstallFailed,
    _fix_shebangs_after_swap,
    _fix_windows_exe_paths_after_swap,
    _force_remove_or_quarantine,
    _is_transient_lock,
    _scan_installed_mcps,
    _uv_bin_if_present,
    _warm_one_mcp,
    _write_runtime_marker,
    begin_sync,
    end_sync,
    install,
    install_failure_cause,
    kept_categories,
    mcp_python_spec,
    rescue_preserved,
    settle_pin,
    verify_installed,
)

if TYPE_CHECKING:
    from ..transport.ws_client import SatelliteWSClient

logger = logging.getLogger("satellite")


# Category directories the platform ships MCPs under (``mcps/<category>/<name>``
# on both sides). ``sync_mcps`` takes the category from the wire spec and uses
# it as a path component, so it is allow-listed rather than slug-checked: an
# unknown value must never create a fresh top-level directory under mcps_dir.
# Every platform MCP is ``core``; ``custom`` and ``community`` are the
# operator-installed and catalog trees.
MCP_CATEGORIES = frozenset({"core", "custom", "community"})


_SOURCE_BUILD_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


def _source_build_of(spec: dict) -> list[str]:
    """The ``source_build`` list of a sync spec: the package names the
    installer may build from source when a wheels-only resolve fails on them,
    each a plain distribution name (the installer's own rule); anything else
    is dropped, a missing or malformed field is the empty list (an older
    proxy)."""
    raw = spec.get("source_build")
    if not isinstance(raw, list):
        return []
    return [e for e in raw if isinstance(e, str) and _SOURCE_BUILD_RE.fullmatch(e)]


def _ends_sync(handler):
    """A ``sync_mcps`` handler, one frame at a time on this machine, that
    forgets what its frame said of its builds' egress when it ends, however
    it ends (``end_sync``). The egress is one value for the machine, so the
    lock is its owner's rule: the platform lets go of a machine while it
    still builds (its own restart, a build past its budget, a request that
    ended early), and a second frame then waits for the first instead of
    clearing the value under its build or building the same tool beside it."""
    @functools.wraps(handler)
    async def run(self, msg: dict, ws: "SatelliteWSClient") -> None:
        async with self._sync_frames:
            try:
                await handler(self, msg, ws)
            finally:
                await asyncio.to_thread(end_sync, self.config)
    return run


class McpSyncMixin:
    """The tools a session needs, installed and checked on this computer."""

    @_ends_sync
    async def sync_mcps(self, msg: dict, ws: "SatelliteWSClient") -> None:
        """Install / update / remove MCPs per a batched platform directive.

        Payload shape (built by proxy/core/remote/remote_start_payload.py):
            {
              command_id: str,
              mcps_to_install: [
                {name, category, source, manifest_data,
                 tarball_b64, version_hash}
              ],
              mcps_to_remove: [name, …],
            }

        For each install:
          1. Write `.install-in-progress-{name}` marker.
          2. Extract tarball into `{mcps_dir}/{category}/{name}.new/`.
          3. Run the shared `mcp_installer.install_mcp` with progress
             callbacks streamed to the platform over WS.
          4. Verify `compute_version_hash` matches the expected hash.
          5. Atomic `os.replace` over existing dir, preserving
             `keys/`, `config/`, `screenshots/` (platform-agnostic user data).
          6. Remove marker.
        Failure: drop `.new`, emit `phase=failed`, keep old version.

        Removes: delete `{mcps_dir}/{category}/{name}/`.

        A spec with ``pin`` (the platform's own install) has its staged
        folder settled to the version the build read back before step 4
        (``settle_pin``), and every result names that version
        (``resolved_version``). The install's own compute machine
        (``own_tools``) installs and removes in ``community`` alone and holds
        the frame's ``egress`` for its builds (``begin_sync``) until the
        frame ends (``_ends_sync``).
        """
        import base64 as _b64
        import io
        import tarfile

        from .._vendored import mcp_installer

        command_id = msg.get("command_id", "")
        to_install = msg.get("mcps_to_install", []) or []
        to_remove = msg.get("mcps_to_remove", []) or []
        # The install's own compute machine keeps the community tools alone,
        # and its builds go where the platform's frame says.
        kept = await asyncio.to_thread(begin_sync, self.config, msg)

        results: dict[str, dict] = {}

        # name + category become path components under mcps_dir (install
        # extract, atomic replace, and rmtree on removal) — the same slug
        # gate every file_push path applies, or a crafted spec gets a
        # write/delete primitive outside the MCPs tree that auth_paths
        # deliberately withholds from the proxy. The category must be one
        # the platform actually ships (MCP_CATEGORIES): rejecting a real one
        # silently drops the MCP from every session on this machine.
        from ..host import auth_paths

        def _bad_mcp_ref(name: str, category: str = "custom") -> str | None:
            if not auth_paths.is_safe_slug(name):
                return f"unsafe mcp name: {name!r}"
            if category not in MCP_CATEGORIES:
                return f"unsafe mcp category: {category!r}"
            return None if kept is None or category in kept else COMMUNITY_ALONE

        async def _progress(ev: dict) -> None:
            # Forward progress events upstream so the pump can surface them
            # as SYSTEM events in the chat.
            try:
                await ws.enqueue_send({
                    "type": "mcp_install_progress",
                    "command_id": command_id,
                    **ev,
                })
            except Exception:
                logger.exception("progress forward failed")

        preserve_subdirs = PRESERVED_SUBDIRS

        # Pre-warm freshly-installed MCPs (cold-start mitigation). Kicked as
        # background tasks right after each successful install so an MCP warms
        # while the NEXT
        # one installs (pipelined), then gathered before the ack. Warm-ups are
        # import/IO-bound (not CPU-bound), so concurrency is a flat 8 — with the
        # short per-MCP timeout this keeps the gather to ~1-2 waves (~10-20s)
        # instead of the old min(4,cpu) × 20s serialization (~4 min on a laptop).
        warm_tasks: list[asyncio.Task] = []
        warm_sem = asyncio.Semaphore(8)

        # --- Installs / updates ---
        for spec in to_install:
            name = spec.get("name", "")
            category = spec.get("category") or "custom"
            if err := _bad_mcp_ref(name, category):
                logger.warning("sync_mcps: rejected install spec — %s", err)
                results[name or "?"] = {"status": "error", "error": err}
                continue
            tarball_b64 = spec.get("tarball_b64", "")
            expected_hash = spec.get("version_hash", "")
            source = spec.get("source", "")
            target_root = self.config.mcps_dir / category / name
            new_root = self.config.mcps_dir / category / (name + ".new")
            marker = self.config.mcps_dir / category / (f".install-in-progress-{name}")
            marker.parent.mkdir(parents=True, exist_ok=True)

            try:
                marker.write_text(expected_hash or "pending")
                # Wipe any stale ``.new/`` from a previous failed install.
                # Critical on Windows where AV-held handles cause silent
                # rmtree failure with ignore_errors=True, leaving a broken
                # venv that the next install would extract over.
                #
                # Windows quirk: a zombie python.exe from a previous crashed
                # `uv venv` / `python -m venv` keeps an exclusive handle on
                # ``venv\Scripts\python.exe``, blocking rmtree even with
                # cmd.exe rmdir fallback. Workaround: if rmtree raises, RENAME
                # the held dir to a quarantine path with a uuid suffix —
                # Windows allows renaming open files even when delete is
                # blocked — then proceed with a fresh ``.new/``. The
                # quarantine dir is GC'd by the satellite startup sweep
                # (next reboot releases the handles).
                if new_root.is_dir():
                    rescue_preserved(new_root)  # a swap that stopped: its keys and data
                _force_remove_or_quarantine(
                    new_root,
                    self.config.mcps_dir / category /
                    f".quarantine-{name}-{uuid.uuid4().hex[:8]}",
                    label=name,
                )
                new_root.mkdir(parents=True, exist_ok=True)

                # Extract the tarball into .new/
                tarbytes = _b64.b64decode(tarball_b64)
                with tarfile.open(fileobj=io.BytesIO(tarbytes), mode="r:gz") as tar:
                    from ..host import auth_paths
                    auth_paths.unpack_tarball(tar, new_root)

                # Sanity-check the extract — manifest.json is required for
                # every MCP, so missing it after extract means the tarball
                # was empty / corrupted / silently filtered by the OS
                # (Defender quarantine on Windows). Catching it here surfaces
                # a clear root-cause error instead of failing two steps
                # later with cryptic "requirements.txt not found" from uv.
                if not (new_root / "manifest.json").is_file():
                    raise RuntimeError(
                        f"tarball extracted but manifest.json missing at "
                        f"{new_root / 'manifest.json'} — tarball may be "
                        f"corrupt or Windows Defender quarantined extracted "
                        f"files. tarball size: {len(tarbytes)} bytes."
                    )

                # Run pip/npm in the .new dir. Emit progress as phase steps.
                await _progress({"mcp": name, "phase": "deps", "pct": 10, "message": "starting install"})
                # Pass sys.executable as python_bin — the default "python3"
                # doesn't exist on Windows (only python.exe / py.exe do).
                # sys.executable is the satellite venv's python, available
                # on every platform we run on.
                # The packages the manifest allows to build from source
                # (everything else installs from wheels only): the proxy's
                # spec carries the list; an older proxy sends none.
                source_build = _source_build_of(spec)
                # A fresh venv runs on this satellite's own Python, never on
                # whatever python3 comes first on the service's PATH.
                python_spec = mcp_python_spec()
                # On a compute machine the tool runs in the platform's
                # sandbox: its Python must be one the sandbox binds (a
                # community tool's a uv-managed one in its own folder, pinned
                # by version: a path pin would keep the image's), and every
                # step of its build runs in that sandbox too.
                roots = None
                compute = self.config if self.compute else None
                if compute is not None:
                    from . import sandbox_host
                    sandbox_host.note_hosted(bool(msg.get("hosted")))
                    roots = sandbox_host.interpreter_roots(compute, new_root)
                    if mcp_installer.is_community(new_root):
                        python_spec = f"{sys.version_info[0]}.{sys.version_info[1]}"
                r = await install(
                    new_root, spec.get("runtime", ""), source, compute=compute,
                    progress_cb=_progress,
                    uv_bin=_uv_bin_if_present(),
                    python_bin=sys.executable,
                    source_build=source_build,
                    python_spec=python_spec,
                    sandbox_roots=roots,
                )
                # Retry past a TRANSIENT Windows file lock: a real-time AV
                # scanner holding a freshly-written file open blocks uv/pip's
                # rename → "Access is denied" (os error 5). It's timing-
                # dependent (the same build succeeds on another run), so wipe
                # the partial venv and retry past the scan window. Mirrors
                # force_rmtree / atomic_replace, which already retry the delete
                # and swap for the same reason. Heavy MCPs (many native .pyd
                # files = lots of scanning) are the ones that hit it. Never on
                # a compute machine (the platform's Linux image, no scanner):
                # the retry is decided by the build's own output.
                _lock_retry = 0
                while (compute is None and not r.ok and _lock_retry < 3
                       and _is_transient_lock(r.log or "")):
                    _lock_retry += 1
                    logger.warning(
                        "sync_mcps install %s: transient file lock (likely AV) "
                        "— retry %d/3", name, _lock_retry,
                    )
                    await _progress({
                        "mcp": name, "phase": "deps", "pct": 30,
                        "message": (
                            "file locked by another process (likely antivirus) "
                            f"— retry {_lock_retry}/3"
                        ),
                    })
                    with contextlib.suppress(OSError):
                        force_rmtree(new_root / "venv")
                    await asyncio.sleep(2.0 * _lock_retry)
                    r = await install(
                        new_root, spec.get("runtime", ""), source, compute=compute,
                        progress_cb=_progress,
                        uv_bin=_uv_bin_if_present(),
                        python_bin=sys.executable,
                        source_build=source_build,
                        python_spec=python_spec,
                        sandbox_roots=roots,
                    )
                if not r.ok:
                    raise InstallFailed(install_failure_cause(r.log or ""))
                # The version the build read back, pinned into the staged
                # folder first when the platform's own install asked (``pin``).
                resolved = await asyncio.to_thread(settle_pin, spec, new_root, source, r)

                # Verify hash. Soft-warn on mismatch; satellite still keeps
                # the install (it works — the hash only keys the sync diff).
                # A persistent mismatch here means the platform will re-ship
                # this MCP on EVERY session (the diff compares the platform's
                # hash against ours), so it must be investigated, not ignored:
                # it indicates the install mutated a hashed file in a way the
                # platform's own install didn't (the canonical package.json
                # rewrite exists precisely to prevent that).
                if expected_hash and r.version_hash != expected_hash:
                    logger.warning(
                        "hash mismatch for %s: expected=%s actual=%s — the "
                        "platform will re-ship this MCP every session until "
                        "the hashes converge",
                        name, expected_hash, r.version_hash,
                    )

                # Preserve per-MCP user data (keys, config, screenshots) by
                # moving the preserved subdirs from the OLD dir into .new before
                # the atomic replace. Track what we moved so we can put it back
                # if the swap is blocked and we keep the old version.
                moved_subdirs: list[str] = []
                try:
                    if target_root.exists():
                        for sub in preserve_subdirs:
                            src = target_root / sub
                            if src.exists():
                                dst = new_root / sub
                                if dst.exists():
                                    shutil.rmtree(dst, ignore_errors=True)
                                shutil.move(str(src), str(dst))
                                moved_subdirs.append(sub)
                        # Robustly clear the OLD dir before the swap. A plain
                        # ignore_errors rmtree SILENTLY leaves it behind on
                        # Windows when a previous session's MCP still holds its
                        # venv python.exe; quarantine-aside on lock so the swap
                        # has a clear target. (preserve_subdirs already moved.)
                        _force_remove_or_quarantine(
                            target_root,
                            self.config.mcps_dir / category /
                            f".quarantine-{name}-{uuid.uuid4().hex[:8]}",
                            label=name,
                        )

                    # Atomic swap (.new → final). atomic_replace retries
                    # os.replace to ride out the brief AV/Defender handle window
                    # on Windows; the old dir was just cleared above.
                    atomic_replace(new_root, target_root)
                    # Post-swap path fixes for venv entry-points whose absolute
                    # interpreter path was baked at install time (Linux shebangs
                    # in venv/bin; Windows distlib .exe wrappers in
                    # venv/Scripts). Without these the entry-point fails on every
                    # spawn (Linux `bad interpreter` / Windows WinError 2).
                    _fix_shebangs_after_swap(new_root, target_root)
                    _fix_windows_exe_paths_after_swap(new_root, target_root)
                except Exception as swap_err:
                    # The swap could not replace the live install — almost always
                    # because the OLD version's MCP process is still running and
                    # holds its files (Windows blocks BOTH delete and rename →
                    # WinError 5). If a healthy old version is still in place,
                    # KEEP it: the session uses the working old version and we
                    # DEFER the update, instead of excluding the MCP and
                    # rebuilding it (~70s) on every later session. Restore any
                    # preserved subdirs we moved into .new, then drop .new. A
                    # genuine failure (no usable old version) re-raises to the
                    # outer handler → reported as an error/exclusion.
                    if not (target_root.exists() and (target_root / "manifest.json").is_file()):
                        raise
                    for sub in moved_subdirs:
                        try:
                            src = new_root / sub
                            dst = target_root / sub
                            if src.exists() and not dst.exists():
                                shutil.move(str(src), str(dst))
                        except OSError:
                            logger.warning(
                                "%s: could not restore preserved '%s' after "
                                "deferred update", name, sub,
                            )
                    with contextlib.suppress(OSError):
                        force_rmtree(new_root)
                    with contextlib.suppress(OSError):
                        marker.unlink()
                    try:
                        old_hash = mcp_installer.compute_version_hash(target_root)
                    except OSError:
                        old_hash = ""
                    logger.warning(
                        "sync_mcps: update swap for %s blocked (in use) — keeping "
                        "existing version, deferring update: %s", name, swap_err,
                    )
                    await _progress({
                        "mcp": name, "phase": "done", "pct": 100,
                        "message": "kept existing version (update deferred — in use)",
                    })
                    results[name] = {
                        "status": "deferred",
                        "version_hash": old_hash,
                        "error": f"{type(swap_err).__name__}: {swap_err}",
                    }
                    continue

                with contextlib.suppress(OSError):
                    marker.unlink()
                # A venv made on this satellite's Python (or a floor the
                # package asked for) is reconciled already: the boot's check
                # leaves it alone. After the swap, which replaces the folder.
                if spec.get("runtime") == "python" and getattr(r, "venv_python", ""):
                    _write_runtime_marker(target_root, python=f"{sys.version_info[0]}.{sys.version_info[1]}")
                await _progress({"mcp": name, "phase": "done", "pct": 100, "message": "installed"})
                results[name] = {"status": "ok", "version_hash": r.version_hash,
                                 **({"resolved_version": resolved} if resolved else {})}
                # Pre-warm in the background so it overlaps the next install.
                # Never on a compute machine: the warm-up starts the tool's own
                # command with no sandbox, and a session's start of it, in the
                # session's sandbox, is the check there.
                if not self.compute:
                    warm_tasks.append(
                        asyncio.create_task(_warm_one_mcp(target_root, name, warm_sem))
                    )
            except Exception as e:
                logger.exception("sync_mcps install %s failed", name)
                # Clean up .new and marker; leave any old version intact.
                # Use force_rmtree (not ignore_errors=True) so a Windows
                # AV-held handle is retried — otherwise a partial .new
                # survives and corrupts the next install attempt.
                try:
                    force_rmtree(new_root)
                except OSError:
                    logger.warning(
                        "%s: failed to wipe stale .new dir at %s — "
                        "next install attempt may fail with broken state",
                        name, new_root,
                    )
                with contextlib.suppress(OSError):
                    marker.unlink()
                err = str(e) if isinstance(e, InstallFailed) else f"{type(e).__name__}: {e}"
                await _progress({"mcp": name, "phase": "failed", "pct": 100, "message": err, "error": err})
                results[name] = {"status": "error", "error": err}

        # --- Removals ---
        # A platform from 1.7.1 sends only MCPs it no longer ships and says
        # so with ``remove_any_category``: those go from any category. An
        # older platform also names MCPs a session merely left out, so
        # without the flag ``core`` stays untouched as before.
        categories = kept or (("core", "custom", "community") if msg.get("remove_any_category")
                              else ("custom", "community"))
        for name in to_remove:
            if err := _bad_mcp_ref(name, categories[0]):
                logger.warning("sync_mcps: rejected removal — %s", err)
                results[name or "?"] = {"status": "error", "error": err}
                continue
            removed = False
            for cat in categories:
                d = self.config.mcps_dir / cat / name
                if d.is_dir():
                    try:
                        shutil.rmtree(d)
                        removed = True
                        logger.info("sync_mcps: removed %s/%s", cat, name)
                        break
                    except OSError as e:
                        logger.warning("failed to remove %s: %s", d, e)
            results[name] = {"status": "removed" if removed else "not_found"}

        # --- Pre-warm gather ---
        # Wait for the pipelined warm-ups to finish before acking, so the
        # proxy's install_done (which awaits this ack) only fires once every
        # freshly-installed MCP has been booted + checked. One aggregate
        # "verifying" progress event lets the dashboard show "Checking MCPs…"
        # for the tail; per-MCP warm-up stays silent (status rides in the ack).
        if warm_tasks:
            await _progress({"phase": "verifying", "pct": 100, "message": "Checking MCPs…"})
            warm_outcomes = await asyncio.gather(*warm_tasks, return_exceptions=True)
            for outcome in warm_outcomes:
                if isinstance(outcome, BaseException):
                    logger.warning("warm-up task crashed: %r", outcome)
                    continue
                warm_name, warm_status = outcome
                if warm_name in results:
                    results[warm_name]["warmup"] = warm_status

        installed = _scan_installed_mcps(self.config.mcps_dir)
        await ws.enqueue_send({
            "type": "ack",
            "command_id": command_id,
            "status": "ok",
            "results": results,
            "installed_mcps": installed,
        })

    async def sync_mcps_verify(self, msg: dict, ws: "SatelliteWSClient") -> None:
        """Compute version hashes for all installed MCPs and return them.

        Called by the platform on reconnect to detect MCPs left in
        half-installed state (marker present) or that have drifted from the
        last-known version_hash. The platform queues re-install for any
        mismatches on the next session warmup. The walk hashes every tool's
        source, so it runs off the loop (``verify_installed``).
        """
        out = await asyncio.to_thread(verify_installed, self.config.mcps_dir, kept_categories(self.config))
        await ws.enqueue_send({
            "type": "ack",
            "command_id": msg.get("command_id", ""),
            "status": "ok",
            "mcps": out,
        })
