# `mcps/_shared`: reusable MCP building blocks

Shared, **MCP-agnostic** components. Each consumer keeps its own copy in its folder, byte for byte the same as
the one here. Edit the copy here first, then every consumer's copy.

## `stream_sidecar.py`: session-lifecycle sidecar

A thin streaming reverse-proxy that sits in front of a **streamable-HTTP** MCP
server (which runs on an internal port). Fully env-driven. It knows nothing about
the MCP behind it. It adds the session lifecycle the OtoDock layer needs:

- It maps the OtoDock `?session_id=<oto>` (injected by the proxy on every
  request) to the server's `mcp-session-id`.
- It **idle-GCs** abandoned sessions (`SESSION_IDLE_S`) via a `DELETE`. That is
  the backstop for a CLI that exits without the session-terminating `DELETE`.
  Such an exit otherwise leaks the server's per-session state, e.g. a browser
  context.
- It exposes **`POST /internal/close-session {"session_id"}`**, so the OtoDock
  proxy (`proxy/services/infra/browser_session.py`) tears a session down the
  instant it kills the agent session.
- It exposes **`GET /internal/sessions?except_prefix=<p>`**, which answers
  `{"open": n}`: the sessions whose OtoDock id does not start with `<p>`.
  Camoufox's health checker leaves its own sessions out this way to tell when
  the browser is idle. No session ids leave the container.

Everything else **streams straight through** (transparent proxy). The
long-lived server-to-client SSE `GET` has no read timeout. A request/response
call is bounded by `OTO_MCP_CALL_TIMEOUT_S`.

An idle SSE stream gets periodic keepalive comments, and every write to an
attached client refreshes its session. So a quiet client that stays connected
is never idle-GC'd. A request whose session the server no longer knows (a 404
upstream) drops it from the map.

It deliberately does **not** keep a session alive on a client's behalf. A
session lives while its client holds the standalone `GET` and answers the
server's heartbeat pings. There is a ping every 3 s from the session's first
tool call. The session is closed when one goes unanswered for 5 s.

### Env contract

| var | default | meaning |
|---|---|---|
| `MCP_UPSTREAM` | `http://127.0.0.1:8930` | the internal MCP server URL |
| `ROUTER_PORT` | `8931` | the public port the sidecar listens on |
| `SESSION_IDLE_S` | `600` | idle-GC: tear down a session idle this long |
| `SSE_KEEPALIVE_S` | `20` | client-SSE idle keepalive-comment interval |
| `OTO_MCP_CALL_TIMEOUT_S` | `90` | read limit of a request/response call (a wedged tool call answers 502) |
| `SCREENSHOTS_DIR` | `/screenshots` | the shared screenshots folder the GC pass keeps small (nothing happens when it does not exist) |
| `SCREENSHOTS_MAX_AGE_S` | `2400` | a screenshot older than this is removed |
| `SCREENSHOTS_MAX_COUNT` | `200` | past the newest this many, a screenshot older than the grace is removed |
| `SCREENSHOTS_GRACE_S` | `180` | the count limit never removes a screenshot younger than this |

### How to use it (vendored copy)

Consumer MCPs are **self-contained**. Vendor a copy of `stream_sidecar.py` into
the MCP's own folder, byte for byte the same as this reference copy. The
community catalog's `camoufox/stream_sidecar.py` is such a copy. Then copy it
in the MCP's `Dockerfile`:

```dockerfile
RUN pip install --no-cache-dir aiohttp
COPY stream_sidecar.py /app/stream_sidecar.py
```

(The old BuildKit `additional_contexts` mount of `../../_shared` was dropped:
catalog installs build from the MCP folder alone.)

Then run it from the entrypoint (after the MCP server is up on the internal port):

```bash
MCP_UPSTREAM=http://127.0.0.1:8930 ROUTER_PORT=8931 python3 /app/stream_sidecar.py &
```

The first consumer is the community catalog's `camoufox`.

### Tests

Unit tests for the pure session-map logic live in the proxy's test suite
rather than in this tree. The file is
**`proxy/tests/mcp/test_stream_sidecar.py`**, and it points its import back
here. The tests cover:

- open/refresh
- the oto-to-mcp mapping and back
- the oto-reuse remap guard
- the attached-stream refresh
- the session count
- one GC pass

aiohttp is imported lazily, so the test file runs with no deps:

```bash
python3 proxy/tests/mcp/test_stream_sidecar.py    # standalone, no pytest / aiohttp / DB
```

The aiohttp-backed handlers are verified end to end over a real MCP, not in unit
tests.

## `tool_args.py`: a tool call's arguments, checked with the schema it was listed with

The MCP SDK checks a call's arguments by default and answers the first
problem without naming the argument. It also refuses a value that misses an
enum only by its case. A custom MCP registers its handler with
`@server.call_tool(validate_input=False)` and checks the arguments itself:

