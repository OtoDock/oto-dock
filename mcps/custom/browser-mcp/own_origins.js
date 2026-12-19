"use strict";
// The addresses OtoDock knows as its own (OTODOCK_OWN_ORIGINS, a line the
// platform writes for every tool, each as a browser writes an origin): no
// page of them loads in a browser this tool drives. Upstream refuses a
// request to an origin on its refused list, and a redirect passes by that
// list; the guard script, which upstream adds to every page, frame and tab,
// empties a document of one of these origins before its own scripts run,
// whatever brought the browser there.

const fs = require("fs");
const os = require("os");
const path = require("path");

function splitList(value) {
  return String(value || "").split(";").map((o) => o.trim()).filter(Boolean);
}

function ownOrigins(env = process.env) {
  return splitList(env.OTODOCK_OWN_ORIGINS);
}

function isOwnAddress(rawUrl, env = process.env) {
  let origin;
  try {
    origin = new URL(String(rawUrl)).origin;
  } catch (_) {
    return false;
  }
  return ownOrigins(env).includes(origin);
}

function guardScript(origins) {
  return `(() => { if (${JSON.stringify(origins)}.includes(location.origin)) { window.stop(); location.replace("about:blank"); } })();\n`;
}

// One guard file a process, written at its first start and removed when the
// process ends.
let guardFile = null;

function writeGuard(origins, adminScript) {
  if (guardFile) return guardFile;
  let body = guardScript(origins);
  if (adminScript) {
    try {
      body += fs.readFileSync(adminScript, "utf8");
    } catch (_) {
      // upstream refuses a missing script itself; the guard still runs
    }
  }
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "otodock-browser-guard-"));
  process.once("exit", () => fs.rmSync(dir, { recursive: true, force: true }));
  guardFile = path.join(dir, "guard.js");
  fs.writeFileSync(guardFile, body);
  return guardFile;
}

// The environment upstream starts with: the own addresses join the refused
// origins (a refused match wins over the agent's allow-list) and the guard
// joins the init scripts, an admin's own script after it. With no own
// address the environment is the process's, unchanged.
function innerEnv(env = process.env) {
  const own = ownOrigins(env);
  if (!own.length) return { ...env };
  return {
    ...env,
    PLAYWRIGHT_MCP_BLOCKED_ORIGINS: [...new Set([...splitList(env.PLAYWRIGHT_MCP_BLOCKED_ORIGINS), ...own])].join(";"),
    PLAYWRIGHT_MCP_INIT_SCRIPT: writeGuard(own, env.PLAYWRIGHT_MCP_INIT_SCRIPT),
  };
}

module.exports = { ownOrigins, isOwnAddress, guardScript, innerEnv };
