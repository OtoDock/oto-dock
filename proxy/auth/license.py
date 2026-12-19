"""License-key validation + deployment-aware enforcement.

Offline Ed25519 signature verification against OtoDock's PUBLIC key (safe to
bake into the platform — public keys aren't secret). The license server (key
signing + activation/dunning ledger), the relay, and the credit ledger are
commercial and out of scope.

Two deployment models (selected by `config.OTODOCK_CLOUD`):

* SELF-HOSTED — community (no license) = 5 users / unlimited agents; licensed
  Pro 15 / Team 50 / Business 100 / Enterprise ∞. From the first day past
  expiry new users are blocked (0-30 days ``grace``, then ``expired``); agents
  are never limited. Existing users + agents + automations always keep working.
* CLOUD — tier enforced by OtoDock's control plane (no customer-held key). Free
  = 1 user / 1 agent. Only a cloud licence that names this install counts
  there (``read_cloud_licence``): it carries its own seat and agent caps, so
  the install holds no table of the cloud's plans.

The baked public key is the commercial keyserver's published key, with `kid`
support for rotation (see `_TRUSTED_PUBLIC_KEYS`); tests monkeypatch
`_LICENSE_PUBLIC_KEY_B64` with a test key and sign test licenses, so this module
is fully testable.

────────────────────────────────────────────────────────────────────────────
DESIGN OF RECORD — subscription licensing & air-gapped mode
────────────────────────────────────────────────────────────────────────────
This file implements the offline foundation (signature + entitlement +
expiry-grace) plus the two-mode subscription model on top:

* **Anti-share invariant (the spine).** Paid seats unlock by EITHER (a) a
  successful relay *binding* — `subscription` keys, self-serve; the relay binds
  key→`install_id` and enforces `activation_limit` — OR (b) the *signature alone*
  — `offline_term` keys, hand-issued to enterprises. A `subscription` key that
  never bound runs at the community cap, never its paid cap. NO config flag can
  convert (a)→(b): `license_mode` lives inside the Ed25519 signature, so it is
  unforgeable and an install cannot self-promote a bind-required key.
* **Signature = entitlement** (tier / seats / `license_mode` / expiry —
  tamper-proof, offline). **Phone-home = liveness** (still-paid / not-canceled /
  not-over-shared). Both kept; the signature is the SOLE enforcement for
  `offline_term` + grace-window operation.
* Two `license_mode`s (signed): `subscription` (bind once, then periodic
  liveness) and `offline_term` (perpetual/term, signed expiry, NEVER phones
  home). A `lifetime:true` key overrides the mode = activate-once (bind) + no
  liveness, perpetual. **Absent `license_mode` defaults to `offline_term`**
  (fail-safe — trust the signature, never lock out on a missing field).
* **The subscription gate is conditioned on `relay_client.is_available()`** (=
  configured for the relay, not a live ping). When the install has no relay
  configured OR is air-gapped, a subscription key CANNOT bind → community cap;
  only `offline_term`/lifetime (signature) grant seats.
* `OTODOCK_AIR_GAPPED` (default false =
  connected) is a **no-outbound switch** (relay AND license server). The FLAG
  governs outbound, the KEY governs licensing — they compose, with ONE policy
  rule: an `offline_term` key is **relay-excluded** (no hosted OAuth /
  api_key_relay) even on a connected box, and never phones home for the license,
  so an `offline_term` install makes zero outbound to OtoDock (see
  `services/billing/relay_client.relay_offered`). `OTODOCK_CLOUD=true` ⇒ air-gapped
  forced false.
* Two INDEPENDENT grace windows: **unreachable** (client, network — fail OPEN,
  keep last-known-good for `UNREACHABLE_GRACE_DAYS=21`, only AFTER a binding;
  deliberate air-gap gets none) and **payment** (server dunning — `active`
  ~7-14d then `canceled`).
* A confirmed lapse blocks only NEW user creation; existing users/agents/
  sessions/automations always keep working. `unactivated` is a SOFT community cap
  (still allows creation up to 5), distinct from the hard-blocking lapse states.
  FREE tiers never phone home. Paid `api_key_relay` is credit-gated on the user's
  OtoDock account, independent of the install license.
* `get_current_license()` is **purely local** (computes the effective status from
  the signed key + cached receipt/verdict/timestamps; NEVER calls the relay) and
  the status is **computed every call, never persisted** (only raw facts are
  stored). Only the liveness worker + the activate/recheck endpoints touch the
  network.

Install-side seams for the subscription layer (`activate_license` / `license_check` /
`deactivate_license`) live in `services/billing/relay_client.py`, stubbed until the
license server ships — exactly like the hosted relay.
"""

