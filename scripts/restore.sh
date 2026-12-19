#!/usr/bin/env bash
# Restore an OtoDock install from a backup.sh run directory, or the database
# alone from a dump (the Backup and restore page of the documentation).
#
#   scripts/restore.sh ./backups/otodock-2.1.0-20261030-031500      # the database and the trees
#   scripts/restore.sh ./backups/otodock-2.1.0-20261030-031500 --db-only
#   scripts/restore.sh ./backups/otodock-otodock-20261127-031500.sql.gz   # a dump alone
#   scripts/restore.sh <backup> --yes    # no question asked: for a script that stopped the platform
#   scripts/restore.sh --marks-only      # after a database restored by other means: the
#                                        # continuity marks alone, the restore marked (below)
#   scripts/restore.sh --remove-kept     # the folders earlier restores kept, removed
#
# DESTRUCTIVE: the trees (the agents' files, the ssh keys, the sessions tree with
# the connected OAuth accounts' tokens, the recover bin, the tools, the skills,
# the earlier versions of documents) are replaced by the archives the backup
# holds, then the database is replaced whole (its public schema recreated, then
# the dump fed in). Each tree's previous content is kept aside inside it until
# every part is back, and removed only then. A tree whose archive the backup
# lacks is left as it is. Stop the platform first; start it after (migrations
# run forward on boot).
#
# Before it changes anything the script refuses:
#   - while the platform runs (the project's proxy or compute container
#     running, restarting or paused, or on bare metal the port the env files
#     publish or the compute unit), and while any other running container
#     writes a tree it would replace (File Tools mounts the agents' files);
#   - a backup taken on a NEWER release than the running images: the server
#     would refuse the database at boot (--allow-newer warns instead; then
#     start the server with OTODOCK_ALLOW_NEWER_DATABASE=true), and a backup
#     taken on a release older than the oldest one this release restores;
#   - a backup whose credentials were encrypted under keys this install
#     cannot read, naming the missing ones (compared by fingerprint between
#     the backup's manifest and what the server recorded at its last boot;
#     --ignore-credential-key restores anyway and every stored credential is
#     unreadable);
#   - a dump or an archive that is cut or damaged, or whose check fails: every
#     archive is read once in full first (nothing under an archived link, no
#     .., no FIFO or device, a hard link inside the root, no path too long
#     for its destination), and its members must fit the free space of the
#     volume or directory they go into.
# OTODOCK_POSTGRES_CONTAINER (a name or an id) names the Postgres outright, as
# for backup.sh.
#
# Topology-agnostic: the dump goes through `docker exec` into the running
# otodock-postgres container; on the containerised stack the trees go into
# the proxy's volumes through a one-off container on its image (the proxy is
# stopped), on bare metal into the directories on this host (the places
# backup.sh reads, one table in both scripts). A checkout without Docker (its
# database the t1 file's postgres service) is this host, and so is one whose
# shell sets OTODOCK_AGENTS_DIR or PLATFORM_DATA_DIR, as for backup.sh; a Docker
# install with no server container is refused. OTODOCK_COMPOSE_PROJECT names the compose
# project (default otodock); set explicitly, no container is found by its bare
# name.
set -euo pipefail

DB_NAME="${POSTGRES_DB:-otodock}"
# The restore role is resolved after the container is found (see below): prefer
# the superuser otodock_admin so the schema recreation and the OWNER TO
# statements all apply; fall back to the app role on an install without it.
DB_USER=""
PROJECT="${OTODOCK_COMPOSE_PROJECT:-otodock}"
NAME_FALLBACK=true
[ -z "${OTODOCK_COMPOSE_PROJECT:-}" ] || NAME_FALLBACK=false
# Where a release's own scripts are downloaded from.
RAW="https://raw.githubusercontent.com/OtoDock/oto-dock"

SRC=""
DB_ONLY=false
ALLOW_NEWER=false
IGNORE_KEY=false
YES=false
MARKS_ONLY=false
REMOVE_KEPT=false
USAGE="usage: $0 <run directory | dump.sql.gz | dump.sql> [--db-only] [--allow-newer] [--ignore-credential-key] [--yes]
       $0 --marks-only
       $0 --remove-kept [--yes]"
for arg in "$@"; do
  case "$arg" in
    --db-only) DB_ONLY=true ;;
    --allow-newer) ALLOW_NEWER=true ;;
    --ignore-credential-key) IGNORE_KEY=true ;;
    --yes) YES=true ;;
    --marks-only) MARKS_ONLY=true ;;
    --remove-kept) REMOVE_KEPT=true ;;
    -*) echo "$USAGE" >&2; exit 1 ;;
    *) SRC="$arg" ;;
  esac
done
if ! $MARKS_ONLY && ! $REMOVE_KEPT && { [ -z "$SRC" ] || ! [ -e "$SRC" ]; }; then
  echo "$USAGE" >&2
  exit 1
fi

say()  { echo "restore.sh: $*"; }
warn() { echo "restore.sh: $*" >&2; }
fail() { echo "restore.sh: error: $*" >&2; exit 1; }

