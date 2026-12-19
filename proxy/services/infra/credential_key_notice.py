"""The admins are told once when the key to the stored passwords and
sign-ins needs them (``storage.identity.credential_keys.settle_at_start``):
it could not be saved in the settings file, the key the record names is
missing from it, a restore brought values no key in it opens, it is set in
the environment alone, or stored values open with no key of the install. Each reason is told once, told again only when
the reasons change, and the mark is cleared when none holds."""

from __future__ import annotations

import asyncio

import config
from storage import database as task_store
from storage.identity import credential_keys

#: The platform setting that names the reasons the admins were told.
FLAG = "credential_key_told"
_KEY = credential_keys.KEY_NAME


def _settings_file() -> str:
    """The settings file as an admin finds it. In a container the server
    cannot see its name on the host: .env in an install's folder,
    config.env in an install from source."""
    if config.RUNNING_IN_DOCKER:
        return ".env in the install's folder (config.env in an install from source)"
    return str(config._config_env)


def _notice(reason: str, unopened: int) -> tuple[str, str]:
    where = _settings_file()
    if reason == credential_keys.UNWRITABLE:
        fix = ("On the Docker host, run chmod 600 on that file, and do not mount it read-only."
               if config.RUNNING_IN_DOCKER else "The account OtoDock runs as must own that file.")
        return ("OtoDock could not save its new key", (
            f"OtoDock could not save the new key to the stored passwords and sign-ins in {where}. Nothing has "
            f"changed, and everything works as before. {fix} Then restart OtoDock."))
    if reason == credential_keys.LOST:
        return ("The key to the stored passwords is missing", (
            f"The line {_KEY} is missing from {where}. Stored passwords and sign-ins do not open until it is "
            "back. OtoDock makes no new key meanwhile. Copy the line from a backup's env file, or from "
            ".env.after-update in the newest backups/upgrade folder. Then restart OtoDock. If no copy is left, "
            "add the line with a new random value of 32 characters or more. Then restart, and enter the "
            "passwords and sign-ins again."))
    if reason == credential_keys.RESTORED:
        return ("The key to the stored passwords is missing", (
            f"No key in {where} can open some of the passwords and sign-ins restored from a backup. OtoDock makes "
            f"no new key meanwhile. Copy the line {_KEY} from the backup's env file into {where}. If the backup's "
            f"env file has no such line, add the line {_KEY} with the value of its JWT_SECRET. Then restart OtoDock. "
            "Without the backup's env file, add the line with a new random value of 32 characters "
            "or more. Then restart, and enter those passwords and sign-ins again."))
    if reason == credential_keys.ENVIRONMENT:
        return ("No backup holds the key", (
            f"The key to the stored passwords and sign-ins is set in OtoDock's environment, and not in {where}. "
            f"A backup copies that file, so no backup holds the key. Add the line {_KEY} with the same value to "
            "that file. Then restart OtoDock."))
    return ("Some stored passwords do not open", (
        f"{unopened} stored passwords or sign-ins cannot be opened with any key of this install. They stay as they "
        f"are, and everything else works. Their key is an older value of the {_KEY} line, an earlier JWT_SECRET, or "
        f"a restored backup's key. If you have it, add it at the end of that line in {where}, after a "
        "comma. Then restart OtoDock. If you do not, enter those passwords and sign-ins again."))


async def tell_admins() -> str | None:
    """At a start (``startup_jobs._boot_continue``), after the key was settled:
    every admin is told each reason not told before. None when there is
    nothing new to tell."""
    settled = credential_keys.last_settled
    if settled is None:
        return None
    now = {f"{r}:{settled.unopened}" if r == credential_keys.UNOPENED else r for r in settled.reasons}
    told = set(filter(None, ((await asyncio.to_thread(task_store.get_platform_setting, FLAG)) or "").split(",")))
    if now == told:
        return None
    from services.notifications import notification_manager
    for mark in sorted(now - told):
        title, body = _notice(mark.split(":", 1)[0], settled.unopened)
        await notification_manager.fire_notification(
            title=title, body=body, severity="warning", scope="admin",
            source="platform", source_id=f"credential-key/{mark.split(':', 1)[0]}",
        )
    await asyncio.to_thread(task_store.set_platform_setting, FLAG, ",".join(sorted(now)))
    return f"the admins told of the key: {', '.join(sorted(now - told))}" if now - told else None
