"""A value of a declared path argument (``tool_arg_paths``) is judged by the
platform before the tool sees it, whatever its shape, and the tool gets the
judged path. The interceptor's own code runs here (the copy a paired computer
runs), with a stand-in judge or with the platform's own.

Run: cd proxy && venv/bin/pytest tests/mcp/test_declared_paths.py -v
"""

from __future__ import annotations

import io
import json
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests._paths import PROXY_DIR, REPO_ROOT

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core import placement
from core.remote.remote_mcp_rewrite import _tool_arg_paths_env
from satellite._vendored import stdio_path_interceptor as itc
from services.mcp.mcp_registry import _parse_tool_arg_paths
from services.path_policy_v2 import (
    ADDRESS_NO_PLACE,
    ADDRESS_REFUSED,
    EDGE_SPACE_REFUSED,
    NO_DRIVE_REFUSED,
    PathPolicyContext,
    ResolveItem,
    resolve_path_batch,
)

_CUSTOM = PROXY_DIR.parent / "mcps" / "custom"

# Every shape a declared value may have: plain paths, and the texts that look
# like something else.
PATHS = ["a.png", "workspace/a.png", "/home/dave/a.png", "~/a.png", "C:/Users/dave/a.png", "C:\\Users\\dave\\a.png"]
ODD = [
    "${HOME}/a.png", "/home/dave/${NAME}/a.png", "$HOME/a.png", "%USERPROFILE%/a.png",
    "{{name}}/a.png", "/home/dave/{{name}}.png",
    "file:///home/dave/a.png", "FILE:///home/dave/a.png", "file:a.png",
    "ftp://host/a.png", "ftps://host/a.png", "data:image/png;base64,AAAA", "DATA:a", "base64:AAAA", "blob:abc",
    "A" * 600, " /home/dave/a.png", "/home/dave/a.png\n", "\ufeff/home/dave/a.png", "[\"/home/dave/a.png\"]",
]
ADDRESSES = ["http://host/a.png", "https://host/a.png?x=1#y", "HTTPS://Host/a.png"]
# Texts that begin as a web address and are none in the strict form.
NEAR_ADDRESSES = [
    "http://", "https:///a.png", "https://?a", "https://host/../a.png", "https://host/a/..", "https://../a",
    "https://host/./a", "https://host\\a", "https://host/a b", "https://host/a\nb", "https://host/a\x00",
    "https://host/a\ufeff",
]


def _decls(*json_paths: str, mode: str = "read", web: bool = False) -> list[dict]:
    return [{"tool": "T", "json_path": p, "mode": mode, "optional": False, **({"web_address": True} if web else {})}
            for p in json_paths]


def _call(arguments, *, name="T", rid=7) -> bytes:
    return (json.dumps({"jsonrpc": "2.0", "id": rid, "method": "tools/call",
                        "params": {"name": name, "arguments": arguments}}) + "\n").encode()


class Judge:
    """The stand-in judge: it keeps what it is asked, and its answer is never
    the text it got."""

    def __init__(self, monkeypatch):
        self.items: list[dict] = []
        self.answer = None
        monkeypatch.setattr(itc, "_hook_post", self)

    def __call__(self, endpoint, body, timeout=10.0):
        assert endpoint == "/v1/hooks/resolve-tool-arg-paths" and body["session_id"] == "sess"
        first = len(self.items)
        self.items.extend(body["items"])
        if self.answer is not None:
            return self.answer
        return {"items": [{"allowed": True, "error": "", "access_path": f"/judged/{first + n}"}
                          for n in range(len(body["items"]))]}

    @property
    def values(self) -> list[str]:
        return [item["value"] for item in self.items]


@pytest.fixture
def judge(monkeypatch):
    return Judge(monkeypatch)


def _sent(line: bytes, decls: list[dict]) -> tuple[dict | None, str]:
    """The arguments the tool gets, or the sentence of the refusal."""
    to_mcp, to_cli = itc._process_inbound_line(line, decls, "sess")
    if to_cli:
        assert to_mcp == b""
        return None, json.loads(to_cli)["error"]["message"]
    return json.loads(to_mcp)["params"]["arguments"], ""


# ---------------------------------------------------------------------------
# Every text at a declared place reaches the judge, and only its answer the tool
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("value", PATHS + ODD + ADDRESSES + NEAR_ADDRESSES)
def test_a_text_at_a_declared_place_is_judged(judge, value):
    args, _ = _sent(_call({"path": value, "other": "kept"}), _decls("path"))
    assert judge.values == [value] and args == {"path": "/judged/0", "other": "kept"}


@pytest.mark.parametrize("value", PATHS + ODD + ADDRESSES + NEAR_ADDRESSES)
def test_a_text_in_a_declared_list_is_judged(judge, value):
    args, _ = _sent(_call({"paths": ["b.png", value, "c.png"]}), _decls("paths[*]"))
    assert judge.values == ["b.png", value, "c.png"]
    assert args == {"paths": ["/judged/0", "/judged/1", "/judged/2"]}


@pytest.mark.parametrize("value", PATHS + ODD + ADDRESSES + NEAR_ADDRESSES)
def test_a_text_inside_a_declared_object_is_judged(judge, value):
    args, _ = _sent(_call({"images": [{"source": value, "caption": "c"}, {"caption": "d"}]}),
                    _decls("images[*].source", mode="write"))
    assert judge.values == [value] and judge.items[0]["write"] is True
    assert args == {"images": [{"source": "/judged/0", "caption": "c"}, {"caption": "d"}]}


def test_a_denied_text_refuses_the_whole_call(judge):
    judge.answer = {"items": [{"allowed": True, "access_path": "/judged/0"},
                              {"allowed": False, "access_path": "", "error": "outside the home"}]}
    args, why = _sent(_call({"paths": ["a", "{{b}}"]}), _decls("paths[*]"))
    assert args is None and why == "Path policy rejected: 'paths[1]' is '{{b}}': outside the home"


