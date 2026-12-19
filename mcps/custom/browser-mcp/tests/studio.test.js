"use strict";
// Capture-studio unit tests — run with: node tests/studio.test.js
// Covers the pure logic in studio.js (display allocation policy, motion
// easing, coordinate mapping, zoom planning, X11 wire format, ffmpeg argv,
// tool routing) — the live Xvfb/Chrome/ffmpeg paths are exercised by the
// standalone smoke drive, not here.
const assert = require("assert");
const fs = require("fs");
const os = require("os");
const path = require("path");
const {
  displayCandidates, minimumJerk, viewportOffsetFromMetrics, zoomPlan,
  sanitizeTakeName, buildRecordArgs, buildAudioArgs, buildMuxArgs, fakeMicArgs,
  keycodeForKeysym, mergeToolsResult,
  buildHandshake, parseSetup, buildQueryExtension, buildGetKeyboardMapping,
  buildGetInputFocus, buildFakeInput, overlayScript,
  ownsTool, toolDefinitions, ZOOM_LADDER, POINTER_STYLES,
  assertStudioUrlAllowed, originEntryRegex,
} = require("../studio.js");
const { classifyClientLine } = require("../index.js");

// --- display allocation policy ---------------------------------------------
{
  const cands = displayCandidates();
  // :98 (film rig) and :99 (inspection browser) must be structurally
  // unreachable, and allocation probes downward from :97.
  assert.ok(!cands.includes(98) && !cands.includes(99), "forbidden displays excluded");
  assert.strictEqual(cands[0], 97);
  assert.ok(cands.length >= 5, "enough candidates for parallel studios");
  assert.deepStrictEqual([...cands].sort((a, b) => b - a), cands, "descending probe order");
}

// --- minimum-jerk easing -----------------------------------------------------
{
  assert.strictEqual(minimumJerk(0), 0);
  assert.strictEqual(minimumJerk(1), 1);
  assert.ok(Math.abs(minimumJerk(0.5) - 0.5) < 1e-9, "symmetric at midpoint");
  let prev = 0;
  for (let i = 1; i <= 20; i++) {
    const v = minimumJerk(i / 20);
    assert.ok(v >= prev, "monotonic");
    prev = v;
  }
  // slow start: far less ground covered in the first 10% than linear
  assert.ok(minimumJerk(0.1) < 0.02);
}

// --- viewport offset (the DIP-vs-CSS zoom fix) -------------------------------
{
  // Kiosk at 100%: no borders, no offset.
  assert.deepStrictEqual(
    viewportOffsetFromMetrics({ sx: 0, sy: 0, ow: 1920, oh: 1080, iw: 1920, ih: 1080 }, 1),
    [0, 0]
  );
  // Kiosk at 150% zoom: inner is CSS px (1280x720), outer stays DIP — naive
  // (ow - iw) math would invent a 320px phantom border; the dpr-scaled math
  // must not.
  assert.deepStrictEqual(
    viewportOffsetFromMetrics({ sx: 0, sy: 0, ow: 1920, oh: 1080, iw: 1280, ih: 720 }, 1.5),
    [0, 0]
  );
  // Windowed: symmetric side borders, the rest of the vertical delta is the
  // title/toolbar chrome above the viewport.
  const [ox, oy] = viewportOffsetFromMetrics(
    { sx: 100, sy: 50, ow: 1000, oh: 800, iw: 996, ih: 700 }, 1
  );
  assert.strictEqual(ox, 102);
  assert.strictEqual(oy, 50 + (800 - 700) - 2);
}

// --- zoom planning ------------------------------------------------------------
{
  assert.deepStrictEqual(zoomPlan(150), { percent: 150, steps: 3 }); // 110, 125, 150
  assert.deepStrictEqual(zoomPlan(100), { percent: 100, steps: 0 });
  assert.deepStrictEqual(zoomPlan(80), { percent: 80, steps: -2 }); // 90, 80
  assert.strictEqual(zoomPlan(147).percent, 150); // snaps to the ladder
  assert.strictEqual(zoomPlan(500).steps, ZOOM_LADDER.length - 1 - ZOOM_LADDER.indexOf(100));
  assert.strictEqual(zoomPlan(-5), null);
  assert.strictEqual(zoomPlan("nope"), null);
}

