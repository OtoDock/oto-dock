#!/usr/bin/env bash
#
# OtoDock: upgrade a Docker install to a newer release.
#
#   cd otodock          # the install folder: the one holding .env and docker-compose.yml
#   curl -fsSLO https://raw.githubusercontent.com/OtoDock/oto-dock/main/scripts/upgrade.sh
#   bash upgrade.sh --dry-run        # print every step, change nothing
#   bash upgrade.sh                  # upgrade to the latest release
#   bash upgrade.sh --to 2.1.0       # upgrade to one release
#
# It updates an install of OLDEST_RELEASE or later (a candidate counts as its release); an older
# one, or one whose release cannot be read, is refused before anything changes. What it does, in
# order (each step announces itself):
#   1. Checks that this folder is a Docker install, that Docker and the Compose plugin work, and
#      which release the install runs: the newest of .env's OTODOCK_VERSION (else the compose
#      file's default) and the release that last migrated the database.
#   2. Downloads the target release's docker-compose.yml and docker-compose.phone.yml to a temporary
#      folder and checks them against this install's own .env, the Docker Engine and Compose
#      floor, the yes/no values and the free disk where Docker keeps its images
#      (OTODOCK_MIN_FREE_GB, 13 by default, 0 skips it; not needed when every image of the target
#      is here already). Nothing has changed yet, so a refusal leaves the old stack running. A
#      phone publish address the files accept but this host does not hold draws a warning. The
#      upgrade notes and the names of the settings new in the release are printed; a dry run
#      ends here.
#   3. Copies .env and the compose files to backups/upgrade-<time>/.
#   4. Puts the new compose files in place and sets at most three lines in .env, its own:
#      OTODOCK_VERSION=<target>, COMPOSE_FILE when an override file or the phone overlay must be
#      listed on it, COLLABORA_SSL_TERMINATION when the target's Collabora reads it and it does not
#      match DASHBOARD_PUBLIC_URL's scheme (true for https). It sets them on .env as it is at that
#      moment, holding flock(2) on the file, the lock a writer of the file is to take (the server's
#      writer takes it from the release that writes the key into .env); every other line stays.
#   5. Pulls every image while the running stack keeps serving.
#   6. Asks the running server to wait for the chats and tasks that are running (up to
#      OTODOCK_DRAIN_BOUND_S seconds, 600 by default) and to hold what is new.
#   7. Dumps the database into the folder of step 3 (--no-db-backup skips it), asking for the hold
#      again every five minutes while the dump runs.
#   8. Stops Collabora, whose open documents save to the server still running, and runs
#      docker compose up -d --remove-orphans.
#   9. Waits for the server to report healthy, then for every service of the stack, each up to
#      OTODOCK_UPGRADE_WAIT_S seconds (300 by default; a release's first boot migrates the
#      database, minutes on a small host), and keeps .env as the new release left it in the folder
#      (.env.after-update).
#
# Two failure regimes. A step that fails BEFORE docker compose up (a download, the file check, the
# pull, the wait, the dump) puts the compose files back from the copy and its own lines of .env
# back to what the copy holds, and the server takes new work again: the old stack keeps running
# its old images and nothing was migrated. So does a docker compose up that fails before anything
# of the new release ran (the new containers could not be created, say): the old files go back,
# the old release starts again, and the script says what failed. Once a container of the new
# release has started, the database may already be migrated forward and .env may hold lines the
# new release wrote: the script then leaves the new files in place and prints the way back (the
# compose files and the version line from the folder, .env kept, the dump through restore.sh).
#
# OTODOCK_COMPOSE_PROJECT names the compose project, as for backup.sh and restore.sh. Unset, it is the
# one docker compose resolves for this folder (otodock by default), and it must hold the database.
#
# Testing a release before it is published (maintainers):
#   bash upgrade.sh --to 2.1.0-rc1 --compose-dir <folder>
# reads docker-compose.yml, docker-compose.phone.yml and, when present, config.env.example and
# CHANGELOG.md from <folder> instead of the published release, and runs images that are present
# locally even when the registry does not have them.
set -euo pipefail

# The copies of .env and every dump hold secrets: keep them private.
umask 077

REPO="OtoDock/oto-dock"
RAW="https://raw.githubusercontent.com/${REPO}"
DOCS="https://docs.otodock.io/administration/upgrading"
# The oldest release this script updates: an older install updates with that release's own script
# first. restore.sh names the same release.
OLDEST_RELEASE=2.0.0
# What the update waits for after the swap, in order (one drain covers both).
ROLL=(otodock-proxy otodock-compute)

say()  { echo "upgrade.sh: $*"; }
warn() { echo "upgrade.sh: $*" >&2; }
fail() { echo "upgrade.sh: $*" >&2; exit 1; }

usage() {
    cat <<'EOF'
usage: bash upgrade.sh [--to <version>] [--dry-run] [--no-db-backup] [--compose-dir <folder>]

  --to <version>          the release to move to (2.1.0 or v2.1.0); default: the latest release
  --dry-run               print every step, change nothing
  --no-db-backup          skip the database dump (only when you have a fresh backup of your own)
  --compose-dir <folder>  read the compose files from <folder> instead of the published
                          release (testing a release candidate; needs --to)

Run it from the install folder, the one holding .env and docker-compose.yml.
EOF
}

# --- arguments ---------------------------------------------------------------
TO=""
DRY_RUN=false
DB_BACKUP=true
COMPOSE_DIR=""
while [ $# -gt 0 ]; do
    case "$1" in
        --to)
            [ $# -ge 2 ] || { usage >&2; exit 2; }
            TO="$2"; shift 2 ;;
        --to=*) TO="${1#--to=}"; shift ;;
        --dry-run) DRY_RUN=true; shift ;;
        --no-db-backup) DB_BACKUP=false; shift ;;
        --compose-dir)
            [ $# -ge 2 ] || { usage >&2; exit 2; }
            COMPOSE_DIR="$2"; shift 2 ;;
        --compose-dir=*) COMPOSE_DIR="${1#--compose-dir=}"; shift ;;
        -h|--help) usage; exit 0 ;;
        *) usage >&2; exit 2 ;;
    esac
done

VERSION_RE='^v?[0-9]+\.[0-9]+\.[0-9]+(-rc[0-9]+)?$'
if [ -n "$TO" ] && ! [[ "$TO" =~ $VERSION_RE ]]; then
    fail "'$TO' is not a release version (expected 2.1.0 or v2.1.0)."
fi
if [ -n "$COMPOSE_DIR" ]; then
    [ -n "$TO" ] || fail "--compose-dir needs --to <version>: the version the candidate images carry."
    for f in docker-compose.yml docker-compose.phone.yml; do
        [ -f "$COMPOSE_DIR/$f" ] || fail "--compose-dir $COMPOSE_DIR has no $f."
    done
elif [[ "$TO" == *-rc* ]]; then
    fail "a release candidate is not published as a release: pass its compose files with --compose-dir."
fi

# --- 1. Preflight ------------------------------------------------------------
command -v curl >/dev/null 2>&1 || fail "curl is required: install it first (apt-get install curl)."
command -v docker >/dev/null 2>&1 || fail "Docker is not installed (the docker command is missing)."
docker compose version >/dev/null 2>&1 \
    || fail "the Docker Compose plugin is missing (docker compose version failed)."
docker info >/dev/null 2>&1 \
    || fail "cannot talk to the Docker daemon. Is it running, and is your user in the 'docker' group?"

if [ ! -f docker-compose.yml ] || [ ! -f .env ]; then
    fail "no OtoDock install here: run this from the install folder, the one holding
  .env and docker-compose.yml (the folder install.sh was run in)."
fi
if [ -f docker-compose.build.yml ] || [ -d .git ]; then
    fail "this folder is a source checkout: upgrade it with git pull and
  scripts/compose.sh up -d --build ($DOCS)."
fi
if [ ! -r .env ] || [ ! -w .env ]; then
    fail "cannot read and write .env as $(id -un): run this as the account that runs docker compose here."
fi

# A shell variable wins over .env for docker compose: the upgrade must run on
# what .env says, which is also what every later docker compose command reads.
for _v in OTODOCK_VERSION COMPOSE_FILE COLLABORA_SSL_TERMINATION; do
    if [ -n "${!_v+x}" ]; then
        warn "your shell sets $_v, which overrides .env for docker compose. This run
  ignores it; unset it in your shell too, or docker compose keeps using it."
        unset "$_v"
    fi
done

# --- .env helpers ------------------------------------------------------------
# The value of the last active KEY= line of an env file (quotes and a trailing
# comment dropped); fails when there is none.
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

# The KEY names an env file defines, commented out or not, one per line, sorted.
env_keys() { # env_keys <file>
    awk '{ line = $0; sub(/^[ \t]*#?[ \t]*/, "", line); sub(/^export[ \t]+/, "", line)
           if (match(line, /^[A-Z][A-Z0-9_]*[ \t]*=/)) { k = substr(line, 1, RLENGTH - 1); sub(/[ \t]+$/, "", k); print k } }' "$1" \
        | LC_ALL=C sort -u
}

