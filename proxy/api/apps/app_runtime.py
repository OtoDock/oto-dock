"""The script every app page gets after ``UI_RUNTIME``: the actions, the
platform's feeds and methods, the state and push events, the viewer's claim
for the app's own server. One static string for every row and every host.
"""

# Static action-runtime extension (NEVER per-row interpolation — see
# wrap_fragment). window.otodock exists: UI_RUNTIME defines it just above.
# otodock.action(id, args) returns a call id; calls issued within one
# macrotask coalesce into a single `app_actions` message the host runs as one
# batch. An `mcp_tool` call ends in exactly one `action_result` (mirroring
# UI_RUNTIME's action_ack bridge: re-fired in-page as `otodock:action-result`
# with {id, ok, result, call_id} — pages that key on `id` keep working); the
# other kinds answer through their own events.
# otodock.feed(name, cb) subscribes to a declared read-only platform feed —
# the HOST answers from the viewer's authenticated context (`feed_update`
# messages: initial snapshot on subscribe, pushes on change); the frame
# itself still has no network. cb(rows, error) — error non-null when the
# feed is undeclared/unapproved/unavailable in this view.
# otodock.open(target) asks the host to move the viewer to a platform page
# by KIND and id ({kind:'chat', id} …; the host builds the route, never the
# page); acked in-page as `otodock:open-ack` {status, reason}.
# Live apps: the host posts `push` {payload, ts} (an agent's app_push) and
# `state` {doc, rev} (the state document, on load and on every write); the
# page sees them as `otodock:push` / `otodock:state` window events, and
# `otodock.state` / `otodock.stateRev` hold the latest delivery (-1 until
# the first one). The runtime lands AFTER a full document's own scripts, so
# pages listen for the window events rather than calling `otodock.onState`
# at parse time.
APP_RUNTIME = """<script>
window.otodock.action = function(id, args){
  var b = window.__otodockBatch = window.__otodockBatch || {calls: [], seq: 0, timer: 0};
  var callId = 'c' + (++b.seq);
  b.calls.push({call_id: callId, id: String(id||''), args: (args===undefined?null:args)});
  if (!b.timer){
    b.timer = setTimeout(function(){
      var calls = b.calls; b.calls = []; b.timer = 0;
      parent.postMessage({source:'otodock-artifact', v:1, type:'app_actions',
        calls: calls}, '*');
    }, 0);
  }
  return callId;
};
window.otodock.feed = function(name, cb){
  var n = String(name||'');
  var reg = window.__otodockFeeds = window.__otodockFeeds || {};
  (reg[n] = reg[n] || []).push(typeof cb === 'function' ? cb : function(){});
  parent.postMessage({source:'otodock-artifact', v:1, type:'feed_subscribe',
    feed:n}, '*');
};
window.otodock.open = function(target){
  parent.postMessage({source:'otodock-artifact', v:1, type:'open_target',
    target: (target && typeof target === 'object') ? target : {}}, '*');
};
// otodock.platform(method, args): a declared platform method (an action of
// type "platform"); resolves with the platform's answer, rejects with the
// reason. The host answers as the viewer; the frame never talks to it.
window.otodock.platform = function(method, args){
  var reg = window.__otodockPlatform = window.__otodockPlatform || {seq: 0, pending: {}};
  var callId = 'p' + (++reg.seq);
  return new Promise(function(resolve, reject){
    reg.pending[callId] = {resolve: resolve, reject: reject};
    parent.postMessage({source:'otodock-artifact', v:1, type:'platform_call',
      call_id: callId, method: String(method||''), args: (args===undefined?null:args)}, '*');
  });
};
window.otodock.state = {};
window.otodock.stateRev = -1;
window.otodock.sharedLink = null;
window.otodock.onPush = function(cb){
  addEventListener('otodock:push', function(e){
    try { cb(e.detail.payload, e.detail); } catch (err) {}
  });
};
window.otodock.onState = function(cb){
  addEventListener('otodock:state', function(e){
    try { cb(e.detail.doc, e.detail.rev); } catch (err) {}
  });
};
// Accounts kept by the host: on a link the host
// keeps the app's own session token in a cookie of its own and tells the
// page through `app_session` (after every viewer_token, and after a set or
// a clear); otodock.session.set(token) / .clear() ask the host and resolve
// with {token, status} — `unavailable` on the dashboard, where a viewer
// has an identity already. The app reads the session from the verified
// claim (`session`), never from a header the page sets.
window.otodock.session = {token: null, _pending: []};
function otodockSessionAsk(msg){
  return new Promise(function(resolve){
    window.otodock.session._pending.push(resolve);
    parent.postMessage(Object.assign({source:'otodock-artifact', v:1}, msg), '*');
    setTimeout(function(){
      var i = window.otodock.session._pending.indexOf(resolve);
      if (i >= 0){ window.otodock.session._pending.splice(i, 1); resolve({token: window.otodock.session.token, status: 'timeout'}); }
    }, 15000);
  });
}
window.otodock.session.set = function(t){ return otodockSessionAsk({type: 'session_set', token: String(t || '')}); };
window.otodock.session.clear = function(){ return otodockSessionAsk({type: 'session_clear'}); };
// otodock.challenge(): the host renders the bot check over the page and
// resolves with a token the page sends on its own request as
// X-OtoDock-Challenge (the proxy verifies it once and never forwards it);
// null when the host has none (the dashboard, an install without one) or
// the person gave up.
window.otodock.challenge = function(){
  var reg = window.__otodockChallenge = window.__otodockChallenge || {seq: 0, pending: {}};
  var callId = 'h' + (++reg.seq);
  return new Promise(function(resolve){
    reg.pending[callId] = resolve;
    parent.postMessage({source:'otodock-artifact', v:1, type:'challenge', call_id: callId}, '*');
    setTimeout(function(){ if (reg.pending[callId]){ delete reg.pending[callId]; resolve(null); } }, 120000);
  });
};
// otodock.openExternal(url): the host opens an absolute http(s) URL in a
// new tab — on a link only a host the manifest declares under
// external.links, on the dashboard behind its consent chip unless declared
// — from a user gesture; the frame itself never navigates. Resolves with
// {status: opened|blocked|denied, reason}. The <a href> bridge posts the
// same `open_url` without a call id and is acked by the window event alone.
window.otodock.openExternal = function(url){
  var reg = window.__otodockOpen = window.__otodockOpen || {seq: 0, pending: {}};
  var callId = 'o' + (++reg.seq);
  return new Promise(function(resolve){
    reg.pending[callId] = resolve;
    parent.postMessage({source:'otodock-artifact', v:1, type:'open_url', url: String(url || ''), call_id: callId}, '*');
    setTimeout(function(){ if (reg.pending[callId]){ delete reg.pending[callId]; resolve({status: 'denied', reason: 'no answer'}); } }, 15000);
  });
};
addEventListener('message', function(e){
  if (!e.data || e.data.source !== 'otodock-host') return;
  if (e.data.type === 'app_session'){
    var sst = String(e.data.status || (e.data.token ? 'ok' : 'none'));
    window.otodock.session.token = e.data.token ? String(e.data.token) : null;
    var spend = window.otodock.session._pending; window.otodock.session._pending = [];
    for (var si = 0; si < spend.length; si++){ try { spend[si]({token: window.otodock.session.token, status: sst}); } catch (err) {} }
    try { window.dispatchEvent(new CustomEvent('otodock:session', {detail: {token: window.otodock.session.token, status: sst}})); } catch (err) {}
  }
  if (e.data.type === 'challenge_result'){
    var creg = window.__otodockChallenge || {pending: {}};
    var cr = creg.pending[String(e.data.call_id || '')];
    if (cr){ delete creg.pending[String(e.data.call_id || '')]; try { cr(e.data.token ? String(e.data.token) : null); } catch (err) {} }
  }
  if (e.data.type === 'open_url_ack' && e.data.call_id){
    var oreg = window.__otodockOpen || {pending: {}};
    var op = oreg.pending[String(e.data.call_id || '')];
    if (op){ delete oreg.pending[String(e.data.call_id || '')]; try { op({status: String(e.data.status || ''), reason: String(e.data.reason || '')}); } catch (err) {} }
  }
  if (e.data.type === 'push'){
    try {
      window.dispatchEvent(new CustomEvent('otodock:push', {
        detail: {payload: e.data.payload, ts: Number(e.data.ts || 0)}
      }));
    } catch (err) {}
  }
  if (e.data.type === 'state'){
    var rev = Number(e.data.rev || 0);
    if (rev > window.otodock.stateRev){
      window.otodock.stateRev = rev;
      window.otodock.state = (e.data.doc && typeof e.data.doc === 'object') ? e.data.doc : {};
      try {
        window.dispatchEvent(new CustomEvent('otodock:state', {
          detail: {doc: window.otodock.state, rev: rev}
        }));
      } catch (err) {}
    }
  }
  if (e.data.type === 'shared_link'){
    // Opened through an external link: the page may hide what a link
    // cannot do (buttons unless `actions`, and never feeds or navigation);
    // `links` are the hosts otodock.openExternal may open from here, `url`
    // the link's own address without its query (what a vendor's return
    // URL points back to), `query` the link page's own query string (data
    // — a Stripe success_url comes back to the link with it).
    var lk = Array.isArray(e.data.links) ? e.data.links.filter(function(h){ return typeof h === 'string'; }) : [];
    window.otodock.sharedLink = {actions: !!e.data.actions, links: lk,
      url: String(e.data.url || '').slice(0, 512), query: String(e.data.query || '').slice(0, 512)};
    try {
      window.dispatchEvent(new CustomEvent('otodock:shared-link', {detail: window.otodock.sharedLink}));
    } catch (err) {}
  }
  if (e.data.type === 'action_result'){
    try {
      window.dispatchEvent(new CustomEvent('otodock:action-result', {
        detail: {id: String(e.data.id || ''), ok: !!e.data.ok,
                 result: String(e.data.result || ''),
                 structured: (e.data.structured && typeof e.data.structured === 'object') ? e.data.structured : null,
                 call_id: String(e.data.call_id || '')}
      }));
    } catch (err) {}
  }
  if (e.data.type === 'open_ack'){
    try {
      window.dispatchEvent(new CustomEvent('otodock:open-ack', {
        detail: {status: String(e.data.status || ''), reason: String(e.data.reason || '')}
      }));
    } catch (err) {}
  }
  if (e.data.type === 'feed_update'){
    var subs = (window.__otodockFeeds || {})[String(e.data.feed || '')] || [];
    for (var i = 0; i < subs.length; i++){
      try { subs[i](e.data.rows || [], e.data.error || null); } catch (err) {}
    }
  }
  if (e.data.type === 'platform_result'){
    var preg = window.__otodockPlatform || {pending: {}};
    var p = preg.pending[String(e.data.call_id || '')];
    if (p){
      delete preg.pending[String(e.data.call_id || '')];
      try {
        if (e.data.ok) p.resolve(e.data.result);
        else { var perr = new Error(String(e.data.reason || 'unavailable')); perr.retry_after_ms = Number(e.data.retry_after_ms || 0); p.reject(perr); }
      } catch (err) {}
    }
  }
});
// Content-height reporting: hosts that size the frame to its content (the
// Dock's single-scroll layout) listen for this; fixed-height hosts ignore it.
// ResizeObserver catches feed-driven re-renders; 'load' covers the initial
// paint on browsers that fire RO before layout settles.
(function(){
  var last = 0;
  function report(){
    var d = document.documentElement;
    var h = Math.ceil(Math.max(d ? d.scrollHeight : 0,
                               document.body ? document.body.scrollHeight : 0));
    if (h > 0 && Math.abs(h - last) > 2){
      last = h;
      parent.postMessage({source:'otodock-artifact', v:1, type:'content_height',
        height:h}, '*');
    }
  }
  if (typeof ResizeObserver === 'function'){
    new ResizeObserver(report).observe(document.documentElement);
  } else {
    setInterval(report, 2000);
  }
  addEventListener('load', report);
})();
// Apps with a server: the host posts `viewer_token` after the
// page's `ready`; otodock.fetch(path, init) calls the app's own API under
// its base (derived from this document's path — the runtime stays static)
// with the token, credentials omitted, and waits through a 503 while the
// server starts; otodock.ws(path) opens the bridge, sends the auth frame
// first, re-sends it on rotation and reconnects with backoff.
(function(){
  var m = location.pathname.match(/^(\\/v1\\/apps\\/[0-9a-f-]{36}|\\/s\\/[A-Za-z0-9_-]+)\\//);
  var base = m ? m[1] : '';
  var tok = {value: '', exp: 0};
  var waiters = [];
  var sockets = [];
  window.otodock.appBase = base;
  window.otodock.viewerToken = function(){ return tok.value; };
  addEventListener('message', function(e){
    if (!e.data || e.data.source !== 'otodock-host' || e.data.type !== 'viewer_token') return;
    tok.value = String(e.data.token || ''); tok.exp = Number(e.data.exp || 0);
    while (waiters.length) { try { waiters.shift()(); } catch (err) {} }
    for (var i = 0; i < sockets.length; i++) { try { sockets[i]._auth(); } catch (err) {} }
    try { window.dispatchEvent(new CustomEvent('otodock:viewer-token', {detail: {exp: tok.exp}})); } catch (err) {}
  });
  function ready(){ return tok.value ? Promise.resolve() : new Promise(function(r){ waiters.push(r); }); }
  function status(state, retry){
    parent.postMessage({source:'otodock-artifact', v:1, type:'server_status', state: state, retry_after: retry || 0}, '*');
  }
  window.otodock.fetch = function(path, init){
    init = init || {};
    var p = String(path || '/');
    var url = base + '/api' + (p.charAt(0) === '/' ? p : '/' + p);
    var started = Date.now();
    return ready().then(function(){
      var h = new Headers(init.headers || {});
      h.set('Authorization', 'Bearer ' + tok.value);
      var opts = Object.assign({}, init, {headers: h, credentials: 'omit'});
      function attempt(){
        return fetch(url, opts).then(function(r){
          if (r.status === 503 && Date.now() - started < 30000){
            var ra = Number(r.headers.get('Retry-After') || 2);
            status(r.headers.get('X-OtoDock-Server') || 'starting', ra);
            return new Promise(function(res){ setTimeout(res, Math.min(ra, 5) * 1000); }).then(attempt);
          }
          status(r.status === 503 ? 'failed' : 'up', 0);
          return r;
        });
      }
      return attempt();
    });
  };
  // ONE socket per path, reused on every later call for it: this wrapper
  // reconnects with its own backoff, so a page that wraps a reconnect of
  // its own around it doubles the sockets on every close until the
  // platform's per-viewer cap refuses them all and the app looks
  // permanently offline. Reuse makes that
  // impossible instead of merely bounded.
  var byPath = {};
  window.otodock.ws = function(path){
    var proto = location.protocol === 'https:' ? 'wss://' : 'ws://';
    var p = path ? String(path) : '';
    var key = p ? (p.charAt(0) === '/' ? p : '/' + p) : '/';
    var held = byPath[key];
    if (held && !held._closed) return held;
    var url = proto + location.host + base + '/ws' + (p ? (p.charAt(0) === '/' ? p : '/' + p) : '');
    var w = {readyState: 0, onopen: null, onmessage: null, onclose: null, _q: [], _ws: null, _closed: false};
    var backoff = 1000;
    w._auth = function(){
      if (w._ws && w._ws.readyState === 1 && tok.value) w._ws.send(JSON.stringify({type: 'auth', token: tok.value}));
    };
    function open(){
      if (w._closed) return;
      ready().then(function(){
        if (w._closed) return;
        var s = new WebSocket(url); w._ws = s;
        s.onopen = function(){
          s.send(JSON.stringify({type: 'auth', token: tok.value}));
          w.readyState = 1; backoff = 1000;
          while (w._q.length) s.send(w._q.shift());
          if (w.onopen) w.onopen();
        };
        s.onmessage = function(ev){ if (w.onmessage) w.onmessage(ev); };
        s.onclose = function(ev){
          w.readyState = 3;
          if (w.onclose) w.onclose(ev);
          if (w._closed) return;
          if (ev.code === 4401){ tok.value = ''; parent.postMessage({source:'otodock-artifact', v:1, type:'viewer_token_expired'}, '*'); }
          if (ev.code === 4429){ try { console.warn('otodock.ws: the platform refused another socket for this app. This socket reconnects on its own — a page must not open or reconnect it a second time.'); } catch (err) {} }
          setTimeout(open, backoff); backoff = Math.min(backoff * 2, 30000);
        };
      });
    }
    w.send = function(d){ if (w._ws && w._ws.readyState === 1) w._ws.send(d); else w._q.push(d); };
    w.close = function(){ w._closed = true; delete byPath[key]; if (w._ws) w._ws.close(); };
    byPath[key] = w; sockets.push(w); open();
    return w;
  };
})();
// The focused text field: on every page it scrolls into view when the
// frame's visible area hides it (a phone's keyboard shrinks the frame). Once
// the host offers dictation (`dictation`), its box is reported
// (`dictation_field`, null when none is focused) and the host draws its own
// microphone over it; never a password field, never one inside
// [data-otodock-dictation="off"]. Words come as `dictation_text`: live words
// show in place, a final phrase lands at the caret, each with an `input`
// event so the page's own code sees typing.
(function(){
  var offered = false, field = null, span = null, raf = 0;
  var KINDS = {text: 1, search: 1, email: 1, url: 1, tel: 1};
  function isText(el){
    if (!el || el.nodeType !== 1 || el.disabled || el.readOnly) return false;
    if (el.closest && el.closest('[data-otodock-dictation="off"]')) return false;
    if (el.tagName === 'TEXTAREA') return true;
    if (el.tagName === 'INPUT') return KINDS[String(el.type || 'text').toLowerCase()] === 1;
    return el.isContentEditable === true;
  }
  function say(rect){
    parent.postMessage({source:'otodock-artifact', v:1, type:'dictation_field', rect: rect}, '*');
  }
  function report(){
    if (!offered) return;
    if (!field || document.activeElement !== field) return say(null);
    var b = field.getBoundingClientRect();
    say({x: b.left, y: b.top, w: b.width, h: b.height});
  }
  function inView(){
    var el = document.activeElement;
    if (!isText(el) || !el.scrollIntoView) return;
    var b = el.getBoundingClientRect();
    if (b.top < 0 || b.bottom > innerHeight) el.scrollIntoView({block: 'nearest'});
  }
  function soon(){
    if (raf) return;
    raf = requestAnimationFrame(function(){ raf = 0; inView(); report(); });
  }
  addEventListener('focusin', function(e){ if (isText(e.target)) { field = e.target; span = null; soon(); } });
  addEventListener('focusout', function(e){
    if (e.target !== field) return;
    field = null; span = null;
    if (offered) say(null);
  });
  addEventListener('resize', soon);
  addEventListener('scroll', function(){ if (field && offered) soon(); }, true);
  function put(text, final, replace){
    var el = field, piece = String(text || '');
    if (!el || document.activeElement !== el) return;
    if (el.isContentEditable){
      if (final && piece) document.execCommand('insertText', false, piece);
      return;
    }
    var v = String(el.value || '');
    if (!span){
      var at = el.selectionStart == null ? v.length : el.selectionStart;
      var end = el.selectionEnd == null ? at : el.selectionEnd;
      span = {start: at, done: 0, live: 0, cut: end};
    }
    var from = span.start + (replace ? 0 : span.done);
    var to = Math.max(span.start + span.done + span.live, span.cut || 0);
    var before = v.charAt(from - 1);
    if (piece && before && !/\\s/.test(before) && !/^[\\s.,;:!?]/.test(piece)) piece = ' ' + piece;
    el.value = v.slice(0, from) + piece + v.slice(to);
    var caret = from + piece.length;
    try { el.setSelectionRange(caret, caret); } catch (err) {}
    span.cut = 0;
    if (replace) { span.done = piece.length; span.live = 0; }
    else if (final) { span.done += piece.length; span.live = 0; }
    else span.live = piece.length;
    el.dispatchEvent(new InputEvent('input', {bubbles: true, inputType: 'insertText', data: piece}));
  }
  addEventListener('message', function(e){
    var d = e.data;
    if (!d || d.source !== 'otodock-host') return;
    if (d.type === 'dictation') { offered = d.available === true; if (offered) soon(); }
    else if (d.type === 'dictation_text') put(d.text, d.final === true, d.replace === true);
    else if (d.type === 'dictation_end') span = null;
  });
})();
// A click the platform refused says why in a small toast of the runtime's
// own, drawn in a closed shadow root so the page's styles never reach it;
// a page that shows refusals itself sets otodock.quiet = true. It shows the
// host's sentence alone, never the reason's code: a page's own mistake has
// no sentence and shows nothing.
(function(){
  window.addEventListener('otodock:action-ack', function(e){
    var d = (e && e.detail) || {};
    if (window.otodock.quiet === true || !d.sentence || !document.body) return;
    var host = document.createElement('div');
    var root = host.attachShadow({mode: 'closed'});
    var box = document.createElement('div');
    box.setAttribute('role', 'status');
    box.setAttribute('style', 'position:fixed;left:50%;bottom:16px;transform:translateX(-50%);' +
      'max-width:90vw;padding:8px 12px;border-radius:8px;background:#1f2937;color:#fff;' +
      'font:13px/1.4 system-ui,sans-serif;z-index:2147483647;box-shadow:0 2px 8px rgba(0,0,0,.3)');
    box.textContent = String(d.sentence);
    root.appendChild(box);
    document.body.appendChild(host);
    setTimeout(function(){ if (host.parentNode) host.parentNode.removeChild(host); }, 4000);
  });
})();
</script>"""