def test_a_refusal_quotes_a_short_part_of_a_long_text(judge):
    judge.answer = {"items": [{"allowed": False, "access_path": "", "error": "no"}]}
    _, why = _sent(_call({"path": "A" * 5000}), _decls("path"))
    assert "A" * 200 + "..." in why and len(why) < 300


@pytest.mark.parametrize("answer", [
    {"items": [{"allowed": True}]},
    {"items": [{"allowed": True, "access_path": ""}]},
    {"items": [{"allowed": True, "access_path": None}]},
    {"items": [{"allowed": "yes", "access_path": "/judged/0"}]},
    {"items": [{"access_path": "/judged/0"}]},
    {"items": ["/judged/0"]},
    {"items": []},
    {"items": {"0": "/judged/0"}},
    {},
    [],
    "ok",
])
def test_an_answer_that_is_no_allowed_path_refuses_the_call(judge, answer):
    judge.answer = answer
    args, why = _sent(_call({"path": "a.png"}), _decls("path"))
    assert args is None and why


def test_a_wrong_count_of_answers_is_named(judge):
    judge.answer = {"items": [{"allowed": True, "access_path": "/judged/0"}] * 2}
    assert _sent(_call({"path": "a.png"}), _decls("path")) == (None, "path policy returned 2 items for 1 requested")


# ---------------------------------------------------------------------------
# What needs no judge: no value, an empty text, a web address where declared
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("arguments", [
    None, {}, {"path": None}, {"path": ""}, {"paths": None}, {"paths": []}, {"paths": ["", None]}, {"images": None},
    {"images": [{"source": None}, {"source": ""}, {}, None]}, {"images": [{"caption": "c"}]}, {"other": "a.png"},
])
def test_no_value_and_an_empty_text_name_no_file(judge, arguments):
    args, _ = _sent(_call(arguments), _decls("path", "paths[*]", "images[*].source"))
    assert args == arguments and judge.items == []


@pytest.mark.parametrize("value, sent", [
    ("http://host/a.png", "http://host/a.png"),
    ("https://host/a.png?x=../y#z", "https://host/a.png?x=../y#z"),
    ("HTTPS://Host/A..png", "https://Host/A..png"),
    ("https://host", "https://host"),
    (" https://host/a.png\n", "https://host/a.png"),
])
def test_a_web_address_is_forwarded_where_it_is_declared(judge, value, sent):
    args, _ = _sent(_call({"images": [{"source": value}, {"source": "a.png"}]}),
                    _decls("images[*].source", web=True))
    assert args == {"images": [{"source": sent}, {"source": "/judged/0"}]} and judge.values == ["a.png"]


@pytest.mark.parametrize("value", NEAR_ADDRESSES)
def test_a_near_address_is_refused_where_addresses_are_declared(judge, value):
    args, why = _sent(_call({"source": value}), _decls("source", web=True))
    assert args is None and judge.items == []
    assert why == ("Write the web address in 'source' with a host, and with no space, no backslash and no part "
                   "that is '.' or '..'.")


@pytest.mark.parametrize("value", PATHS + ODD + ["http", "https:a", "http:/host/a.png"])
def test_every_other_text_is_judged_where_addresses_are_declared(judge, value):
    args, _ = _sent(_call({"source": value}), _decls("source", web=True))
    assert judge.values == [value] and args == {"source": "/judged/0"}


@pytest.mark.parametrize("mark", ["true", 1, None, False])
def test_only_a_true_mark_declares_addresses(judge, mark):
    args, _ = _sent(_call({"path": "https://host/a.png"}), [{"tool": "T", "json_path": "path", "web_address": mark}])
    assert judge.values == ["https://host/a.png"] and args == {"path": "/judged/0"}


# ---------------------------------------------------------------------------
# What no judge can answer for is refused
# ---------------------------------------------------------------------------

_TEXT, _LIST = "a path in plain text", "a list of paths in plain text"
_OBJECTS = "a list of objects with 'source'"


@pytest.mark.parametrize("json_path, arguments, name, wanted", [
    ("path", {"path": 3}, "path", _TEXT),
    ("path", {"path": 0}, "path", _TEXT),
    ("path", {"path": True}, "path", _TEXT),
    ("path", {"path": False}, "path", _TEXT),
    ("path", {"path": 1.5}, "path", _TEXT),
    ("path", {"path": ["a.png"]}, "path", _TEXT),
    ("path", {"path": []}, "path", _TEXT),
    ("path", {"path": {"a": "a.png"}}, "path", _TEXT),
    ("paths[*]", {"paths": "a.png"}, "paths", _LIST),
    ("paths[*]", {"paths": "[\"a.png\"]"}, "paths", _LIST),
    ("paths[*]", {"paths": {"0": "a.png"}}, "paths", _LIST),
    ("paths[*]", {"paths": 3}, "paths", _LIST),
    ("paths[*]", {"paths": ["b.png", ["a.png"]]}, "paths[1]", _TEXT),
    ("paths[*]", {"paths": ["b.png", 3]}, "paths[1]", _TEXT),
    ("images[*].source", {"images": "a.png"}, "images", _OBJECTS),
    ("images[*].source", {"images": {"source": "a.png"}}, "images", _OBJECTS),
    ("images[*].source", {"images": ["a.png"]}, "images[0]", "an object with 'source'"),
    ("images[*].source", {"images": [["a.png"]]}, "images[0]", "an object with 'source'"),
    ("images[*].source", {"images": [{}, {"source": ["a.png"]}]}, "images[1].source", _TEXT),
    ("data.path", {"data": "{\"path\": \"a.png\"}"}, "data", "an object with 'path'"),
    ("data.path", {"data": ["a.png"]}, "data", "an object with 'path'"),
    ("path", ["a.png"], "arguments", "an object with 'path'"),
    ("path", "{\"path\": \"a.png\"}", "arguments", "an object with 'path'"),
    ("path", 3, "arguments", "an object with 'path'"),
])
def test_a_value_of_another_shape_is_refused(judge, json_path, arguments, name, wanted):
    args, why = _sent(_call(arguments), _decls(json_path))
    assert args is None and judge.items == []
    assert why == f"Write '{name}' as {wanted}."