# Whether the Docker Engine API version <v> is at least <major>.<minor>.
api_at_least() { # api_at_least <v> <major> <minor>
    awk -v v="$1" -v M="$2" -v m="$3" 'BEGIN { n = split(v, a, "."); if (n < 2) exit 1
        exit !((a[1] + 0 > M) || (a[1] + 0 == M && a[2] + 0 >= m)) }'
}

# Runs <command> holding flock(2) on .env, waited for up to 60 seconds: the lock a writer of the file
# is to take (the server's writer takes it from the release that writes the key into .env). A host
# with no flock, or whose flock cannot lock the file, runs it without the lock.
env_locked() { # env_locked <command>...
    local rc=0
    {
        flock -w 60 -E 40 9 2>/dev/null || rc=$?
        if [ "$rc" -eq 40 ]; then
            warn "another program kept .env locked for 60 seconds, so this script did not change it."
            return 1
        fi
        "$@"
    } 9<>.env
}

# The lines of .env this script owns: OTODOCK_VERSION (a commented-out line too) and active lines
# of COMPOSE_FILE and COLLABORA_SSL_TERMINATION. own_key sets OWN_KEY to the one <line> sets and
# OWN_I to its place among the keys given.
own_key() { # own_key <line> <KEY>...
    local k c re i=0
    for k in "${@:2}"; do
        c=""
        [ "$k" != OTODOCK_VERSION ] || c='(#[[:space:]]*)?'
        re="^[[:space:]]*${c}(export[[:space:]]+)?${k}[[:space:]]*="
        if [[ "$1" =~ $re ]]; then
            OWN_KEY="$k"
            OWN_I="$i"
            return 0
        fi
        i=$((i + 1))
    done
    return 1
}