import base64
import json
import logging
from dataclasses import dataclass
from datetime import datetime, timezone

import psycopg

import config
from storage import database as db

logger = logging.getLogger("otodock")

COMMUNITY_MAX_USERS = 5
# Cloud free tier caps.
CLOUD_FREE_USERS = 1
CLOUD_FREE_AGENTS = 1
# Sentinel: agent count is unlimited.
UNLIMITED = -1
# A cloud licence's tier and deployment: no self-hosted reader of any release
# takes the tier (it is not in ``_TIERS``), so a cloud licence never grants a
# seat there.
CLOUD_TIER = "cloud"
CLOUD_DEPLOYMENT = "cloud"
CLOUD_FREE_PLAN = "free"
# Days past expiry an offline_term licence reads as ``grace`` before ``expired``
# (both block new users alone).
GRACE_DAYS = 30
# Subscription unreachable-grace: keep last-known-good entitlement this many days
# after the last SUCCESSFUL relay check before lapsing (a network/relay outage
# must never downgrade a paying customer; only applies AFTER a binding).
UNREACHABLE_GRACE_DAYS = 21


@dataclass
class LicenseInfo:
    tier: str  # community | pro | team | business | enterprise
    max_users: int
    valid_until: str = ""          # ISO expiry date, or "" for perpetual/community
    # Effective enforcement status (computed by get_current_license):
    #   valid | grace | expired | lifetime | community          (signature-derived)
    #   unactivated | grace_unreachable | lapsed                 (subscription)
    status: str = "valid"
    days_since_expiry: int = 0
    company_name: str = ""
    lifetime: bool = False
    # Subscription mode + cached activation/liveness facts (filled by get_current_license).
    license_mode: str = "offline_term"   # subscription | offline_term (default = fail-safe)
    activation_state: str = "none"        # none | activated
    check_status: str = ""                # last raw relay verdict: active|past_due|canceled
    last_ok_at: str = ""                  # ISO ts of last successful check (grace math)
    # A cloud licence's own fields (``read_cloud_licence``); empty on a
    # self-hosted key. ``agent_limit`` is UNLIMITED for no cap.
    deployment: str = ""
    plan: str = ""
    install_id: str = ""
    sequence: int = 0
    expiry_date: str = ""
    agent_limit: int = UNLIMITED


# Tier → seat cap. Agents are unlimited at every self-hosted tier.
_TIERS: dict[str, int] = {
    "community": COMMUNITY_MAX_USERS,
    "pro": 15,
    "team": 50,
    "business": 100,
    "enterprise": 999999,
}

# Baked Ed25519 public key (base64url, no padding) — the DEFAULT license-verifying
# key. It verifies any token whose payload carries no `kid` (activation receipts +
# liveness responses don't) and is the fallback when a license's `kid` isn't in
# `_TRUSTED_PUBLIC_KEYS`. Public keys aren't secret — safe to bake in. Tests
# monkeypatch this with a test public key.
#
# Published by the commercial license server (`scripts/gen_keys.py` prints it; the
# service exposes it at `app.keyserver.public_key_b64()`). This is OtoDock's CURRENT
# license-signing public key (kid `k1`). Rotation: move the retiring key into
# `_TRUSTED_PUBLIC_KEYS` under its kid and bake the new current key here. Public
# keys aren't secret — safe to bake into OSS.
_LICENSE_PUBLIC_KEY_B64 = "bqeVwnhwhXmVDiZ24GP8YEALcxyGQhZEyvqf7j9i0jU"