# Where a run that stops leaves the person: check (nothing changed yet), trees
# (some trees are back, the database is as it was), database (every tree is
# back, the database is partial), marks (the database is back, its marks are
# not), remove (the kept folders' own mode), complete.
STAGE=check
on_exit() {
  local rc=$? t not=() back=() kept=()
  set +e
  [ "$rc" -ne 0 ] || exit 0
  case "$STAGE" in
    check)
      echo "restore.sh: Nothing was changed." >&2 ;;
    trees)
      for t in ${DONE[@]+"${DONE[@]}"}; do back+=("$(tree_words "$t")"); done
      for t in ${TO_RESTORE[@]+"${TO_RESTORE[@]}"}; do
        case " ${DONE[*]+${DONE[*]}} " in *" $t "*) ;; *) not+=("$(tree_words "$t")") ;; esac
      done
      not+=("the database")
      for t in ${ASIDES[@]+"${ASIDES[@]}"} ${EARLIER[@]+"${EARLIER[@]}"}; do [ -n "$t" ] && kept+=("$(tree_words "${t%%|*}"): $(kept_where "${t%%|*}" "${t#*|}")"); done
      {
        echo "restore.sh: The restore stopped while it put back $(tree_words "$CURRENT")."
        [ "${#back[@]}" -eq 0 ] || echo "  Back from the backup: $(words_list ${back[@]+"${back[@]}"})."
        echo "  Not back yet: $(words_list ${not[@]+"${not[@]}"})."
        [ "${#kept[@]}" -eq 0 ] || echo "  Your previous files are kept in: $(printf '%s; ' ${kept[@]+"${kept[@]}"} | sed 's/; $//')."
        echo "  Do not start OtoDock yet. Run the same restore again."
      } >&2 ;;
    database)
      schema_owner_guard 2>/dev/null || true
      for t in ${ASIDES[@]+"${ASIDES[@]}"} ${EARLIER[@]+"${EARLIER[@]}"}; do [ -n "$t" ] && kept+=("$(tree_words "${t%%|*}"): $(kept_where "${t%%|*}" "${t#*|}")"); done
      {
        echo "restore.sh: The restore stopped while it put back the database."
        if [ "${#DONE[@]}" -gt 0 ]; then
          echo "  The files are back. The database is not whole: do not start OtoDock on it."
          echo "  Run: ${SELF:-bash $0} \"$(CDPATH='' cd -- "$(dirname -- "$SRC")" && pwd)/$(basename -- "$SRC")\" --db-only"
        else
          echo "  The database is not whole: do not start OtoDock on it. Run the same restore again."
        fi
        [ "${#kept[@]}" -eq 0 ] || echo "  Your previous files are kept in: $(printf '%s; ' ${kept[@]+"${kept[@]}"} | sed 's/; $//').
  When OtoDock runs again, remove them: ${SELF:-bash $0} --remove-kept"
      } >&2 ;;
  esac
  exit "$rc"
}
trap on_exit EXIT

# --- the trees: one block in backup.sh and restore.sh ---
# What a backup holds and where each part lives, held equal byte for byte in
# the two scripts by a test. Each line of TREES is
# "<archive name>|<manifest key>|<path in the proxy container>|<place on this
# host>"; a place of "-" is a tree a bare-metal install keeps in its source
# checkout (the tools, the skills), which a backup does not take.
# shellcheck disable=SC2034  # one block for both scripts: each reads its own part
OLDEST_RELEASE=2.0.0
VERSION_RE='^v?[0-9]+\.[0-9]+\.[0-9]+(-rc[0-9]+|-dev)?$'

# The install folder: the script's own folder when it sits beside
# docker-compose.yml (a Docker install), else the one above scripts/ (an
# install from source). An install from source holds the server's code: what
# the install is decides how its files are reached, never which containers run.
SCRIPT_DIR="$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)"
# This script as a line a person runs from any folder: its whole path, and the project when not the default.
SELF="bash $SCRIPT_DIR/$(basename -- "$0")"
[ "$PROJECT" = otodock ] || SELF="OTODOCK_COMPOSE_PROJECT=$PROJECT $SELF"
INSTALL_DIR="$(CDPATH='' cd -- "$SCRIPT_DIR/.." && pwd)"
[ -f "$SCRIPT_DIR/docker-compose.yml" ] && INSTALL_DIR="$SCRIPT_DIR"
SOURCE_INSTALL=false
[ -f "$INSTALL_DIR/proxy/app.py" ] && SOURCE_INSTALL=true

# The value of the last active KEY= line of an env file (quotes and a
# trailing comment dropped); fails when there is none.
env_value() { # env_value <KEY> <file>
  awk -v k="$1" -v q="'" '
    { line = $0; sub(/\r$/, "", line); sub(/^[ \t]*/, "", line); sub(/^export[ \t]+/, "", line)
      if (match(line, "^" k "[ \t]*=")) { v = substr(line, RLENGTH + 1); found = 1 } }
    END {
      if (!found) exit 1
      sub(/^[ \t]+/, "", v)
      f = substr(v, 1, 1)
      if ((f == "\"" || f == q) && length(v) > 1 && index(substr(v, 2), f)) {
        v = substr(v, 2); v = substr(v, 1, index(v, f) - 1)
      } else {
        sub(/[ \t]+#.*$/, "", v); sub(/[ \t]+$/, "", v)
      }
      print v
    }' "$2"
}

# The files that may hold an install's settings: the server's own first
# (OTODOCK_ENV_FILE, $PLATFORM_CONFIG_DIR/config.env), then the install
# folder's and the current folder's, then /etc/otodock/config.env, where a
# native install keeps them outside the checkout.
settings_files() {
  local f
  for f in "${OTODOCK_ENV_FILE:-}" "${PLATFORM_CONFIG_DIR:-}/config.env" "$INSTALL_DIR/.env" \
           "$INSTALL_DIR/config.env" ./.env ./config.env /etc/otodock/config.env; do
    case "$f" in /config.env|/.env|"") continue ;; esac
    [ -f "$f" ] && printf '%s\n' "$f"
  done
  return 0
}

# A key's value from the first of those files that sets it; empty when none does.
config_value() { # config_value <KEY>
  local f v
  while IFS= read -r f; do
    v="$(env_value "$1" "$f" 2>/dev/null || true)"
    if [ -n "$v" ]; then
      printf '%s\n' "$v"
      return 0
    fi
  done < <(settings_files)
  return 0
}

# The settings file of an install from source: the first of those files that
# is there; empty when none is.
host_settings_file() {
  local f
  for f in "${OTODOCK_ENV_FILE:-}" "${PLATFORM_CONFIG_DIR:-}/config.env" \
           "$INSTALL_DIR/config.env" "$INSTALL_DIR/.env" ./config.env ./.env /etc/otodock/config.env; do
    case "$f" in /config.env|/.env|"") continue ;; esac
    if [ -f "$f" ]; then printf '%s' "$f"; return 0; fi
  done
}

# With no setting, the install's own folders, wherever the script is started
# from: a line in cron runs it from /. The data folder is the shell's
# PLATFORM_DATA_DIR, else the settings file's line, else the install folder.
DATA_DIR="${PLATFORM_DATA_DIR:-$(config_value PLATFORM_DATA_DIR)}"
DATA_DIR="${DATA_DIR:-$INSTALL_DIR}"
# shellcheck disable=SC2034  # one block for both scripts: each reads its own part
OUT_DIR="${OTODOCK_BACKUP_DIR:-$INSTALL_DIR/backups}"
TREES="agents|agents|/opt/otodock/agents|${OTODOCK_AGENTS_DIR:-$DATA_DIR/agents}
ssh-keys|ssh_keys|/opt/otodock/mcps/custom/ssh-hosts/keys|${OTODOCK_SSH_KEYS_DIR:-$INSTALL_DIR/mcps/custom/ssh-hosts/keys}
sessions|sessions|/opt/otodock/sessions|${OTODOCK_SESSIONS_DIR:-$DATA_DIR/sessions}
recover-bin|recover_bin|/opt/otodock/recover-bin|$DATA_DIR/recover-bin
tools|tools|/opt/otodock/mcps/community|-
skills|skills|/opt/otodock/mcps/skills|-
previews|previews|/opt/otodock/preview-snapshots|$DATA_DIR/preview-snapshots"
# What the tools' archive leaves out: at the volume's top the Python builds uv
# fetched (mcp_installer.interpreter_dirs), at the top of each tool's folder
# what a tool travels without (mcp_tarball._EXCLUDE_DIRS). Tests hold both
# equal to their owners.
# shellcheck disable=SC2034  # one block for both scripts: each reads its own part
TOOLS_LEAVE_OUT_TOP=".uv-python"
# shellcheck disable=SC2034  # one block for both scripts: each reads its own part
TOOLS_LEAVE_OUT_EACH="venv,.venv,node_modules,__pycache__,.git,screenshots,.mypy_cache,.pytest_cache,.cache"
# The server's own Python on this host and in its image, and the key function
# they run: a settings file's text on standard input, "<fingerprint> <label>"
# out per key the server decrypts with (credential_keys.key_fingerprints, held
# equal by a test), read by the server's loader and importing none of its code.
HOST_PY=python3
[ -x "$INSTALL_DIR/proxy/venv/bin/python" ] && HOST_PY="$INSTALL_DIR/proxy/venv/bin/python"
IMAGE_PY=/opt/otodock/proxy/venv/bin/python
KEY_FUNCTION_PY='
import hashlib, hmac, io, sys
from dotenv import dotenv_values
cfg = dotenv_values(stream=io.StringIO(sys.stdin.read()))
fp = lambda v: hmac.new(v.encode(), b"otodock secret floor", hashlib.sha256).hexdigest()[:32]
whole, out = cfg.get("CREDENTIAL_ENCRYPTION_KEY") or "", {}
keys = [k.strip() for k in whole.split(",") if k.strip()]
for n, key in enumerate(keys, 1): out.setdefault(fp(key), "CREDENTIAL_ENCRYPTION_KEY entry %d" % n)
if whole and whole not in keys: out.setdefault(fp(whole), "CREDENTIAL_ENCRYPTION_KEY as one value")
if cfg.get("JWT_SECRET"): out.setdefault(fp(cfg["JWT_SECRET"]), "JWT_SECRET")
print("\n".join(f + " " + label for f, label in out.items()))'
# -I: the folder it runs from (often / or root's home, from cron) is not on its import path.
key_fingerprints_of() { # key_fingerprints_of <image>: in a one-off container on it, else on this host
  if [ -n "${1:-}" ]; then docker run --rm -i --network none --entrypoint "$IMAGE_PY" "$1" -I -c "$KEY_FUNCTION_PY"
  else "$HOST_PY" -I -c "$KEY_FUNCTION_PY"; fi
}
record_key() { # record_key <record> <label>: the fingerprint the record gives that label
  printf '%s' "$1" | sed -nE 's/.*"([0-9a-f]{32})"[[:space:]]*:[[:space:]]*"'"$2"'".*/\1/p' | head -n1
}
# The keys a backup's secrets need: its first key alone when the server's pass
# was done for it (credential_rows_key), else every key its record names but
# the whole line read as one value (1.7.0's key), which no step can add.
required_keys() { # required_keys <record> <rows key>
  local first whole
  first="$(record_key "$1" "CREDENTIAL_ENCRYPTION_KEY entry 1")"
  whole="$(record_key "$1" "CREDENTIAL_ENCRYPTION_KEY as one value")"
  if [ -n "$2" ] && [ "$2" = "$first" ]; then echo "$first"
  else printf '%s' "$1" | grep -oE '[0-9a-f]{32}' | grep -vx "${whole:-none}" | sort -u || true; fi
}
key_names() { # key_names <record> <fingerprints, one a line>: " <label> <8 characters>…" each, ";" between
  local fp label out=""
  while IFS= read -r fp; do
    [ -n "$fp" ] || continue
    label="$(printf '%s' "$1" | sed -nE 's/.*"'"$fp"'"[[:space:]]*:[[:space:]]*"([^"]*)".*/\1/p' | head -n1)"
    [ -n "$label" ] || label="$(printf '%s' "$1" | sed -nE 's/.*"([A-Z_]+)"[[:space:]]*:[[:space:]]*\[[^]]*"'"$fp"'".*/\1/p' | head -n1)"
    out="$out ${label:-a key} ${fp:0:8}…;"
  done <<< "$2"
  printf '%s' "${out%;}"
}
# --- end of the trees ---

# The backup: a run directory (its manifest and files) or a dump alone.
MANIFEST=""
DUMP=""
if $MARKS_ONLY || $REMOVE_KEPT; then
  :
elif [ -d "$SRC" ]; then
  [ -f "$SRC/manifest" ] || fail "$SRC has no manifest: not a backup.sh run directory"
  MANIFEST="$SRC/manifest"
  # The dump's name is in the manifest (db.sql.gz from backup.sh; upgrade.sh's
  # snapshot keeps its timestamped name).
  DUMP="$SRC/$(sed -nE 's/^db=(.*)$/\1/p' "$MANIFEST" | head -n1)"
  [ "$DUMP" != "$SRC/" ] || DUMP="$SRC/db.sql.gz"
  [ -f "$DUMP" ] || fail "$SRC has no $(basename "$DUMP")"
else
  case "$SRC" in
    *.sql|*.sql.gz) DUMP="$SRC" ;;
    *) fail "$SRC is neither a run directory nor a .sql or .sql.gz dump" ;;
  esac
fi
manifest_value() { # manifest_value <KEY>: '' when absent
  [ -n "$MANIFEST" ] || return 0
  sed -nE "s/^$1=(.*)$/\1/p" "$MANIFEST" | head -n1
}

# upgrade.sh's snapshot holds the database, .env and the compose files, never
# the trees: trees=none.
UPGRADE_SNAPSHOT=false
[ -z "$MANIFEST" ] || [ "$(manifest_value trees)" != none ] || UPGRADE_SNAPSHOT=true

# The platform's own container for a compose service: the named project's
# (by label), else, when no project was named, one whose WHOLE name is the
# bare-metal container_name. Never a name substring: a community MCP
# container is named otodock-<install_id>-mcp-<manifest name>, free text.
# More than one match is refused, never guessed. -a includes a stopped one.
platform_container() {  # <compose service> [<bare-metal container_name>] [-a]
  local ids all="" st
  if [ "$1" = otodock-postgres ] && [ -n "${OTODOCK_POSTGRES_CONTAINER:-}" ]; then
    st="$(docker inspect -f '{{.Id}} {{.State.Status}}' "$OTODOCK_POSTGRES_CONTAINER" 2>/dev/null)" \
      || { echo "error: OTODOCK_POSTGRES_CONTAINER=$OTODOCK_POSTGRES_CONTAINER is not a container on this daemon" >&2; return 1; }
    [ "${st#* }" = running ] || { echo "error: OTODOCK_POSTGRES_CONTAINER=$OTODOCK_POSTGRES_CONTAINER is not running (${st#* })" >&2; return 1; }
    printf '%s' "${st%% *}"
    return 0
  fi
  [ "${3:-}" = "-a" ] && all="-a"
  ids="$(docker ps $all --filter "label=com.docker.compose.project=$PROJECT" \
    --filter "label=com.docker.compose.service=$1" --format '{{.ID}}')"
  if [ -z "$ids" ] && [ -n "${2:-}" ] && [ "$NAME_FALLBACK" = true ]; then
    ids="$(docker ps $all --filter "name=^/?${2}\$" --format '{{.ID}}')"
  fi
  if [ "$(printf '%s\n' "$ids" | grep -c .)" -gt 1 ]; then
    echo "error: more than one running container is the platform's $1 ($(printf '%s' "$ids" | tr '\n' ' ')); refusing to guess, stop the extra one" >&2
    return 1
  fi
  printf '%s' "$ids"
}

# The one version rule (storage/schema.py::parse_version). version_cmp prints
# -1, 0 or 1, or "?" when a side is not a release number.
version_key() { # version_key <version>: "major minor patch pre n"
  local v="${1#v}" nums pre=0 n=0
  nums="${v%%-*}"
  case "$v" in
    *-dev) pre=-2 ;;
    *-rc*) pre=-1; n="${v##*-rc}" ;;
  esac
  printf '%s %s %s\n' "${nums//./ }" "$pre" "$n"
}
version_cmp() { # version_cmp <A> <B>
  if ! [[ "$1" =~ $VERSION_RE ]] || ! [[ "$2" =~ $VERSION_RE ]]; then echo "?"; return; fi
  local a b i
  read -r -a a <<< "$(version_key "$1")"
  read -r -a b <<< "$(version_key "$2")"
  for i in 0 1 2 3 4; do
    [ "${a[i]}" -lt "${b[i]}" ] && { echo -1; return; }
    [ "${a[i]}" -gt "${b[i]}" ] && { echo 1; return; }
  done
  echo 0
}