# Sets the script's own lines on .env as it is at that moment, read and written back in place (the
# running proxy has .env bind-mounted, and its owner and mode stay) under env_locked. Every other
# line stays as it is, byte for byte.
#   set_own_lines <KEY> <value>...        every line of KEY becomes KEY=<value>; with none, one is
#                                         appended (none for COLLABORA_SSL_TERMINATION=false, what an
#                                         absent line means)
#   set_own_lines --from <copy> <KEY>...  the lines of KEY become the copy's lines of KEY, one for
#                                         one in their places, the rest appended; none when the copy
#                                         has none
set_own_lines() {
    local from=""
    if [ "$1" = --from ]; then from="$2"; shift 2; fi
    env_locked write_own_lines "$from" "$@"
}
write_own_lines() {
    local from="$1" line nl k i j add out="" keys=() vals=() ats=() seens=() ck=() cl=()
    shift
    if [ -n "$from" ]; then
        keys=("$@")
        while IFS= read -r line || [ -n "$line" ]; do
            if own_key "$line" ${keys[@]+"${keys[@]}"}; then ck+=("$OWN_KEY"); cl+=("$line"); fi
        done < "$from"
    else
        while [ $# -gt 1 ]; do keys+=("$1"); vals+=("$2"); shift 2; done
    fi
    for ((i = 0; i < ${#keys[@]}; i++)); do ats[i]=0; seens[i]=""; done
    while :; do
        nl=$'\n'
        IFS= read -r line || { [ -n "$line" ] || break; nl=""; }
        if ! own_key "$line" ${keys[@]+"${keys[@]}"}; then
            out+="$line$nl"
        elif [ -z "$from" ]; then
            out+="$OWN_KEY=${vals[OWN_I]}$nl"
            seens[OWN_I]=1
        else
            k="$OWN_KEY"
            i="$OWN_I"
            for ((j = ats[i]; j < ${#cl[@]}; j++)); do
                if [ "${ck[j]}" = "$k" ]; then out+="${cl[j]}$nl"; break; fi
            done
            ats[i]=$((j + 1))
        fi
        [ -n "$nl" ] || break
    done < .env
    for ((i = 0; i < ${#keys[@]}; i++)); do
        k="${keys[i]}"
        add=""
        if [ -n "$from" ]; then
            for ((j = ats[i]; j < ${#cl[@]}; j++)); do
                if [ "${ck[j]}" = "$k" ]; then add+="${cl[j]}"$'\n'; fi
            done
        elif [ -z "${seens[i]}" ] && [ "$k=${vals[i]}" != COLLABORA_SSL_TERMINATION=false ]; then
            add="$k=${vals[i]}"$'\n'
        fi
        [ -n "$add" ] || continue
        if [ -n "$out" ] && [ "${out: -1}" != $'\n' ]; then out+=$'\n'; fi
        out+="$add"
    done
    printf '%s' "$out" | cmp -s - .env || printf '%s' "$out" > .env
}

# The platform's own container for a compose service of the project (the compose file names it
# otodock), found by its compose labels, never by a part of a name: a community MCP container's name
# is free text. -a includes a stopped one. More than one match is refused, never guessed.
platform_container() { # platform_container <compose service> [-a]
    local ids
    ids="$(docker ps ${2:+"$2"} --filter "label=com.docker.compose.project=$PROJECT" \
        --filter "label=com.docker.compose.service=$1" --format '{{.ID}}')"
    if [ "$(printf '%s\n' "$ids" | grep -c .)" -gt 1 ]; then
        warn "more than one container is the platform's $1 ($(printf '%s' "$ids" | tr '\n' ' ')); refusing to guess, remove the extra one"
        return 1
    fi
    printf '%s' "$ids"
}

# `docker compose` with a stand-in POSTGRES_PASSWORD when neither .env nor the shell sets one: the
# compose files refuse to parse without it, and this is a check of the files, not of the password.
compose_check() {
    if [ -z "${POSTGRES_PASSWORD:-}" ] && [ -z "$(env_value POSTGRES_PASSWORD .env || true)" ]; then
        POSTGRES_PASSWORD=upgrade-check docker compose "$@"
    else
        docker compose "$@"
    fi
}

# The compose project: OTODOCK_COMPOSE_PROJECT, else the name compose resolves for this folder (the
# file's, an override's, COMPOSE_PROJECT_NAME), else, when compose refuses the folder's files, the one
# project of the containers started from it (as the shell or the disk names it). Never a guess, and
# never a project with no OtoDock database while another has one: a stack under another name opens
# the same named volumes beside the one that runs. Exported: every compose call names the same one.
projects_with() { docker ps -a --filter "label=$1" --format '{{.Label "com.docker.compose.project"}}' | sort -u; }
_held="$(projects_with com.docker.compose.service=otodock-postgres)"
_dbs="${_held:+ These projects have an otodock-postgres service: $(paste -sd' ' - <<<"$_held").}"
if [ -n "${OTODOCK_COMPOSE_PROJECT:-}" ]; then
    PROJECT="$OTODOCK_COMPOSE_PROJECT"
else
    PROJECT="$(compose_check config 2>/dev/null | sed -n "1{/^name:/{s/^name: *//;s/^[\"']//;s/[\"']\$//;p;};}" || true)"
    [ -n "$PROJECT" ] || PROJECT="$(for _d in "$PWD" "$(pwd -P)"; do projects_with "com.docker.compose.project.working_dir=$_d"; done | sort -u | sed -n '1{$p;}')"
    [ -n "$PROJECT" ] || fail "docker compose does not accept this folder's files, and the containers started from
  this folder name no single project.$_dbs Run again with OTODOCK_COMPOSE_PROJECT=<the project of this install>."
fi
[ -z "$_held" ] || grep -qxF -- "$PROJECT" <<<"$_held" || fail "no container of the project $PROJECT is OtoDock's database.$_dbs
  Run again with OTODOCK_COMPOSE_PROJECT=<the project of this install>. If none is, start this install's stack first."
export COMPOSE_PROJECT_NAME="$PROJECT"

# Does this host hold the IPv4 address $1? Wildcard and loopback always bind; no readable `ip`: yes.
host_holds_ipv4() { # host_holds_ipv4 <address>
    local addrs
    case "$1" in 0.0.0.0|127.*) return 0 ;; esac
    command -v ip >/dev/null 2>&1 || return 0
    addrs="$(ip -o -4 addr show 2>/dev/null)" || return 0
    grep -qxF -- "$1" <<< "$(awk '{ sub(/\/.*/, "", $4); print $4 }' <<< "$addrs")"
}

# Is A an older release than B? The one version rule the server and
# restore.sh apply: X.Y.Z-rcN is older than X.Y.Z, X.Y.Z-dev older than every rc.
version_key() { # version_key <version>: "major minor patch pre n"
    local v="${1#v}" nums pre=0 n=0
    nums="${v%%-*}"
    case "$v" in
        *-dev) pre=-2 ;;
        *-rc*) pre=-1; n="${v##*-rc}" ;;
    esac
    printf '%s %s %s\n' "${nums//./ }" "$pre" "$n"
}
version_lt() { # version_lt <A> <B>
    local a b i
    read -r -a a <<< "$(version_key "$1")"
    read -r -a b <<< "$(version_key "$2")"
    for i in 0 1 2 3 4; do
        [ "${a[i]:-0}" -lt "${b[i]:-0}" ] && return 0
        [ "${a[i]:-0}" -gt "${b[i]:-0}" ] && return 1
    done
    return 1
}

# --- the wait for open work ---------------------------------------------------
# The running server waits for its open work, then holds what is new until it stops (admin_cli.py
# drain). The bound: the shell's OTODOCK_DRAIN_BOUND_S, else .env's, else 600 seconds.
ADMIN_CLI=(/opt/otodock/proxy/venv/bin/python /opt/otodock/proxy/admin_cli.py)
DRAINED=false
DRAIN_BOUND="${OTODOCK_DRAIN_BOUND_S:-$(env_value OTODOCK_DRAIN_BOUND_S .env || true)}"
if [[ "$DRAIN_BOUND" =~ ^[0-9]+$ ]]; then DRAIN_BOUND=$((10#$DRAIN_BOUND)); else DRAIN_BOUND=600; fi

span() { # span <seconds>: "10 minutes", "90 seconds"
    local n="$1" unit=second
    if [ "$n" -ge 60 ] && [ $((n % 60)) -eq 0 ]; then n=$((n / 60)); unit=minute; fi
    [ "$n" -eq 1 ] || unit="${unit}s"
    printf '%s %s' "$n" "$unit"
}

# The server waits for the open work of every service of ROLL and holds what is new, its lines
# printed as this script's own. Never fatal: a server that does not answer is cut.
drain_before_swap() {
    local cid line
    cid="$(platform_container otodock-proxy || true)"
    if [ -n "$cid" ]; then
        say "waiting for open work, up to $(span "$DRAIN_BOUND"), before the swap"
        DRAINED=true
        if ! docker exec "$cid" ${ADMIN_CLI[@]+"${ADMIN_CLI[@]}"} drain --bound "$DRAIN_BOUND" 2>&1 \
                | while IFS= read -r line; do say "$line"; done; then
            case "${PIPESTATUS[0]}" in
                3) warn "No server is running, so no work is open. The update goes on." ;;
                *) warn "The running server did not say it had finished, so the update does not wait. Open work is cut and continues after the update." ;;
            esac
        fi
    fi
    # Its log leaves with its container: the last lines stay with this run's files.
    [ -z "$cid" ] || docker logs --tail 1000 "$cid" >"$SNAP/otodock-proxy.log" 2>&1 || true
}

# The server lets a hold lapse when nobody asks for it again within 15 minutes, and a dump can outlast
# that: while it runs, the drain is asked again every HOLD_RENEW_S seconds, until stop_renewing.
# A TERM ends the loop and its step at once: the pause and the ask each run behind `wait`, and the
# trap ends the one that runs. Neither holds a file of the script's (the loop's output goes nowhere),
# so a step left behind by a TERM between two steps only runs out its own time. A killed script runs no
# trap: the loop ends at its next step, and the server's own lapse then ends the hold.
# OTODOCK_UPGRADE_TEST_HOLD_RENEW_S is the tests' stand-in for the five minutes.
HOLD_RENEW_S="${OTODOCK_UPGRADE_TEST_HOLD_RENEW_S:-300}"
HOLD_PID=""
# The system's own sleep by its path: a timer that waits whole seconds or a fraction on Linux
# and macOS alike, and leaves the command `sleep` as the shell finds it.
SYSTEM_SLEEP=/bin/sleep
[ -x "$SYSTEM_SLEEP" ] || SYSTEM_SLEEP="sleep"
renew_hold() { # renew_hold <server container>
    local step=""
    trap 'kill $step 2>/dev/null; exit 0' TERM
    while :; do
        "$SYSTEM_SLEEP" "$HOLD_RENEW_S" & step=$!
        wait "$step" || true
        kill -0 "$$" 2>/dev/null || exit 0
        docker exec "$1" ${ADMIN_CLI[@]+"${ADMIN_CLI[@]}"} drain --bound "$DRAIN_BOUND" --quiet & step=$!
        wait "$step" || true
    done
}
# A TERM that arrives between two steps waits for the next one to start: after a second, KILL.
stop_renewing() {
    local i
    [ -n "$HOLD_PID" ] || return 0
    kill "$HOLD_PID" 2>/dev/null || true
    for i in 1 2 3 4 5 6 7 8 9 10; do
        kill -0 "$HOLD_PID" 2>/dev/null || break
        "$SYSTEM_SLEEP" 0.1
    done
    kill -KILL "$HOLD_PID" 2>/dev/null || true
    wait "$HOLD_PID" 2>/dev/null || true
    HOLD_PID=""
}

# Calls the drain off when the old server goes on running. Quiet, never fatal.
undo_drain() {
    local cid
    stop_renewing
    $DRAINED || return 0
    cid="$(platform_container otodock-proxy 2>/dev/null || true)"
    [ -z "$cid" ] || docker exec "$cid" ${ADMIN_CLI[@]+"${ADMIN_CLI[@]}"} resume >/dev/null 2>&1 || true
}

# The rest of ROLL, never fatal: until it signs in, chats, tasks and calls are refused.
wait_for_compute() {
    local cid line svc
    cid="$(platform_container otodock-proxy || true)"
    for svc in "${ROLL[@]:1}"; do
        [ -n "$cid" ] && [ -n "$(platform_container "$svc" || true)" ] || continue
        say "waiting for the compute machine to sign in"
        docker exec "$cid" ${ADMIN_CLI[@]+"${ADMIN_CLI[@]}"} compute --wait "${OTODOCK_UPGRADE_WAIT_S:-300}" 2>&1 \
            | while IFS= read -r line; do say "$line"; done \
            || warn "It may still be preparing its tools. To see why, run docker compose logs $svc in $PWD."
    done
}

# --- cleanup and restore on exit ----------------------------------------------
# STAGE: check (nothing changed yet) -> armed (config copied and verified, a failure puts it back)
# -> up (docker compose up started: the database may be migrated, so nothing is put back) ->
# finished. An up that fails before the new server started goes up -> rollback (the old files back,
# the old release starting) -> rolledback.
STAGE=check
TMP=""
SNAP=""
DUMP=""
CONFIG_FILES=(.env docker-compose.yml docker-compose.phone.yml docker-compose.override.yml)
# The lines of .env this run set: the ones restore_config sets back.
OWN_SET=()

# Replace a compose file atomically, keeping the mode of the one it replaces.
put_file() { # put_file <source> <dest>
    if [ -f "$2" ]; then
        cp -p "$2" "$2.upgrade-tmp"
    else
        ( umask 022; : > "$2.upgrade-tmp" )
    fi
    cat "$1" > "$2.upgrade-tmp"
    mv -f "$2.upgrade-tmp" "$2"
}

# The compose files back from the copy (CONFIG_FILES after .env), and the lines of .env this run set
# back to the copy's lines. Every other line of .env stays as it is now: the server may have written
# it since the copy.
restore_config() {
    local f bad=()
    for f in "${CONFIG_FILES[@]:1}"; do
        if [ -f "$SNAP/$f" ]; then
            cmp -s "$SNAP/$f" "$f" || put_file "$SNAP/$f" "$f" || bad+=("$f")
        else
            rm -f "$f" || bad+=("$f")   # this run created it
        fi
    done
    if [ "${#bad[@]}" -gt 0 ]; then
        warn "could not put back ${bad[*]+${bad[*]}}: copy them from $SNAP by hand."
    fi
    if [ "${#OWN_SET[@]}" -gt 0 ] && ! set_own_lines --from "$SNAP/.env" ${OWN_SET[@]+"${OWN_SET[@]}"}; then
        warn "could not set back ${OWN_SET[*]+${OWN_SET[*]}} in .env: set each as $SNAP/.env has it, and leave
  the other lines of .env as they are."
        bad+=(.env)
    fi
    [ "${#bad[@]}" -eq 0 ]
}

# .env as the new release left it, beside the copy taken before (mode 0600), read under env_locked:
# never a half-written file.
keep_env_after() {
    local kept="$SNAP/.env.after-update"
    [ -n "$SNAP" ] && [ -d "$SNAP" ] || return 1
    if ! { env_locked cp .env "$kept.part" && chmod 600 "$kept.part" && mv -f "$kept.part" "$kept"; }; then
        rm -f "$kept.part"
        return 1
    fi
    KEPT_LINE="The settings file as $TARGET left it is kept as $kept."
}
KEPT_LINE=""

# Docker's StartedAt for a container that never started.
NEVER_STARTED=0001-01-01T00:00:00Z
# Every container of the project right before docker compose up, one "<id> <StartedAt>" line each.
BEFORE_UP=""
# FROM came from the database's own record, newer than .env's release.
FROM_RAISED=false

# "<id> <StartedAt>" of every container of the project, -a; fails when one cannot be read.
project_starts() {
    local ids id started
    ids="$(docker ps -a --filter "label=com.docker.compose.project=$PROJECT" --format '{{.ID}}')" || return 1
    while read -r id; do
        [ -n "$id" ] || continue
        started="$(docker inspect -f '{{.State.StartedAt}}' "$id" 2>/dev/null)" || return 1
        printf '%s %s\n' "$id" "$started"
    done <<< "$ids"
}

# After a failed docker compose up: did anything of the project run during it? A container that
# started anew may have changed the database (the server migrates it, otodock-db-init converges its
# roles before the server starts). A container that cannot be read counts as one that ran, so
# nothing is undone on a guess.
ran_since_up() {
    local now line
    now="$(project_starts)" || return 0
    while read -r line; do
        [ -n "$line" ] || continue
        [ "${line#* }" = "$NEVER_STARTED" ] && continue
        grep -qxF -- "$line" <<< "$BEFORE_UP" && continue
        return 0
    done <<< "$now"
    return 1
}

# What a failed docker compose up leaves behind: the containers it created that never ran, removed
# (they hold nothing), and the old ones it renamed <12 hex>_<name> on the way, their names given
# back when free. The old release's up trips over both otherwise: Compose 2.26 removes the old
# container, then stops on the name.
clear_failed_up() {
    local rows id name state names renamed
    rows="$(docker ps -a --filter "label=com.docker.compose.project=$PROJECT" --format '{{.ID}} {{.Names}}')" || return 1
    while read -r id name; do
        [ -n "$id" ] || continue
        state="$(docker inspect -f '{{.State.Status}} {{.State.StartedAt}}' "$id" 2>/dev/null)" || continue
        if [ "$state" = "created $NEVER_STARTED" ]; then
            say "removing $name, which the failed start created and never ran"
            docker rm "$id" >/dev/null || return 1
        fi
    done <<< "$rows"
    rows="$(docker ps -a --filter "label=com.docker.compose.project=$PROJECT" --format '{{.ID}} {{.Names}}')" || return 1
    names="$(docker ps -a --format '{{.Names}}')" || return 1
    renamed='^[0-9a-f]{12}_(.+)$'
    while read -r id name; do
        [[ "$name" =~ $renamed ]] || continue
        grep -qxF "${BASH_REMATCH[1]}" <<< "$names" && continue
        say "renaming $name back to ${BASH_REMATCH[1]}"
        docker rename "$id" "${BASH_REMATCH[1]}" || return 1
    done <<< "$rows"
}

# Waits for the server's healthcheck: 0 once healthy, 1 with the reason said
# when it stops running or the wait runs out (WAIT_HINT opens the advice).
WAIT_HINT=""
wait_for_server() {
    local limit="${OTODOCK_UPGRADE_WAIT_S:-300}" waited=0 proxy status state
    while :; do
        proxy="$(platform_container otodock-proxy -a || true)"
        status=""
        state=""
        if [ -n "$proxy" ]; then
            status="$(docker inspect -f '{{.State.Status}}' "$proxy" 2>/dev/null || true)"
            state="$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' "$proxy" 2>/dev/null || true)"
        fi
        [ "$state" = healthy ] && return 0
        if [ -n "$proxy" ] && [ "$status" != running ]; then
            warn "otodock-proxy is not running (state: ${status:-unknown}): its log has the cause
  (docker compose logs otodock-proxy)."
            return 1
        fi
        if [ "$waited" -ge "$limit" ]; then
            warn "otodock-proxy did not report healthy within ${limit}s (state: ${state:-not running}).
  ${WAIT_HINT}docker compose ps shows when it turns healthy (OTODOCK_UPGRADE_WAIT_S
  raises this wait)."
            return 1
        fi
        sleep 5
        waited=$((waited + 5))
    done
}

# Every container of the project once the server is healthy, up to OTODOCK_UPGRADE_WAIT_S. One whose
# restart policy is no is not judged: a one-shot the server waits for stopped the start already
# when it failed, and the render browser starts on demand. Up is running, and healthy when it has a
# healthcheck. Still starting when the wait ends: a warning. Restarting, unhealthy or stopped: each
# service named with its log command, and 1.
wait_for_services() {
    local limit="${OTODOCK_UPGRADE_WAIT_S:-300}" waited=0 id policy status health svc failed starting restarting
    local settling was_restarting=""
    say "waiting for every service of the stack to start"
    while :; do
        failed="" starting="" restarting="" settling=""
        while read -r id; do
            [ -n "$id" ] || continue
            read -r policy status health svc <<< "$(docker inspect -f '{{.HostConfig.RestartPolicy.Name}} {{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}} {{index .Config.Labels "com.docker.compose.service"}}' "$id" 2>/dev/null || true)"
            [ "${policy:-no}" != no ] || continue
            if [ "$status" = restarting ]; then
                restarting+=" ${svc:-$id}"
            elif [ "$status" != running ] || [ "$health" = unhealthy ]; then
                failed+=" ${svc:-$id}"
            elif [ "$health" = starting ]; then
                starting+=" ${svc:-$id}"
            elif [[ "$was_restarting " == *" ${svc:-$id} "* ]]; then
                settling+=" ${svc:-$id}"
            fi
        done <<< "$(docker ps -a --filter "label=com.docker.compose.project=$PROJECT" --format '{{.ID}}' || true)"
        # A service may restart once while it starts: one seen restarting counts once two looks in a
        # row find it running, and fails when the wait ends before that.
        [ "$waited" -lt "$limit" ] || failed+="$restarting$settling"
        failed="$(tr ' ' '\n' <<< "$failed" | sed '/^$/d' | sort -u | paste -sd' ' -)"
        if [ -n "$failed" ]; then
            warn "The update started $TARGET, but these services are not running: ${failed// /, }. To see
  why, run: docker compose logs $failed. Fix the cause and run the update again."
            return 1
        fi
        if { [ -z "$starting" ] && [ -z "$restarting" ] && [ -z "$settling" ]; } || [ "$waited" -ge "$limit" ]; then
            break
        fi
        was_restarting="$restarting"
        sleep 5
        waited=$((waited + 5))
    done
    for svc in $(tr ' ' '\n' <<< "$starting" | sort -u); do
        if [ "$svc" = otodock-compute ]; then
            warn "$svc is still starting. Chats and tasks wait until it is ready. To watch it, run: docker compose ps"
        else
            warn "$svc is still starting. To watch it, run: docker compose ps"
        fi
    done
}

# docker compose up -d, waiting out a server that outlasts Compose's own wait (see the up below):
# 0 once the server is healthy and every service is up.
start_and_wait() { # start_and_wait [<run after a failed up>]
    local again=false proxy status
    if ! docker compose up -d --remove-orphans; then
        [ -z "${1:-}" ] || "$1"
        proxy="$(platform_container otodock-proxy -a || true)"
        status=""
        [ -n "$proxy" ] && status="$(docker inspect -f '{{.State.Status}}' "$proxy" 2>/dev/null || true)"
        if [ "$status" != running ]; then
            warn "docker compose up failed (the message above)."
            return 1
        fi
        warn "docker compose up stopped waiting for otodock-proxy, which is still starting: waiting for it here"
        again=true
    fi
    say "waiting for the server to report healthy"
    wait_for_server || return 1
    if $again; then
        say "starting the services that waited on the server (docker compose up -d --remove-orphans)"
        docker compose up -d --remove-orphans || { warn "docker compose up failed (the message above)."; return 1; }
    fi
}

# Not when FROM came from the database: the copied files run an older
# release than the one that last migrated it.
roll_back_unless_ran() {
    $FROM_RAISED && return 0
    ran_since_up || roll_back
}

# A docker compose up that failed before anything of the new release ran
# changed no data: the old files go back and the old release starts again.
roll_back() {
    STAGE=rollback
    WAIT_HINT=""
    warn "the upgrade to $TARGET failed before the new server started (the error is above):
  putting $FROM back"
    restore_config || exit 1
    clear_failed_up || { warn "could not clear what the failed start left (docker ps -a shows it)."; exit 1; }
    compose_check config -q >/dev/null || exit 1 # an up of files compose refuses starts nothing
    say "starting $FROM again (docker compose up -d --remove-orphans)"
    start_and_wait || exit 1
    STAGE=rolledback
    undo_drain
    warn "this install is back on $FROM, with the files from $SNAP in place.
  Nothing was migrated. Fix the cause (the error above), then re-run
      bash upgrade.sh --to $TARGET"
    exit 1
}

# The way back once the new release ran: the compose files and the version line from <folder>,
# .env kept as it is (the new release may have written to it), the database through restore.sh
# from <folder>, or from the person's own backup when the run took no copy ("own").
way_back() { # way_back <release> <folder> [own]
    local release="$1" folder="$2" files=docker-compose.yml step4 since="the update started"
    [ ! -f "$folder/docker-compose.phone.yml" ] || files="docker-compose.yml and docker-compose.phone.yml"
    if [ "${3:-}" = own ]; then
        step4="4. Restore your own backup of the database, taken before the update, with restore.sh."
        since="your backup was taken"
    elif [ -f restore.sh ]; then
        step4="4. Run: bash restore.sh $folder"
    else
        step4="4. Download the restore script, then run it:
       curl -fsSLO $RAW/v$TARGET/scripts/restore.sh
       bash restore.sh $folder"
    fi
    warn "To go back to $release:
  1. Copy $files from $folder into this folder.
  2. In .env, set OTODOCK_VERSION=$release. Leave the rest of .env as it is. Do not copy the old .env back.
  3. Run: docker compose stop otodock-proxy otodock-compute file-tools
  $step4
  5. Run: docker compose up -d
  Going back puts the database back as it was when $since. What people did in OtoDock
  since then is lost. Files that agents wrote since then stay. An engine or account that signed in
  again since may ask to sign in again."
}

on_exit() {
    local rc=$? f
    set +e
    stop_renewing
    for f in ${CONFIG_FILES[@]+"${CONFIG_FILES[@]}"}; do rm -f "$f.upgrade-tmp"; done
    [ -n "$DUMP" ] && rm -f "$DUMP.part"
    [ -n "$TMP" ] && rm -rf "$TMP"
    [ "$rc" -eq 0 ] && exit 0
    case "$STAGE" in
        check)
            [ -n "$SNAP" ] && rmdir "$SNAP" 2>/dev/null
            warn "Nothing was changed: the running stack was not touched." ;;
        armed)
            undo_drain
            if restore_config; then
                warn "stopped before docker compose up: the compose files and the lines this script
  set in .env are back as they were (copies in $SNAP). The running stack was not
  touched and nothing was migrated."
            fi ;;
        up)
            undo_drain
            keep_env_after
            warn "the upgrade failed after docker compose up started (the error is above).
  The $TARGET files stay in place: the database may already be migrated to
  $TARGET, and the $FROM compose files do not undo a migration.
  To finish the upgrade: fix the cause (docker compose ps, then
  docker compose logs <service>), then re-run
      bash upgrade.sh --to $TARGET"
            [ -z "$KEPT_LINE" ] || warn "$KEPT_LINE"
            if [ -n "$FIRST_RUN_DIR" ]; then
                warn "$FIRST_RUN_LINE"
                way_back "$FIRST_RUN_VERSION" "$FIRST_RUN_DIR"
            elif [ -n "$DUMP" ]; then
                way_back "$FROM" "$SNAP"
            else
                warn "No copy of the database was taken (--no-db-backup)."
                way_back "$FROM" "$SNAP" own
            fi ;;
        rollback)
            warn "putting $FROM back did not finish (the message above).
  Nothing ran the new release, so the database is as it was. Copy the compose
  files from $SNAP back where they differ, remove the containers that
      docker ps -a --filter label=com.docker.compose.project=$PROJECT
  shows as Created, give any <12 hex>_<name> one its name back (docker rename),
  then run docker compose up -d."
            if $DRAINED; then
                warn "An old server still running holds new work. It takes new work again by itself
  within 15 minutes, or at once with: bash otodock-admin.sh resume"
            fi ;;
    esac
    exit "$rc"
}
trap on_exit EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

# --- 2. The target release and its files -------------------------------------
FROM="$(env_value OTODOCK_VERSION .env || true)"
if [ -z "$FROM" ]; then
    FROM="$(sed -nE 's/.*otodock-proxy:\$\{OTODOCK_VERSION:-([^}]+)\}.*/\1/p' docker-compose.yml | head -n1)"
fi
[[ "$FROM" =~ $VERSION_RE ]] || FROM=""
FROM="${FROM#v}"

if [ -z "$TO" ]; then
    say "looking up the latest release"
    _url="$(curl -fsSL -o /dev/null -w '%{url_effective}' "https://github.com/${REPO}/releases/latest")" \
        || fail "could not look up the latest release: check your network, or pass --to <version>."
    TO="${_url##*/tag/}"
    [[ "$TO" =~ $VERSION_RE ]] || fail "could not read the latest release from $_url: pass --to <version>."
fi
TARGET="${TO#v}"

if [ -n "$FROM" ] && version_lt "$TARGET" "$FROM"; then
    fail "this install runs $FROM; refusing to move it back to $TARGET: database
  migrations only run forward. To go back, restore a backup taken on $TARGET."
fi

# The database records the release that last migrated it (schema_meta): a row newer than the target
# is a downgrade whatever .env says, and one newer than .env's version (a hand-edited .env, a
# restore) is the real starting point. Read-only; absent on a stopped stack.
DB_VERSION=""
_pg="$(platform_container otodock-postgres || true)"
if [ -n "$_pg" ]; then
    DB_VERSION="$(docker exec "$_pg" psql -U otodock -d otodock -tAc \
        "SELECT last_migrated_by FROM schema_meta WHERE id = 1" 2>/dev/null | head -n1 || true)"
    [[ "$DB_VERSION" =~ $VERSION_RE ]] || DB_VERSION=""
    DB_VERSION="${DB_VERSION#v}"
fi
if [ -n "$DB_VERSION" ]; then
    if version_lt "$TARGET" "$DB_VERSION"; then
        fail "the database was last migrated by OtoDock $DB_VERSION: moving the images to $TARGET
  is a downgrade, and migrations only run forward. To go back, restore a backup
  taken on $TARGET with restore.sh."
    fi
    if [ -z "$FROM" ] || version_lt "$FROM" "$DB_VERSION"; then
        say "the database says it was last migrated by $DB_VERSION (.env says ${FROM:-nothing}): upgrading from there"
        FROM="$DB_VERSION"
        FROM_RAISED=true
    fi
fi
if [ -z "$FROM" ]; then
    fail "The script could not read which release this install runs. Start OtoDock (docker compose
  up -d). Then run this again."
fi
if version_lt "${FROM%%-*}" "$OLDEST_RELEASE"; then
    fail "This install runs OtoDock $FROM. This script updates OtoDock $OLDEST_RELEASE and later.
  Update to $OLDEST_RELEASE first. Run these two lines:
      curl -fsSLO $RAW/v$OLDEST_RELEASE/scripts/upgrade.sh
      bash upgrade.sh --to $OLDEST_RELEASE
  They replace this script with the one for $OLDEST_RELEASE. When $OLDEST_RELEASE runs, download
  this script again and run it."
fi
if [ "$FROM" = "$TARGET" ]; then
    say "this install is set to $TARGET already: its compose files and .env lines
  are brought in line with $TARGET again"
else
    say "upgrading from $FROM to $TARGET"
fi
# A second run (on the target already, or past .env's release by the database): its own folder
# will hold a copy of the newer database, so the way back to the release before is the newest
# folder of an earlier run whose copy is of an older release.
BACKUP_ROOT="${OTODOCK_BACKUP_DIR:-./backups}"
FIRST_RUN_LINE=""
FIRST_RUN_DIR=""
FIRST_RUN_VERSION=""
if [ "$FROM" = "$TARGET" ] || $FROM_RAISED; then
    for _m in "$BACKUP_ROOT"/upgrade-*/manifest; do
        [ -f "$_m" ] || continue
        _v="$(sed -n 's/^otodock_version=//p' "$_m" | head -n1)"
        _d="${_m%/manifest}"
        if [[ "$_v" =~ $VERSION_RE ]] && version_lt "$_v" "$FROM"; then
            FIRST_RUN_LINE="The way back to $_v is the folder ${_d#./} of the first run."
            FIRST_RUN_DIR="$_d"
            FIRST_RUN_VERSION="$_v"
        fi
    done
    [ -z "$FIRST_RUN_LINE" ] || say "$FIRST_RUN_LINE"
fi

TMP="$(mktemp -d)"
NEW="$TMP/new"
mkdir "$NEW"

# Fetch a file atomically: a failed download never leaves a partial file.
fetch() { # fetch <url> <dest>
    curl -fsSL "$1" -o "$2.tmp" || { rm -f "$2.tmp"; return 1; }
    mv "$2.tmp" "$2"
}

if [ -n "$COMPOSE_DIR" ]; then
    say "reading the $TARGET compose files from $COMPOSE_DIR (release candidate)"
    cp "$COMPOSE_DIR/docker-compose.yml" "$COMPOSE_DIR/docker-compose.phone.yml" "$NEW/"
    for f in config.env.example CHANGELOG.md; do
        if [ -f "$COMPOSE_DIR/$f" ]; then cp "$COMPOSE_DIR/$f" "$NEW/"; fi
    done
else
    say "downloading the $TARGET compose files"
    for f in docker-compose.yml docker-compose.phone.yml; do
        fetch "$RAW/v$TARGET/$f" "$NEW/$f" \
            || fail "could not download $f of $TARGET ($RAW/v$TARGET/$f): check the version and your network."
    done
    fetch "$RAW/v$TARGET/config.env.example" "$NEW/config.env.example" 2>/dev/null || true
    fetch "$RAW/v$TARGET/CHANGELOG.md" "$NEW/CHANGELOG.md" 2>/dev/null || true
fi

# The Upgrade notes of every release this upgrade crosses (FROM < X <= BOUND; the bound's alone when
# FROM is unknown), from the target's CHANGELOG.md: the entries under a "### Upgrade notes" heading
# and those whose bold lead is "Upgrade note:". Printed before anything changes, in the dry run and
# the real run. A release candidate is built from its release's commit, so its changelog's section
# is the release's: the bound of X.Y.Z-rcN is X.Y.Z.
NOTES_BOUND="${TARGET%%-rc*}"
print_notes() {
    local notes
    if [ ! -f "$NEW/CHANGELOG.md" ]; then
        say "no CHANGELOG.md for $TARGET could be read; the release notes: https://github.com/${REPO}/releases/tag/v$NOTES_BOUND"
        return 0
    fi
    notes="$(awk -v from="${FROM:-}" -v bound="$NOTES_BOUND" '
        function key(v,   a, n, pre, num) {
            # the one version rule: X.Y.Z; -rcN older than the release; -dev older than every rc
            pre = 0; num = 0
            if (v ~ /-dev$/) { pre = -2; sub(/-dev$/, "", v) }
            else if (v ~ /-rc[0-9]+$/) { pre = -1; num = v; sub(/.*-rc/, "", num); sub(/-rc[0-9]+$/, "", v) }
            n = split(v, a, ".")
            return sprintf("%06d%06d%06d%03d%06d", a[1], a[2], a[3], pre + 10, num)
        }
        function flush() {
            if (entry != "" && (heading ~ /^[Uu]pgrade notes/ || entry ~ /^\*\*[Uu]pgrade note/)) {
                gsub(/\*\*/, "", entry); gsub(/[ \t]+/, " ", entry)
                print "  - " entry
            }
            entry = ""
        }
        /^## \[[0-9]+\.[0-9]+\.[0-9]+(-rc[0-9]+)?\]/ {
            flush(); heading = ""
            v = $0; sub(/^## \[/, "", v); sub(/\].*/, "", v)
            take = (key(v) <= key(bound)) && (from == "" ? v == bound : key(v) > key(from))
            if (take) print "" v ":"
            next
        }
        /^## / { flush(); take = 0; next }
        !take { next }
        /^### / { flush(); heading = substr($0, 5); next }
        /^- / { flush(); entry = substr($0, 3); next }
        /^[ \t]+[^ \t]/ && entry != "" { line = $0; sub(/^[ \t]+/, "", line); entry = entry " " line; next }
        { flush() }
        END { flush() }
    ' "$NEW/CHANGELOG.md")"
    local of=""
    [ "$NOTES_BOUND" = "$TARGET" ] || of=", the notes of $NOTES_BOUND"
    if grep -q '^  - ' <<< "$notes"; then
        say "upgrade notes from $FROM to $TARGET$of (the entries that change a running install):"
        printf '%s\n' "$notes" | grep -v '^$' | sed 's/^/    /' | fold -s -w 96
        echo
    else
        say "no upgrade notes for $TARGET in its CHANGELOG.md; the release notes: https://github.com/${REPO}/releases/tag/v$NOTES_BOUND"
    fi
}

# --- which compose files the upgraded stack loads -----------------------------
# Compose loads docker-compose.override.yml by itself only while COMPOSE_FILE is unset, so a set
# line lists it too. The list is built base first: docker-compose.yml, then the phone overlay when
# it is in use, then the override. Files are added by exact token (a leading ./ ignored), so a
# re-run adds nothing twice; the order of the tokens already there is kept.
has_token() { # has_token <file> <token>...
    local want="${1#./}" t
    shift
    for t in "$@"; do [ "${t#./}" = "$want" ] && return 0; done
    return 1
}

HAVE_OVERRIDE=false
[ -f docker-compose.override.yml ] && HAVE_OVERRIDE=true
CF_OLD=""
CF_HAS_LINE=false
if CF_OLD="$(env_value COMPOSE_FILE .env)"; then CF_HAS_LINE=true; fi
TOKENS=()
if $CF_HAS_LINE; then
    IFS=: read -r -a _toks <<< "$CF_OLD"
    for t in ${_toks[@]+"${_toks[@]}"}; do [ -n "$t" ] && TOKENS+=("$t"); done
    PHONE=false
    if has_token docker-compose.phone.yml ${TOKENS[@]+"${TOKENS[@]}"}; then PHONE=true; fi
    if ! has_token docker-compose.yml ${TOKENS[@]+"${TOKENS[@]}"}; then
        TOKENS=(docker-compose.yml ${TOKENS[@]+"${TOKENS[@]}"})
    fi
    if $HAVE_OVERRIDE && ! has_token docker-compose.override.yml ${TOKENS[@]+"${TOKENS[@]}"}; then
        TOKENS+=(docker-compose.override.yml)
    fi
else
    # No line: compose loads docker-compose.yml (and the override) by itself,
    # so the phone overlay is in use only when its container was started with
    # -f; the line is written then, else not at all.
    PHONE=false
    if [ -n "$(platform_container otodock-phone -a)" ]; then
        PHONE=true
        TOKENS=(docker-compose.yml docker-compose.phone.yml)
        $HAVE_OVERRIDE && TOKENS+=(docker-compose.override.yml)
    fi
fi
CF_NEW=""
if [ "${#TOKENS[@]}" -gt 0 ]; then
    CF_NEW="$(IFS=:; printf '%s' "${TOKENS[*]+${TOKENS[*]}}")"
fi
CF_WRITE=false
if [ -n "$CF_NEW" ] && { ! $CF_HAS_LINE || [ "$CF_NEW" != "$CF_OLD" ]; }; then
    CF_WRITE=true
fi

# The -f list of the upgraded stack, the new files standing in for the old.
EFFECTIVE=()
if [ "${#TOKENS[@]}" -gt 0 ]; then
    EFFECTIVE=(${TOKENS[@]+"${TOKENS[@]}"})
else
    EFFECTIVE=(docker-compose.yml)
    $HAVE_OVERRIDE && EFFECTIVE+=(docker-compose.override.yml)
fi
CHECK_ARGS=(--project-directory . --env-file ./.env)
for t in ${EFFECTIVE[@]+"${EFFECTIVE[@]}"}; do
    case "${t#./}" in
        docker-compose.yml|docker-compose.phone.yml) CHECK_ARGS+=(-f "$NEW/${t#./}") ;;
        *) CHECK_ARGS+=(-f "$t") ;;
    esac
done

say "checking the $TARGET compose files against this install's .env"
if ! compose_check ${CHECK_ARGS[@]+"${CHECK_ARGS[@]}"} config -q; then
    fail "the $TARGET compose files do not accept this install's .env (the message
  above). A host name in OTO_AUDIOSOCKET_PUBLIC_HOST is refused by the phone
  overlay: set OTO_PHONE_BIND=<this host's LAN IP> in .env. Fix .env, then re-run.
  An older Docker Compose refuses the volume subpath of Collabora's key (an
  'additional property subpath' message): OtoDock needs Docker Compose 2.26 or
  later. Update Docker, then re-run."
fi
# Collabora's proof key is mounted as one file of a volume (a subpath): Docker Engine 26 (API 1.45)
# and Docker Compose 2.26 or later. An older engine, or a Compose that parses the field but does not
# pass it on (2.25, moby#47687), mounts the whole volume and Collabora runs without its key, every
# document refused.
_api="$(docker version --format '{{.Server.APIVersion}}' 2>/dev/null || true)"
_cv="$(docker compose version --short 2>/dev/null || true)"
_msg=""
if ! api_at_least "$_api" 1 45; then
    _msg="this host's Docker Engine (API ${_api:-unknown}) is older than 26, and the
  $TARGET compose file needs Docker Engine 26 or later: update Docker, then re-run."
elif ! api_at_least "${_cv#v}" 2 26; then
    _msg="this host's Docker Compose (${_cv:-unknown}) is older than 2.26, which the
  $TARGET compose file needs (an older one mounts the editor's key wrong):
  update Docker, then re-run."
fi
if [ -n "$_msg" ]; then
    if $DRY_RUN; then warn "$_msg (the real run stops here)"; else fail "$_msg"; fi
fi
# Collabora's ssl.termination: the target's compose file reads it from COLLABORA_SSL_TERMINATION
# (Collabora has no shell to derive it from DASHBOARD_PUBLIC_URL at start): true for an https URL,
# else false, the file's default. This script owns the line.
SSL_TERM=""
if grep -q 'COLLABORA_SSL_TERMINATION' "$NEW/docker-compose.yml"; then
    case "$(env_value DASHBOARD_PUBLIC_URL .env 2>/dev/null || true)" in
        [Hh][Tt][Tt][Pp][Ss]://*) _want=true ;;
        *) _want=false ;;
    esac
    _have="$(env_value COLLABORA_SSL_TERMINATION .env 2>/dev/null || echo false)"
    [ "$_have" = "$_want" ] || SSL_TERM="$_want"
fi
if ! $PHONE; then
    if ! compose_check --project-directory . --env-file ./.env -f "$NEW/docker-compose.yml" \
            -f "$NEW/docker-compose.phone.yml" config -q >/dev/null 2>&1; then
        warn "the phone overlay is not in use here, and $TARGET's would not accept this .env:
  before you turn it on, set OTO_PHONE_BIND=<this host's LAN IP> in .env."
    fi
fi
# The phone ports publish on OTO_PHONE_BIND, else on OTO_AUDIOSOCKET_PUBLIC_HOST. A literal address
# there passes the file check even when this host does not hold it, and the phone container then
# fails to start after the swap. A host name is the file check's to refuse, never judged here.
if $PHONE && [ -z "$(env_value OTO_PHONE_BIND .env || true)" ]; then
    _pub="$(env_value OTO_AUDIOSOCKET_PUBLIC_HOST .env || true)"
    _ipv4='^[0-9]{1,3}(\.[0-9]{1,3}){3}$'
    if [[ "$_pub" =~ $_ipv4 ]] && ! host_holds_ipv4 "$_pub"; then
        warn "OTO_AUDIOSOCKET_PUBLIC_HOST=$_pub is not an address of this host, and the
  phone ports publish on it while OTO_PHONE_BIND is unset: the phone container
  would not start after the upgrade. Set OTO_PHONE_BIND=<this host's LAN IP> in .env."
    fi
fi

# Every yes/no key takes 1/true/yes/on and 0/false/no/off, and another word stops the server at
# start: such a value stops the update before anything changes (the dry run warns), since the
# upgraded proxy would exit in a loop.
# tests/config/test_config_keys.py keeps YESNO_KEYS equal to the _cfg_bool keys of config.py and its config_*.py pieces.
YESNO_KEYS="OIDC_ENABLED OTODOCK_AIR_GAPPED OTODOCK_CLOUD DASHBOARD_ENABLED AUTH_PROVIDER_BYPASS
  OIDC_CONFIRM_FRESH_LOGIN OIDC_CONFIRM_REQUIRE_AUTH_TIME MCP_AUTO_INSTALL_SYSTEM_DEPS
  OTODOCK_MCP_BUILD_LOCAL OTODOCK_RELEASE_CHECK OTODOCK_ALLOW_NEWER_DATABASE COOKIE_SECURE
  OTODOCK_LOCAL_PBX_ENABLED RUNNING_IN_DOCKER WOPI_ACCEPT_UNSIGNED"
_bad_yesno=""
for _k in $YESNO_KEYS; do
    _v="$(env_value "$_k" .env 2>/dev/null | tr '[:upper:]' '[:lower:]' | sed 's/^[[:space:]]*//;s/[[:space:]]*$//' || true)"
    case "$_v" in
        ""|1|true|yes|on|0|false|no|off) ;;
        auto) case "$_k" in COOKIE_SECURE|RUNNING_IN_DOCKER|OTODOCK_LOCAL_PBX_ENABLED) ;; *) _bad_yesno="$_bad_yesno $_k=$_v" ;; esac ;;
        *) _bad_yesno="$_bad_yesno $_k=$_v" ;;
    esac