def test_two_declarations_cover_a_text_and_a_list(judge):
    decls = _decls("file", "file[*]")
    assert _sent(_call({"file": "{{a}}"}), decls)[0] == {"file": "/judged/0"}
    assert _sent(_call({"file": ["b", "{{c}}"]}), decls)[0] == {"file": ["/judged/1", "/judged/2"]}
    assert judge.values == ["{{a}}", "b", "{{c}}"]
    for value in (3, {"a": "b"}):
        assert _sent(_call({"file": value}), decls) == (None, f"Write 'file' as {_TEXT} or {_LIST}.")
    assert _sent(_call({"file": [["b"]]}), decls) == (None, f"Write 'file[0]' as {_TEXT}.")


@pytest.mark.parametrize("json_paths, wrong, right", [
    (["path"], {"path": 3}, {"path": "a"}),
    (["paths[*]"], {"paths": "a"}, {"paths": ["a"]}),
    (["paths[*]"], {"paths": ["a", 3]}, {"paths": ["a", "b"]}),
    (["images[*].source"], {"images": "a"}, {"images": [{"source": "a"}]}),
    (["images[*].source"], {"images": ["a"]}, {"images": [{"source": "a"}]}),
    (["data.path", "data.to"], {"data": "a"}, {"data": {"path": "a", "to": "b"}}),
    (["a[*].b[*]"], {"a": "x"}, {"a": [{"b": ["x"]}]}),
])
def test_an_agent_that_writes_what_the_sentence_says_gets_through(judge, json_paths, wrong, right):
    decls = _decls(*json_paths)
    args, why = _sent(_call(wrong), decls)
    assert args is None and why.startswith("Write '")
    assert _sent(_call(right), decls)[1] == ""


def test_a_sentence_names_every_shape_of_the_place(judge):
    def why(json_paths, arguments):
        return _sent(_call(arguments), _decls(*json_paths))[1]
    assert why(["a[*].b[*]"], {"a": "x"}) == "Write 'a' as a list of objects with 'b'."
    assert why(["a[*].b[*]"], {"a": [{"b": "x"}]}) == "Write 'a[0].b' as a list of paths in plain text."
    assert why(["d.path", "d.to"], {"d": 1}) == "Write 'd' as an object with 'path' and 'to'."
    assert why(["a[*][*]"], {"a": "x"}) == "Write 'a' as a list of lists of paths in plain text."


def test_every_declaration_of_one_place_is_asked(judge):
    decls = [{"tool": "T", "json_path": "path", "mode": "read"}, {"tool": "T", "json_path": "path", "mode": "write"}]
    assert _sent(_call({"path": "a.png"}), decls)[0] == {"path": "/judged/1"}
    assert [(i["value"], i["write"]) for i in judge.items] == [("a.png", False), ("a.png", True)]


@pytest.mark.parametrize("first", [True, False])
def test_an_address_passes_only_where_every_declaration_takes_it(judge, first):
    decls = [{"tool": "T", "json_path": "path", "mode": "read", "web_address": mark} for mark in (first, not first)]
    assert _sent(_call({"path": "https://host/a.png"}), decls)[0] == {"path": "/judged/0"}
    assert judge.values == ["https://host/a.png"]


@pytest.mark.parametrize("json_path", ["path\n", "", None, 5, "a[0]", "..."])
def test_a_declaration_it_cannot_read_refuses_the_call(judge, json_path):
    decls = [*_decls("path"), {"tool": "T", "json_path": json_path, "mode": "read"}]
    args, why = _sent(_call({"path": "a.png"}), decls)
    assert args is None and judge.items == [] and why == "A path declaration of this tool could not be read."


# ---------------------------------------------------------------------------
# A line that cannot be read is not forwarded, and what was judged is sent
# ---------------------------------------------------------------------------

_DEEP = b'{"jsonrpc":"2.0","id":7,"method":"tools/call","params":{"name":"T","arguments":{"path":"a","x":' \
        + b"[" * 200_000 + b"]" * 200_000 + b"}}}\n"
UNREADABLE = {
    "no JSON": b"not-json\n",
    "bad UTF-8": b'{"jsonrpc":"2.0","id":7,"method":"tools/call","params":{"name":"T","arguments":{"path":"\xff"}}}\n',
    "a deep nest": _DEEP,
    "a long number": b'{"id":7,"method":"tools/call","params":{"name":"T","arguments":{"path":"a","n":' + b"1" * 5000
                     + b"}}}\n",
    "a number JSON cannot hold": b'{"id":7,"method":"tools/call","params":{"name":"T","arguments":{"n":1e999}}}\n',
    "a batch": b"[" + _call({"path": "a"}).strip() + b"]\n",
    "a text": b'"tools/call"\n',
    "a call with no params": b'{"id":7,"method":"tools/call"}\n',
    "a call whose params are a list": b'{"id":7,"method":"tools/call","params":["T"]}\n',
    "a call whose name is no text": b'{"id":7,"method":"tools/call","params":{"name":["T"],"arguments":{"path":"a"}}}\n',
}


@pytest.mark.parametrize("line", UNREADABLE.values(), ids=UNREADABLE.keys())
def test_a_line_that_cannot_be_read_is_answered_and_not_forwarded(judge, line):
    to_mcp, to_cli = itc._process_inbound_line(line, _decls("path"), "sess")
    assert to_mcp == b"" and judge.items == []
    assert json.loads(to_cli)["error"]["message"] == "This call could not be read, so its paths could not be checked."


def test_a_call_with_no_id_is_judged(judge):
    line = b'{"jsonrpc":"2.0","method":"tools/call","params":{"name":"T","arguments":{"path":"${A}"}}}\n'
    to_mcp, to_cli = itc._process_inbound_line(line, _decls("path"), "sess")
    assert to_cli == b"" and judge.values == ["${A}"]
    assert json.loads(to_mcp)["params"]["arguments"] == {"path": "/judged/0"}