# --- the containers and the topology -----------------------------------------
PG_CID="$(platform_container otodock-postgres otodock-postgres)" || exit 1
[ -n "$PG_CID" ] || fail "no running otodock-postgres container found (project $PROJECT; is the stack up?)"
PROXY_CID="$(platform_container otodock-proxy "" -a)" || exit 1
# The image by id: a tag can move under a stopped container (a rebuild).
IMAGE=""
[ -z "$PROXY_CID" ] || IMAGE="$(docker inspect -f '{{.Image}}' "$PROXY_CID" 2>/dev/null || true)"
# What the install is decides how its trees are reached, never which containers
# happen to run. A Docker install keeps them in the proxy's volumes: a folder
# with the stack's compose file and no code always is one; a checkout is one
# when its database is the stack's own service, otodock-postgres, and an
# install without Docker when it runs the t1 file's postgres. A shell that
# names the folders (OTODOCK_AGENTS_DIR, PLATFORM_DATA_DIR) means this host.
PG_SERVICE="$(docker inspect -f '{{index .Config.Labels "com.docker.compose.service"}}' "$PG_CID" 2>/dev/null || true)"
if [ -n "${OTODOCK_AGENTS_DIR:-}" ] || [ -n "${PLATFORM_DATA_DIR:-}" ]; then
  TOPOLOGY=host
elif [ -n "$PROXY_CID" ] || [ "$PG_SERVICE" = otodock-postgres ] || { [ -f "$SCRIPT_DIR/docker-compose.yml" ] && ! $SOURCE_INSTALL; }; then
  TOPOLOGY=docker
else
  TOPOLOGY=host
fi
# The command a person types for the stack: Compose in a Docker install's
# folder, scripts/compose.sh in a checkout that runs in Docker. Without Docker
# the server is a unit and a container is stopped by its name.
COMPOSE=""
if [ "$TOPOLOGY" = docker ] && $SOURCE_INSTALL; then
  COMPOSE="bash $INSTALL_DIR/scripts/compose.sh"
  [ "$PROJECT" = otodock ] || COMPOSE="COMPOSE_PROJECT_NAME=$PROJECT $COMPOSE"
elif [ "$TOPOLOGY" = docker ]; then
  COMPOSE="docker compose"
  [ "$PROJECT" = otodock ] || COMPOSE="docker compose -p $PROJECT"
fi
STOP_ALL="$COMPOSE stop otodock-proxy otodock-compute file-tools"
if [ "$TOPOLOGY" = docker ] && [ -z "$PROXY_CID" ] && ! $MARKS_ONLY; then
  fail "this install runs in Docker, and its server container is not there (project $PROJECT): the
  restore puts the files back into the server's volumes through it. Start OtoDock once ($COMPOSE up -d),
  stop it ($STOP_ALL), then run this restore again."
fi
mount_name() { # mount_name <destination>: the volume name the proxy mounts there
  docker inspect -f '{{range .Mounts}}{{if eq .Destination "'"$1"'"}}{{.Name}}{{end}}{{end}}' "$PROXY_CID" 2>/dev/null || true
}

# The words a person reads for each tree.
tree_words() { # tree_words <archive name>
  case "$1" in
    sessions) echo "the sign-in tokens" ;;
    ssh-keys) echo "the SSH keys" ;;
    agents) echo "the agents' files" ;;
    recover-bin) echo "the deleted files" ;;
    tools) echo "the tools" ;;
    skills) echo "the skills" ;;
    previews) echo "the document versions" ;;
    *) echo "$1" ;;
  esac
}
# A list read as words: "a, b and c".
words_list() { # words_list <word>...
  local n=$# i=0 out="" w
  for w in "$@"; do
    i=$((i + 1))
    if [ "$i" -eq 1 ]; then out="$w"; elif [ "$i" -eq "$n" ]; then out="$out and $w"; else out="$out, $w"; fi
  done
  printf '%s' "$out"
}

