"""The request bodies of the remote machines API."""

from pydantic import BaseModel

# --- Request models ---

class PairMachineRequest(BaseModel):
    name: str
    # Per-machine filesystem-access policy. When `None`, the
    # pair endpoint applies its scope-specific default: admin pairing
    # defaults to TRUE (operational machines), user pairing defaults to
    # FALSE (personal laptops, home-only is the safer baseline). Callers
    # that explicitly want the opposite pass the bool.
    allow_full_fs: bool | None = None


class SetAllowFullFsRequest(BaseModel):
    enabled: bool


class SetMaxSessionsRequest(BaseModel):
    # Proxy-side concurrent-session override for this satellite. `None`
    # (empty input in the UI) clears the override → the satellite's own
    # recommendation is used. The satellite still hard-caps at its physical
    # max regardless of this value.
    max_sessions: int | None = None


class SetDeviceGrantsRequest(BaseModel):
    # The device-control capabilities granted on this machine:
    # any of "computer" / "browser" / "app".
    # Empty list = block all device-local MCPs.
    grants: list[str]


class SetBrowserModeRequest(BaseModel):
    # "dedicated" (the per-agent browser profile) or "own" (the machine
    # user's signed-in Chrome/Edge/Brave through the Playwright Extension).
    # "own" needs the "browser" device grant.
    mode: str


class SetBrowserTokenRequest(BaseModel):
    # The token shown on the Playwright Extension's page; the whole
    # `PLAYWRIGHT_MCP_EXTENSION_TOKEN=…` line its copy button yields is fine.
    token: str


class SetBrowserUnattendedRequest(BaseModel):
    enabled: bool


class SetAllRolesRequest(BaseModel):
    # "Every role of its agents runs here" (``placement.admits_every_role``).
    enabled: bool


class SetBrowserProfileRequest(BaseModel):
    # "Browser profile": the profile that has the Playwright Extension, as
    # the browser names it ("" = the one profile that has it).
    profile: str = ""


class ExchangeTokenRequest(BaseModel):
    machine_id: str
    pairing_token: str


class AssignAgentRequest(BaseModel):
    agent_slug: str


class AutoUpdateToggleRequest(BaseModel):
    enabled: bool


class UpdateNowRequest(BaseModel):
    """"Update now"'s body, which may be absent: ``anyway`` pushes at once to a
    computer that runs work, where a press otherwise waits for it to end."""
    anyway: bool = False


class SetUserTargetRequest(BaseModel):
    machine_id: str