// --- take names ----------------------------------------------------------------
assert.strictEqual(sanitizeTakeName("take1"), "take1");
assert.strictEqual(sanitizeTakeName("take one.mp4"), "take_one");
assert.strictEqual(sanitizeTakeName("../../etc/passwd"), ".._.._etc_passwd".replace(/\//g, "_"));
assert.ok(!sanitizeTakeName("a/b\\c").match(/[/\\]/));
assert.strictEqual(sanitizeTakeName(""), "take");
assert.strictEqual(sanitizeTakeName(".."), "take");

// --- ffmpeg argv -----------------------------------------------------------------
{
  const base = { display: 97, width: 1920, height: 1080, fps: 30, crf: 18, drawMouse: true, outPath: "/tmp/t.mp4" };
  const v = buildRecordArgs(base);
  assert.ok(v.includes("x11grab") && v.includes(":97") && v.includes("1920x1080"));
  assert.ok(v.includes("-draw_mouse") && v[v.indexOf("-draw_mouse") + 1] === "1");
  // The take ffmpeg is VIDEO-ONLY by design — a combined x11grab+PCM process
  // is signal-deaf and mangles the video timeline (see buildRecordArgs).
  assert.ok(!v.includes("s16le") && !v.includes("aac") && !v.includes("pipe:0"), "video leg carries no audio");
  assert.strictEqual(v[v.length - 1], "/tmp/t.mp4");
  assert.ok(buildRecordArgs({ ...base, drawMouse: false })[v.indexOf("-draw_mouse") + 1] === "0",
    "overlay takes hide the real cursor");
  const a = buildAudioArgs("/tmp/a.pcm", "/tmp/a.m4a");
  assert.ok(a.includes("/tmp/a.pcm") && a.includes("s16le") && a.includes("aac"), "audio leg: fifo → aac");
  assert.strictEqual(a[a.length - 1], "/tmp/a.m4a");
  // Mux: positive offset delays the audio; negative trims its lead-in.
  const mPos = buildMuxArgs("/v.mp4", "/a.m4a", 1.234, "/out.mp4");
  assert.ok(mPos.join(" ").includes("-itsoffset 1.234 -i /a.m4a"));
  assert.ok(mPos.join(" ").includes("-c copy"), "mux is lossless");
  const mNeg = buildMuxArgs("/v.mp4", "/a.m4a", -0.5, "/out.mp4");
  assert.ok(mNeg.join(" ").includes("-ss 0.500 -i /a.m4a"));
  assert.ok(!mNeg.includes("-itsoffset"));
}

// --- fake microphone flags --------------------------------------------------------
{
  const f = fakeMicArgs("/takes/prompt.wav", false);
  assert.ok(f.includes("--use-fake-device-for-media-stream"), "fake capture device");
  assert.ok(f.includes("--use-fake-ui-for-media-stream"), "permission auto-accept (no bubble on camera)");
  // Default plays once then feeds silence — a looping prompt would re-trigger
  // STT before its silence endpoint fires.
  assert.ok(f.includes("--use-file-for-fake-audio-capture=/takes/prompt.wav%noloop"));
  const loop = fakeMicArgs("/takes/bed.wav", true);
  assert.ok(loop.includes("--use-file-for-fake-audio-capture=/takes/bed.wav"), "loop mode drops %noloop");
  assert.ok(!loop.join(" ").includes("%noloop"));
}

// --- keysym → keycode -----------------------------------------------------------
{
  // Synthetic 2-column map for keycodes 8..10: '=' unshifted on 9, Control on 10.
  const mapping = { minKeycode: 8, perKeycode: 2, keysyms: [0x61, 0x41, 0x3d, 0x2b, 0xffe3, 0] };
  assert.strictEqual(keycodeForKeysym(mapping, 0x3d), 9);
  assert.strictEqual(keycodeForKeysym(mapping, 0xffe3), 10);
  assert.strictEqual(keycodeForKeysym(mapping, 0x2b), 9); // shifted column found too
  assert.strictEqual(keycodeForKeysym(mapping, 0x999), null);
}

// --- X11 wire format --------------------------------------------------------------
{
  const hs = buildHandshake();
  assert.strictEqual(hs.length, 12);
  assert.strictEqual(hs.readUInt8(0), 0x6c); // little-endian
  assert.strictEqual(hs.readUInt16LE(2), 11); // protocol 11
  assert.strictEqual(hs.readUInt16LE(6), 0); // no auth
}
{
  const qe = buildQueryExtension("XTEST");
  assert.strictEqual(qe.length, 16); // 8 + 5 + 3 pad
  assert.strictEqual(qe.readUInt8(0), 98);
  assert.strictEqual(qe.readUInt16LE(2), 4); // length in 4-byte units
  assert.strictEqual(qe.readUInt16LE(4), 5); // name length
  assert.strictEqual(qe.toString("latin1", 8, 13), "XTEST");
}
{
  const km = buildGetKeyboardMapping(8, 248);
  assert.strictEqual(km.length, 8);
  assert.strictEqual(km.readUInt8(0), 101);
  assert.strictEqual(km.readUInt16LE(2), 2);
  assert.strictEqual(km.readUInt8(4), 8);
  assert.strictEqual(km.readUInt8(5), 248);
}
{
  const gif = buildGetInputFocus();
  assert.strictEqual(gif.length, 4);
  assert.strictEqual(gif.readUInt8(0), 43);
  assert.strictEqual(gif.readUInt16LE(2), 1);
}
{
  // FakeInput is exactly 36 bytes (xXTestFakeInputReq): motion carries
  // absolute root coords at offsets 24/26.
  const fi = buildFakeInput(130, 6, 0, 960, 540);
  assert.strictEqual(fi.length, 36);
  assert.strictEqual(fi.readUInt8(0), 130); // queried major opcode
  assert.strictEqual(fi.readUInt8(1), 2); // X_XTestFakeInput
  assert.strictEqual(fi.readUInt16LE(2), 9); // 36 / 4
  assert.strictEqual(fi.readUInt8(4), 6); // MotionNotify
  assert.strictEqual(fi.readInt16LE(24), 960);
  assert.strictEqual(fi.readInt16LE(26), 540);
  assert.strictEqual(fi.readUInt32LE(8), 0); // CurrentTime
  assert.strictEqual(fi.readUInt32LE(12), 0); // current-screen root
  const key = buildFakeInput(130, 2, 37, 0, 0); // KeyPress keycode 37
  assert.strictEqual(key.readUInt8(4), 2);
  assert.strictEqual(key.readUInt8(5), 37);
  const btn = buildFakeInput(130, 5, 1, 0, 0); // ButtonRelease button 1
  assert.strictEqual(btn.readUInt8(4), 5);
  assert.strictEqual(btn.readUInt8(5), 1);
}
{
  // Setup body: min/max keycode at offsets 26/27 of the fixed part.
  const body = Buffer.alloc(40);
  body.writeUInt32LE(0x02000000, 4); // resource-id-base
  body.writeUInt32LE(0x001fffff, 8); // resource-id-mask
  body.writeUInt8(8, 26);
  body.writeUInt8(255, 27);
  const setup = parseSetup(body);
  assert.strictEqual(setup.minKeycode, 8);
  assert.strictEqual(setup.maxKeycode, 255);
  assert.strictEqual(setup.resourceIdBase, 0x02000000);
}

// --- overlay cursors ---------------------------------------------------------------
{
  for (const style of ["overlay-arrow", "overlay-touch"]) {
    const js = overlayScript(style);
    // The imperative hook is the iframe-freeze fix — every glide step calls it.
    assert.ok(js.includes("__studioCursorSet"), `${style} has the imperative position hook`);
    assert.ok(js.includes("pointer-events:none"), `${style} cursor never eats clicks`);
    assert.ok(js.includes("2147483647"), `${style} sits above everything`);
  }
  const touch = overlayScript("overlay-touch");
  assert.ok(touch.includes("__studio_ripple") && touch.includes("__studioRipple"), "touch has the tap ripple");
  assert.ok(touch.includes("scale(.82)"), "touch has press-shrink feedback");
  assert.ok(overlayScript("overlay-arrow").includes("<svg"), "arrow is the SVG cursor");
}

// --- tool surface -------------------------------------------------------------------
{
  const defs = toolDefinitions();
  const names = defs.map((d) => d.name);
  assert.strictEqual(new Set(names).size, names.length, "unique tool names");
  for (const d of defs) {
    assert.ok(d.name.startsWith("studio_"), "family prefix");
    assert.ok(d.description && d.inputSchema && d.inputSchema.type === "object");
    assert.ok(ownsTool(d.name), `handler exists for ${d.name}`);
  }
  for (const required of [
    "studio_start", "studio_stop", "studio_record_start", "studio_record_stop",
    "studio_glide", "studio_click", "studio_type", "studio_press", "studio_scroll",
    "studio_set_zoom", "studio_screenshot", "studio_wait_text", "studio_wait_text_gone",
  ]) {
    assert.ok(names.includes(required), `${required} present`);
  }
  assert.ok(!ownsTool("browser_navigate"), "everyday browser tools are not intercepted");
  const start = defs.find((d) => d.name === "studio_start");
  assert.deepStrictEqual(start.inputSchema.properties.pointer.enum, POINTER_STYLES);
}

// --- tools/list merge ----------------------------------------------------------------
{
  const msg = { jsonrpc: "2.0", id: 3, result: { tools: [{ name: "browser_navigate" }] } };
  const merged = mergeToolsResult(msg, toolDefinitions());
  assert.strictEqual(merged.result.tools[0].name, "browser_navigate");
  assert.ok(merged.result.tools.some((t) => t.name === "studio_start"));
  // Error responses and odd shapes pass through untouched.
  const err = { jsonrpc: "2.0", id: 4, error: { code: -1, message: "x" } };
  assert.deepStrictEqual(mergeToolsResult(err, toolDefinitions()), err);
}

// --- client-line routing ---------------------------------------------------------------
{
  const owns = (n) => n.startsWith("studio_");
  assert.deepStrictEqual(
    classifyClientLine('{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"studio_status"}}', owns),
    { kind: "studio", id: 1, params: { name: "studio_status" } }
  );
  assert.deepStrictEqual(
    classifyClientLine('{"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}', owns),
    { kind: "tools-list", id: 2 }
  );
  assert.strictEqual(
    classifyClientLine('{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"browser_click"}}', owns).kind,
    "forward"
  );
  assert.strictEqual(classifyClientLine('{"jsonrpc":"2.0","id":4,"method":"initialize"}', owns).kind, "forward");
  assert.strictEqual(classifyClientLine("not json", owns).kind, "forward");
  // A notification named like a studio call (no id) is not a request — forward.
  assert.strictEqual(
    classifyClientLine('{"jsonrpc":"2.0","method":"tools/call","params":{"name":"studio_stop"}}', owns).kind,
    "forward"
  );
}

// --- studio_goto origin limits -----------------------------------------------------
// The studio honours the two @playwright/mcp lists with the same entry
// semantics (origin, bare host[:port] on any scheme, `https://host:*`).
{
  const withEnv = (vars, fn) => {
    const saved = {};
    for (const k of ["PLAYWRIGHT_MCP_ALLOWED_ORIGINS", "PLAYWRIGHT_MCP_BLOCKED_ORIGINS", "OTODOCK_OWN_ORIGINS"]) {
      saved[k] = process.env[k];
      delete process.env[k];
    }
    Object.assign(process.env, vars);
    try { fn(); } finally {
      for (const k of Object.keys(saved)) {
        if (saved[k] === undefined) delete process.env[k]; else process.env[k] = saved[k];
      }
    }
  };
  const ok = (url) => assert.doesNotThrow(() => assertStudioUrlAllowed(url), url);
  const refused = (url, re) => assert.throws(() => assertStudioUrlAllowed(url), re, url);

  // entry → URL-glob regex, mirroring originOrHostGlob + globToRegex
  assert.ok(originEntryRegex("https://example.com:*").test("https://example.com:8443/p"));
  assert.ok(!originEntryRegex("https://example.com:*").test("https://example.com/p"));
  assert.ok(originEntryRegex("https://example.com:443").test("https://example.com/"), "default port normalised");
  assert.ok(originEntryRegex("example.com").test("http://example.com/x") &&
            originEntryRegex("example.com").test("https://example.com/x"), "bare host, any scheme");
  assert.ok(!originEntryRegex("example.com").test("https://sub.example.com/"), "no subdomain creep");
  assert.ok(!originEntryRegex("localhost:3000").test("http://localhost:3001/"));

  // no lists: whatever the machine reaches, loopback included (F46)
  withEnv({}, () => {
    ok("http://localhost:8400/");
    ok("https://example.com/");
    refused("file:///etc/passwd", /http\(s\) URLs only/);
  });
  // allow-list: everything outside it refuses, inside it opens (loopback too)
  withEnv({ PLAYWRIGHT_MCP_ALLOWED_ORIGINS: "https://docs.example.com; http://localhost:8400" }, () => {
    ok("https://docs.example.com/guide?x=1");
    ok("http://localhost:8400/login");
    refused("https://example.com/", /outside this agent's allowed origins/);
    refused("http://localhost:8401/", /outside this agent's allowed origins/);
  });
  // blocked list: a match refuses even when the allow-list names it (deny wins)
  withEnv({ PLAYWRIGHT_MCP_BLOCKED_ORIGINS: "localhost:*;https://internal.example.com",
            PLAYWRIGHT_MCP_ALLOWED_ORIGINS: "https://internal.example.com;https://example.com" }, () => {
    refused("https://internal.example.com/", /blocked origins list/);
    refused("http://localhost:8400/", /blocked origins list/);
    ok("https://example.com/");
  });
  // As shipped the studio opens OtoDock's own address under the agent's
  // other limits. With its switch on, the one answer refuses the address
  // whatever the allow-list names, and opens the same host on another port.
  const { OWN_ADDRESS } = require("../studio.js");
  withEnv({ OTODOCK_OWN_ORIGINS: "https://otodock.example.com;http://192.0.2.10:8400",
            PLAYWRIGHT_MCP_ALLOWED_ORIGINS: "https://otodock.example.com;https://example.com;http://192.0.2.10:8401" }, () => {
    ok("https://otodock.example.com/agents");
    refused("http://192.0.2.10:8400/", /outside this agent's allowed origins/);
    OWN_ADDRESS.refused = true;
    try {
      refused("https://otodock.example.com/agents", /this OtoDock's own address/);
      refused("http://192.0.2.10:8400/", /this OtoDock's own address/);
      ok("https://example.com/");
      ok("http://192.0.2.10:8401/");
    } finally {
      OWN_ADDRESS.refused = false;
    }
  });
}

// --- the studio's later addresses -------------------------------------------------
// Its start address is judged before anything starts, its context carries the
// guard, and a main frame a page leads to an address it may not open goes
// blank (a page's frames and non-web addresses are left to the guard).
(async () => {
  const { guardStudioContext, watchStudioPage, Studio, OWN_ADDRESS, assertStudioUrlAllowed } = require("../studio.js");
  const { guardScript } = require("../own_origins.js");
  const saved = process.env.OTODOCK_OWN_ORIGINS;
  process.env.OTODOCK_OWN_ORIGINS = "https://otodock.example.com";
  const own = { url: () => "https://otodock.example.com/by-redirect" };
  const watched = () => {
    const gone = [];
    const page = { mainFrame: () => own, on: (e, f) => { page.handler = f; },
                   goto: async (u) => { gone.push(u); } };
    watchStudioPage(page);
    return { page, gone };
  };
  try {
    // As shipped the switch allows, in both places together: the address is
    // judged like any other, no page is guarded, and a page led there stays.
    assert.strictEqual(OWN_ADDRESS.refused, false);
    assertStudioUrlAllowed("https://otodock.example.com/agents");
    const lifted = [];
    await guardStudioContext({ addInitScript: async (s) => lifted.push(s), on: () => {} });
    assert.deepStrictEqual(lifted, []);
    const shipped = watched();
    shipped.page.handler(own);
    assert.deepStrictEqual(shipped.gone, []);
    // Turned to refuse, both places refuse together.
    OWN_ADDRESS.refused = true;
    try {
      if (process.platform === "linux") {
        await assert.rejects(new Studio().start({ url: "https://otodock.example.com/agents" }),
                             /this OtoDock's own address/);
      }
      const scripts = [], listeners = {};
      await guardStudioContext({ addInitScript: async (s) => scripts.push(s), on: (e, f) => { listeners[e] = f; } });
      assert.deepStrictEqual(scripts, [guardScript(["https://otodock.example.com"])]);
      assert.strictEqual(typeof listeners.page, "function");
      const { page, gone } = watched();
      page.handler(own);
      page.handler({ url: () => "https://otodock.example.com/in-a-frame" });
      const other = { url: () => "https://example.com/" };
      page.mainFrame = () => other;
      page.handler(other);
      page.handler({ url: () => "about:blank" });
      assert.deepStrictEqual(gone, ["about:blank"]);
    } finally {
      OWN_ADDRESS.refused = false;
    }
  } finally {
    if (saved === undefined) delete process.env.OTODOCK_OWN_ORIGINS; else process.env.OTODOCK_OWN_ORIGINS = saved;
  }
})().catch((e) => { console.error(e); process.exit(1); });

// --- the environment upstream starts with ------------------------------------------
// OtoDock's own addresses join the refused list, the admin's own entries
// stay, and the guard script that empties a document of them is upstream's
// init script, with the admin's own script after it. No own address: the
// environment is the process's.
{
  const { innerEnv, guardScript } = require("../own_origins.js");
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "own-origins-"));
  const admin = path.join(tmp, "admin.js");
  fs.writeFileSync(admin, "window.adminScript = 1;\n");
  const env = innerEnv({ OTODOCK_OWN_ORIGINS: "https://otodock.example.com;http://192.0.2.10:8400",
                         PLAYWRIGHT_MCP_BLOCKED_ORIGINS: "https://internal.example.com",
                         PLAYWRIGHT_MCP_INIT_SCRIPT: admin, OTHER: "kept" });
  assert.strictEqual(env.PLAYWRIGHT_MCP_BLOCKED_ORIGINS,
                     "https://internal.example.com;https://otodock.example.com;http://192.0.2.10:8400");
  assert.strictEqual(env.OTHER, "kept");
  const guard = fs.readFileSync(env.PLAYWRIGHT_MCP_INIT_SCRIPT, "utf8");
  assert.ok(guard.startsWith(guardScript(["https://otodock.example.com", "http://192.0.2.10:8400"])));
  assert.ok(guard.endsWith("window.adminScript = 1;\n"));
  const none = innerEnv({ PLAYWRIGHT_MCP_BLOCKED_ORIGINS: "https://internal.example.com" });
  assert.deepStrictEqual(none, { PLAYWRIGHT_MCP_BLOCKED_ORIGINS: "https://internal.example.com" });
  // The everyday tools refuse the address whatever the studio's switch says:
  // the same environment either way, and their code never names it.
  const { OWN_ADDRESS } = require("../studio.js");
  for (const refusedByStudio of [false, true]) {
    OWN_ADDRESS.refused = refusedByStudio;
    try {
      const again = innerEnv({ OTODOCK_OWN_ORIGINS: "https://otodock.example.com;http://192.0.2.10:8400",
                               PLAYWRIGHT_MCP_BLOCKED_ORIGINS: "https://internal.example.com",
                               PLAYWRIGHT_MCP_INIT_SCRIPT: admin, OTHER: "kept" });
      assert.deepStrictEqual(again, env, refusedByStudio);
    } finally {
      OWN_ADDRESS.refused = false;
    }
  }
  for (const file of ["../own_origins.js", "../index.js"]) {
    assert.ok(!/OWN_ADDRESS/.test(fs.readFileSync(path.join(__dirname, file), "utf8")), file);
  }
  // The guard empties a document of an own address and leaves any other.
  for (const [origin, emptied] of [["https://otodock.example.com", true], ["https://example.com", false]]) {
    let stopped = false, replaced = null;
    const window = { stop: () => { stopped = true; } };
    const location = { origin, replace: (u) => { replaced = u; } };
    new Function("window", "location", guardScript(["https://otodock.example.com"]))(window, location);
    assert.strictEqual(stopped, emptied, origin);
    assert.strictEqual(replaced, emptied ? "about:blank" : null, origin);
  }
  fs.rmSync(tmp, { recursive: true, force: true });
  // The guard's folder goes when the process that wrote it ends.
  const written = require("child_process").execFileSync(process.execPath, ["-e",
    `const { innerEnv } = require(${JSON.stringify(require.resolve("../own_origins.js"))});
     process.stdout.write(innerEnv({ OTODOCK_OWN_ORIGINS: "https://otodock.example.com" }).PLAYWRIGHT_MCP_INIT_SCRIPT);`],
    { encoding: "utf8" });
  assert.ok(written.endsWith("guard.js"), written);
  assert.ok(!fs.existsSync(path.dirname(written)), written);
}

// --- non-Linux gating ---------------------------------------------------------------
// Off-Linux the tools must not be advertised, but a stray studio_* call must
// still be answered with the clear "requires Linux" error (not forwarded to
// the playwright child as an unknown tool). Async because dispatch reads
// process.platform inside its queued op — the stub must stay in place until
// the dispatches are awaited.
(async () => {
  const { dispatch } = require("../studio.js");
  const realPlatform = Object.getOwnPropertyDescriptor(process, "platform");
  const setPlatform = (v) =>
    Object.defineProperty(process, "platform", { value: v, configurable: true });
  try {
    for (const os of ["win32", "darwin"]) {
      setPlatform(os);
      assert.deepStrictEqual(toolDefinitions(), [], `no studio tools advertised on ${os}`);
      assert.ok(ownsTool("studio_start"), `dispatch still owns studio calls on ${os}`);
      const msg = { jsonrpc: "2.0", id: 9, result: { tools: [{ name: "browser_navigate" }] } };
      assert.strictEqual(mergeToolsResult(msg, toolDefinitions()).result.tools.length, 1);
    }
    setPlatform("win32");
    for (const name of ["studio_start", "studio_goto", "studio_click"]) {
      const resp = await dispatch(10, { name, arguments: {} });
      assert.ok(resp.result.isError, `${name} errors on win32`);
      assert.ok(
        resp.result.content[0].text.includes("requires Linux"),
        `${name} reports the Linux requirement, got: ${resp.result.content[0].text}`
      );
    }
    setPlatform("linux");
    assert.ok(toolDefinitions().length >= 15, "linux keeps the full studio tool set");
  } finally {
    Object.defineProperty(process, "platform", realPlatform);
  }
  console.log("capture-studio: all tests passed");
})().catch((e) => {
  console.error(e);
  process.exit(1);
});
