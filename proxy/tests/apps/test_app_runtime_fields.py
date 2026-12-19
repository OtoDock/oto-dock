"""The runtime script's text fields (``api/apps/app_runtime.py``), run under
node with a stand-in page: the focused field comes into view on every page;
after the host offers dictation the field's box is reported (never a password
field's, never one the page marked off), and the words land at the caret with
an ``input`` event."""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")

HARNESS = """
  var listeners = [], posted = [], events = [], scrolled = [];
  globalThis.window = globalThis;
  globalThis.otodock = {};
  globalThis.location = {protocol: 'https:', host: 'h', pathname: '/'};
  globalThis.parent = {postMessage: function(m){ posted.push(m); }};
  globalThis.addEventListener = function(t, cb){ listeners.push([t, cb]); };
  globalThis.dispatchEvent = function(){};
  globalThis.CustomEvent = function(){};
  globalThis.InputEvent = function(type, init){ this.type = type; this.data = init.data; };
  globalThis.setInterval = function(){};
  globalThis.requestAnimationFrame = function(cb){ cb(); return 0; };
  globalThis.innerHeight = 800;
  function field(tag, over){
    var f = {nodeType: 1, tagName: tag, type: 'text', value: '', selectionStart: 0, selectionEnd: 0,
      top: 20, closest: function(){ return null; },
      getBoundingClientRect: function(){ return {left: 10, top: this.top, width: 200, height: 40,
                                                 bottom: this.top + 40}; },
      setSelectionRange: function(a){ this.selectionStart = this.selectionEnd = a; },
      scrollIntoView: function(){ scrolled.push(this.name); },
      dispatchEvent: function(e){ events.push([this.name, e.type, e.data]); }};
    for (var k in over) f[k] = over[k];
    return f;
  }
  globalThis.document = {documentElement: {scrollHeight: 1}, body: {scrollHeight: 1}, activeElement: null};
  function fire(type, ev){
    for (var i = 0; i < listeners.length; i++) if (listeners[i][0] === type) listeners[i][1](ev);
  }
  function focus(f){ document.activeElement = f; fire('focusin', {target: f}); }
  function host(d){ d.source = 'otodock-host'; fire('message', {data: d}); }
  function fields(){ return posted.filter(function(m){ return m.type === 'dictation_field'; })
                                   .map(function(m){ return m.rect; }); }
"""


def _run(tail: str) -> dict:
    from api.apps.app_runtime import APP_RUNTIME
    body = APP_RUNTIME.replace("<script>", "", 1)
    body = body[: body.rindex("</script>")]
    out = subprocess.run(["node", "-e", HARNESS + body + tail], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr[-800:]
    return json.loads(out.stdout.strip().splitlines()[-1])


def test_a_field_is_reported_only_after_the_offer_and_never_a_password_or_one_marked_off():
    seen = _run("""
      var note = field('TEXTAREA', {name: 'note'});
      focus(note);
      var before = fields().length;
      host({type: 'dictation', available: true});
      var offered = fields().slice();
      focus(field('INPUT', {name: 'pw', type: 'password'}));
      focus(field('INPUT', {name: 'off', closest: function(){ return {}; }}));
      focus(field('INPUT', {name: 'gone', disabled: true}));
      document.activeElement = null;
      fire('focusout', {target: note});
      console.log(JSON.stringify({before: before, offered: offered, after: fields()}));
    """)
    assert seen["before"] == 0
    assert seen["offered"] == [{"x": 10, "y": 20, "w": 200, "h": 40}]
    assert seen["after"] == [{"x": 10, "y": 20, "w": 200, "h": 40}, None]


def test_words_land_at_the_caret_with_an_input_event():
    seen = _run("""
      var note = field('TEXTAREA', {name: 'note', value: 'Hello', selectionStart: 5, selectionEnd: 5});
      focus(note);
      host({type: 'dictation', available: true});
      host({type: 'dictation_text', text: 'good', final: false});
      var live = note.value;
      host({type: 'dictation_text', text: 'good morning', final: true});
      host({type: 'dictation_text', text: 'again', final: true});
      host({type: 'dictation_end'});
      document.activeElement = null;
      fire('focusout', {target: note});
      host({type: 'dictation_text', text: 'nowhere', final: true});
      console.log(JSON.stringify({live: live, value: note.value, caret: note.selectionStart, events: events}));
    """)
    assert seen["live"] == "Hello good"
    assert seen["value"] == "Hello good morning again"
    assert seen["caret"] == len("Hello good morning again")
    assert seen["events"] == [["note", "input", " good"], ["note", "input", " good morning"],
                              ["note", "input", " again"]]


def test_a_focused_field_the_frame_hides_comes_into_view_on_every_page():
    seen = _run("""
      var low = field('INPUT', {name: 'low', top: 900});
      focus(low);
      var shown = field('INPUT', {name: 'shown', top: 100});
      focus(shown);
      document.activeElement = low;
      fire('resize', {});
      console.log(JSON.stringify({scrolled: scrolled, posted: fields().length}));
    """)
    assert seen == {"scrolled": ["low", "low"], "posted": 0}