# The order the trees go back in: the sign-in tokens and the keys first.
RESTORE_ORDER="sessions ssh-keys agents recover-bin tools skills previews"
tree_row() { # tree_row <archive name>: its line of TREES
  printf '%s\n' "$TREES" | grep "^$1|" | head -n1
}
# A tree's place: its volume on Docker (what the proxy mounts at its path), its
# folder on this host ("-" when a bare-metal install keeps it in its checkout).
tree_place() { # tree_place <archive name>
  local name key cpath hdir
  IFS='|' read -r name key cpath hdir <<< "$(tree_row "$1")"
  if [ "$TOPOLOGY" = docker ]; then mount_name "$cpath"; else printf '%s' "$hdir"; fi
}
# Where a kept folder is, as a person finds it: at the top of a volume, or a
# folder on this host.
kept_where() { # kept_where <archive name> <folder name>
  local place
  place="$(tree_place "$1")"
  if [ "$TOPOLOGY" = docker ]; then printf '%s in the volume %s' "$2" "$place"; else printf '%s/%s' "$place" "$2"; fi
}

# The programs the trees go back with, run where the tree is: in a one-off
# container on the proxy's image with the volume mounted, or on this host.
in_tree() { # in_tree <archive name> <ro|rw> <program> <args...>: the program on the tree's place
  local name="$1" mode="$2" prog="$3" place cpath
  shift 3
  place="$(tree_place "$name")"
  cpath="$(tree_row "$name" | cut -d'|' -f3)"
  if [ "$TOPOLOGY" = docker ]; then
    local ro=""
    [ "$mode" = ro ] && ro=":ro"
    docker run --rm -i --network none -v "$place:$cpath$ro" --entrypoint python3 "$IMAGE" -c "$prog" "$cpath" "$@"
  else
    # A check only reads: it never makes the folder.
    [ "$mode" = ro ] || [ -d "$place" ] || mkdir -p "$place"
    "$HOST_PY" -c "$prog" "$place" "$@"
  fi
}

# What earlier restores kept in each tree, and the way to remove it: the folders
# sit at a tree's top, named .pre-restore-<time>; a later run never removes them.
LIST_KEPT_PY='import os, sys
root = sys.argv[1]
for name in sorted(os.listdir(root)) if os.path.isdir(root) else []:
    if name.startswith(".pre-restore-") and os.path.isdir(os.path.join(root, name)) \
            and not os.path.islink(os.path.join(root, name)):
        print(name)'
# Removes the named kept folders at a tree's top, giving the owner write rights
# on each folder first (a module cache keeps its folders read only). One that
# cannot be removed is printed as "kept <name>", never an error.
REMOVE_PY='import os, shutil, stat, sys
root = os.path.abspath(sys.argv[1])
for name in sys.argv[2:]:
    path = os.path.join(root, name)
    if not name.startswith(".pre-restore-") or "/" in name or os.path.islink(path) or not os.path.isdir(path):
        continue
    for dirpath, _dirs, _files in os.walk(path):
        try:
            os.chmod(dirpath, stat.S_IMODE(os.lstat(dirpath).st_mode) | stat.S_IRWXU)
        except OSError:
            pass
    try:
        shutil.rmtree(path)
    except OSError:
        print("kept " + name)'

# Every folder earlier restores kept, one "<tree>|<folder>" line each, read
# without a change. docker run -i reads its input to the end: the calls that
# take none get /dev/null, so an answer piped to this script stays for its prompt.
kept_folders() {
  local t place k
  for t in $RESTORE_ORDER; do
    place="$(tree_place "$t")"
    { [ -n "$place" ] && [ "$place" != - ]; } || continue
    [ "$TOPOLOGY" = docker ] || [ -d "$place" ] || continue
    while IFS= read -r k; do
      [ -z "$k" ] || printf '%s|%s\n' "$t" "$k"
    done < <(in_tree "$t" ro "$LIST_KEPT_PY" </dev/null)
  done
}