@pytest.mark.parametrize("line", UNREADABLE.values(), ids=UNREADABLE.keys())
def test_a_server_without_declarations_keeps_its_plain_pipe(judge, line):
    assert itc._process_inbound_line(line, [], "sess") == (line, b"")


@pytest.mark.parametrize("line", [b"\n", b"  \r\n"])
def test_a_blank_line_is_forwarded_as_it_is(judge, line):
    assert itc._process_inbound_line(line, _decls("path"), "sess") == (line, b"")


_OTHERS = {
    "numbers": [0, -1, 7, 1.5, -0.25, 1e-9, 12345678901234567890, 2**70],
    "text with marks": "\u03b1\u0301 \u00e9 \U0001f600 \u2028 \x7f \" \\ / <b>&amp;</b> \n\t\x00 \ud83d",
    "nested": {"z": [{"y": [[], {}, None, True, False]}], "a": {"b": {"c": ["", " ", "0"]}}},
    "order": {"zeta": 1, "alpha": 2, "Mid": 3, "10": 4, "9": 5},
}


@pytest.mark.parametrize("msg", [
    {"id": 1, "method": "ping"}, {"id": "r", "result": _OTHERS}, {"method": "notifications/cancelled", "params": {}},
    {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "U", "arguments": {"path": "${A}", **_OTHERS}}},
    {"jsonrpc": "2.0", "id": None, "method": "tools/call",
     "params": {"name": "T", "arguments": _OTHERS, "_meta": {"progressToken": 5}}, "extra": [1, 2]},
])
def test_every_other_line_means_the_same_after_it(judge, msg):
    to_mcp, to_cli = itc._process_inbound_line(json.dumps(msg).encode() + b"\n", _decls("path"), "sess")
    assert to_cli == b"" and to_mcp.endswith(b"\n") and to_mcp.count(b"\n") == 1 and judge.items == []
    assert json.loads(to_mcp) == msg and json.dumps(json.loads(to_mcp)) == json.dumps(msg)


def test_a_declared_calls_other_arguments_mean_the_same_after_it(judge):
    to_mcp, _ = itc._process_inbound_line(_call({"b": _OTHERS, "path": "a.png", "a": 1.5}), _decls("path"), "sess")
    got = json.loads(to_mcp)["params"]["arguments"]
    assert got == {"b": _OTHERS, "path": "/judged/0", "a": 1.5} and list(got) == ["b", "path", "a"]


@pytest.mark.parametrize("line, name", [
    (b'{"id":7,"method":"tools/call","params":{"name":"T","name":"U","arguments":{"path":"x"}}}\n', b'"U"'),
    (b'{"id":7,"method":"tools/call","method":"ping","params":{"name":"T","arguments":{"path":"x"}}}\n', b'"ping"'),
])
def test_a_key_that_comes_twice_is_one_key_after_it(judge, line, name):
    to_mcp, _ = itc._process_inbound_line(line, _decls("path"), "sess")
    assert to_mcp.count(b'"name"') == 1 and to_mcp.count(b'"method"') == 1 and name in to_mcp


def test_the_tool_gets_the_value_that_was_judged_when_a_key_comes_twice(judge):
    line = b'{"id":7,"method":"tools/call","params":{"name":"T","arguments":{"path":"/first","path":""}}}\n'
    to_mcp, _ = itc._process_inbound_line(line, _decls("path"), "sess")
    assert b"/first" not in to_mcp and json.loads(to_mcp)["params"]["arguments"] == {"path": ""}


def test_an_error_of_the_judge_is_answered_and_not_forwarded(monkeypatch):
    def broken(*a, **k):
        raise RuntimeError("broken")
    monkeypatch.setattr(itc, "_hook_post", broken)
    to_mcp, to_cli = itc._process_inbound_line(_call({"path": "a"}), _decls("path"), "sess")
    assert to_mcp == b"" and json.loads(to_cli)["id"] == 7


@pytest.mark.parametrize("line", UNREADABLE.values(), ids=UNREADABLE.keys())
def test_the_pump_forwards_no_line_it_cannot_read(judge, line):
    class Sink(io.BytesIO):
        def close(self):
            pass
    to_mcp, to_cli = Sink(), io.BytesIO()
    itc._pump_inbound(io.BytesIO(line + _call({"path": "a.png"})), to_mcp, to_cli, _decls("path"), "sess",
                      threading.Event())
    assert [json.loads(x)["params"]["arguments"] for x in to_mcp.getvalue().splitlines()] == [{"path": "/judged/0"}]
    assert len(to_cli.getvalue().splitlines()) == 1


@pytest.mark.parametrize("line", UNREADABLE.values(), ids=UNREADABLE.keys())
def test_the_stand_in_forwards_no_line_it_cannot_read(judge, line):
    to_cli, to_mcp = io.BytesIO(), io.BytesIO()
    stand_in = itc.StandIn(["true"], _decls("path"), "sess", {"v": 1, "label": "Fake"},
                           stdin=io.BytesIO(), stdout=to_cli, stderr=io.BytesIO())
    stand_in.proc = SimpleNamespace(stdin=to_mcp)
    assert stand_in._forward(line) and stand_in._forward(_call({"path": "a.png"}))
    assert [json.loads(x)["params"]["arguments"] for x in to_mcp.getvalue().splitlines()] == [{"path": "/judged/0"}]
    assert len(to_cli.getvalue().splitlines()) == 1


@pytest.mark.parametrize("line, sent", [
    (_call({"path": "${A}"}), {"path": "/judged/0"}),
    (_call({"path": 3}), None),
    (UNREADABLE["a batch"], None),
])
def test_the_call_that_starts_a_late_tool_is_judged(judge, monkeypatch, line, sent):
    """A tool that starts late gets the line it was started for after its
    start: that line goes through the judge as every later one does."""
    to_cli, to_mcp = io.BytesIO(), io.BytesIO()
    stand_in = itc.StandIn(["true"], _decls("path"), "sess", {"v": 1, "label": "Fake"},
                           stdin=io.BytesIO(), stdout=to_cli, stderr=io.BytesIO())

    def start():
        stand_in.proc = SimpleNamespace(stdin=to_mcp)
    monkeypatch.setattr(stand_in, "_start", start)
    stand_in.held = [line]
    assert stand_in._try_start() is True and stand_in.held == []
    got = [json.loads(x)["params"]["arguments"] for x in to_mcp.getvalue().splitlines()]
    assert got == ([sent] if sent else []) and bool(to_cli.getvalue()) is (sent is None)


