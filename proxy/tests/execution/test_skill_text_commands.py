"""A command written in a skill's text never runs by itself: every Claude
Code start, on the platform, a compute machine and a paired computer, runs
with ``disableSkillShellExecution`` in its settings, so the CLI puts a
placeholder where the skill's text holds a ``!`` block or an inline ``!``
command. The one builder of every start's settings carries it
(``cli_start_settings``); a start that loses it fails here."""

from __future__ import annotations

import pytest

cli_start_settings = pytest.importorskip("core.layers.cli.cli_start_settings")


@pytest.mark.parametrize("status_line, start_parts, inner_sandbox_off", [
    (False, 0, True),     # a headless session in the platform's sandbox
    (True, 3, True),      # a terminal there
    (False, 0, False),    # a headless session on a paired computer
    (True, 3, False),     # a terminal on a paired computer
])
def test_every_start_keeps_a_skills_text_from_running_a_command(status_line, start_parts, inner_sandbox_off):
    out = cli_start_settings.settings(
        lambda name: f"python3 -I /hooks/{name}", gate_timeout=3600, stop_timeout=3600, deny=None,
        status_line=status_line, start_parts=start_parts, inner_sandbox_off=inner_sandbox_off)
    assert out["disableSkillShellExecution"] is True