# --- the folders earlier restores kept, removed on request -------------------------
if $REMOVE_KEPT; then
  STAGE=remove
  [ "$TOPOLOGY" = host ] || [ -n "$IMAGE" ] || fail "the server container's image cannot be read: start OtoDock once ($COMPOSE up -d), stop it ($STOP_ALL), then run this again"
  KEPT=()
  while IFS= read -r k; do KEPT+=("$k"); done < <(kept_folders)
  if [ "${#KEPT[@]}" -eq 0 ]; then
    say "no folder kept by an earlier restore is here."
    exit 0
  fi
  _shown=()
  for k in ${KEPT[@]+"${KEPT[@]}"}; do _shown+=("$(tree_words "${k%%|*}"): $(kept_where "${k%%|*}" "${k#*|}")"); done
  echo "These folders hold your files from before a restore: $(printf '%s; ' ${_shown[@]+"${_shown[@]}"} | sed 's/; $//')."
  echo "Removing them deletes those files for good. They cannot be brought back."
  if ! $YES; then
    printf "Type 'yes' to remove them: "
    read -r confirm || true
    [ -t 0 ] || echo
    [ "$confirm" = "yes" ] || { echo "Aborted. Nothing was removed."; exit 1; }
  fi
  left=()
  for t in $RESTORE_ORDER; do
    names=()
    for k in ${KEPT[@]+"${KEPT[@]}"}; do [ "${k%%|*}" = "$t" ] && names+=("${k#*|}"); done
    [ "${#names[@]}" -gt 0 ] || continue
    while IFS= read -r line; do
      case "$line" in "kept "*) left+=("$(tree_words "$t"): $(kept_where "$t" "${line#kept }")") ;; esac
    done < <(in_tree "$t" rw "$REMOVE_PY" ${names[@]+"${names[@]}"} </dev/null)
  done
  if [ "${#left[@]}" -gt 0 ]; then
    warn "these folders could not be removed: $(printf '%s; ' ${left[@]+"${left[@]}"} | sed 's/; $//'). Remove them by hand."
    exit 1
  fi
  say "the folders kept by earlier restores are removed."
  exit 0
fi

# Resolve the restore role. Prefer the superuser otodock_admin (it can
# recreate the schema and re-own every object). The probe passes -d "$DB_NAME"
# on purpose: without it psql connects to a database named after the user,
# which does not exist, and every install would false-negative to the
# fallback. The local socket is `trust`, so no password is needed.
if [ -n "${POSTGRES_USER:-}" ]; then
  DB_USER="$POSTGRES_USER"
elif docker exec "$PG_CID" psql -U otodock_admin -d "$DB_NAME" -tAc 'SELECT 1' >/dev/null 2>&1; then
  DB_USER="otodock_admin"
else
  DB_USER="otodock"
fi
say "restoring as database role '${DB_USER}' (project $PROJECT, $TOPOLOGY)."

# --- the platform must be stopped --------------------------------------------------
# A running platform writes mid-restore and serves the old rows from its
# in-process caches afterwards, and a container that mounts a tree read-write
# writes into it while it goes back. Every one of them is named in one refusal:
# the project's services by their names (docker compose stop), any other
# container by its own (docker stop). On bare metal the port the env files
# publish and the compute unit are asked too: PROXY_PORT from the shell, else
# PORT, else PROXY_PORT from the env files (config_value), else 8400, asked on
# 127.0.0.1 on that port and on 8400 (a compose .env without PROXY_PORT
# publishes 8400 whatever config.env says) and, when PROXY_BIND_IP names another
# address, that one on the port too; :: is asked as ::1.
STILL=()    # the project's services that run or write a tree
OTHERS=()   # any other container that writes a tree
add_still() { # add_still <service>
  local s
  for s in ${STILL[@]+"${STILL[@]}"}; do [ "$s" = "$1" ] && return 0; done
  STILL+=("$1")
}
# A crash-looping container (restarting) comes back mid-restore and a proxy
# migrates a half-restored database; a paused one resumes: both count as running.
container_runs() { # container_runs <id>: running, restarting or paused
  case "$(docker inspect -f '{{.State.Status}}' "$1" 2>/dev/null || true)" in
    running|restarting|paused) return 0 ;;
  esac
  return 1
}
# Every running container that mounts one of <places> (volume names, or folders
# on this host) read-write: "service <name>" for the project's on a Docker
# install, "container <name>" for any other.
tree_writers() { # tree_writers <place>...
  local id vol src rw p hit project service
  for id in $(docker ps -q 2>/dev/null || true); do
    hit=false
    while IFS='|' read -r vol src rw; do
      [ "$rw" = true ] || continue
      for p in "$@"; do
        [ -n "$p" ] || continue
        case "$p" in
          /*) case "$src/" in "$p"/*) hit=true ;; esac
              case "$p/" in "$src"/*) [ -n "$src" ] && hit=true ;; esac ;;
          *) [ "$vol" = "$p" ] && hit=true ;;
        esac
      done
    done < <(docker inspect -f '{{range .Mounts}}{{.Name}}|{{.Source}}|{{.RW}}{{"\n"}}{{end}}' "$id" 2>/dev/null || true)
    $hit || continue
    project="$(docker inspect -f '{{index .Config.Labels "com.docker.compose.project"}}' "$id" 2>/dev/null || true)"
    service="$(docker inspect -f '{{index .Config.Labels "com.docker.compose.service"}}' "$id" 2>/dev/null || true)"
    if [ "$TOPOLOGY" = docker ] && [ "$project" = "$PROJECT" ] && [ -n "$service" ]; then
      echo "service $service"
    else
      echo "container $(docker inspect -f '{{.Name}}' "$id" 2>/dev/null | sed 's|^/||')"
    fi
  done
}
refuse_while_running() { # refuse_while_running <tree place>...
  local line
  if [ "$TOPOLOGY" = docker ]; then
    [ -z "$PROXY_CID" ] || ! container_runs "$PROXY_CID" || add_still otodock-proxy
  else
    PROXY_PORT="${PROXY_PORT:-${PORT:-$(config_value PROXY_PORT)}}"
    PROXY_PORT="${PROXY_PORT:-8400}"
    bind_ip="${PROXY_BIND_IP:-$(config_value PROXY_BIND_IP)}"
    bind_ip="${bind_ip#[}"
    bind_ip="${bind_ip%]}"
    probes=("127.0.0.1 ${PROXY_PORT}")
    [ "$PROXY_PORT" = 8400 ] || probes+=("127.0.0.1 8400")
    case "$bind_ip" in
      ""|0.0.0.0|127.0.0.1) ;;
      ::)  probes+=("[::1] ${PROXY_PORT}") ;;
      *:*) probes+=("[${bind_ip}] ${PROXY_PORT}") ;;
      *)   probes+=("${bind_ip} ${PROXY_PORT}") ;;
    esac
    for probe in ${probes[@]+"${probes[@]}"}; do
      host="${probe% *}"
      port="${probe##* }"
      if curl -fs -m 2 "http://${host}:${port}/health" >/dev/null 2>&1; then
        echo "error: the platform is running on ${host} port ${port}: stop the proxy first" >&2
        echo "       (sudo systemctl stop otodock-proxy otodock-compute)" >&2
        exit 1
      fi
    done
    # The compute unit outlives a stop of the proxy's unit, and its sessions
    # write the agents tree.
    if command -v systemctl >/dev/null 2>&1 && systemctl is-active --quiet otodock-compute; then
      echo "error: the compute unit otodock-compute is running:" >&2
      echo "       stop it first: sudo systemctl stop otodock-proxy otodock-compute" >&2
      exit 1
    fi
  fi
  # The compute service's sessions write the agents tree: it stops with the proxy.
  COMPUTE_CID="$(platform_container otodock-compute "" -a)" || exit 1
  if [ -n "$COMPUTE_CID" ] && container_runs "$COMPUTE_CID"; then
    if [ "$TOPOLOGY" = docker ]; then
      add_still otodock-compute
    else
      OTHERS+=("$(docker inspect -f '{{.Name}}' "$COMPUTE_CID" 2>/dev/null | sed 's|^/||')")
    fi
  fi
  if [ "$#" -gt 0 ]; then
    while IFS= read -r line; do
      case "$line" in
        "service "*) add_still "${line#service }" ;;
        "container "*) OTHERS+=("${line#container }") ;;
      esac
    done < <(tree_writers "$@")
  fi
  [ "${#STILL[@]}" -gt 0 ] || [ "${#OTHERS[@]}" -gt 0 ] || return 0
  if [ "${#STILL[@]}" -gt 0 ]; then
    echo "restore.sh: parts of OtoDock still run (${STILL[*]+${STILL[*]}}). Stop them first: $COMPOSE stop ${STILL[*]+${STILL[*]}}" >&2
  fi
  if [ "${#OTHERS[@]}" -gt 0 ]; then
    echo "restore.sh: these containers still write the files a restore replaces. Stop them first: docker stop ${OTHERS[*]+${OTHERS[*]}}" >&2
  fi
  exit 1
}

# When the source was last alive says nothing of this install: with the marks
# gone the next boot takes up nothing the dump left open. A chat gets its card,
# a run fails with its one report, and no one-time task fires again. The same
# statement leaves the restore's own mark, so that boot sends none of the
# results and messages that waited either (a database with no mark is an older
# release's); platform_settings has had both columns since the first release.
# The restored record of the keys is the SOURCE's; the next boot writes this
# install's own, and a second restore before that must not compare against it.
# credential_key_awaited is the key's own mark (credential_keys): a start with
# no key line makes none while a restored value opens with no key. One
# statement, one transaction: all of it is written, or none and the run says so.
MARKS_SQL="DELETE FROM platform_settings WHERE key IN ('platform_alive_at', 'platform_held_at', 'platform_clean_stop', 'credential_key_fingerprints', 'credential_rows_key'); INSERT INTO platform_settings (key, value) VALUES ('platform_restored', '1'), ('credential_key_awaited', '1') ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value"
clear_marks() {
  docker exec "$PG_CID" psql -q -v ON_ERROR_STOP=1 -U "$DB_USER" -d "$DB_NAME" -c "$MARKS_SQL" >/dev/null 2>&1
}
if $MARKS_ONLY; then
  refuse_while_running
  clear_marks || fail "the marks could not be written to the database."
  say "the continuity marks are cleared and the restore is marked: the next start takes up nothing the database left open."
  exit 0
fi

# --- the versions ---------------------------------------------------------------------
BACKUP_VERSION="$(manifest_value otodock_version)"
RUNNING_VERSION=""
if [ "$TOPOLOGY" = docker ] && [ -n "$IMAGE" ]; then
  RUNNING_VERSION="$(docker run --rm --network none --entrypoint sed "$IMAGE" -nE \
    's/^[[:space:]]*OTODOCK_VERSION[[:space:]]*=[[:space:]]*([^[:space:]#]+).*/\1/p' /opt/otodock/VERSIONS.md 2>/dev/null | head -n1 || true)"
elif [ -f "$INSTALL_DIR/VERSIONS.md" ]; then
  RUNNING_VERSION="$(sed -nE 's/^[[:space:]]*OTODOCK_VERSION[[:space:]]*=[[:space:]]*([^[:space:]#]+).*/\1/p' "$INSTALL_DIR/VERSIONS.md" | head -n1)"
fi
case "$(version_cmp "$BACKUP_VERSION" "$RUNNING_VERSION")" in
  1)
    msg="this backup was taken on OtoDock $BACKUP_VERSION and this install runs $RUNNING_VERSION: the server would
  refuse the database at boot (migrations only run forward). Upgrade first (upgrade.sh --to $BACKUP_VERSION)
  and restore then, or pass --allow-newer and start the server with OTODOCK_ALLOW_NEWER_DATABASE=true."
    if [ "$ALLOW_NEWER" = true ]; then warn "WARNING: $msg"; else fail "$msg"; fi ;;
  "?")
    if [ -z "$MANIFEST" ]; then
      warn "a dump alone: its release is not recorded, so the version check is skipped (a run directory carries it)"
    else
      warn "the version check is skipped (backup ${BACKUP_VERSION:-unknown}, running ${RUNNING_VERSION:-unknown})"
    fi ;;
esac
# A candidate counts as its release: 2.0.0-rc3 is 2.0.0.
# The two lines that run the oldest release's own script are given only for an
# install of that release: on a newer one they would take the old database
# forward on a road no release tests.
if [[ "$BACKUP_VERSION" =~ $VERSION_RE ]] && [ "$(version_cmp "${BACKUP_VERSION%%-*}" "$OLDEST_RELEASE")" = -1 ]; then
  _older="This backup was taken on OtoDock ${BACKUP_VERSION#v}. This release restores backups of $OLDEST_RELEASE and later."
  # The old release's script gets a name of its own, so a paste in the wrong folder replaces no script.
  _get="      curl -fsSL -o restore-$OLDEST_RELEASE.sh $RAW/v$OLDEST_RELEASE/scripts/restore.sh"
  _here="run these two lines in this script's folder:
$_get
      bash restore-$OLDEST_RELEASE.sh \"$SRC\"
  Then start OtoDock once and update it to this release."
  _there="Restore it on an install of OtoDock $OLDEST_RELEASE (its install script: $RAW/v$OLDEST_RELEASE/scripts/install.sh).
  These two lines restore it there, in that install's folder, never in this one:
$_get
      bash restore-$OLDEST_RELEASE.sh \"<the backup's folder on that host>\"
  Then start OtoDock there once and update that install to this release."
  case "$(version_cmp "${RUNNING_VERSION%%-*}" "$OLDEST_RELEASE")" in
    0) fail "$_older
  This install runs OtoDock $OLDEST_RELEASE: $_here" ;;
    "?") fail "$_older
  This script could not read which release this install runs. If it runs OtoDock $OLDEST_RELEASE, $_here
  On any other release: $_there" ;;
    *) fail "$_older
  $_there" ;;
  esac