@pytest.mark.parametrize("raw", ["null", "not json", "{\"tool\": \"T\"}", "[\"T\"]", "[{}, 3]", "3"])
def test_declarations_that_cannot_be_read_end_the_start(monkeypatch, raw, capsys):
    started = []
    monkeypatch.setattr(itc.subprocess, "Popen", lambda *a, **k: started.append(a))
    monkeypatch.setattr(itc.sys, "argv", ["stdio_path_interceptor.py", "--", "true"])
    monkeypatch.setenv("OTO_TOOL_ARG_PATHS", raw)
    monkeypatch.delenv(itc.STANDIN_ENV, raising=False)
    assert itc.main() == 2 and started == []
    assert "path declarations could not be read" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# Every declaration of the platform's own tools
# ---------------------------------------------------------------------------


def _declared() -> list[tuple[str, dict]]:
    out = []
    for path in sorted(_CUSTOM.glob("*/manifest.json")):
        raw = json.loads(path.read_text(encoding="utf-8")).get("tool_arg_paths")
        declared = _tool_arg_paths_env(SimpleNamespace(tool_arg_paths=_parse_tool_arg_paths(raw, path.parent.name)))
        out.extend((path.parent.name, d) for d in json.loads(declared or "[]"))
    return out


_DECLARED = _declared()
_PLACES = [pytest.param(mcp, d, id=f"{mcp}:{d['tool']}:{d['json_path']}") for mcp, d in _DECLARED]
# The arguments that also take a web address. A new one needs the proof that
# its tool opens no file by it.
_TAKES_ADDRESSES = {("display-mcp", "display_images", "images[*].source"),
                    ("display-mcp", "display_video", "source"), ("display-mcp", "display_audio", "source")}


def _arguments(json_path: str, value):
    """The arguments that hold ``value`` at a declared place, a list between
    two others."""
    for kind, name in reversed(itc._tokenize_jsonpath(json_path)):
        value = {name: value} if kind == "field" else [value, value]
    return value


def test_the_platforms_own_tools_declare_paths():
    assert len(_DECLARED) > 15


def test_only_the_listed_arguments_take_web_addresses():
    marked = [(mcp, d) for mcp, d in _DECLARED if d.get("web_address")]
    assert {(mcp, d["tool"], d["json_path"]) for mcp, d in marked} == _TAKES_ADDRESSES
    assert {d["mode"] for _, d in marked} == {"read"}


@pytest.mark.parametrize("mcp, decl", _PLACES)
def test_every_declared_argument_is_judged_whatever_the_shape(judge, mcp, decl):
    declared = [d for m, d in _DECLARED if m == mcp]
    places = 2 ** decl["json_path"].count("[*]")
    marked = (mcp, decl["tool"], decl["json_path"]) in _TAKES_ADDRESSES
    for value in PATHS + ODD + ([] if marked else ADDRESSES + NEAR_ADDRESSES):
        judge.items.clear()
        args, _ = _sent(_call(_arguments(decl["json_path"], value), name=decl["tool"]), declared)
        assert judge.values == [value] * places, value
        assert {item["write"] for item in judge.items} == {decl["mode"] == "write"}
        assert "/judged/" in json.dumps(args) and json.dumps(value) not in json.dumps(args), value
    if marked:
        judge.items.clear()
        for value in NEAR_ADDRESSES:
            assert _sent(_call(_arguments(decl["json_path"], value), name=decl["tool"]), declared)[0] is None
        assert judge.items == []


# ---------------------------------------------------------------------------
# The platform's own judge behind the interceptor
# ---------------------------------------------------------------------------


def _ctx(os_name: str = "linux", *, full: bool = False) -> PathPolicyContext:
    home = {"linux": "/home/dave", "windows": "C:/Users/dave"}[os_name]
    folder = {"linux": "/.oto-dock/agents", "windows": "/OtoDock/agents"}[os_name]
    return PathPolicyContext(
        agent_slug="my-agent", role="manager", relative_anchor="/users/dave", workspace="/users/dave/workspace",
        placement=placement.PlacementCapabilities(
            kind=placement.KIND_USER_REMOTE, machine_id="m", home_dir=home, agents_dir=home + folder, os=os_name,
            allow_full_fs=full))


def _real_judge(monkeypatch, ctx):
    def hook(endpoint, body, timeout=10.0):
        answers = resolve_path_batch(ctx, [
            ResolveItem(raw_path=i["value"], write=i["write"], relative_anchor=i.get("relative_anchor", ""))
            for i in body["items"]])
        return {"items": [{"allowed": a.allowed, "error": a.error, "access_path": a.access_path} for a in answers]}
    monkeypatch.setattr(itc, "_hook_post", hook)


@pytest.mark.parametrize("value", PATHS[:4] + ODD + ADDRESSES + NEAR_ADDRESSES)
def test_the_tool_gets_a_judged_absolute_path_or_a_refusal(monkeypatch, value):
    _real_judge(monkeypatch, _ctx())
    args, why = _sent(_call({"path": value}), _decls("path"))
    if args is None:
        assert "Path policy rejected" in why
    else:
        assert args["path"].startswith("/home/dave/") and args["path"] == args["path"].strip()


@pytest.mark.parametrize("value", [v for v in ODD if v.lower().startswith(("file:", "ftp"))] + ADDRESSES)
def test_an_address_is_refused_with_a_sentence(monkeypatch, value):
    _real_judge(monkeypatch, _ctx(full=True))
    assert _sent(_call({"path": value}), _decls("path"))[1].endswith(": " + ADDRESS_REFUSED)
    assert ADDRESS_REFUSED == "An address is not the path of a file. Save the file first and give its path."
    assert _sent(_call({"path": value}), _decls("path", mode="write"))[1].endswith(": " + ADDRESS_NO_PLACE)
    assert ADDRESS_NO_PLACE == "An address is no place to save a file. Write the path to save it at."