done
if [ -n "$_bad_yesno" ]; then
    _msg="these .env values are not yes/no words (true/false, 1/0, yes/no, on/off):$_bad_yesno.
  OtoDock refuses to start on them: set each to true or false, then run the upgrade again."
    if $DRY_RUN; then warn "$_msg (the real run stops here)"; else fail "$_msg"; fi
fi

# The hosted switch (OTODOCK_CLOUD) belongs to installs OtoDock runs, which also hold the key its licence
# push arrives with (OTODOCK_LICENSE_PUSH_TOKEN). From 2.1 on a server with the switch refuses sign-ins over
# plain HTTP, so an install that set it by mistake stops here, before anything changes.
_cloud="$(env_value OTODOCK_CLOUD .env 2>/dev/null | tr '[:upper:]' '[:lower:]' | tr -d '[:space:]' || true)"
case "$_cloud" in 1|true|yes|on)
    if ! version_lt "${TARGET%%-*}" 2.1.0 \
        && [ -z "$(env_value OTODOCK_LICENSE_PUSH_TOKEN .env 2>/dev/null | tr -d '[:space:]' || true)" ]; then
        _msg="This install's settings turn on OtoDock cloud's hosted mode (OTODOCK_CLOUD in .env). That switch is
  only for installs OtoDock runs: after this upgrade nobody could sign in over plain HTTP. Remove the line
  OTODOCK_CLOUD from .env and run the upgrade again."
        if $DRY_RUN; then warn "$_msg (the real run stops here)"; else fail "$_msg"; fi
    fi ;;
