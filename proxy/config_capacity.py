"""How much the platform takes on at once: the database pool and its lanes, the executor and
HTTP concurrency, the socket and satellite send buffers, a session's memory estimate and the
admission waits, the session index flush, the scheduler's mode, spacing and task caps."""

from config_env import _cfg, _cfg_float, _cfg_int
from config_server import PORT

# Database
DATABASE_URL = _cfg(
    "DATABASE_URL",
    "postgresql://otodock:otodock@localhost:5432/otodock"
)


# Connection pools and the threads around the event loop (storage/pg.py,
# startup.py, app.py). Per process at these defaults: the shared pool (30),
# the run_db lane pool (fast + bulk + 2) and the loop pool (3): 52, plus 3
# for a moment during a loop-pool recovery, against Postgres' 100.
DB_POOL_MAX_SIZE = _cfg_int("DB_POOL_MAX_SIZE", 30)


DB_POOL_TIMEOUT_S = _cfg_float("DB_POOL_TIMEOUT_S", 10)


DB_FAST_LANE_WORKERS = _cfg_int("DB_FAST_LANE_WORKERS", 6, minimum=1)


DB_BULK_LANE_WORKERS = _cfg_int("DB_BULK_LANE_WORKERS", 10, minimum=1)


# The event loop's own pool: how long it waits for a connection before the
# breaker opens, how long the breaker stays open, and after how long one
# operation triggers a liveness probe of Postgres (0 disables the probe).
DB_LOOP_POOL_TIMEOUT_S = _cfg_float("DB_LOOP_POOL_TIMEOUT_S", 0.5)


DB_LOOP_BREAKER_S = _cfg_float("DB_LOOP_BREAKER_S", 5)


DB_LOOP_LIVENESS_PROBE_S = _cfg_float("DB_LOOP_LIVENESS_PROBE_S", 1.0)


# Server-side statement_timeout and idle_in_transaction_session_timeout on
# every pool connection; 0 disables each (PgBouncer in transaction mode).
DB_STATEMENT_TIMEOUT_S = _cfg_float("DB_STATEMENT_TIMEOUT_S", 300)


DB_IDLE_IN_TX_TIMEOUT_S = _cfg_float("DB_IDLE_IN_TX_TIMEOUT_S", 60)


# The asyncio default executor (asyncio.to_thread). More threads worsen GIL
# contention with the loop (measured); 32 covers the to_thread sites.
DEFAULT_EXECUTOR_WORKERS = _cfg_int("DEFAULT_EXECUTOR_WORKERS", 32, minimum=1)


# uvicorn limit_concurrency: past this many open connections (WebSockets
# included) a new HTTP request gets 503. 0 disables.
HTTP_LIMIT_CONCURRENCY = _cfg_int("HTTP_LIMIT_CONCURRENCY", 4000)


# A WebSocket's write buffer (app.py, _BoundedWebSocketProtocol): past this
# many buffered bytes a sender waits for the reader instead of growing the
# buffer, and a reader that drains none of it for WS_WRITE_STALL_S is
# dropped. The stall sits past the keepalive's ping plus pong timeout so a
# satellite that merely stalls its loop for a moment is never cut by it.
WS_WRITE_BUFFER_MAX_BYTES = _cfg_int("WS_WRITE_BUFFER_MAX_BYTES", 4 * 1024 * 1024, minimum=64 * 1024)


WS_WRITE_STALL_S = _cfg_float("WS_WRITE_STALL_S", 60, minimum=1.0)


# Satellite transfers: the file bytes
# a connection may have in flight to a satellite (its pong queues behind
# every byte already handed to the transport), and how long a push or a
# pull may go without any transfer frame on its connection before it fails.
BULK_CREDIT_BYTES = _cfg_int("BULK_CREDIT_BYTES", 1024 * 1024, minimum=64 * 1024)


PUSH_STALL_S = _cfg_float("PUSH_STALL_S", 90, minimum=10.0)


PULL_STALL_S = _cfg_float("PULL_STALL_S", 90, minimum=10.0)