@pytest.mark.parametrize("value, judged", [
    ("/home/dave/{{name}}/a.png", "/home/dave/{{name}}/a.png"),
    ("${HOME}/a.png", "/home/dave/.oto-dock/agents/my-agent/users/dave/${HOME}/a.png"),
    ("data:image/png;base64,AA", "/home/dave/.oto-dock/agents/my-agent/users/dave/data:image/png;base64,AA"),
    ("A" * 600, "/home/dave/.oto-dock/agents/my-agent/users/dave/" + "A" * 600),
    (" /home/dave/a.png\n", "/home/dave/a.png"),
    ("\ufeff/home/dave/a.png\xa0", "/home/dave/a.png"),
])
def test_a_text_is_judged_as_it_is_written(monkeypatch, value, judged):
    _real_judge(monkeypatch, _ctx())
    assert _sent(_call({"path": value}), _decls("path"))[0] == {"path": judged}


@pytest.mark.parametrize("value", ["/etc/{{x}}", "/etc/${X}", "/home/dave/.ssh/id_rsa\n", "\u2003/home/dave/p/.env",
                                   " ", "/home/dave/{{x}}/.ssh/k", "/users/dave/.claude/${X}.json"])
def test_an_odd_text_meets_the_policys_own_rules(monkeypatch, value):
    _real_judge(monkeypatch, _ctx())
    args, why = _sent(_call({"path": value}), _decls("path"))
    assert args is None and "Path policy rejected" in why


@pytest.mark.parametrize("space", [" ", "\n", "\t", "\xa0", "\x85", "\x1c", "\u2003", "\ufeff", " \ufeff "])
def test_an_answer_never_begins_or_ends_with_white_space(monkeypatch, space):
    _real_judge(monkeypatch, _ctx())
    for value in (f"/home/dave/p/.env{space}/.", f"/home/dave/a{space}/"):
        assert _sent(_call({"path": value}), _decls("path"))[1].endswith(": " + EDGE_SPACE_REFUSED)
    assert _sent(_call({"path": f"{space}/home/dave/a{space}"}), _decls("path"))[0] == {"path": "/home/dave/a"}
    assert _sent(_call({"path": f"/home/dave/a{space}/b"}), _decls("path"))[0] == {"path": f"/home/dave/a{space}/b"}


@pytest.mark.parametrize("value", ["data:image/png;base64,AAAA", "blob:abc", "/workspace/a.", "/workspace/a /b.png",
                                   "/users/dave/workspace/a.png::$DATA", "REPORT~1.TXT", "a./b.png",
                                   "nul", "/workspace/CON", "/workspace/aux.txt", "com1", "/workspace/lpt9.log",
                                   "/workspace/COM\u00b9.txt", "conin$", "/users/dave/workspace/PRN .md"])
def test_a_name_windows_opens_as_another_is_refused_in_the_agents_own_tree(monkeypatch, value):
    _real_judge(monkeypatch, _ctx("windows", full=True))
    assert _sent(_call({"path": value}), _decls("path"))[0] is None
    _real_judge(monkeypatch, _ctx("linux", full=True))
    assert _sent(_call({"path": value}), _decls("path"))[0] is not None


def test_windows_keeps_its_ordinary_paths(monkeypatch):
    _real_judge(monkeypatch, _ctx("windows", full=True))
    for value, judged in (("C://Users/dave/a.png", "c:/Users/dave/a.png"), ("workspace/a.png", None),
                          ("/workspace/a b.png", None), ("C:\\Users\\dave\\a.png", "c:/Users/dave/a.png"),
                          ("/workspace/console.txt", None), ("/workspace/auxiliary/null", None),
                          ("/workspace/com10", None), ("/workspace/my.con", None)):
        args, why = _sent(_call({"path": value}), _decls("path"))
        assert args is not None and (judged is None or args["path"] == judged), why


@pytest.mark.parametrize("value", ["/Users/dave/a.png", "/Windows/a.png", "/c/Users/dave/a.png", "\\Users\\dave\\a.png",
                                   "/Users/dave/OtoDock/agents/my-agent/workspace/a.png"])
@pytest.mark.parametrize("mode", ["read", "write"])
def test_a_windows_answer_names_its_drive(monkeypatch, value, mode):
    _real_judge(monkeypatch, _ctx("windows", full=True))
    assert _sent(_call({"path": value}), _decls("path", mode=mode))[1].endswith(": " + NO_DRIVE_REFUSED)
    assert NO_DRIVE_REFUSED == "The path has no drive letter. Write it with its drive, as in C:/Users."
    _real_judge(monkeypatch, _ctx("linux", full=True))
    assert _sent(_call({"path": value}), _decls("path", mode=mode))[0] is not None


@pytest.mark.parametrize("value", ["C:/Windows/nul", "C:/Users/dave/con.txt", "C:/Users/dave/AUX/a.png"])
def test_a_windows_device_is_no_file_anywhere(monkeypatch, value):
    _real_judge(monkeypatch, _ctx("windows", full=True))
    assert "names a Windows device" in _sent(_call({"path": value}), _decls("path"))[1]


def test_no_machine_runs_a_program_that_asks_about_less():
    """The floor is at or above the first program whose copy asks about every
    declared value: below it the judge would not be asked."""
    from ws import satellite

    def number(version: str) -> list[int]:
        return [int(part) for part in version.split(".")]
    first = "0.5.198"
    assert number(satellite.MIN_SATELLITE_VERSION) >= number(first)
    assert number(satellite.SATELLITE_VERSION_LATEST) >= number(satellite.MIN_SATELLITE_VERSION)


# ---------------------------------------------------------------------------
# A declaration's own folder for a relative path
# ---------------------------------------------------------------------------

_TREE = "/home/dave/.oto-dock/agents/my-agent"