esac

# The free disk where Docker keeps its images, before the pull: OTODOCK_MIN_FREE_GB GB (13, the
# install's floor; 0 skips the check), judged on a local daemon only (a unix socket, not Docker
# Desktop), and not when every image of the target is on this host already.
free_disk_check() {
    local floor_gb="${OTODOCK_MIN_FREE_GB:-13}" endpoint root free_k images img msg
    if ! [[ "$floor_gb" =~ ^[0-9]+$ ]]; then
        say "OTODOCK_MIN_FREE_GB='$floor_gb' is not a whole number of GB: using 13."
        floor_gb=13
    fi
    [ "$floor_gb" -gt 0 ] || return 0
    [ "$(uname -s 2>/dev/null || true)" = Linux ] || return 0
    endpoint="$(docker context inspect --format '{{.Endpoints.docker.Host}}' 2>/dev/null || true)"
    case "$endpoint" in unix://*) ;; *) return 0 ;; esac
    case "$(docker info -f '{{.OperatingSystem}}' 2>/dev/null || true)" in *"Docker Desktop"*) return 0 ;; esac
    root="$(docker info -f '{{.DockerRootDir}}' 2>/dev/null || true)"
    [ -n "$root" ] || return 0
    free_k="$(df -Pk "$root" 2>/dev/null | awk 'NR == 2 { print $4 }' || true)"
    [[ "$free_k" =~ ^[0-9]+$ ]] && [ "$free_k" -lt $((floor_gb * 1024 * 1024)) ] || return 0
    images="$(compose_check ${CHECK_ARGS[@]+"${CHECK_ARGS[@]}"} config --images 2>/dev/null || true)"
    if [ -n "$images" ]; then
        while IFS= read -r img; do
            [ -z "$img" ] || docker image inspect "$img" >/dev/null 2>&1 || break
        done <<< "$images"
        [ -z "$img" ] && return 0
    fi
    msg="Only $((free_k / 1024 / 1024)) GB is free where Docker keeps its images ($root). The update
  needs about $floor_gb GB. Remove images you no longer use, then run this again. docker image ls
  lists them. To skip this check, set OTODOCK_MIN_FREE_GB=0."
    if $DRY_RUN; then warn "$msg (the real run stops here)"; else fail "$msg"; fi
}
free_disk_check