# What the platform holds for one machine (core/remote/connection/machine_socket.py,
# core/remote/machine_push_lane.py): the bytes of the frames queued for its
# socket, past which for ten seconds a machine that reads too slowly is
# disconnected (it reconnects and catches up), and the file names one agent
# may be owed there before the pair is settled by one merge instead.
SAT_SEND_QUEUE_MAX_BYTES = _cfg_int("SAT_SEND_QUEUE_MAX_BYTES", 64 * 1024 * 1024, minimum=1024 * 1024)


SAT_PUSH_LANE_MAX_NAMES = _cfg_int("SAT_PUSH_LANE_MAX_NAMES", 100_000, minimum=100)


# ---------------------------------------------------------------------------
# Concurrency admission (core/concurrency.py + core/sandbox/host_resources.py)
# ---------------------------------------------------------------------------
# Local-session admission is a TWO-GATE test, not a static count ceiling:
#   GATE 1 (reservation budget): Σ per-session estimate ≤ total_RAM × BUDGET_FRACTION
#   GATE 2 (live-RAM veto):      live_available_RAM − estimate ≥ FLOOR
# A new LOCAL session is admitted iff BOTH pass. Gate 1 is the instant, deterministic
# burst bound; Gate 2 (a cheap cgroup/proc read) is the precise OOM backstop that sees
# REAL usage, so small boxes pack to real capacity and the box can't OOM under
# non-session pressure. Remote sessions never count (their satellite enforces).
#
# The per-session estimate is coarse by session TYPE (calibrated via
# scripts/loadtest_sessions.py): a CLI/Codex session's process tree (the CLI + its
# STDIO MCP children — Docker MCPs are sibling containers, remote MCPs are HTTP, so
# both add ~0 here) measured ~0.9–1.1 GB grown (~330 MB fresh + ~115 MB/stdio MCP);
# a Direct-LLM session (no CLI process, just the in-proxy adapter + usually zero
# or one sandboxed stdio MCP) is far lighter. The estimates sit at the LOW end of
# the grown range on purpose — they are admission bookkeeping, not allocations:
# Gate 2's live MemAvailable read (grow-in-debited) is the real OOM safety and
# reclaims/penalizes the difference as sessions actually grow, so a smaller
# estimate buys small hosts real concurrency without losing the burst bound.
SESSION_EST_HEAVY_MB = _cfg_int("SESSION_EST_HEAVY_MB", 850)    # CLI/Codex/interactive/phone-CLI/task reserve


SESSION_EST_LIGHT_MB = _cfg_int("SESSION_EST_LIGHT_MB", 250)    # floor of the Direct-LLM estimate (no CLI process)


# Gate-1 budget = total RAM × this. Generous on purpose — Gate 1 is a coarse cap +
# burst bound, Gate 2 is the real safety, so this never needs precise tuning.
BUDGET_FRACTION = _cfg_float("BUDGET_FRACTION", 0.90)


# Gate-2 reserve kept free for the OS, the programs' code and the satellite. The
# reserve is max(this, total_mb × 0.05) on the platform's host and every compute
# machine (host_resources.reserve_mb); a machine's memory guard keeps the same.
SESSION_RESERVE_FLOOR_MB = _cfg_int("SESSION_RESERVE_FLOOR_MB", 512)


# Gate-2 SWAP CREDIT: MemAvailable counts zero swap, so a small box with swap
# configured denies sessions it could comfortably run by paging out cold heap
# (idle CLI sessions spend most of their life blocked on the API — their
# coldest pages swap gracefully). The live reading gains min(SwapFree / 2,
# this cap): half of free swap so the credit shrinks as swap fills, capped so
# admission never leans DEEP into swap. 0 (the default) disables: a machine's
# memory guard reads the same credit, and with one it would let free memory fall
# that far under the reserve before it stops a runaway. Boxes without swap are
# unaffected (SwapFree = 0).
SESSION_SWAP_CREDIT_MB = _cfg_int("SESSION_SWAP_CREDIT_MB", 0)


# A ceiling per session (MB) on compute machines and admin-paired computers, sent
# to each machine's memory guard; never under host_resources.WORK_FLOOR_MB there.
# 0 = none: a session may use everything above its machine's reserve.
OTODOCK_SESSION_MEMORY_MAX_MB = _cfg_int("OTODOCK_SESSION_MEMORY_MAX_MB", 0)