# Trusted public keys by `kid`, for key ROTATION. A license carries the `kid` it
# was signed under, so rotating the signing key doesn't invalidate keys issued
# under the previous one. On rotation: move the retiring key here under its kid
# and bake the new current key as `_LICENSE_PUBLIC_KEY_B64` (a keyed match wins
# over the default). Empty until the first rotation, e.g. {"k1": "<old pubkey>"}.
_TRUSTED_PUBLIC_KEYS: dict[str, str] = {}


# ---------------------------------------------------------------------------
# Offline signature verification
# ---------------------------------------------------------------------------

def _b64url_decode(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _key_obj(b64: str):
    """Build an Ed25519 public key object from a base64url(no-pad) string, or
    None if the string is empty/invalid."""
    if not b64:
        return None
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
        return Ed25519PublicKey.from_public_bytes(_b64url_decode(b64))
    except (ImportError, ValueError):
        return None


def _public_key_for_kid(kid: str | None):
    """Resolve the trusted verifying key for a payload's `kid`.

    A keyed match in `_TRUSTED_PUBLIC_KEYS` wins (rotation); otherwise the default
    baked key (`_LICENSE_PUBLIC_KEY_B64`), which also covers tokens with no `kid`
    (activation receipts + liveness responses). None if neither is configured.
    """
    return _key_obj(_TRUSTED_PUBLIC_KEYS.get(kid or "") or _LICENSE_PUBLIC_KEY_B64)


def verify_license_token(token: str, public_key=None) -> dict | None:
    """Verify a `<payload_b64url>.<sig_b64url>` Ed25519 license token.

    The signature is over the raw payload bytes. When `public_key` is not given,
    the verifying key is selected by the payload's `kid` (`_public_key_for_kid`).
    Selecting the key by an as-yet-unverified `kid` is safe: it only decides WHICH
    trusted key to check the signature against — an attacker still can't forge a
    valid signature for a key they don't hold. Returns the decoded payload dict on
    success, else None (malformed / bad signature / no key configured).
    """
    if not token or "." not in token:
        return None
    try:
        from cryptography.exceptions import InvalidSignature
        payload_b64, sig_b64 = token.strip().split(".", 1)
        payload_bytes = _b64url_decode(payload_b64)
        payload = json.loads(payload_bytes)
        if not isinstance(payload, dict):
            return None
        pk = public_key if public_key is not None else _public_key_for_kid(payload.get("kid"))
        if pk is None:
            return None
        pk.verify(_b64url_decode(sig_b64), payload_bytes)  # raises on bad sig
        return payload
    except InvalidSignature:
        return None
    except (ImportError, ValueError, TypeError):
        return None


def _compute_status(expiry_date: str, lifetime: bool, now: datetime | None = None) -> tuple[str, int]:
    """Return (status, days_since_expiry) for a license (offline/signature view).

    ``now`` defaults to the real wall clock (keeps ``validate_license_key`` pure
    + testable); ``get_current_license`` passes the rollback-clamped effective
    now so a backdated clock can't dodge an ``offline_term`` expiry.
    """
    if lifetime:
        return "lifetime", 0
    if not expiry_date:
        return "valid", 0
    try:
        exp = datetime.fromisoformat(expiry_date.replace("Z", "+00:00"))
        if exp.tzinfo is None:
            exp = exp.replace(tzinfo=timezone.utc)
    except ValueError:
        return "valid", 0
    if now is None:
        now = datetime.now(timezone.utc)
    if now <= exp:
        return "valid", 0
    days = (now - exp).days
    return ("grace", days) if days <= GRACE_DAYS else ("expired", days)


def validate_license_key(key: str) -> LicenseInfo | None:
    """Validate a signed license key → LicenseInfo (entitlement) or None.

    PURE: verifies the signature + maps the payload; NO I/O, NO activation/
    liveness (``get_current_license`` layers those on). ``status`` here is the
    signature/expiry view; for a ``subscription`` key the effective status is
    overridden by the activation state machine.

    Payload shape: ``{company_name, tier, user_limit, license_mode, issue_date,
    expiry_date, lifetime}``. ``license_mode`` ∈ {subscription, offline_term};
    absent → ``offline_term`` (fail-safe). No ``deployment`` field — the install
    knows its deployment via ``OTODOCK_CLOUD``.
    """
    if not key or not key.strip():
        return None
    payload = verify_license_token(key.strip())
    if not payload:
        return None
    tier = payload.get("tier", "")
    if tier not in _TIERS:
        return None
    lifetime = bool(payload.get("lifetime"))
    expiry = "" if lifetime else (payload.get("expiry_date") or "")
    status, days = _compute_status(expiry, lifetime)
    # License mode is signed; absent → offline_term (fail-safe: trust the
    # signature rather than demand an activation that can't happen yet).
    license_mode = payload.get("license_mode") or "offline_term"
    if license_mode not in ("subscription", "offline_term"):
        license_mode = "offline_term"
    # `user_limit` from the key overrides the tier default (e.g. a 3-seat Pro
    # key). Falls back to the tier's standard cap.
    try:
        user_limit = int(payload.get("user_limit") or _TIERS[tier])
    except (TypeError, ValueError):
        user_limit = _TIERS[tier]
    return LicenseInfo(
        tier=tier,
        max_users=user_limit,
        valid_until=expiry,
        status=status,
        days_since_expiry=days,
        company_name=payload.get("company_name", ""),
        lifetime=lifetime,
        license_mode=license_mode,
    )


def _whole(value, minimum: int) -> int | None:
    """A JSON whole number of at least ``minimum`` (a bool is no number)."""
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        return None
    return value


def read_cloud_licence(token: str) -> LicenseInfo | None:
    """A cloud licence → its LicenseInfo, else None.

    PURE, like ``validate_license_key``: the same envelope and signature
    (``verify_license_token``), then the cloud's payload ``{deployment:
    "cloud", tier: "cloud", plan, install_id, sequence, user_limit,
    agent_limit, issue_date, expiry_date, company_name}``. Any field missing or
    malformed makes it unreadable. ``agent_limit`` -1 is no cap. Whether it
    names this install is the caller's question (``get_current_license``).
    """
    if not token or not token.strip():
        return None
    payload = verify_license_token(token.strip())
    if not payload:
        return None
    if payload.get("deployment") != CLOUD_DEPLOYMENT or payload.get("tier") != CLOUD_TIER:
        return None
    plan, install_id = payload.get("plan"), payload.get("install_id")
    expiry = payload.get("expiry_date")
    if not (isinstance(plan, str) and plan and isinstance(install_id, str) and install_id):
        return None
    if not isinstance(expiry, str) or _parse_iso(expiry) is None:
        return None
    sequence = _whole(payload.get("sequence"), 1)
    users = _whole(payload.get("user_limit"), 1)
    raw_agents = payload.get("agent_limit")
    agents = UNLIMITED if _whole(raw_agents, UNLIMITED) == UNLIMITED else _whole(raw_agents, 1)
    if sequence is None or users is None or agents is None:
        return None
    company = payload.get("company_name", "")
    return LicenseInfo(
        tier=plan, max_users=users, status="valid", license_mode="",
        company_name=company if isinstance(company, str) else "",
        deployment=CLOUD_DEPLOYMENT, plan=plan, install_id=install_id,
        sequence=sequence, expiry_date=expiry, agent_limit=agents,
    )


def _cloud_free() -> LicenseInfo:
    return LicenseInfo(
        tier=CLOUD_FREE_PLAN, max_users=CLOUD_FREE_USERS, status="valid", license_mode="",
        deployment=CLOUD_DEPLOYMENT, plan=CLOUD_FREE_PLAN, agent_limit=CLOUD_FREE_AGENTS,
    )


def _cloud_license() -> LicenseInfo:
    """The licence in force on a hosted install: the cloud licence on file
    when it names this install, else Free. Its expiry is not read here: seats
    and agents move only by a new licence."""
    from services.billing import relay_client
    lic = read_cloud_licence(get_license_key())
    if lic is None or lic.install_id != relay_client.get_install_id():
        return _cloud_free()
    return lic


NO_SEAT = ("This account has no seat on the current plan of this OtoDock. "
           "Ask an admin of this OtoDock.")
#: Who changes a hosted install's plan: the website holds its owner alone.
_PLAN_CHANGES = "The owner changes the plan on the OtoDock website."
AGENT_PAUSED = ("This agent is paused: the current plan allows fewer agents than this OtoDock has. "
                + _PLAN_CHANGES)
#: What a paused agent's chat sessions are closed under.
PAUSE_CLOSE = "paused"


def seat_locked(user_row: dict | None) -> bool:
    """Whether the person holds no seat on a hosted install's plan
    (``api/auth/seat_lock.py``). A self-hosted install locks nobody: its boot
    clears what an install moved from the cloud carried."""
    return bool(config.OTODOCK_CLOUD and user_row and user_row.get("seat_locked_at"))


NO_SEAT_WORK = "The person this belongs to has no seat on the current plan, so it does not run."
NO_SEAT_KEY = "This key's account has no seat on the current plan."


def seat_limit_refusal(current: int, max_users: int) -> str:
    """The sentence of a full plan when a person is added."""
    if config.OTODOCK_CLOUD:
        if max_users == 1:
            return f"This plan has 1 seat, and it is taken. {_PLAN_CHANGES}"
        return f"This plan has {max_users} seats, and all are taken. {_PLAN_CHANGES}"
    return f"This install already has {current} users, and its license allows {max_users}. The license in Setup, OtoDock sets the limit."


def agent_limit_refusal(max_agents: int) -> str:
    """The sentence of a hosted plan with no room for another agent (a
    self-hosted install never refuses one)."""
    if max_agents == 1:
        return f"This plan allows 1 agent, and it is in use. {_PLAN_CHANGES}"
    return f"This plan allows {max_agents} agents, and all are in use. {_PLAN_CHANGES}"


def refuse_new_agents(count: int = 1) -> str:
    """On a hosted install, why ``count`` new agents may not be made now, or
    "" (a self-hosted install never refuses an agent). No cap is room for
    any number."""
    if not config.OTODOCK_CLOUD or count <= 0:
        return ""
    allowed, current, cap = check_agent_count_limit()
    if cap == UNLIMITED or current + count <= cap:
        return ""
    return agent_limit_refusal(cap)


def sub_seat_locked(sub: str) -> bool:
    """``seat_locked`` for a caller that holds only the person's id: one read,
    on a hosted install alone."""
    if not config.OTODOCK_CLOUD or not sub:
        return False
    from storage.identity import db_seats
    return db_seats.is_seat_locked(sub)


def agent_paused(slug: str) -> bool:
    """Whether the agent is paused on a hosted install's plan. Reads memory
    only (``agent_store.paused_slugs``, written by the seat pass)."""
    if not config.OTODOCK_CLOUD or not slug:
        return False
    from storage.agents import agent_store
    return slug in agent_store.paused_slugs()


def pause_refusal(agent: str, *, last_step: bool = False) -> str | None:
    """Why new work of ``agent`` may not start because of a pause, or None:
    the one answer every door of new work asks. ``last_step``: the last step
    of work under way at the pause (a check's judge of a run, a call's
    wrap-up), which passes; neither can follow work that starts after the
    pause, since that work is refused at its own start. Reads memory only."""
    if last_step or not agent_paused(agent):
        return None
    return AGENT_PAUSED


def _community() -> LicenseInfo:
    return LicenseInfo(
        tier="community", max_users=COMMUNITY_MAX_USERS, valid_until="",
        status="valid",
    )


# ---------------------------------------------------------------------------
# License-key storage — encrypted at rest in the credential store. The signed
# entitlement token is kept out of plain-text platform_settings AND out of the
# admin API response. Falls back to the legacy platform_settings location when
# the credential store is unavailable (e.g. unit tests with no DB), and migrates
# a legacy plain key into the encrypted store on first read.
# ---------------------------------------------------------------------------

_LICENSE_CRED_SLUG = "otodock-license"
_LICENSE_CRED_KEY = "license_key"


def get_license_key() -> str:
    """The install's license key (decrypted). Reads the encrypted credential
    store first; falls back to — and migrates from — the legacy plain
    ``platform_settings.license_key``."""
    try:
        from storage.identity import credential_store
        enc = (credential_store.get_infra_credentials(_LICENSE_CRED_SLUG) or {}).get(
            _LICENSE_CRED_KEY, "")
        if enc:
            return enc
    except (ImportError, psycopg.Error):
        pass
    legacy = (db.get_platform_setting("license_key") or "").strip()
    if legacy:
        try:  # one-time migration: move the plain key into the encrypted store
            from storage.identity import credential_store
            credential_store.set_infra_credentials(
                _LICENSE_CRED_SLUG, {_LICENSE_CRED_KEY: legacy})
            db.set_platform_setting("license_key", "")
        except (ImportError, RuntimeError, psycopg.Error):
            pass
    return legacy


def set_license_key(key: str) -> None:
    """Store the license key ENCRYPTED (credential store); never leave a plain
    copy in platform_settings. An empty key clears it."""
    key = (key or "").strip()
    try:
        from storage.identity import credential_store
        if key:
            credential_store.set_infra_credentials(
                _LICENSE_CRED_SLUG, {_LICENSE_CRED_KEY: key})
        else:
            credential_store.delete_infra_credential_key(
                _LICENSE_CRED_SLUG, _LICENSE_CRED_KEY)
        db.set_platform_setting("license_key", "")
    except (ImportError, RuntimeError, psycopg.Error):
        # Credential store unavailable (e.g. unit tests, no DB) → keep it in
        # platform_settings so the license still works; migrates on next read.
        db.set_platform_setting("license_key", key)
    # Every licence write passes here (the admin's paste and clear, the
    # worker's adoptions): the relay identity the pushes send is read afresh.
    from services.billing import relay_client
    relay_client.reset_identity_cache()


NO_PUSH_KEY_LINE = ("OTODOCK_CLOUD is on and no licence push key is set. That switch is only for "
                    "installs OtoDock runs. A self-hosted install removes the line OTODOCK_CLOUD "
                    "from its settings file.")


def push_key_line() -> str:
    """The start's line about the licence push key, or "": a hosted install
    with no usable key (the switch set by mistake, most likely), or a
    self-hosted install that sets one."""
    if config.OTODOCK_CLOUD and not config.LICENSE_PUSH_TOKEN:
        return NO_PUSH_KEY_LINE
    if not config.OTODOCK_CLOUD and config.LICENSE_PUSH_TOKEN:
        return "OTODOCK_LICENSE_PUSH_TOKEN is not read on a self-hosted install"
    return ""


def seed_license_key() -> str:
    """The boot's seed of ``OTODOCK_LICENSE_KEY``: written ONCE, when the
    install has no key on file; the ``license_check_worker`` then owns
    updates via the relay re-issue (adopt-on-check), so a worker-adopted key
    is never overwritten. Not read on a hosted install, whose licence comes
    from OtoDock's service alone. Returns what it did: "seeded", "kept",
    "unset" or "hosted"."""
    if not config.OTODOCK_LICENSE_KEY:
        return "unset"
    if config.OTODOCK_CLOUD:
        logger.info("OTODOCK_LICENSE_KEY is not read on a hosted install")
        return "hosted"
    if get_license_key():
        return "kept"
    set_license_key(config.OTODOCK_LICENSE_KEY)
    logger.info("Seeded license_key from OTODOCK_LICENSE_KEY (bootstrap)")
    return "seeded"


# ---------------------------------------------------------------------------
# Effective license (subscription state machine) — composes the signed entitlement with
# the cached activation + liveness facts. PURELY LOCAL: reads platform_settings,
# NEVER calls the relay (only the worker + activate/recheck endpoints do).
# ---------------------------------------------------------------------------

def _parse_iso(s: str) -> datetime | None:
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt
    except ValueError:
        return None


def _effective_now() -> datetime:
    """Real now, clamped up to the persisted monotonic floor so a backdated
    system clock can't extend an expiry/grace window (best-effort). The floor
    is advanced by the enforcement gates + the liveness worker, never by this
    read-only function."""
    now = datetime.now(timezone.utc)
    floor = _parse_iso(db.get_platform_setting("license_last_seen_clock"))
    return max(now, floor) if floor else now


def _advance_seen_clock() -> None:
    """Advance the anti-rollback floor to max(stored, real_now). Called by the
    enforcement gates + the worker (infrequent — never a hot path)."""
    now = datetime.now(timezone.utc)
    floor = _parse_iso(db.get_platform_setting("license_last_seen_clock"))
    if floor is None or now > floor:
        db.set_platform_setting("license_last_seen_clock", now.isoformat())


def _receipt_valid(receipt_token: str, key: str) -> bool:
    """True iff ``receipt_token`` is a relay-signed activation receipt that binds
    to THIS license key + this install_id. Verified with the same Ed25519 key +
    ``<payload>.<sig>`` envelope as a license key (``verify_license_token``), so
    tamper / wrong-key / wrong-install → False → treated as unactivated."""
    if not receipt_token:
        return False
    payload = verify_license_token(receipt_token)
    if not payload:
        return False
    from services.billing import relay_client
    return (payload.get("license_key") == key
            and payload.get("install_id") == relay_client.get_install_id())


def _subscription_status(check_status: str, last_ok_at: str, last_check_at: str,
                         now: datetime) -> str:
    """Effective status for an ACTIVATED subscription key from cached liveness.

    canceled → lapsed; >UNREACHABLE_GRACE_DAYS since the last SUCCESSFUL check →
    lapsed; within grace but a check is currently failing → grace_unreachable;
    otherwise → valid. Unknown verdicts fail OPEN (never lapse on a surprise).
    """
    if check_status == "canceled":
        return "lapsed"
    ok_dt = _parse_iso(last_ok_at)
    if ok_dt is not None and (now - ok_dt).days >= UNREACHABLE_GRACE_DAYS:
        return "lapsed"
    # Within the unreachable-grace window (or freshly activated). A check
    # attempted AFTER the last success means it's currently failing — surface
    # the amber banner; otherwise healthy. Both fail-open to the full cap.
    chk_dt = _parse_iso(last_check_at)
    if ok_dt is not None and chk_dt is not None and chk_dt > ok_dt:
        return "grace_unreachable"
    return "valid"


def get_current_license() -> LicenseInfo:
    """Effective license: signed entitlement composed with cached activation +
    liveness facts. PURELY LOCAL (one settings read; never calls the relay); the
    effective status is computed fresh every call, never persisted. See the
    module docstring's state machine.
    """
    if config.OTODOCK_CLOUD:
        return _cloud_license()
    from services.billing import relay_client
    settings = db.get_all_platform_settings()
    key = get_license_key()
    if not key:
        return _community()
    lic = validate_license_key(key)
    if lic is None:
        return _community()

    # Surface the cached liveness facts on the returned object (for the admin UI).
    lic.check_status = settings.get("license_check_status", "")
    lic.last_ok_at = settings.get("license_last_ok_at", "")
    activated = _receipt_valid(settings.get("license_activation_receipt", ""), key)
    lic.activation_state = "activated" if activated else "none"

    now = _effective_now()

    # offline_term (incl. an absent/default mode) = signature-only, no subscription binding.
    # Recompute the expiry status against the rollback-clamped clock. No
    # activation, no liveness.
    if not lic.lifetime and lic.license_mode == "offline_term":
        lic.status, lic.days_since_expiry = _compute_status(lic.valid_until, False, now)
        return lic

    # subscription / lifetime — a binding governs paid seats (the invariant).
    if not relay_client.is_available():
        # Relay not configured (unbuilt today) or air-gapped → can't bind. A
        # lifetime key already bound (cached receipt) stays perpetual; a
        # subscription key (or never-bound lifetime) gets no paid seats here.
        lic.status = "lifetime" if (lic.lifetime and activated) else "unactivated"
        return lic

    # Relay available → activation governs.
    if not activated:
        lic.status = "unactivated"
    elif lic.lifetime:
        lic.status = "lifetime"   # bound lifetime → perpetual, no liveness check
    else:
        lic.status = _subscription_status(
            lic.check_status, lic.last_ok_at,
            settings.get("license_last_check_at", ""), now,
        )
    return lic


# ---------------------------------------------------------------------------
# Enforcement — deployment-aware. Named to avoid colliding with the cost-based
# `usage_service.check_user_limit` / `check_agent_limit`.
# ---------------------------------------------------------------------------

def check_seat_limit() -> tuple[bool, int, int]:
    """Can another user be created? Returns (allowed, current_count, max_users).

    * Cloud: the seats of the cloud licence in force, Free's one without one
      (no grace concept here).
    * Self-hosted: community 5 / licensed cap. Effective status (subscription):
      `unactivated` → SOFT community cap (still create up to 5 until the key
      binds); `grace`/`expired`/`lapsed` → hard-block NEW users (existing keep
      working); `valid`/`lifetime`/`grace_unreachable` → up to the signed cap.
    """
    _advance_seen_clock()   # anti-rollback floor (infrequent call site)
    lic = get_current_license()
    if config.OTODOCK_CLOUD:
        from storage.identity import db_seats
        current = db_seats.count_seated_users()
        return current < lic.max_users, current, lic.max_users
    current = db.count_users()
    if lic.status == "unactivated":
        # Paid seats require a relay binding; until then, community cap.
        return current < COMMUNITY_MAX_USERS, current, COMMUNITY_MAX_USERS
    if lic.status in ("grace", "expired", "lapsed"):
        return False, current, lic.max_users
    return current < lic.max_users, current, lic.max_users


def _count_user_agents() -> int:
    """The agents a self-hosted install has (counted, never capped)."""
    from storage.agents import agent_store
    return len(agent_store.get_all_agents())


def check_agent_count_limit() -> tuple[bool, int, int]:
    """Can another agent be created? Returns (allowed, current, max_agents).

    ``max_agents == UNLIMITED`` (-1) means no cap. A hosted install's cap is
    the agents of its cloud licence in force, Free's one without one. A
    self-hosted install is limited by its people (``check_seat_limit``),
    never by its agents: no cap at any licence status.
    """
    _advance_seen_clock()   # anti-rollback floor (infrequent call site)
    if config.OTODOCK_CLOUD:
        from storage.identity import db_seats
        current = db_seats.count_running_agents()
        cap = get_current_license().agent_limit
        return (cap == UNLIMITED or current < cap), current, cap
    return True, _count_user_agents(), UNLIMITED
