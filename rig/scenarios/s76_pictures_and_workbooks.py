"""The file tools and the picture tool on a fresh install: a background removed
inside a box, the picture tool's options and an earlier version's model word, and a
workbook with another kind's name. Each answer comes from the tool itself: no vendor
is asked and nothing is spent."""
from __future__ import annotations

import base64
import contextlib

from lib import png
from lib.chat import script, tool_rows, tool_said
from lib.scenario import CheckFailed, check, scenario
from lib.tools import tool_on
from run import ENGINES

CLAUDE, CLAUDE_MODEL = ENGINES["claude"]

# A sample photo: a warm square on a cool background, and the box drawn around it.
PHOTO, CUT = "rig-photo.png", "rig-photo-cut.png"
PHOTO_SIZE = (96, 64)
BOX = (24, 16, 48, 32)  # x, y, width, height

# The picture tool, and the option its list must hold. A model name no list has
# makes the tool answer with its list, before any key is read. Every call also
# names an aspect ratio no list has, so the tool's argument check refuses it
# before any vendor is asked, with or without a key: its answer lists the model
# only when the model was not taken.
PICTURE_TOOL = "image-gen-mcp"
OPTION = "nano-banana-3"
NO_SUCH_MODEL = "rig-no-such-model"
NO_SUCH_RATIO = "rig-no-such-ratio"
# Released 2.0.0's option, which an agent may still hold: the tool runs it as OPTION.
EARLIER_OPTION = "nano-banana"
# The words of a tool's argument check (``mcps/_shared/tool_args.py``).
ONE_OF = "must be one of"

# A new workbook under another kind's name (``file-tools-mcp/excel.py``).
WORKBOOK = "rig-report"
NOTHING_SAVED = "Nothing saved:"
SAVE_AS = "Save it as"


