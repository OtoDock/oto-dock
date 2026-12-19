"""Characterization of what importing ``config`` does, in a fresh interpreter: the order of its
steps, and the two settings files it refuses.

The module runs at import and its settings stand in pieces it imports in place, so the order
decides values: one setting reads another, the environment is read as the module runs, a
generated secret is written to ``config.env`` as it is made. The order is held as steps (the
guards, the load of the file, the egress proxy's export, the settings, the file's mode, what is
written back, the unknown keys' warning last), never as a list of keys and never as a value: a
new setting, a version or a price changes nothing here.

The refused files: ``config.env`` as a folder, and one this account cannot read, each with its
exit and what is printed.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests.fixtures.characterization.golden_master import check_golden

PROXY = Path(__file__).resolve().parents[2]
ROOT = PROXY.parent

# Imports config and prints its steps: [step, key], the key None where a step has none.
_STEPS = r'''
import json, sys
steps = []
_STEP_OF = {"_reject_directory_config": "refuse a folder", "_reject_unreadable_config": "refuse an unreadable file",
            "dotenv_values": "load the file", "export_egress_proxy": "export the egress proxy",
            "_cfg": "read a setting", "_tighten_config_mode": "tighten the file's mode",
            "_persist_secret": "write a secret back", "_set_config_line": "write a line back",
            "unknown_config_keys": "warn of unknown keys"}

def _profile(frame, event, arg):
    step = _STEP_OF.get(frame.f_code.co_name) if event == "call" else None
    if step:
        steps.append([step, frame.f_locals.get("key")])

sys.setprofile(_profile)
import config
sys.setprofile(None)
json.dump(steps, sys.stdout)
'''


def _import(tmp_path: Path, code: str = _STEPS) -> subprocess.CompletedProcess:
    """``config`` imported on ``tmp_path``'s settings file by ``code``; nothing of the machine
    reaches it (an empty PATH, a home of its own, the container question and the call relay's
    host given)."""
    for d in ("data", "home", "bin"):
        (tmp_path / d).mkdir()
    env = {"PATH": str(tmp_path / "bin"), "HOME": str(tmp_path / "home"), "LANG": "C.UTF-8", "TZ": "UTC",
           "PYTHONPATH": f"{PROXY}{os.pathsep}{ROOT}", "RUNNING_IN_DOCKER": "false",
           "PLATFORM_CONFIG_DIR": str(tmp_path / "cfg"), "PLATFORM_DATA_DIR": str(tmp_path / "data"),
           "OTO_AUDIOSOCKET_PUBLIC_HOST": "203.0.113.7"}
    return subprocess.run([sys.executable, "-c", code], cwd=str(tmp_path), env=env,
                          capture_output=True, text=True, timeout=120, check=False)


def test_the_order_of_what_importing_config_does(tmp_path: Path) -> None:
    (tmp_path / "cfg").mkdir()
    # no secret in the file, so each is made; the address' scheme asks for a line of its own
    (tmp_path / "cfg" / "config.env").write_text("DASHBOARD_PUBLIC_URL=https://otodock.example.com\n")
    run = _import(tmp_path)
    assert run.returncode == 0, run.stderr[-4000:]
    steps = json.loads(run.stdout)
    kinds = [step for step, _ in steps]
    assert list(dict.fromkeys(kinds)) == [
        "refuse a folder", "refuse an unreadable file", "load the file", "export the egress proxy",
        "read a setting", "tighten the file's mode", "write a secret back", "write a line back",
        "warn of unknown keys"]
    assert kinds[-1] == "warn of unknown keys", "a setting is read after the warning: its key would be unknown"
    once = [k for k in kinds if k in ("load the file", "export the egress proxy", "warn of unknown keys")]
    assert len(once) == 3, once
    for at, (step, key) in enumerate(steps):
        read_before = ["read a setting", key] in steps[:at]
        if step == "write a secret back":
            assert read_before, f"{key} is made and written back before it is read"
        elif step == "write a line back":
            assert not read_before, f"{key} is read before the line the import writes for it"
            assert ["read a setting", key] in steps[at:], f"{key} is written back and not read after"


def _refused(tmp_path: Path) -> dict:
    """The exit and what is printed when the import stops at a guard."""
    run = _import(tmp_path)
    text = run.stderr.replace(str(tmp_path), "<TMP>").replace(str(ROOT), "<ROOT>")
    return {"returncode": run.returncode, "stdout": run.stdout,
            "stderr": text.replace(f"uid {os.getuid()}", "uid <UID>").splitlines()}


def test_a_config_env_that_is_a_folder_stops_the_import(tmp_path: Path) -> None:
    (tmp_path / "cfg" / "config.env").mkdir(parents=True)
    check_golden("config-import/config-env-folder", _refused(tmp_path))


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a file of any mode")
def test_a_config_env_this_account_cannot_read_stops_the_import(tmp_path: Path) -> None:
    (tmp_path / "cfg").mkdir()
    cfg = tmp_path / "cfg" / "config.env"
    cfg.write_text("PROXY_PORT=8400\n")
    cfg.chmod(0)
    try:
        check_golden("config-import/config-env-unreadable", _refused(tmp_path))
    finally:
        cfg.chmod(0o600)


def test_the_retired_idle_key_is_named_at_the_start(tmp_path: Path) -> None:
    """``DIRECT_SESSION_TIMEOUT`` never changed anything and no component
    reads it: an install whose file still sets it reads the start's line of
    keys nothing reads, which names it, and the idle setting beside it is
    not named."""
    (tmp_path / "cfg").mkdir()
    (tmp_path / "cfg" / "config.env").write_text(
        "DIRECT_SESSION_TIMEOUT=900\nPERSISTENT_SESSION_TIMEOUT=900\n")
    run = _import(tmp_path, "import config")
    assert run.returncode == 0, run.stderr[-4000:]
    (line,) = [ln for ln in run.stderr.splitlines() if "sets keys no OtoDock component reads" in ln]
    assert line.endswith("reads: DIRECT_SESSION_TIMEOUT (a misspelt key is silently ignored; "
                         "config.env.example lists every key).")