fi
if [ "$UPGRADE_SNAPSHOT" = true ]; then
  _composes="docker-compose.yml"
  [ ! -f "$SRC/docker-compose.phone.yml" ] || _composes="docker-compose.yml and docker-compose.phone.yml"
  note="This folder was made by the update script. It holds the database and no files: the files stay as they are.
  To go back, copy $_composes from this folder into the install folder, keep .env as it is and set its
  OTODOCK_VERSION line${BACKUP_VERSION:+ to ${BACKUP_VERSION#v}}."
  [ ! -f "$SRC/.env.after-update" ] || note="$note The settings file as the update left it is $SRC/.env.after-update."
  warn "$note"
fi

# --- the credential keys --------------------------------------------------------------
# The backup's manifest carries the fingerprints of the keys its source could
# decrypt with (credential_key_fingerprints) and, once the server's pass is done,
# the first key every secret was written under (credential_rows_key). The keys
# its secrets need (required_keys) must all be in this install's own settings
# file, read by the key function: no start is needed first. No secret is parsed
# in bash. The backup's settings file: a run's env, an update's folder's .env.
BACKUP_ENV=""
if [ -n "$MANIFEST" ]; then
  if [ -f "$SRC/env" ]; then BACKUP_ENV="$SRC/env"; elif [ -f "$SRC/.env" ]; then BACKUP_ENV="$SRC/.env"; fi
fi
# This install's own settings file, as the person finds it on this host.
if [ "$TOPOLOGY" = docker ]; then
  TARGET_ENV="$(docker inspect -f '{{range .Mounts}}{{if eq .Destination "/opt/otodock/config.env"}}{{.Source}}{{end}}{{end}}' "$PROXY_CID" 2>/dev/null || true)"
else
  TARGET_ENV="$(host_settings_file)"
fi
TARGET_ENV="${TARGET_ENV:-.env}"
target_keys() { # the keys this install's settings file holds, by the server's own loader
  if [ "$TOPOLOGY" = host ]; then key_fingerprints_of "" < "$TARGET_ENV"
  elif [ -r "$TARGET_ENV" ]; then key_fingerprints_of "$IMAGE" < "$TARGET_ENV"
  else docker run --rm --network none -v "$TARGET_ENV:/env:ro" --entrypoint cat "$IMAGE" /env | key_fingerprints_of "$IMAGE"; fi
}
SRC_KEYS_JSON="$(manifest_value credential_keys)"
if [ -n "$SRC_KEYS_JSON" ]; then
  TGT_KEYS="$(target_keys 2>/dev/null | cut -d' ' -f1 | sort -u || true)"
  missing="$(comm -23 <(required_keys "$SRC_KEYS_JSON" "$(manifest_value credential_rows_key)") <(printf '%s\n' "$TGT_KEYS") || true)"
  if [ -z "$TGT_KEYS" ]; then
    msg="the keys of this install cannot be read from its settings file, $TARGET_ENV. Run this
  restore as an account that may read that file, or with --ignore-credential-key."
    if [ "$IGNORE_KEY" = true ]; then warn "WARNING: $msg"; else fail "$msg"; fi
  elif [ -n "$missing" ]; then
    msg="the stored passwords and sign-ins in this backup need keys this install does not have
  (missing:$(key_names "$SRC_KEYS_JSON" "$missing")). Add the backup's keys after this install's own, never in their place:
  1. Open the backup's settings file: ${BACKUP_ENV:-the env file kept with the backup}.
  2. Copy the value of each key named above. Entry N of CREDENTIAL_ENCRYPTION_KEY is the Nth value
     of that line, between its commas.
  3. In this install's settings file, $TARGET_ENV, add each value at the end of the
     CREDENTIAL_ENCRYPTION_KEY line, with a comma before it. If it has no such line, add one:
     CREDENTIAL_ENCRYPTION_KEY=<the value>.
  4. Run this restore again.
  This install's own JWT_SECRET and CREDENTIAL_ENCRYPTION_KEY values stay as they are: what it
  stores now needs them. With --ignore-credential-key the restore goes on and the credentials
  under the missing keys are unreadable: engine sign-ins, MCP accounts, SMTP and 2FA secrets, so
  an account with 2FA cannot sign in until its 2FA is cleared
  (UPDATE users SET totp_enabled = false, totp_secret_enc = NULL WHERE email = '...')."
    if [ "$IGNORE_KEY" = true ]; then warn "WARNING: $msg"; else fail "$msg"; fi
  else
    say "credential keys: every key the backup needs is in $TARGET_ENV."
  fi
  # The mark names the first key: every secret is under it, so the whole line locks none.
  whole="$(record_key "$SRC_KEYS_JSON" "CREDENTIAL_ENCRYPTION_KEY as one value")"
  [ "$(manifest_value credential_rows_key)" != "$(record_key "$SRC_KEYS_JSON" "CREDENTIAL_ENCRYPTION_KEY entry 1")" ] \
    || whole=""
  [ -z "$whole" ] || [ -z "$TGT_KEYS" ] || grep -qx "$whole" <<< "$TGT_KEYS" || warn "WARNING: a password or \
sign-in stored by OtoDock 1.7.0 opens only with the backup's CREDENTIAL_ENCRYPTION_KEY line exactly as it is."
elif [ -z "$MANIFEST" ]; then
  warn "a dump alone: the credential keys cannot be checked. The keys that open its stored passwords
  and sign-ins are in the settings file of the install it was taken on: keep that file."
else
  say "credential keys: the backup names none, so none is checked (it was taken before OtoDock's
  first start after a restore, or by a release before 1.8). Its keys are in its settings file:
  ${BACKUP_ENV:-the env file kept with the backup}."
fi

TREE_ERRORS="$(manifest_value errors)"
if [ -n "$TREE_ERRORS" ] && [ "$TREE_ERRORS" != 0 ]; then
  warn "WARNING: this backup's tree is incomplete (its run reported errors=$TREE_ERRORS: a file or a
  database that could not be copied, named in that run's output). The restore replaces the current
  tree with this archive, so what the archive lacks is gone after it."
fi

# --- the trees to restore ----------------------------------------------------------------
# A run directory with its agents archive brings its trees back; a tree whose
# archive the run lacks is left as this install has it.
RESTORE_TREES=false
TO_RESTORE=()   # the archive names of the trees this run puts back, in RESTORE_ORDER
if [ -n "$MANIFEST" ] && [ "$DB_ONLY" = false ]; then
  if [ -f "$SRC/agents.tar.gz" ]; then
    RESTORE_TREES=true
    if [ "$TOPOLOGY" = host ] && [ ! -d "$(tree_place agents)" ]; then
      fail "there is no agents folder at $(tree_place agents), where this install would keep the agents'
  files. On an install from source, name its data folder: PLATFORM_DATA_DIR=<folder> bash $0 \"$SRC\"
  On a Docker install, run this restore with neither OTODOCK_AGENTS_DIR nor PLATFORM_DATA_DIR set."
    fi
    if [ "$TOPOLOGY" = docker ] && { [ -z "$(mount_name /opt/otodock/agents)" ] || [ -z "$IMAGE" ]; }; then
      warn "the proxy container's agents volume cannot be found: start OtoDock once ($COMPOSE up -d), stop it ($STOP_ALL) and run this again. The database alone is restored now."
      RESTORE_TREES=false
    fi
  elif [ "$(manifest_value agents)" = pruned ]; then
    warn "this run's tree archives were pruned by the retention: the database and nothing else is restored"
  elif [ "$(manifest_value agents)" = skipped ]; then
    warn "this run's backup skipped the trees (the agents directory was not readable when it ran): the database and nothing else is restored"
  fi
fi
if [ "$RESTORE_TREES" = true ]; then
  for t in $RESTORE_ORDER; do
    place="$(tree_place "$t")"
    key="$(tree_row "$t" | cut -d'|' -f2)"
    if [ ! -f "$SRC/$t.tar.gz" ]; then
      case "$t" in
        sessions)
          case "$(manifest_value sessions)" in
            pruned) warn "this run's sessions archive was pruned by the retention: the connected OAuth accounts' tokens are not restored, connect the accounts again" ;;
            skipped) warn "this run's backup skipped the sessions tree (not readable when it ran): the connected OAuth accounts' tokens are not restored, connect the accounts again" ;;
            *) warn "this run has no sessions archive: the connected OAuth accounts' tokens are not restored, connect the accounts again" ;;
          esac ;;
        recover-bin) say "This backup holds no deleted files. The list of deleted files stays as it is on this server." ;;
        tools) [ "$TOPOLOGY" = host ] || [ "$(manifest_value "$key")" = pruned ] || say "This backup holds no tools: on a new server, install them again under Admin, MCP Servers." ;;
        skills) [ "$TOPOLOGY" = host ] || [ "$(manifest_value "$key")" = pruned ] || say "This backup holds no skills: on a new server, install them again under Admin, Skills." ;;
      esac
      continue
    fi
    if [ -z "$place" ] || [ "$place" = - ]; then
      if [ "$TOPOLOGY" = docker ]; then
        case "$t" in
          sessions) warn "the proxy mounts no sessions volume: sessions.tar.gz will not be restored (the connected OAuth accounts need connecting again)" ;;
          *) warn "the proxy mounts no volume at $(tree_row "$t" | cut -d'|' -f3): $t.tar.gz will not be restored" ;;
        esac
      else
        warn "this install keeps $(tree_words "$t") in its source checkout: $t.tar.gz is not restored"
      fi
      continue
    fi
    TO_RESTORE+=("$t")
  done