# Settings the target release documents that the old one did not and that
# .env does not carry in any form. Only the names are printed; nothing is written.
NEW_KEYS=""
KEYS_NOTE=""
if [ -f "$NEW/config.env.example" ] && [ -n "$FROM" ] && [[ "$FROM" != *-rc* ]] \
        && fetch "$RAW/v$FROM/config.env.example" "$TMP/old.example" 2>/dev/null; then
    NEW_KEYS="$(LC_ALL=C comm -13 <(env_keys "$TMP/old.example") <(env_keys "$NEW/config.env.example") \
        | LC_ALL=C comm -23 - <(env_keys .env) | grep -vxE 'OTODOCK_VERSION|COMPOSE_FILE' || true)"
else
    KEYS_NOTE="review config.env.example of $TARGET for new settings: $RAW/v$TARGET/config.env.example"
fi

print_keys() {
    if [ -n "$NEW_KEYS" ]; then
        say "settings new in $TARGET that .env does not set (their defaults apply; see
  config.env.example of $TARGET, $RAW/v$TARGET/config.env.example):"
        printf '%s\n' "$NEW_KEYS" | tr '\n' ' ' | fold -s -w 72 | sed 's/^/    /'
        echo
    elif [ -n "$KEYS_NOTE" ]; then
        say "$KEYS_NOTE"
    fi
}

