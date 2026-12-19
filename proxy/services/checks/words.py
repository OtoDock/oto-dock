"""What a check does, in the sentences a person reads. The card that saves
an agent's check (``api/cards/actions_self_config``), the Checks page's
offer of a check from the catalog and the install, update and department
dialogs take them from here."""

from __future__ import annotations

from core.plain_words import one_line

#: An agent's check's script runs inside each session the check judges, with
#: that session's own identity, files and role, never above a manager's
#: (``script_kind.role_ceiling``): no person's role is read for it.
SCRIPT_LINE = "Its script runs in each chat or task it checks, on that chat's files. It has a manager's role at most."
#: A judge that lists no tool, or one the catalog's summary of a check
#: describes (it names no tool).
JUDGE_LINE = "A judge reads the work."
#: An offer's line for a schema section (the card shows the schema itself).
SCHEMA_LINE = "It checks that the answer has the right form."
#: The places a check applies to, as ``documents.APPLIES`` orders them.
PLACES = ("chats", "tasks", "delegations")


def tool_labels(names: list[str]) -> list[str]:
    """A judge's tools by the label of the installed tool, else by name in
    quotes (``quoted``): a name the platform does not know is the agent's."""
    from services.cards.actions import quoted
    from services.mcp import mcp_registry
    shown = []
    for n in names:
        manifest = mcp_registry.get_manifest(n)
        shown.append(one_line(manifest.label or manifest.name) if manifest else quoted(n))
    return shown


def summary_of(doc: dict) -> dict:
    """A check's document in the shape of the catalog's summary of a check,
    with its judge's tools."""
    handler, judge = doc.get("handler"), doc.get("judge")
    return {"sections": [s for s in ("schema", "script", "handler", "judge") if doc.get(s)],
            "applies": list(doc.get("applies") or PLACES),
            "handler_app": str(handler.get("app") or "") if isinstance(handler, dict) else "",
            "judge_tools": [str(n) for n in judge.get("mcps") or []] if isinstance(judge, dict) else []}


def run_lines(summary: dict) -> list[str]:
    """What a check runs, one sentence a line: its script, the app that
    handles it, its judge (``summary_of``, or the catalog's summary)."""
    from services.cards.actions import joined, quoted
    sections = set(summary.get("sections") or [])
    lines = []
    if "script" in sections:
        lines.append(SCRIPT_LINE)
    if "handler" in sections:
        lines.append(f"It wakes the app {quoted(one_line(summary.get('handler_app') or ''))} with the work.")
    if "judge" in sections:
        tools = tool_labels(list(summary.get("judge_tools") or []))
        lines.append(f"Its judge may use {joined(tools)}." if tools else JUDGE_LINE)
    return lines


def check_words(summary: dict) -> str:
    """A check as an offer shows it: what it runs, its schema, and where it
    applies when that is fewer places than all."""
    from services.cards.actions import joined
    lines = run_lines(summary)
    if "schema" in set(summary.get("sections") or []):
        lines.append(SCHEMA_LINE)
    places = [p for p in PLACES if p in (summary.get("applies") or PLACES)]
    if 0 < len(places) < len(PLACES):
        lines.append(f"It applies to {joined(places)} only.")
    return " ".join(lines)