fi

# --- the platform stopped ----------------------------------------------------------------
_places=()
for t in ${TO_RESTORE[@]+"${TO_RESTORE[@]}"}; do _places+=("$(tree_place "$t")"); done
refuse_while_running ${_places[@]+"${_places[@]}"}

# --- the checks -------------------------------------------------------------------------
# The same tarfile filter checks and extracts: names stay under the root (no
# absolute name, no .., nothing under an archived link), symlinks are kept
# verbatim (the engines and the agents' venvs make absolute ones), a hard
# link may point only inside the root, FIFOs and devices are refused, no
# owner is taken from the archive. The whole archive is read once before
# anything is touched; then the current children are moved aside inside the
# root and the archive is extracted, ownership following the root's when
# running as root. What was moved aside is removed only once every tree and
# the database are back.
#
# tar_filter's realpath check sees only what is on disk: a symlink the same
# archive created earlier and a member written through it (a/esc -> /x, then
# a/esc/f) pass the read-only check, where nothing is on disk yet, and fail
# only at the extraction. So the filter remembers the archived links and
# refuses any later member whose path is at or under one, and any hard link
# whose target is.
FILTER_PY=$(cat <<'PY'
import os
import sys
import tarfile

if not hasattr(tarfile, "data_filter"):
    print("error: this Python's tarfile has no extraction filters (3.12, or 3.10.12 / 3.11.4 and later): refusing to extract", file=sys.stderr)
    sys.exit(2)

_links = set()


def _norm(name):
    return os.path.normpath("/" + name).lstrip("/")


def _under_a_link(name):
    parts = _norm(name).split("/")
    return next(("/".join(parts[:i]) for i in range(1, len(parts) + 1) if "/".join(parts[:i]) in _links), None)


def oto_filter(member, dest):
    member = tarfile.tar_filter(member, dest)
    if member.isdev() or member.isfifo():
        raise tarfile.SpecialFileError(member)
    link = _under_a_link(member.name)
    if link is not None:
        raise tarfile.FilterError(f"{member.name!r} is at or under the archived link {link!r}")
    if member.islnk():
        link = _under_a_link(member.linkname)
        if link is not None:
            raise tarfile.FilterError(f"hard link {member.name!r} points through the archived link {link!r}")
        root = os.path.realpath(dest)
        target = os.path.realpath(os.path.join(dest, member.linkname))
        if os.path.commonpath([target, root]) != root:
            raise tarfile.LinkOutsideDestinationError(member, target)
    if member.issym():
        _links.add(_norm(member.name))
    return member.replace(uid=None, gid=None, uname=None, gname=None, deep=False)
PY
)
# The check: every member through the length rule of the place it goes to
# (argv[1]: the volume mounted read-only, or the directory; a whole path of
# 4,096 bytes or more, or a name part of more than 255, cannot be written
# back) and then the filter, every file read in full, the sizes summed against
# that place's free space, with room per member. A refusal is one sentence
# naming the entry. The rule comes first, so a name too long for the place is
# named as too long. The filter's realpath can raise OSError for a name the
# system cannot resolve (ENAMETOOLONG past 4,096 bytes): that entry is refused
# as one that cannot be restored, never read as a damaged archive.
VALIDATE_PY="$FILTER_PY"$(cat <<'PY'


import shutil
import zlib

dest = "/otodock-restore-check"
where = sys.argv[1] if len(sys.argv) > 1 else ""
archive = (sys.argv[2] + ".tar.gz") if len(sys.argv) > 2 else "the archive"
n = total = 0
current = ""
try:
    with tarfile.open(fileobj=sys.stdin.buffer, mode="r|gz") as tf:
        for member in tf:
            current = member.name
            whole = os.fsencode(os.path.join(where or dest, member.name))
            if len(whole) >= 4096 or any(len(part) > 255 for part in whole.split(b"/")):
                raise tarfile.FilterError(f"{member.name!r} is too long for {where or dest}")
            try:
                oto_filter(member, dest)
            except OSError as e:
                raise tarfile.FilterError(f"{member.name!r} cannot be resolved as a path ({e})") from e
            if member.isreg():
                fh = tf.extractfile(member)
                while fh.read(1 << 20):
                    pass
                total += member.size
            total += 4096
            n += 1
except (tarfile.FilterError, tarfile.SpecialFileError, tarfile.LinkOutsideDestinationError) as e:
    print(f"The backup's file {archive} holds an entry that cannot be restored safely: {current}. "
          "Use another backup.", file=sys.stderr)
    print(f"({e})", file=sys.stderr)
    sys.exit(1)
except (tarfile.TarError, OSError, EOFError, zlib.error) as e:
    print(f"The backup's file {archive} is damaged and cannot be read. Use another backup. ({e})", file=sys.stderr)
    sys.exit(1)
if where and os.path.isdir(where):
    free = shutil.disk_usage(where).free
    if total > free:
        print(f"The backup's file {archive} unpacks to about {total >> 20} MB and {where} has {free >> 20} MB free. "
              "Free space there first: the previous files are set aside, not deleted, while it goes back.",
              file=sys.stderr)
        sys.exit(1)
print(f"{n} member(s) checked, {total >> 20} MB", file=sys.stderr)
PY
)
# The extraction: the tree's current content moved aside into
# .pre-restore-<time> inside it, then the archive extracted. It prints "aside
# <name>" first and "earlier <name>" for each folder an earlier restore kept;
# the aside stays until the script removes it at the end.
RESTORE_PY="$FILTER_PY"$(cat <<'PY'


root = os.path.abspath(sys.argv[1])
aside_name = ".pre-restore-" + sys.argv[2]
try:
    # A run again within the same second takes the next free name.
    n = 1
    while True:
        try:
            os.mkdir(os.path.join(root, aside_name))
            break
        except FileExistsError:
            n += 1
            aside_name = f".pre-restore-{sys.argv[2]}-{n}"
    aside = os.path.join(root, aside_name)
    print("aside " + aside_name, flush=True)
    for child in os.listdir(root):
        if child.startswith(".pre-restore-"):
            if child != aside_name:
                print("earlier " + child, flush=True)
            continue
        os.rename(os.path.join(root, child), os.path.join(aside, child))
    with tarfile.open(fileobj=sys.stdin.buffer, mode="r|gz") as tf:
        tf.extractall(root, filter=oto_filter)
except BaseException as e:
    print(f"error: {e}", file=sys.stderr)
    sys.exit(1)
if os.geteuid() == 0:
    # Each folder is entered from its parent's handle and each name owned
    # from there, never through a link: a container that still writes the
    # tree cannot send the walk elsewhere. The tree's real place is walked,
    # so a tree that is the operator's link keeps its ownership pass.
    real = os.path.realpath(root)
    st = os.lstat(real)
    for dirpath, dirnames, filenames, dirfd in os.fwalk(real):
        if dirpath == real:
            dirnames[:] = [d for d in dirnames if not d.startswith(".pre-restore-")]
        for name in dirnames + filenames:
            if name.startswith(".pre-restore-"):
                continue
            try:
                os.chown(name, st.st_uid, st.st_gid, dir_fd=dirfd, follow_symlinks=False)
            except OSError:
                pass
PY
)