# Under Gate-1 pressure, an idle LOCAL session this old (seconds) may be gracefully
# evicted to admit an active one (clamped below the idle-reap timeout). Streaming
# sessions have ~0 idle age and are never eligible.
SESSION_EVICT_FLOOR_S = _cfg_int("SESSION_EVICT_FLOOR_S", 300)


# Optional HARD cap on concurrent LOCAL sessions — an env-only escape hatch (no admin
# UI). 0 = no cap (pure budget, the default). For operators on noisy shared boxes who
# want a deterministic ceiling regardless of the live-RAM reading.
OTODOCK_MAX_LOCAL_SESSIONS = _cfg_int("OTODOCK_MAX_LOCAL_SESSIONS", 0)


# Sessions one person may hold at once (0 = no cap).
MAX_SESSIONS_PER_USER = _cfg_int("OTODOCK_MAX_SESSIONS_PER_USER", 8)


# Minutes a task run may wait for a free place while no run ahead of it starts,
# before it ends as refused; 0 waits without end. Each run that starts begins the
# clock again, and a day by default is the longest one run may last
# (``task_fields.MAX_TIMEOUT_S``), so a queue the box serves in turn never meets it.
OTODOCK_TASK_WAIT_MINUTES = _cfg_int("OTODOCK_TASK_WAIT_MINUTES", 1440)


# Session processes a compute machine starts at once, sent to it at its
# sign-in (0 = the machine's own: half its CPUs, at least 2). A personal or
# admin-paired computer always keeps its own.
SESSION_SPAWN_CONCURRENCY = max(0, _cfg_int("SESSION_SPAWN_CONCURRENCY", 0))


# Admission: how long a session start waits in the queue for a slot, and how
# long a parked delegate result or continuation wake waits for one before it
# is stored for the chat's next turn.
ADMISSION_QUEUE_WAIT_S = _cfg_float("ADMISSION_QUEUE_WAIT_S", 30)


ADMISSION_WAKE_WAIT_S = _cfg_float("ADMISSION_WAKE_WAIT_S", 600)


# The session index is written behind: dirty entries flush at most this often.
SESSION_INDEX_FLUSH_S = _cfg_float("SESSION_INDEX_FLUSH_S", 2.0)


SCHEDULER_TIMEZONE = _cfg("SCHEDULER_TIMEZONE", "UTC")


SCHEDULER_MODE = _cfg("SCHEDULER_MODE", "embedded")  # embedded | standalone


PROXY_INTERNAL_URL = _cfg("PROXY_INTERNAL_URL", f"http://localhost:{PORT}")


SCHEDULER_SYNC_INTERVAL = _cfg_int("SCHEDULER_SYNC_INTERVAL", 30)


# Minimum seconds between scheduled-task SESSION SPAWNS. Tasks that share a
# fire time (several 06:30 digests) otherwise start their CLI + sandbox +
# MCP handshakes in the same second — a burst that spikes RAM/CPU on small
# hosts. The fire times themselves stay exact; only the session starts are
# spaced. 0 disables. Manual Run-Now and event triggers are never spaced.
TASK_SPAWN_SPACING_SECONDS = _cfg_int("TASK_SPAWN_SPACING_SECONDS", 10)


# How long a delegated follow-up waits at its lane's gate for a cut turn
# nobody has taken up again (services/scheduler/lanes.py). Past it the
# follow-up ends as not started, never behind a turn that runs. The floor
# keeps it above what a lane needs to come back: the continue pass starts
# records a few seconds apart, and a session's start can take minutes.
LANE_GATE_CEILING_S = _cfg_int("LANE_GATE_CEILING_S", 1800, minimum=300)


# Active clocked tasks (recurring, and one-time not yet fired) one person may
# create and one agent may hold (429 past them; admins are exempt), and the
# pending self-continuations per chat and per agent. 0 = no cap.
TASK_MAX_ACTIVE_PER_USER = _cfg_int("TASK_MAX_ACTIVE_PER_USER", 25)


TASK_MAX_ACTIVE_PER_AGENT = _cfg_int("TASK_MAX_ACTIVE_PER_AGENT", 100)


CONTINUATION_MAX_ACTIVE_PER_CHAT = _cfg_int("CONTINUATION_MAX_ACTIVE_PER_CHAT", 10)


CONTINUATION_MAX_ACTIVE_PER_AGENT = _cfg_int("CONTINUATION_MAX_ACTIVE_PER_AGENT", 100)