def sample_photo() -> bytes:
    width, height = PHOTO_SIZE
    x, y, w, h = BOX
    rows = []
    for row in range(height):
        rows.append([(200, 60, 40) if x + 8 <= col < x + w - 8 and y + 6 <= row < y + h - 6
                     else (70 + row, 120, 180 - col // 2) for col in range(width)])
    return png.make(rows)


def outside_the_box(data: bytes, size: tuple[int, int], box: tuple[int, int, int, int]) -> str:
    """What is wrong with a picture cut inside ``box``: its size when it is not the
    photo's, else the pixels outside the box that are not see-through. "" when none."""
    width, height, opacity = png.read(data)
    if (width, height) != size:
        return f"the cut picture is {width}x{height}, the photo {size[0]}x{size[1]}"
    x, y, w, h = box
    seen = [(col, row, a) for row, line in enumerate(opacity) for col, a in enumerate(line)
            if a and not (x <= col < x + w and y <= row < y + h)]
    if seen:
        col, row, a = seen[0]
        return f"{len(seen)} pixel(s) outside the box are not see-through, the first at ({col}, {row}) with opacity {a}"
    return ""


def _workspace(ctx, name: str) -> str:
    """A file of the owner's workspace as the agents folder names it."""
    return f"users/{ctx.owner.username}/workspace/{name}"


def _remove(ctx, *names: str) -> None:
    """Files an earlier run left, removed as the files page removes them."""
    for name in names:
        ctx.owner.call("POST", f"/v1/agents/{ctx.agent}/delete", {"path": _workspace(ctx, name)})


def _one_call(ctx, words: str, *steps: dict) -> list[dict]:
    chat = ctx.owner.chat(ctx.agent, engine=CLAUDE, model=CLAUDE_MODEL, text=f"{words} {script(*steps)}")
    try:
        chat.wait_done(timeout=300)
        return chat.rows()
    finally:
        chat.close()


@scenario("picture-cut-in-a-box", needs=("turn-claude",),
          about="A background removed inside a box leaves the rest of the photo see-through, at its size.")
def picture_cut_in_a_box(ctx, broken: bool = False):
    """A background removed inside a box keeps the photo's size, and the picture is
    see-through outside the box. Broken: the call names a colour behind the subject,
    so nothing of the picture is see-through."""
    folder = f"/users/{ctx.owner.username}/workspace"
    x, y, w, h = BOX
    op = {"op": "remove_background", "x": x, "y": y, "width": w, "height": h}
    if broken:
        op["background_color"] = "white"
    _remove(ctx, CUT)
    photo = base64.b64encode(sample_photo()).decode()
    rows = _one_call(
        ctx, "Cut the subject out.",
        {"tool": "shell", "input": {"command": f"mkdir -p {folder} && echo {photo} | base64 -d > {folder}/{PHOTO}"}},
        {"tool": "edit_image", "input": {"path": f"{folder}/{PHOTO}", "output_path": f"{folder}/{CUT}",
                                         "operations": [op]}},
        {"text": "Cut."})
    steps = tool_rows(rows, "edit_image")
    check(steps, "edit_image was never called")
    check(not steps[-1].get("is_error"), tool_said(steps[-1], "edit_image"))
    status, data, _ = ctx.owner.raw("GET", f"/v1/agents/{ctx.agent}/files/{_workspace(ctx, CUT)}?download=true")
    check(status == 200, f"the cut picture answered {status}: {data[:200]!r}")
    try:
        wrong = outside_the_box(data, PHOTO_SIZE, BOX)
    except png.NotAPicture as exc:
        raise CheckFailed(f"the cut picture: {exc}") from None
    check(not wrong, wrong)
    return f"{PHOTO_SIZE[0]}x{PHOTO_SIZE[1]}, see-through outside the box {w}x{h} at ({x}, {y})"


@contextlib.contextmanager
def _given(ctx):
    """The picture tool given to the agent for the block, as an admin gives it on the
    tool's page: an agent sees this one only through an instance. It holds no key."""
    made = ctx.owner.ok("POST", f"/v1/admin/mcps/{PICTURE_TOOL}/instances",
                        {"instance_name": "rig", "field_values": {}, "agents": [ctx.agent]})
    try:
        yield
    finally:
        ctx.owner.call("DELETE", f"/v1/admin/mcps/{PICTURE_TOOL}/instances/{made['id']}")


def _refused_picture(ctx, model: str) -> tuple[dict, str]:
    """The picture tool's step and answer for a call its argument check refuses."""
    with _given(ctx), tool_on(ctx, PICTURE_TOOL):
        rows = _one_call(ctx, "Draw a lighthouse.",
                         {"tool": "generate_image", "input": {"prompt": "A lighthouse at dusk", "model": model,
                                                              "aspect_ratio": NO_SUCH_RATIO}},
                         {"text": "Asked."})
    steps = tool_rows(rows, "generate_image")
    check(steps, "generate_image was never called")
    answer = str(steps[-1].get("tool_result") or "")
    check(f"aspect_ratio {ONE_OF} " in answer, tool_said(steps[-1], "generate_image"))
    return steps[-1], answer


@scenario("picture-tool-options", needs=("turn-claude",),
          about="The picture tool offers Nano Banana 3.")
def picture_tool_options(ctx, broken: bool = False):
    """The picture tool lists nano-banana-3 among the models it takes, in its own
    answer to a model it does not have. Broken: the call names a model it takes, so
    the tool lists nothing."""
    step, answer = _refused_picture(ctx, OPTION if broken else NO_SUCH_MODEL)
    check(f"model {ONE_OF} " in answer, tool_said(step, "generate_image"))
    listed = answer.split(f"model {ONE_OF} ", 1)[1].split(" (got", 1)[0]
    check(f'"{OPTION}"' in listed, f"the options the tool listed: {listed}")
    return f"the tool takes {listed}"


@scenario("picture-tool-earlier-option", needs=("turn-claude",),
          about="The picture tool takes the model word of 2.0.0.")
def picture_tool_earlier_option(ctx, broken: bool = False):
    """A call that names nano-banana, released 2.0.0's option, is taken: the tool's
    refusal of its other argument names no model. Broken: the call names a model no
    version had, so the refusal names the model too."""
    step, answer = _refused_picture(ctx, NO_SUCH_MODEL if broken else EARLIER_OPTION)
    check(f"model {ONE_OF} " not in answer, tool_said(step, "generate_image"))
    return f"{EARLIER_OPTION} is taken"


@scenario("workbook-name-refused", needs=("turn-claude",),
          about="A new workbook named .xls is refused with the name to use, and nothing is saved.")
def workbook_name_refused(ctx, broken: bool = False):
    """A new workbook named .xls is refused with the name to use, and nothing is
    saved under either name. Broken: the name is .xlsx, so the workbook is saved."""
    folder = f"/users/{ctx.owner.username}/workspace"
    name = f"{WORKBOOK}.xlsx" if broken else f"{WORKBOOK}.xls"
    _remove(ctx, f"{WORKBOOK}.xls", f"{WORKBOOK}.xlsx")
    try:
        rows = _one_call(ctx, "Make the report.",
                         {"tool": "write_xlsx", "input": {"path": f"{folder}/{name}", "operations": [
                             {"op": "write_cells", "data": [["Month", "Total"], ["March", 12]]}]}},
                         {"text": "Made."})
        steps = tool_rows(rows, "write_xlsx")
        check(steps, "write_xlsx was never called")
        answer = str(steps[-1].get("tool_result") or "")
        check(NOTHING_SAVED in answer and f"{SAVE_AS} {WORKBOOK}.xlsx." in answer,
              tool_said(steps[-1], "write_xlsx"))
        for kept in (f"{WORKBOOK}.xls", f"{WORKBOOK}.xlsx"):
            status, _ = ctx.owner.call("GET", f"/v1/agents/{ctx.agent}/files/{_workspace(ctx, kept)}")
            check(status == 404, f"{kept} answered {status}: something was saved")
    finally:
        _remove(ctx, f"{WORKBOOK}.xls", f"{WORKBOOK}.xlsx")
    return f"refused with the name {WORKBOOK}.xlsx, nothing saved"