@pytest.mark.parametrize("anchor, value, judged", [
    ("", "ui/a.html", f"{_TREE}/users/dave/ui/a.html"),
    ("workspace", "ui/a.html", f"{_TREE}/users/dave/workspace/ui/a.html"),
    ("workspace", " ui/a.html ", f"{_TREE}/users/dave/workspace/ui/a.html"),
    ("workspace", "./ui/../a.html", f"{_TREE}/users/dave/workspace/a.html"),
    ("workspace", "../context/a.html", f"{_TREE}/users/dave/context/a.html"),
    ("workspace", "/workspace/a.html", f"{_TREE}/workspace/a.html"),
    ("workspace", "/home/dave/a.html", "/home/dave/a.html"),
    ("workspace", f"{_TREE}/workspace/a.html", f"{_TREE}/workspace/a.html"),
    ("workspace", "~/a.html", "/home/dave/a.html"),
    ("/workspace", "a.html", f"{_TREE}/workspace/a.html"),
    ("/workspace/", "ui/a.html", f"{_TREE}/workspace/ui/a.html"),
])
def test_a_relative_value_is_placed_below_the_declared_folder(monkeypatch, anchor, value, judged):
    _real_judge(monkeypatch, _ctx())
    decl = {"tool": "T", "json_path": "path", "mode": "read", **({"relative_anchor": anchor} if anchor else {})}
    assert _sent(_call({"path": value}), [decl])[0] == {"path": judged}


@pytest.mark.parametrize("write, sentence", [
    (False, "An address is not the path of a file. Save the file first and give its path."),
    (True, "An address is no place to save a file. Write the path to save it at.")])
@pytest.mark.parametrize("anchor", ["workspace", "/workspace"])
def test_an_address_is_no_path_below_the_declared_folder(monkeypatch, anchor, write, sentence):
    _real_judge(monkeypatch, _ctx(full=True))
    decl = {"tool": "T", "json_path": "path", "mode": "write" if write else "read", "relative_anchor": anchor}
    for value in ("https://example.com/a.html", "file:a.html", "FILE:///a.html", " ftp://h/a.html"):
        assert _sent(_call({"path": value}), [decl])[1].endswith(f": {sentence}"), value


@pytest.mark.parametrize("full", [False, True])
@pytest.mark.parametrize("value", ["../../../a.html", "../../../etc/hosts", "../../../../../../a"])
def test_a_relative_value_never_leaves_the_sessions_folders(monkeypatch, full, value):
    _real_judge(monkeypatch, _ctx(full=full))
    for anchor in ("workspace", "/users/dave/workspace"):
        decl = {"tool": "T", "json_path": "path", "mode": "read", "relative_anchor": anchor}
        assert _sent(_call({"path": value}), [decl])[1].endswith(
            ": The path leaves the session's folders. Write the absolute path.")


@pytest.mark.parametrize("anchor", ["etc", "/etc", "..", "/workspace/../../etc"])
def test_an_anchor_outside_the_sessions_folders_places_nothing(monkeypatch, anchor):
    _real_judge(monkeypatch, _ctx(full=True))
    decl = {"tool": "T", "json_path": "path", "mode": "read", "relative_anchor": anchor}
    assert _sent(_call({"path": "hosts"}), [decl])[0] is None


def test_the_declared_folder_wins_over_the_folder_a_terminal_started_in(monkeypatch):
    import dataclasses
    ctx = dataclasses.replace(_ctx(), work_cwd="/home/dave/project")
    _real_judge(monkeypatch, ctx)
    decl = {"tool": "T", "json_path": "path", "mode": "read"}
    assert _sent(_call({"path": "a.html"}), [decl])[0] == {"path": "/home/dave/project/a.html"}
    assert _sent(_call({"path": "a.html"}), [{**decl, "relative_anchor": "workspace"}])[0] == {
        "path": f"{_TREE}/users/dave/workspace/a.html"}


def test_the_platform_is_asked_with_the_declared_folder(judge):
    decls = [{"tool": "T", "json_path": "a", "mode": "read", "relative_anchor": "workspace"},
             {"tool": "T", "json_path": "b", "mode": "read"}]
    _sent(_call({"a": "x", "b": "y"}), decls)
    assert [i.get("relative_anchor") for i in judge.items] == ["workspace", None]


@pytest.mark.parametrize("optional, way_out", [(True, True), (False, False), (None, False), ("yes", False), (1, False)])
def test_a_refused_optional_argument_may_be_left_out_and_the_sentence_says_so(monkeypatch, optional, way_out):
    _real_judge(monkeypatch, _ctx())
    decls = [{"tool": "T", "json_path": "files[*].path", "mode": "read", "optional": optional},
             {"tool": "T", "json_path": "name", "mode": "read", "optional": optional, "relative_anchor": "workspace"}]
    words = _sent(_call({"files": [{"path": "a.md"}, {"path": "/etc/hosts"}]}), decls)[1]
    assert words.endswith(". Leave 'files[1].path' out, or name a place in your workspace.") is way_out
    assert "'files[1].path' is '/etc/hosts': " in words
    words = _sent(_call({"name": "../../../a"}), decls)[1]
    assert words.endswith("Write the absolute path. Leave 'name' out, or name a place in your workspace.") is way_out
    for args in ({}, {"name": "a.md"}, {"name": ""}):
        assert _sent(_call(args), decls)[0] is not None


@pytest.mark.parametrize("username, workspace", [("dave", "/users/dave/workspace"), ("", "/workspace")])
def test_the_sessions_workspace_is_the_one_its_tools_are_told(username, workspace):
    from auth.path_policy import SecurityContext
    from services import path_roles
    from services.path_policy_v2 import context_from_security
    ctx = SecurityContext(role="viewer", username=username, agent="my-agent", is_admin_agent=False,
                          placement=_ctx().placement)
    assert context_from_security(ctx).workspace == workspace
    assert path_roles.resolve_role("workspace", username=username, user_role="viewer") == workspace


# ---------------------------------------------------------------------------
# A media tool's bare file name: the anchor's folder form
# ---------------------------------------------------------------------------

