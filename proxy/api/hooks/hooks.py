"""Hook callback endpoints -- permission gate, image/url/file display, document
preview, tool results, permission responses, and the location bridge.

Path forms accepted by file-tools-style hooks (``/v1/hooks/file``,
``/v1/hooks/document-preview``, ``/v1/hooks/file-written``):

  * **Agents-relative** (canonical for Docker MCPs):
      ``personal-assistant/users/<user>/workspace/foo.docx``
  * **Sandbox-virtual** (canonical for stdio MCPs running with ``OTO_*`` env):
      ``/users/<user>/workspace/foo.docx``
  * **Satellite-absolute** (for remote sessions):
      ``{satellite_agents_dir}/personal-assistant/users/<user>/workspace/foo.docx``

Host-absolute paths (post-/agents/ mount) are NOT a valid form post-v2 — they
broke remote-satellite sessions where the host path doesn't exist on the
platform side. ``paths._classify_and_pull`` resolves whichever form arrives
(sandbox-virtual, satellite-absolute, or agent-relative).

The routes live in one module per concern, each with its own ``APIRouter``
that this module's ``router`` includes (``proxy/app.py`` mounts only this one):

* ``paths.py``      — resolve-path, resolve-tool-arg-paths, the path helpers
* ``routing.py``    — which chat a hook belongs to, the meeting turn-end backstop
* ``permission.py`` — permission, codex-question; ``decide_tool_permission`` is the
                      single authority (its question path in ``questions.py``)
* ``credentials.py`` — mcp-credentials, cli-credential, ssh-agent
* ``tool_start.py`` — tool-listing, tool-start (a tool's stand-in)
* ``artifacts.py``  — images, image-generating, image-gen-failed, url, file, media, ui
* ``pins.py``       — apps/pin, apps/unpin, apps/list, files/pin, files/unpin
* ``preview.py``    — document-preview
* ``lifecycle.py``  — tool-result, stop, subagent, file-written,
                      location/request
* ``usage.py``      — usage-report (a terminal's report of its account's windows)
* ``listen.py``     — listen (whether a tool may hand the model a clip of sound)

A test that patches a name a route reads patches the module that holds the
route (``api.hooks.artifacts.verify_session_match_async``), never this facade.
"""

from fastapi import APIRouter

from api.hooks import (
    app_deploy,
    artifacts,
    credentials,
    lifecycle,
    listen,
    paths,
    permission,
    pins,
    preview,
    tool_start,
    usage,
)
from api.hooks.permission import ask_user_question, decide_tool_permission  # noqa: F401
from api.hooks.routing import resolve_hook_chat_id, resolve_hook_route  # noqa: F401

router = APIRouter()
for _piece in (paths, permission, credentials, tool_start, artifacts, pins, app_deploy, preview, lifecycle,
               usage, listen):
    router.include_router(_piece.router)