```python
from _tool_args import ToolArgs

TOOL_ARGS = ToolArgs()

@server.list_tools()
async def list_tools():
    return TOOL_ARGS.listed([...])          # records each tool's inputSchema

@server.call_tool(validate_input=False)
async def call_tool(name, arguments):
    arguments, refusal = TOOL_ARGS.check(name, arguments)
    if refusal is not None:
        return refusal                      # CallToolResult, isError=True
    ...
```

`check` takes a string that equals exactly one member of its enum, once both
are folded, as that member. Folding covers case, and `-` or a space read as
`_`. `check` walks nested objects and array items. It never guesses between
two members and never coerces a type.

What is still invalid is refused with the SDK's own validation steps (the
same draft, `check_schema`, no format checker). The refusal has:

- every problem named by its argument (`operations[2].op`, `notify.severity`)
- an enum's allowed values listed
- the SDK's own first problem first
- five at most
- the tool to call again

A tool that was never listed passes unchecked, as with the SDK. A schema
jsonschema cannot read raises, which the SDK answers as an error result.

### How to use it (vendored copy)

Copy this file into the MCP's folder as `_tool_args.py`, byte for byte. An MCP
imports nothing outside its own folder, and a Docker MCP's `COPY *.py` takes
the file along. `proxy/tests/mcp/test_tool_args.py` holds every copy equal to
this one. It also calls each server through the SDK with an argument it must
refuse. The file holds no module-level state: the copies share one module
name.

## `refusal.py`: what an agent reads when the platform refuses a call

A first-party tool that calls the platform turns a refusal into a sentence:
what was not done, then why. `refused(what, response)` reads the route's own
`detail`, else `error`, when it is text. With none it answers one of three
fixed sentences, for a 422, a 5xx and any other status. The raw answer never
reaches the agent, which passes what it reads on to a person.

```python
from _refusal import refused

if resp.status_code >= 400:
    return _error(refused("The reminder was not created.", resp))
```

`reason_of(status, body)` answers the reason alone, for a tool that already
holds the body. A machine's code (`tunnel-no-response`) is never a reason. A
`detail` that is an object reads as its message, with the names it lists.

A call that starts work passes `starts_work=True`: a delegation, a task's
run, a new agent, a phone call, a check's run and a meeting. When the
platform fails with no sentence, the work may have begun. The tool then
answers `MAY_HAVE_BEEN_DONE` alone, never that it was not done, and never
to try again.

### How to use it (vendored copy)

Copy this file into the MCP's folder as `_refusal.py`, byte for byte.
`proxy/tests/mcp/test_refusal.py` holds every copy equal to this one. It
also lists every tool that has one and calls each with a refused answer.

## `path_guard.py`: where a media tool saves a file it made

A media tool (pictures, video, music, speech, saved web pictures) saves what it
made under the workspace the platform hands it through the manifest's
`path_env` (the `workspace` role). `save_path(root, save_path, ext=...,
prefix=..., root_name=...)` answers the place. `save_paths(root, save_path,
count, ...)` answers the places of the files one call makes:

- nothing given: `<root>/generated-assets/<prefix>_<8 hex>.<ext>`
- a bare file name: that name in `<root>/generated-assets/`
- a relative path with a folder: joined under the root
- an absolute path under the root: kept
- an absolute path elsewhere, or a relative one that climbs out: its file name
  in `<root>/generated-assets/`
- a folder (a path ending in `/`, or one that names an existing folder): a
  made-up file name in it, and the workspace itself counts as nothing given
- several files: a made-up name each in a folder, and a file's own name
  numbered (`cat_1.png`, `cat_2.png`)

A bare name, or a path that leaves the workspace, is looked up in
`<root>/generated-assets/` alone. So `photos` saves the file
`generated-assets/photos`, even when the workspace has a folder `photos/`.

A tool passes `default_dir` for a folder of its own (image search keeps
`images/`). `save_refusal(root)` is asked before a paid call: a session that
cannot write the workspace makes nothing. The tool answers with the refusal
as it is, an error answer. The guard is a courtesy, never the
boundary: the platform judges a declared path argument before the tool sees it.

### How to use it (vendored copy)

Copy this file into the MCP's folder as `_path_guard.py`, byte for byte.
`proxy/tests/mcp/test_path_guard.py` holds every copy equal to this one and
tests the rules once.

## `tool_job.py`: a long call that runs on as a job

A tool whose call can outlast its caller's wait (a vendor's video, a long
render) asks the platform for a job at the start of the call:

```python
from _tool_job import HANDED_ON, ToolJob

job = await ToolJob.open(mcp="video-gen-mcp", tool="generate_video",
                         arguments=arguments, title="Seedance 2.5 clip, 10 seconds",
                         declared_s=600)
return await job.run(work(job), handed_on=[TextContent(type="text", text=HANDED_ON + " ...")])
```

- The platform answers with the job and how long the caller waits. Inside
  the work, `job.progress(fraction, message)` reports how far it is (sent
  with the next beat) and `job.note(text)` the sentence the chat gets if the
  job is lost.
- `run` waits for the work up to the caller's wait less a margin, or less
  when the tool passes `hand_on_after_s`. A work that ends in time ends its
  job inside the call. Otherwise the call answers `handed_on`, and the work
  goes on in the same program. The first line of `handed_on` must be
  `HANDED_ON`: a priced tool's answer with that line has no price, since the
  job counts the call. The work's end reaches the chat as the job's line and
  the agent's wake.
- Some calls have no job: a meeting, a phone call, an app's button, or a
  platform that does not answer. Then `run` awaits the work, and the tool
  keeps it inside `job.call_deadline_s` from the call's start.
- Two answers end the work early: the job's own `{"go": false}` (a stop, a
  cancel, an end the platform asked), and a 404 when the platform no longer
  knows the job. The work task is cancelled and the tool's own cancel path
  runs. A connection error, a 5xx and a 401 end nothing. The job's end is
  tried until its ceiling.
- `run(..., on_end=...)` calls `on_end(own)` once the platform took the
  job's end. `own` is False when the platform had ended the job first: this
  late end only added the fee of work that was made. `noun` names what the
  work makes ("video", "picture") for the chat's line.
- A call whose job stopped before its hand-on answers the platform's
  sentence of who stopped it, as an error answer. The reply prices nothing
  for it, and the job alone counts the work.
- `collected(job_id, answer)` tells the platform that a later call collected
  an ended job's work, as a record that kept the job's id allows. A lost,
  cancelled or stopped job counts its fee then, once.
- `job.keep(ref, until)` names the work for a later call (a draft's id) until
  the day `until`, 31 days at most. The platform keeps the job's row that
  long. `kept(mcp, ref)` answers its tool and the arguments its price rules
  read to a call of the same agent and person. A text argument a price reads
  comes back cut at 513 characters. No tool that keeps a record prices by
  words today.
- `close_all()` at the program's end settles every job still at work, within
  the grace. A work that named its result and still saves is cut when the
  grace ends, and its count stays on the job's row.

### A stopped job: one rule for every tool

A Stop or a Cancel can reach a work whose provider already makes it. The
helper settles that work by one rule. It names no provider, and the tool
tells it three things:

- `job.sent(stop)` when the request goes out to the provider. `stop` asks the
  provider to stop it and answers `NOT_STARTED`, `MADE` or `RUNNING`, or ""
  when it cannot tell. A request held open gives no `stop`. A second call
  gives the `stop` once a submit named its request.
- `job.made()` when the provider named the result, or its cancel came too
  late. `job.made(saved=path)` names a file the work saved of it.
- `job.stopping` is read before each further paid request: the next picture,
  a second send after a busy answer.

The rule, in order:

1. A work stopped before `sent` counts nothing and is cut.
2. After it, the helper asks `stop` and waits up to ten seconds. `NOT_STARTED`
   counts nothing. `MADE` or `RUNNING` counts the work at once, on a beat
   with `made: true`. No answer counts it too, since no word can come any
   more.
3. A request held open has no `stop`, so its own end decides. An error answer
   counts nothing, and a plain answer counts.
4. The provider then has up to `LOOK_S` (a minute) to name what it made. A
   work that said `made()` in that minute finishes its save, up to
   `SAVE_S`. A work still running at the minute's end is counted and cut.
5. The job ends stopped, cancelled or lost, by who asked, and never done. Its
   end carries `settled`: `saved`, `counted` or `none`, with the noun and
   the folder of the saved file. The platform writes the chat's line from
   them and wakes nobody.

The call itself answers at once, and the rule runs after it in the same
program. At the program's end the minute shrinks to `CANCEL_GRACE_S`.

A new tool keeps one convention the rule rests on: an error answer means
nothing was made. A paid tool that never says `sent()` is counted at a stop
only when it says `made()`: a work that returns its result after the stop
counts nothing. The count at the provider's word prices by the call's
arguments alone. So a price rule that reads the answer's words (`result_has`)
counts a stopped job only at its end.

It serves a stdio program, one per session: the platform keeps the session
open while its job runs, and the program ends with the session. A Docker
tool's work outlives a session, so it needs a pass of its own, which the
helper does not have.

### How to use it (vendored copy)

Copy this file into the MCP's folder as `_tool_job.py`, byte for byte.
`proxy/tests/mcp/test_tool_job.py` holds every copy equal to this one and
tests the helper once.