check_tree() { # check_tree <archive name>
  local t="$1"
  say "checking $t.tar.gz"
  in_tree "$t" ro "$VALIDATE_PY" "$t" < "$SRC/$t.tar.gz" || exit 1
}
# The histories of memory and settings live in the sessions tree (history/).
# A run that brings back the agents tree alone would leave this install's own
# beside folders they do not belong to: they are set aside by one rename,
# never deleted, and the next start takes what the restored folders hold.
set_histories_aside() {
  local ts out="" py='import os, sys
src = os.path.join(sys.argv[1], "history")
if os.path.isdir(src) and not os.path.islink(src):
    os.rename(src, src + ".before-restore-" + sys.argv[2])
    print("history.before-restore-" + sys.argv[2])'
  ts="$(date +%Y%m%d-%H%M%S)"
  local place
  place="$(tree_place sessions)"
  if [ "$TOPOLOGY" = docker ] && [ -n "$place" ]; then
    out="$(docker run --rm --network none -v "$place:/opt/otodock/sessions" --entrypoint python3 "$IMAGE" -c "$py" /opt/otodock/sessions "$ts")" \
      || warn "this install's histories of memory and settings could not be set aside: they may not match the restored folders"
  elif [ "$TOPOLOGY" = host ] && [ -d "$place" ]; then
    out="$("$HOST_PY" -c "$py" "$place" "$ts")" \
      || warn "this install's histories of memory and settings could not be set aside: they may not match the restored folders"
  fi
  [ -z "$out" ] || say "the histories of memory and settings did not come with this run: this install's own are kept aside as $out in the sessions tree, and the next start takes what the restored folders hold."
}

# The dump and every archive are read whole before anything changes.
case "$DUMP" in
  *.gz) gzip -t "$DUMP" 2>/dev/null || fail "The backup's database file is cut short. Use another backup." ;;
esac
for t in ${TO_RESTORE[@]+"${TO_RESTORE[@]}"}; do check_tree "$t"; done

# --- confirm ---------------------------------------------------------------------------
echo "WARNING: restoring '${SRC}' into database '${DB_NAME}' (container ${PG_CID}, project ${PROJECT})."
echo "The database is replaced whole."
if [ "${#TO_RESTORE[@]}" -gt 0 ]; then
  _shown=()
  for t in ${TO_RESTORE[@]+"${TO_RESTORE[@]}"}; do _shown+=("$(tree_words "$t") in $(tree_place "$t")"); done
  echo "$(printf '%s; ' ${_shown[@]+"${_shown[@]}"} | sed 's/; $//'): replaced by the backup's."
elif [ -z "$MANIFEST" ]; then
  echo "A dump alone: the agents tree and the env file are not in it."
fi
echo "This OVERWRITES current data."
if ! $YES; then
  printf "Type 'yes' to continue: "
  read -r confirm || true
  [ -t 0 ] || echo
  [ "$confirm" = "yes" ] || { echo "Aborted."; exit 1; }
fi

schema_owner_guard() {
  [ "$DB_USER" != "otodock" ] || return 0
  local owner app_role
  owner="$(docker exec "$PG_CID" psql -U "$DB_USER" -d "$DB_NAME" -tAc "SELECT pg_get_userbyid(nspowner) FROM pg_namespace WHERE nspname = 'public'" 2>/dev/null || true)"
  app_role="$(docker exec "$PG_CID" psql -U "$DB_USER" -d "$DB_NAME" -tAc "SELECT 1 FROM pg_roles WHERE rolname = 'otodock' AND NOT rolsuper" 2>/dev/null || true)"
  case "$owner" in
    ""|pg_database_owner|otodock) ;;
    *)
      if [ "$app_role" = 1 ]; then
        docker exec "$PG_CID" psql -q -U "$DB_USER" -d "$DB_NAME" -v ON_ERROR_STOP=1 -c "ALTER SCHEMA public OWNER TO otodock" >/dev/null
        echo "The database's tables belonged to the account ${owner}. They now belong to otodock, the account OtoDock signs in with."
      fi ;;
  esac
}
DONE=()       # the trees back from the backup
ASIDES=()     # "<archive name>|<kept folder>" of this run
EARLIER=()    # "<archive name>|<kept folder>" of earlier runs
CURRENT=""

# --- the trees, then the database ---------------------------------------------------------
STAGE=trees
for t in ${TO_RESTORE[@]+"${TO_RESTORE[@]}"}; do
  CURRENT="$t"
  say "restoring $t.tar.gz into $(tree_place "$t")"
  rc=0
  out="$(in_tree "$t" rw "$RESTORE_PY" "$(date +%Y%m%d-%H%M%S)" < "$SRC/$t.tar.gz")" || rc=$?
  while IFS= read -r line; do
    case "$line" in
      "aside "*) ASIDES+=("$t|${line#aside }") ;;
      "earlier "*) EARLIER+=("$t|${line#earlier }") ;;
    esac
  done <<< "$out"
  [ "$rc" = 0 ] || exit 1
  DONE+=("$t")
done
if [ "$RESTORE_TREES" = true ]; then
  case " ${TO_RESTORE[*]+${TO_RESTORE[*]}} " in *" sessions "*) ;; *) set_histories_aside ;; esac
fi

# The public schema is recreated first: a table the dump does not know (one
# of a newer release, schema_meta included) cannot survive the restore nor
# block a DROP TABLE under ON_ERROR_STOP through a foreign key.
STAGE=database
# Postgres's notices (the list of what the drop takes with it) are not said;
# a failed recreation must not feed the dump into the old schema.
_out="$(docker exec "$PG_CID" psql -q -v ON_ERROR_STOP=1 -U "$DB_USER" -d "$DB_NAME" \
  -c "SET client_min_messages = warning" -c "DROP SCHEMA IF EXISTS public CASCADE" -c "CREATE SCHEMA public" 2>&1)" \
  || fail "the public schema could not be recreated: $_out"
[ -z "$_out" ] || printf '%s\n' "$_out"
# The dump's own queries print results (its set_config): they go nowhere, an
# error still reaches stderr.
case "$DUMP" in
  *.gz) gunzip -c "$DUMP" | docker exec -i "$PG_CID" psql -q -o /dev/null -v ON_ERROR_STOP=1 -U "$DB_USER" -d "$DB_NAME" ;;
  *)    docker exec -i "$PG_CID" psql -q -o /dev/null -v ON_ERROR_STOP=1 -U "$DB_USER" -d "$DB_NAME" < "$DUMP" ;;
esac
# The recreated schema belongs to the restore role; on the containerised stack
# that is the superuser, and the proxy's migrations then fail with "no schema
# has been selected to create in". The one-shot otodock-db-init would move it
# on the next `up -d`, but the proxy is usually restarted before that, so the
# app role is given the schema here, before the marks: a run that stops at
# them has already given it. A no-op on bare metal (otodock is the bootstrap
# superuser).
schema_owner_guard
STAGE=marks
clear_marks || fail "the database is back, but the restore could not mark it as restored. Before
  OtoDock starts, run: ${SELF:-bash $0} --marks-only"
say "database restored."
STAGE=complete

# --- this run's kept folders removed, every part being back ------------------------------
for t in ${TO_RESTORE[@]+"${TO_RESTORE[@]}"}; do
  names=()
  for a in ${ASIDES[@]+"${ASIDES[@]}"}; do [ "${a%%|*}" = "$t" ] && names+=("${a#*|}"); done
  [ "${#names[@]}" -gt 0 ] || continue
  while IFS= read -r line; do
    case "$line" in
      "kept "*) say "The restore is complete. It kept your previous files in $(kept_where "$t" "${line#kept }") ($(tree_words "$t")) and could not remove them.
  Delete that folder when you no longer need it: ${SELF:-bash $0} --remove-kept" ;;
    esac
  done < <(in_tree "$t" rw "$REMOVE_PY" ${names[@]+"${names[@]}"} </dev/null || true)
done
# A run that put no tree back saw none of them: they are read now.
if [ "${#TO_RESTORE[@]}" -eq 0 ] && { [ "$TOPOLOGY" = host ] || [ -n "$IMAGE" ]; }; then
  while IFS= read -r k; do EARLIER+=("$k"); done < <(kept_folders || true)
fi
if [ "${#EARLIER[@]}" -gt 0 ]; then
  _shown=()
  for a in ${EARLIER[@]+"${EARLIER[@]}"}; do _shown+=("$(tree_words "${a%%|*}"): $(kept_where "${a%%|*}" "${a#*|}")"); done
  say "Folders kept by an earlier restore are still here: $(printf '%s; ' ${_shown[@]+"${_shown[@]}"} | sed 's/; $//').
  To remove them, run: ${SELF:-bash $0} --remove-kept"
fi
if [ -f "$SRC/docker-compose.override.yml" ]; then
  say "The backup holds the install's docker-compose.override.yml (its shared folders and other changes).
  Copy it from \"$SRC\" into the install folder before OtoDock starts."
fi
# A compose stack is started with up -d, not start/restart: a container keeps the
# env file it mounted, and an editor that wrote .env as a new file (sed -i too)
# leaves a started container on the old contents.
if [ "$TOPOLOGY" = docker ]; then
  echo "Restore complete. Start the platform with: $COMPOSE up -d. It starts with the settings in $TARGET_ENV, updates the database as it starts, and gives the compute service a new sign-in if it needs one."
else
  echo "Restore complete. Start OtoDock with: sudo systemctl start otodock-proxy otodock-compute. It updates the database as it starts."
fi