TS="$(date +%Y%m%d-%H%M%S)"
SNAP="$BACKUP_ROOT/upgrade-$TS"
_n=1
while [ -e "$SNAP" ]; do
    _n=$((_n + 1))
    SNAP="$BACKUP_ROOT/upgrade-$TS-$_n"
done

print_notes

# The database the dump reads, found before anything changes. A stopped one starts by its id, also
# while compose refuses the folder's files.
PG=""
if $DB_BACKUP && ! $DRY_RUN; then
    PG="$(platform_container otodock-postgres)" || exit 1
    _off="$(platform_container otodock-postgres -a || true)"
    _start="stack (docker compose up -d)"; [ -z "$_off" ] || _start="database (docker start $_off)"
    [ -n "$PG" ] || fail "no running otodock-postgres container found: start the $_start and re-run,
  or pass --no-db-backup when you have a fresh backup of your own."
fi

if $DRY_RUN; then
    say "dry run: nothing is changed. The upgrade would:"
    _copies=()
    for f in ${CONFIG_FILES[@]+"${CONFIG_FILES[@]}"}; do [ -f "$f" ] && _copies+=("$f"); done
    echo "  - copy ${_copies[*]+${_copies[*]}} to $SNAP"
    echo "  - replace docker-compose.yml and docker-compose.phone.yml with $TARGET's"
    echo "  - set OTODOCK_VERSION=$TARGET in .env"
    if $CF_WRITE; then
        echo "  - set COMPOSE_FILE=$CF_NEW in .env"
    else
        echo "  - leave COMPOSE_FILE in .env as it is"
    fi
    if [ -n "$SSL_TERM" ]; then
        echo "  - set COLLABORA_SSL_TERMINATION=$SSL_TERM in .env (the scheme of DASHBOARD_PUBLIC_URL)"
    fi
    echo "  - run docker compose pull"
    if [ -n "$(platform_container otodock-proxy || true)" ]; then
        echo "  - wait for open work, up to $(span "$DRAIN_BOUND"), before the swap"
    fi
    if $DB_BACKUP; then
        echo "  - dump the database to $SNAP/otodock-otodock-$TS.sql.gz"
        if [ -z "$(platform_container otodock-postgres || true)" ]; then
            echo "    (no otodock-postgres container runs now: start the stack first)"
        fi
    else
        echo "  - skip the database dump (--no-db-backup)"
    fi
    if [ -n "$(platform_container collabora || true)" ]; then
        echo "  - stop Collabora (its open documents save to the running server)"
    fi
    echo "  - run docker compose up -d --remove-orphans"
    print_keys
    exit 0