_MEDIA = {  # each tool: its save arguments, and the folder its own guard saves into
    "image-gen-mcp": (("generate_image", "save_path"), ("edit_image_ai", "save_path")),
    "video-gen-mcp": (("generate_video", "save_path"), ("generate_transition", "save_path"),
                      ("edit_video", "save_path"), ("finish_video", "save_path"), ("fetch_video", "save_path")),
    "music-gen-mcp": (("compose_music", "save_path"), ("sound_effect", "save_path")),
    "tts-mcp": (("generate_speech", "save_path"),),
    "image-search-mcp": (("save_image", "dest_path"),),
}
_VALUES = ["logo.png", "shots/logo.png", "shots/", "a/../b.png", "..", "../x.png", "deep/../../x.png"]


def _guard():
    import importlib.util
    spec = importlib.util.spec_from_file_location("media_path_guard", REPO_ROOT / "mcps" / "_shared" / "path_guard.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _guard_folder(mcp: str) -> str:
    """The folder the tool's own code hands its guard (``default_dir``)."""
    import re
    source = (REPO_ROOT / "mcps" / "custom" / mcp / "server.py").read_text()
    named = re.search(r"default_dir=([A-Z_]+)", source)
    if named is None:
        return _guard().DEFAULT_SUBDIR
    return re.search(rf"^{named.group(1)} = \"([^\"]+)\"", source, re.M).group(1)


def _own_chat_ctx() -> PathPolicyContext:
    return PathPolicyContext(
        agent_slug="my-agent", role="manager", relative_anchor="/workspace", workspace="/workspace",
        placement=placement.PlacementCapabilities(
            kind=placement.KIND_USER_REMOTE, machine_id="m", home_dir="/home/dave",
            agents_dir="/home/dave/.oto-dock/agents", os="linux"))


@pytest.mark.parametrize("mcp", sorted(_MEDIA))
def test_each_media_tool_declares_the_folder_its_guard_saves_into(mcp):
    manifest = json.loads((REPO_ROOT / "mcps" / "custom" / mcp / "manifest.json").read_text())
    for tool, arg in _MEDIA[mcp]:
        decl = manifest["tool_arg_paths"][tool][arg]
        assert decl["relative_anchor"] == f"workspace:{_guard_folder(mcp)}", (tool, arg)


@pytest.mark.parametrize("ctx", [_ctx(), _own_chat_ctx()], ids=["a person's chat", "an agent's own chat"])
def test_a_bare_name_lands_in_the_tools_folder_on_a_paired_computer(ctx):
    def judged(value):
        [r] = resolve_path_batch(ctx, [ResolveItem(raw_path=value, write=True,
                                                   relative_anchor="workspace:generated-assets")])
        return r.sandbox_relative if r.allowed else None
    ws = ctx.workspace
    assert judged("logo.png") == f"{ws}/generated-assets/logo.png"
    assert judged("shots/logo.png") == f"{ws}/shots/logo.png"
    assert judged("../x.png") is None, "a value that leaves the workspace is refused"
    assert judged("../workspace-old/x.png") is None, "a folder beside it whose name begins with the workspace's"
    [plain] = resolve_path_batch(ctx, [ResolveItem(raw_path="logo.png", write=True, relative_anchor="workspace")])
    assert plain.sandbox_relative == f"{ws}/logo.png", "the plain word keeps today's place"


@pytest.mark.parametrize("mcp", sorted(_MEDIA))
def test_the_judge_and_the_tools_guard_put_a_value_in_the_same_place(mcp, tmp_path):
    """On the platform the guard places the raw value; on a paired computer
    it places the judge's answer. Both land on the same file below the
    workspace, or the judge refuses (it is the stricter side)."""
    guard, folder, ctx = _guard(), _guard_folder(mcp), _ctx()
    host_ws = resolve_path_batch(ctx, [ResolveItem(raw_path=ctx.workspace)])[0].access_path
    for n, value in enumerate(_VALUES):
        platform_root, computer_root = tmp_path / "p" / str(n), tmp_path / "c" / str(n)
        platform_root.mkdir(parents=True)
        computer_root.mkdir(parents=True)
        place, made_up = guard._place(str(platform_root), value, folder)
        on_platform = (Path(place).relative_to(platform_root).as_posix(), made_up)
        [r] = resolve_path_batch(ctx, [ResolveItem(raw_path=value, write=True,
                                                   relative_anchor=f"workspace:{folder}")])
        if not r.allowed:
            assert ".." in value, value
            continue
        assert r.access_path == host_ws or r.access_path.startswith(host_ws + "/"), (value, r.access_path)
        answer = str(computer_root) + r.access_path[len(host_ws):]
        place, made_up = guard._place(str(computer_root), answer, folder)
        assert (Path(place).relative_to(computer_root).as_posix(), made_up) == on_platform, value


@pytest.mark.parametrize("mcp", sorted(_MEDIA) + ["transcribe-mcp"])
def test_a_media_tools_other_relative_values_stay_at_the_sessions_folder(mcp):
    """Only what the guard places carries the folder form. Every other
    argument opens a relative value from the process's folder on the
    platform, the session's own root, and the judge places it there too
    (image-search's read alone joins under its workspace)."""
    manifest = json.loads((REPO_ROOT / "mcps" / "custom" / mcp / "manifest.json").read_text())
    saves = set(_MEDIA.get(mcp, ()))
    ctx = _ctx()
    for tool, decls in manifest["tool_arg_paths"].items():
        for arg, decl in decls.items():
            if (tool, arg) in saves:
                continue
            anchor = decl.get("relative_anchor", "")
            if (mcp, tool, arg) == ("image-search-mcp", "search_by_image", "image_path"):
                assert anchor == "workspace"
                continue
            assert anchor == "", (tool, arg)
            [r] = resolve_path_batch(ctx, [ResolveItem(raw_path="clip.mp4", write=decl.get("mode") == "write")])
            assert r.sandbox_relative == f"{ctx.relative_anchor}/clip.mp4", (tool, arg)

