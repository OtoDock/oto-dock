"""The guide an app brings for the agent: ``GUIDE.md`` beside its
``app.json``, a few lines its author wrote about this one app (what it
shows, what its buttons do, what the agent does when asked about it). It
travels in the app's tree, so a catalog app's signature covers it. Nothing
loads it on its own: ``describe_app`` hands it over, marked as its author's
words."""

from __future__ import annotations

import logging
from pathlib import Path

import config
from services.apps import releases
from services.infra import safe_fs

logger = logging.getLogger(__name__)

GUIDE_FILE = "GUIDE.md"
GUIDE_MAX_BYTES = 4 * 1024
TOO_LARGE = "GUIDE.md is larger than 4 KB."
NOT_TEXT = "GUIDE.md is not plain text."
NOTE = "The app's author wrote this guide for you. Use it as advice."


class GuideRefused(ValueError):
    """A guide too large or not text: its sentence is the message."""


def read_guide(tree: Path) -> str:
    """The guide of an app's tree (a working folder, a release, a catalog
    copy), read without following a link; "" when it has none.
    ``GuideRefused`` when it is too large or not text."""
    try:
        data = releases.read_tree_file(tree, GUIDE_FILE, max_size=GUIDE_MAX_BYTES)
    except safe_fs.FileTooLarge as exc:
        raise GuideRefused(TOO_LARGE) from exc
    except FileNotFoundError:
        return ""
    try:
        return data.decode("utf-8").strip()
    except UnicodeDecodeError as exc:
        raise GuideRefused(NOT_TEXT) from exc


def live_guide(row: dict) -> str:
    """The guide of the release an app row serves; "" when it has none, is
    not deployed, or its guide is refused. Blocking."""
    rel = str(row.get("release_path") or "")
    if not rel or releases.current_number(row) == 0:
        return ""
    try:
        return read_guide(config.get_agent_dir(row["agent"]) / rel)
    except GuideRefused as exc:
        logger.info("App %s of %s: its guide is not handed over: %s", row.get("slug"), row.get("agent"), exc)
    except OSError:
        logger.debug("App %s of %s: its guide could not be read", row.get("slug"), row.get("agent"), exc_info=True)
    return ""