fi

# --- 3. The copies of .env and the compose files ------------------------------
mkdir -p "$BACKUP_ROOT"
mkdir "$SNAP"
say "copying .env and the compose files to $SNAP"
for f in ${CONFIG_FILES[@]+"${CONFIG_FILES[@]}"}; do
    if [ -f "$f" ]; then
        if [ "$f" = .env ]; then env_locked cp .env "$SNAP/.env"; else cp "$f" "$SNAP/$f"; fi
        cmp -s "$f" "$SNAP/$f" || fail "the copy of $f in $SNAP does not match it."
    fi
done
STAGE=armed

# --- 4. The new files and the .env lines --------------------------------------
say "replacing docker-compose.yml and docker-compose.phone.yml with $TARGET's"
put_file "$NEW/docker-compose.phone.yml" docker-compose.phone.yml
put_file "$NEW/docker-compose.yml" docker-compose.yml

OWN_SET=(OTODOCK_VERSION)
_own=(OTODOCK_VERSION "$TARGET")
if $CF_WRITE; then
    OWN_SET+=(COMPOSE_FILE)
    _own+=(COMPOSE_FILE "$CF_NEW")
    say "setting OTODOCK_VERSION=$TARGET and COMPOSE_FILE=$CF_NEW in .env"
else
    say "setting OTODOCK_VERSION=$TARGET in .env"
fi
if [ -n "$SSL_TERM" ]; then
    OWN_SET+=(COLLABORA_SSL_TERMINATION)
    _own+=(COLLABORA_SSL_TERMINATION "$SSL_TERM")
    say "setting COLLABORA_SSL_TERMINATION=$SSL_TERM in .env (the scheme of DASHBOARD_PUBLIC_URL)"
fi
set_own_lines ${_own[@]+"${_own[@]}"}

compose_check config -q \
    || fail "docker compose does not accept the upgraded files (the message above)."

# --- 5. Pull -----------------------------------------------------------------
if [ -n "$COMPOSE_DIR" ]; then
    say "pulling the images (a release candidate: images present only locally are kept)"
    docker compose pull --ignore-pull-failures || true
    _images="$(compose_check config --images)"
    _missing=()
    while IFS= read -r img; do
        [ -n "$img" ] || continue
        docker image inspect "$img" >/dev/null 2>&1 || _missing+=("$img")
    done <<< "$_images"
    [ "${#_missing[@]}" -eq 0 ] || fail "these images are neither on the registry nor on this host: ${_missing[*]+${_missing[*]}}"
else
    say "pulling the $TARGET images (the running stack keeps serving meanwhile)"
    docker compose pull
fi

# --- 6. The wait for open work -----------------------------------------------
drain_before_swap

# --- 7. The database, while new work waits ------------------------------------
# The copy the way back restores, taken once the running work has finished, so nothing written
# before the swap is lost on the way back. The snapshot is a restore.sh run directory (the database
# and the env and compose copies, never the trees: trees=none): its manifest, written after the
# dump, carries the release and the credential key fingerprints, so a way back through restore.sh
# gets the same checks.
if $DB_BACKUP; then
    DUMP="$SNAP/otodock-otodock-$TS.sql.gz"
    say "backing up the database to $DUMP"
    if $DRAINED; then
        renew_hold "$(platform_container otodock-proxy || true)" >/dev/null 2>&1 &
        HOLD_PID=$!
    fi
    docker exec "$PG" pg_dump -U otodock --clean --if-exists otodock | gzip > "$DUMP.part"
    mv "$DUMP.part" "$DUMP"
    stop_renewing
    _keys="$(docker exec "$PG" psql -U otodock -d otodock -tAc \
        "SELECT value FROM platform_settings WHERE key = 'credential_key_fingerprints'" 2>/dev/null | head -n1 || true)"
    {
        echo "otodock_version=$FROM"
        echo "created_at=$(date -u +%Y-%m-%dT%H:%M:%SZ)"
        echo "topology=docker"
        echo "project=$PROJECT"
        echo "database=otodock"
        echo "db=$(basename "$DUMP")"
        echo "env=1"
        echo "trees=none"
        case "$_keys" in \{*\}) echo "credential_keys=$_keys" ;; esac
        echo "errors=0"
        echo "complete=1"
    } > "$SNAP/manifest"
else
    say "skipping the database dump (--no-db-backup)"
fi

# --- 8. The swap --------------------------------------------------------------
STAGE=up
# Collabora saves its open documents as it stops: stopped here, those saves reach the server still
# running, before a new one that may refuse an older Collabora's unsigned calls starts.
if [ -n "$(platform_container collabora || true)" ]; then
    say "stopping Collabora first (its open documents save to the running server)"
    docker compose stop -t 30 collabora || warn "could not stop Collabora first: docker compose up replaces it"
fi
say "starting $TARGET (docker compose up -d --remove-orphans)"
# Compose starts the services that depend on otodock-proxy only once it is healthy and stops waiting
# once Docker calls it unhealthy, which a slow first boot can outlast: a running proxy is waited
# for, and up runs once more after it (start_and_wait). An up that fails before anything of the new
# release ran is undone first (roll_back).
BEFORE_UP="$(project_starts)" || BEFORE_UP="unreadable"
WAIT_HINT="A large database can take longer to migrate: "
start_and_wait roll_back_unless_ran || exit 1

# --- 9. Every service, and .env as the new release left it --------------------
wait_for_services || exit 1
STAGE=finished
keep_env_after || warn "could not keep .env as $TARGET left it in $SNAP."
# An up that recreated nothing (a run on the same version, its advice after a
# failure) leaves the server that drained: it takes new work again (a new one
# holds nothing). The update has finished before the compute machine's wait.
undo_drain
wait_for_compute

echo
say "done: this install runs $TARGET (was $FROM)."
if [ -n "$DUMP" ]; then
    echo "  Database dump:      $DUMP"
fi
echo "  Update's folder:    $SNAP"
echo "  Replaced:           docker-compose.yml, docker-compose.phone.yml"
_lines="OTODOCK_VERSION=$TARGET"
$CF_WRITE && _lines="$_lines, COMPOSE_FILE=$CF_NEW"
[ -z "$SSL_TERM" ] || _lines="$_lines, COLLABORA_SSL_TERMINATION=$SSL_TERM"
echo "  .env:               $_lines"
[ -z "$KEPT_LINE" ] || echo "  $KEPT_LINE"
[ -z "$FIRST_RUN_LINE" ] || echo "  $FIRST_RUN_LINE"
print_keys
echo "  The release notes: https://github.com/${REPO}/releases/tag/v$NOTES_BOUND"
echo "  The old images stay on disk until you remove them (docker image ls 'ghcr.io/otodock/*')."
