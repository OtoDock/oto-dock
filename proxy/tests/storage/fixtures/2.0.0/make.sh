#!/bin/bash
# Makes this folder's fixtures again with 2.0.0's own code: a worktree of 2.0.0's revision, a database of
# its own on the test server, a settings file holding the test's FIXTURE_JWT. Nothing of today's code
# locks a value.
#
#   TEST_DATABASE_URL=postgresql://…/<name holding "test"> bash make.sh <2.0.0's revision> <scratch folder>
#
# The revision is the commit 2.0.0 was published from (the tag v2.0.0 in the public repository). PYTHON
# is the server's Python (this checkout's proxy/venv by default); OTODOCK_TEST_POSTGRES names the test
# server's container, whose pg_dump writes the schema.
set -euo pipefail
[ $# -eq 2 ] || { echo "usage: bash make.sh <2.0.0's revision> <scratch folder>" >&2; exit 2; }
REV="$1"
SCRATCH="$(mkdir -p "$2" && cd "$2" && pwd)"
OUT="$(cd "$(dirname "$0")" && pwd)"
REPO="$(git -C "$OUT" rev-parse --show-toplevel)"
PY="${PYTHON:-$REPO/proxy/venv/bin/python}"
PG="${OTODOCK_TEST_POSTGRES:-otodock-test-postgres}"
URL="${TEST_DATABASE_URL:?set TEST_DATABASE_URL to the test server}"
case "$URL" in *test*) ;; *) echo "TEST_DATABASE_URL must name a test database" >&2; exit 2 ;; esac
DB="$(basename "${URL%%\?*}")_v200_maker"
DB_URL="${URL%/*}/$DB"
WT="$SCRATCH/wt"
JWT="$(sed -n 's/^FIXTURE_JWT = "\(.*\)"$/\1/p' "$OUT/../../test_restore_from_2_0_0.py")"
[ ${#JWT} -ge 32 ] || { echo "FIXTURE_JWT not found" >&2; exit 1; }

cleanup() {
  "$PY" -c 'import sys, psycopg
with psycopg.connect(sys.argv[1], autocommit=True) as c: c.execute(f"DROP DATABASE IF EXISTS \"{sys.argv[2]}\" WITH (FORCE)")' \
    "${URL%/*}/postgres" "$DB" || true
  git -C "$REPO" worktree remove --force "$WT" 2>/dev/null || true
  rm -rf "$SCRATCH/cfg" "$SCRATCH/data"
}
trap cleanup EXIT
cleanup
git -C "$REPO" worktree add --detach "$WT" "$REV" >/dev/null
mkdir -p "$SCRATCH/cfg" "$SCRATCH/data"
printf 'JWT_SECRET=%s\nPROXY_API_KEY=%s\nPHONE_API_SECRET=%s\nOTODOCK_INSTALL_ID=f1x7ure0\nVAPID_PUBLIC_KEY=pub\nVAPID_PRIVATE_KEY=priv\n' \
  "$JWT" "$(printf 'p%.0s' {1..43})" "$(printf 'q%.0s' {1..43})" > "$SCRATCH/cfg/config.env"
"$PY" -c 'import sys, psycopg
with psycopg.connect(sys.argv[1], autocommit=True) as c: c.execute(f"CREATE DATABASE \"{sys.argv[2]}\"")' \
  "${URL%/*}/postgres" "$DB"

cd "$WT/proxy"
env -i HOME="$SCRATCH" PATH=/usr/bin:/bin LANG=C.UTF-8 RUNNING_IN_DOCKER=false PLATFORM_CONFIG_DIR="$SCRATCH/cfg" \
  PLATFORM_DATA_DIR="$SCRATCH/data" OTO_AUDIOSOCKET_PUBLIC_HOST=203.0.113.7 PYTHONPATH="$WT/proxy:$WT" \
  DATABASE_URL="$DB_URL" "$PY" - "$OUT" <<'PY'
import json, sys
from pathlib import Path
from storage.pg import get_conn
from storage import schema, database as db, db_app_secrets, remote_store
from storage.automation import webhook_subscription_store as hooks
from storage.identity import credential_store as cs, oauth_client_registrations as oauth

T = "2026-11-01T00:00:00Z"
with get_conn() as conn:
    schema.init_schema(conn)
    schema.run_migrations(conn)
    schema.record_platform_version(conn, "2.0.0")
    conn.commit()
    conn.execute("INSERT INTO users (sub, email, name, role, created_at, last_login, totp_secret_enc, "
                 "totp_enabled, totp_recovery_enc) VALUES ('fixture-admin', 'admin@fixture.invalid', 'Fixture Admin', "
                 "'admin', %s, %s, %s, TRUE, %s)",
                 (T, T, cs._encrypt("FIXTURETOTPSEED2"), cs._encrypt(json.dumps(["fixture-recovery-1", "fixture-recovery-2"]))))
    conn.execute("INSERT INTO mcp_instances (mcp_name, instance_name, field_values_enc, created_at, updated_at) "
                 "VALUES ('fixture-tool', 'office', %s, %s, %s)",
                 (cs._encrypt(json.dumps({"endpoint": "https://tool.fixture.invalid", "login": "fixture-login"})), T, T))
    # A tool instance with no field keeps the column's default, '{}'.
    conn.execute("INSERT INTO mcp_instances (mcp_name, instance_name, created_at, updated_at) "
                 "VALUES ('fixture-tool', 'empty', %s, %s)", (T, T))
    conn.execute("INSERT INTO execution_layer_subscriptions (id, layer, provider, auth_type, credential_data_enc, "
                 "created_at, updated_at) VALUES ('fixture-sub', 'claude-code-cli', 'anthropic', 'oauth', %s, %s, %s)",
                 (cs._encrypt(json.dumps({"login": "fixture-engine-sign-in"})), T, T))
    # An engine subscription with no sign-in keeps the column's default, ''.
    conn.execute("INSERT INTO execution_layer_subscriptions (id, layer, provider, auth_type, created_at, updated_at) "
                 "VALUES ('fixture-sub-empty', 'codex-cli', 'openai', 'oauth', %s, %s)", (T, T))
    conn.execute("INSERT INTO pinned_apps (id, agent, slug, rel_path, created_at, updated_at) "
                 "VALUES ('fixture-app', 'fixture-agent', 'board', 'apps/board', %s, %s)", (T, T))
    conn.commit()
cs.set_user_credentials("fixture-admin", "fixture-tool", {"login": "fixture-person-login"}, "default")
cs.set_infra_credentials("fixture-infra", {"login": "fixture-infra-login", "endpoint": "fixture-endpoint"})
db.set_platform_setting("smtp_password_enc", cs._encrypt("fixture-mail-login"))
db.set_platform_setting("turnstile_secret_key_enc", cs._encrypt("fixture-turnstile-secret"))
db_app_secrets.set_value("fixture-app", "API_TOKEN", "fixture-app-token", "fixture-admin")
oauth.insert(issuer="https://id.fixture.invalid", redirect_uri="https://otodock.fixture.invalid/cb",
             registration_endpoint="https://id.fixture.invalid/register", client_id="fixture-client",
             client_secret="fixture-client-secret", registration_access_token="fixture-registration-token")
# A public client: no secret and no registration token, so both columns hold ''.
oauth.insert(issuer="https://public.fixture.invalid", redirect_uri="https://otodock.fixture.invalid/cb",
             registration_endpoint="https://public.fixture.invalid/register", client_id="fixture-public-client")
hooks.create_subscription(scope="user", owner="fixture-admin", agent=None, mcp_name="fixture-tool",
                          provider_id="fixture", account_label="fixture", vendor_target="fixture-target",
                          selected_events=["fixture.event"], selected_subevents={},
                          signing_secret="fixture-signing-secret", created_by="fixture-admin",
                          subscription_id="fixture-hook")
remote_store.create_remote_machine("fixture-machine", "fixture-machine", "fixture-admin")
remote_store.set_browser_extension_token("fixture-machine", "fixture-browser-token")
cs.startup_key_canary()

out = Path(sys.argv[1])
# In an order the foreign keys accept.
tables = ("schema_meta", "users", "user_credentials", "infra_credentials", "mcp_instances",
          "execution_layer_subscriptions", "pinned_apps", "app_secrets", "oauth_client_registrations",
          "webhook_subscriptions", "remote_machines", "platform_settings")
rows = []
with get_conn() as conn:
    for t in tables:
        for r in conn.execute(f"SELECT * FROM {t} ORDER BY 1").fetchall():
            rows.append({"table": t, "row": dict(r)})
(out / "rows-2.0.0.json").write_text(json.dumps(rows, indent=1, sort_keys=True, default=str) + "\n")
print(len(rows), "rows")
PY
cd "$OUT"
docker exec "$PG" pg_dump -U otodock --schema-only --no-owner --no-privileges "$DB" \
  | grep -v '^-- Dumped \(from\|by\)' | grep -v '^\\\(un\)\?restrict ' > "$OUT/schema-2.0.0.sql"
