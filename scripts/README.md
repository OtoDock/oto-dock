# `scripts/`

Repo-wide tooling: scripts that operate across the whole OtoDock stack rather
than inside any single service (`proxy/`, `dashboard/`, `phone/`, `satellite/`,
`audio/`). They live at the repo root alongside the other whole-stack artifacts
(`docker-compose*.yml`, `VERSIONS.md`, `config.env.example`).

## Install / host setup

| Script | Purpose | Consumed by |
|--------|---------|-------------|
| `install.sh` | One-command bootstrap for the Docker quick start, in the directory it is run from. Fresh installs only. Its steps are below the table. | self-host operators (fetched raw from GitHub, per the README quick start) |
| `upgrade.sh` | Moves a Docker quick-start install to a newer release. Its steps are below the table. | self-host operators (fetched raw from GitHub, like `install.sh`) |
| `install-baseline-tools.sh` | Installs the baseline dev toolchain (git, gh, python+uv, node+pnpm, ripgrep, …) every agent sandbox expects. Below `PASST_MIN_VERSION` it builds the pinned passt from its tag (`OTODOCK_PASST_BUILD`: `auto`, `required` or `distro`, see VERSIONS.md). Bun's zip and Homebrew's installer run only when their SHA-256 is the one VERSIONS.md names. | `satellite/install.sh`, the platform `proxy/Dockerfile` |
| `install-baseline-tools.ps1` | Windows (winget) equivalent of the above, for Windows satellite hosts. uv comes from its release zip, checked by its SHA-256, and a person without admin rights is told which machine-wide tools were skipped. | `satellite/install.ps1` |
| `oto-git-credential-helper` | The host's git credential helper for `github.com`, installed into `/usr/local/bin` and wired into `/etc/gitconfig`. It reads a `GH_TOKEN` from the environment. A platform session resets it and names its own credential helper (`proxy/hooks/credential_helper.py`), so it serves a shell outside the platform's sessions only. | installed by `install-baseline-tools.sh` |
| `setup-apparmor-userns.sh` | One-time host setup for Ubuntu 24.04+ (`kernel.apparmor_restrict_unprivileged_userns=1`). It installs and loads the scoped `otodock_userns` AppArmor profile, so the compute container can create the unprivileged user namespaces the agent sandbox is built on. It does so WITHOUT disabling the system-wide hardening. Self-contained: the pull-only compose flow fetches just this file. Idempotent. It does nothing on hosts without the restriction. | self-host operators (`sudo`). `compose.sh` runs it automatically when needed. |
| `setup-host-tuning.sh` | One-time host tuning that keeps the platform out of swap. It writes `/etc/sysctl.d/90-otodock.conf` with `vm.swappiness=10` and applies it at once. So a memory burst from a sandboxed tool container cannot park the server's worker processes in swap and stall the dashboard on the page-in. Self-contained: the pull-only compose flow fetches just this file. Idempotent. Non-Linux hosts and a host already at 10 or below are left untouched. A higher-sorted drop-in in `/etc/sysctl.d/` overrides it. | self-host operators (`sudo`) |
| `sandbox-doctor.sh` | Read-only sandbox diagnosis: no root, and it writes nothing. It reads host facts (userns sysctls, AppArmor profiles, tool versions). Then it tries the namespace steps in order: `unshare -Urn`, one-level bwrap with the session flags, nested bwrap and Codex's npm-vendored bwrap. It ends in a copy-paste report block. Run it on the host (T1) or with `docker compose exec otodock-compute` (T2/T3) when sessions do not start. | self-host operators |

### `install.sh`

- It checks Docker and Compose before anything is written: Docker Engine 26
  and Docker Compose 2.26 or later.
- It installs into the directory it is run from, and refuses `$HOME`.
  `OTODOCK_DIR` is honored as a legacy override.
- It writes `.env` with a generated Postgres password.
- It handles the Ubuntu 24.04+ userns step: it fetches and runs
  `setup-apparmor-userns.sh` under one sudo prompt.
- It fetches the release-pinned `docker-compose.yml` and the phone overlay.
  The overlay is enabled via `COMPOSE_FILE` in the generated `.env`: remove it
  from that line to opt out.
- It writes `COLLABORA_SSL_TERMINATION` from `.env`'s `DASHBOARD_PUBLIC_URL`
  and starts the stack.
- The `COMPOSE_FILE` line it writes is base first, with a
  `docker-compose.override.yml` already in the folder listed last.
- Fresh installs only: it refuses to touch an existing one (`upgrade.sh` moves
  one to a newer release). It is idempotent on re-run after a stop.

### `upgrade.sh`

Run it from the install folder. `--to <version>` names the release, default
the latest. `--dry-run` prints every step and changes nothing.

In order:

1. It reads the release the install runs: `.env`'s `OTODOCK_VERSION`, or the
   newer release the database records.
2. It downloads the release's `docker-compose.yml` and
   `docker-compose.phone.yml`. It checks the files the upgraded stack loads
   against the install's own `.env`
   (`docker compose --env-file ./.env ... config -q`) before any change. So a
   value the new files refuse (a hostname in `OTO_AUDIOSOCKET_PUBLIC_HOST`)
   stops it with nothing touched.
3. With the phone overlay in use and `OTO_PHONE_BIND` unset, it checks
   `OTO_AUDIOSOCKET_PUBLIC_HOST`. An IPv4 address this host does not hold
   (`ip -o -4 addr`) draws a warning: the phone container would not start.
4. It stops on a `.env` yes/no value that is not a yes/no word, since
   OtoDock would not start on it. The dry run warns.
5. It checks the free disk where Docker keeps its images (below). It stops
   when `.env` turns on the hosted switch, `OTODOCK_CLOUD`, without the key
   OtoDock's licence push arrives with. That switch is only for installs
   OtoDock runs.
6. It prints the Upgrade notes of every release the upgrade crosses, from the
   target's `CHANGELOG.md`. It also prints the names of the settings the
   release adds. A dry run ends here.
7. It copies `.env` and the compose files to `backups/upgrade-<time>/`.
8. It replaces the compose files and sets its own lines of `.env` (below).
9. `docker compose pull`, while the running stack keeps serving.
10. The wait for open work, then a dump of the database into the same folder
    (`--no-db-backup` skips it). Its `manifest` makes the folder a
    `restore.sh` run directory.
11. A stop of Collabora, then `docker compose up -d --remove-orphans`.
12. A wait for the server, then for every service (below). The folder then
    keeps `.env.after-update`: the settings file as the new release left it.

**The lines of `.env`.** It sets only its own lines:

- `OTODOCK_VERSION=<target>`.
- `COMPOSE_FILE` when a file must be listed. The base file comes first, then
  the phone overlay when in use, then an existing override. No file is listed
  twice.
- `COLLABORA_SSL_TERMINATION` when it disagrees with the scheme of
  `DASHBOARD_PUBLIC_URL`.

It sets them on `.env` as the file is at that moment. It holds the file's
lock while it writes, and waits up to 60 seconds for it. Every other line
stays as it is. The names of the settings the release adds are printed,
never appended.

**The free disk.** Before the pull it needs `OTODOCK_MIN_FREE_GB` GB free
where Docker keeps its images, 13 by default. `0` skips the check. It is
skipped when every image of the release is on the host already. It is skipped
on Docker Desktop and a remote Docker too.

**The wait for open work.**

- The running server is asked to wait for its chats and tasks, and to hold
  what is new. The script runs `admin_cli.py drain` in its container. It
  waits up to `OTODOCK_DRAIN_BOUND_S` seconds: the shell's value, else
  `.env`'s, else 600. Its lines are printed as the script's own.
- A silent server is asked again for about a minute.
- A server that does not answer or is not running draws a warning. The
  upgrade goes on.
- The dump comes after the wait, while new work is held. So going back loses
  no work that finished before the restart. The hold is asked for again every
  five minutes while the dump runs.
- The drain is called off (`resume`) when the run stops before the swap or
  the swap is rolled back.
- The old server's last 1,000 log lines are kept as `otodock-proxy.log` in the
  run's folder.

**Every service.** It waits for the server to report healthy, then for every
service of the stack. Each wait lasts up to `OTODOCK_UPGRADE_WAIT_S` seconds,
300 by default.

- A service that is unhealthy or stopped fails the update. The message names
  it and the command that shows its log.
- A service may restart once while it starts. After a restart it counts as
  running when two looks, five seconds apart, find it running. One that keeps
  restarting through the wait fails the update the same way.
- A service still starting when the wait ends is a warning.
- A service that runs once, or only on demand, is not judged.

**When a step fails.**

- A failure before `up` puts the compose files and the script's own lines of
  `.env` back: nothing migrated.
- So does an `up` that fails before anything of the new release ran. The
  script then also removes the containers that start created and never ran.
  It gives the old ones it renamed `<12 hex>_<name>` their names back. It
  starts the old release again and says what failed.
- Once anything of the new release has started, a failure leaves the new
  files in place. The database may be migrated already. The script prints
  the way back.

**The way back** once the new release has started:

1. Copy the compose files from the run's folder into the install folder.
2. In `.env`, set `OTODOCK_VERSION` to the old release. Leave the rest of
   `.env` as it is. Do not copy the old `.env` back.
3. Run `docker compose stop otodock-proxy otodock-compute file-tools`.
4. Run `bash restore.sh <the run's folder>`. When the install folder has no
   `restore.sh`, the script gives the line that downloads it first.
5. Run `docker compose up -d`.

The database goes back to how it was when the update started. What people
did in OtoDock since then is lost.

After `--no-db-backup` the folder holds no copy of the database. Step 4 is
then to restore your own backup of the database, taken before the update,
with `restore.sh`. The database goes back to how it was when you took it.

When you run the update a second time, it names the first run's folder as
the way back. When that run fails after the start, its steps name the first
run's folder and release.

**The compose project.** `OTODOCK_COMPOSE_PROJECT` names the compose project,
as for `backup.sh`. The default is the one compose resolves for the folder,
`otodock`. When compose refuses the folder's files, the project is the one
the folder's own containers carry. With none or two of them the script stops:
it never starts a stack under a guessed name.

**What it refuses.**

- A source checkout.
- A downgrade: a target below `.env`'s version or below the release the
  database records.
- An install whose release it cannot read. Start OtoDock, then run it again.
- An install older than the oldest release it updates. The message gives the
  two lines that update it to that release first.

**Release candidates.** `--compose-dir <folder>` (with `--to`) reads the
compose files, `config.env.example` and `CHANGELOG.md` from a folder instead
of the release. It is for testing a release candidate, and runs images
present only locally. A release candidate target (`X.Y.Z-rcN`) prints the
upgrade notes and release links of the release it precedes.

## Compose / version pinning (self-host)

| Script | Purpose | Consumed by |
|--------|---------|-------------|
| `versions.sh` | Parses the pinned image/CLI versions out of [`VERSIONS.md`](../VERSIONS.md) (the single source of truth) and exports them. Sourceable, or `versions.sh KEY` to print one. | `compose.sh`. It mirrors `proxy/config_paths.py::_read_pinned_version`. |
| `compose.sh` | `docker compose` wrapper for the fully-containerised stack. Its steps are below the table. | self-host operators |
| `copy-tools-to-compute.sh` | Copies the community tools the server's volume holds into the compute service's own tools volume, once: every Python or Node tool's folder and the community interpreters. It never copies a Docker tool, a backup, a failed install, a staged folder or another hidden entry. Writes its mark last. A tool the compute volume already holds is left as it is. Exit 3 with one line when the volume is too small, 1 when a folder could not be copied. | the `otodock-tools-copy` one-shot of `docker-compose.yml` (uid 1000, the two tools volumes alone), at every start |
| `remote-compute-install.sh` | Adds a server as a compute machine of an install. It checks the server, makes the machine's secret there and sends only its hash to pair. Then it starts the platform's image under the systemd unit `otodock-remote-compute.service`. | served by the platform's `/v1/satellite/bootstrap` with `otodock-remote-compute.sh` and `setup-apparmor-userns.sh`, run with sudo from the command the Compute card shows |
| `otodock-remote-compute.sh` | The host service of a compute machine on another server, installed as `/opt/otodock-remote-compute/otodock-remote-compute`. `run` starts the platform's image in a container. When the machine exits, it asks the platform which image tag to run and whether an admin removed the machine. `trial` runs ten minutes after a new tag starts. A tag that has not signed in by then goes back to the tag before it, once, while the platform answers. `remove` takes away everything the machine keeps on the server. `status` says what runs. | the unit `otodock-remote-compute.service`, a transient timer for `trial`, and admins by hand for `remove` and `status` |

### `compose.sh`

- It checks for the `docker` CLI and the compose v2 plugin up front: a clear
  error instead of a raw `exec` failure.
- It stacks `docker-compose.yml` and `docker-compose.build.yml`, and
  `docker-compose.phone.yml` when present. It builds the server, the file
  tools and the render browser, and pulls the phone service's image at its
  pinned version.
- It sources `versions.sh`, so the image build stays in lockstep with
  `VERSIONS.md`.
- On Ubuntu 24.04+ it also selects the `otodock_userns` AppArmor profile (via
  `OTODOCK_APPARMOR_PROFILE`). It runs `setup-apparmor-userns.sh` (sudo)
  itself when the profile isn't installed yet.
- It exports `COLLABORA_SSL_TERMINATION` from the scheme of `config.env`'s
  `DASHBOARD_PUBLIC_URL`. A value set in the shell wins.
- For `up`, `create`, `run` and `start`, it refuses a Docker Engine older
  than 26 or a Docker Compose older than 2.26.

## Development bootstrap

| Script | Purpose | Consumed by |
|--------|---------|-------------|
| `generate-openapi.py` | Writes `proxy/api/public/openapi.json`, the description of the public API, from the listed routes alone. Run it with the proxy's venv after changing a public route. A test fails while the committed file differs. | developers / contributors |
| `dev-setup.sh` | One-shot DEV bootstrap for the bare-metal (host-process) install. NOT the production installer. Its steps are below the table. | developers / contributors |
| `prose/prose_check.py` | Checks every page written for people against the writing rules of [`WRITING.md`](../WRITING.md). The words and caps are in `prose/rules.json`, and `.prose.json` names the pages. `--file` checks a few pages, `--self-test` the rules themselves. | contributors, CI's `prose` job, the release gate |

### `dev-setup.sh`

`--service` generates and enables the systemd unit(s) for this checkout.
`--phone` includes the phone service.

It sets up:

- Pinned Node, Python, uv and pnpm from `VERSIONS.md`.
- Baseline tools and Docker.
- The proxy venv and `proxy/setup.sh` (config.env).
- Postgres via `docker-compose.t1.yml`.
- The dashboard build.

It is idempotent. Re-run it after `git pull` to reconcile the toolchain, with
the proxy and the compute unit stopped. A re-run:

- Rebuilds a venv whose Python is not the pin, a patch release included.
- Recreates the Postgres container on a new `POSTGRES_IMAGE`, its data kept.
- Stops while the `otodock-proxy` or `otodock-compute` unit is active. With
  `--phone`, also `otodock-phone`.
- Moves Node to the pinned major through one NodeSource source.
- Stops before any change on a `node` outside `/usr` (a version manager's).

It is NOT the production installer: it has no sudoers or quota tooling, and
production is Docker Compose.

## Database backup / restore

| Script | Purpose | Consumed by |
|--------|---------|-------------|
| `backup.sh` | Writes one run directory per backup, `backups/otodock-<version>-<time>/`. Its content is below the table. | operators (cron / systemd-timer) |
| `restore.sh` | Restores a `backup.sh` run directory or a bare dump. Destructive, with a confirmation. Its rules are below the table. | operators |
| `otodock-admin.sh` | The admin command line, for the day nobody can sign in. Its commands are below the table. | operators (fetched raw from GitHub for the release the install runs) |

### `backup.sh`

A run directory holds:

- The database: `db.sql.gz`, `pg_dump --clean --if-exists` through
  `docker exec`.
- The env file: `env`, 0600. It holds every secret.
- The agents tree: `agents.tar.gz`. Every SQLite database is copied through
  the backup API, and links are kept.
- The SSH keys: `ssh-keys.tar.gz`.
- The sessions tree: `sessions.tar.gz`. It holds the connected OAuth accounts'
  token files, and is the only copy of them.
- The deleted files you can still restore: `recover-bin.tar.gz`.
- The community tools as installed: `tools.tar.gz`. It leaves out what a tool
  builds again, such as its `venv` and `node_modules`.
- The installed skills: `skills.tar.gz`.
- The document versions a chat's preview shows: `previews.tar.gz`.
- The install's `docker-compose.override.yml`, when it has one. A restore
  leaves it in the run directory and says to copy it back before OtoDock
  starts.
- A `manifest` naming the release, the topology, the credential key
  fingerprints and each part it holds.

On bare metal the tools and skills live in the source checkout. No backup
holds them there, uploaded tools included.

A backup holds the sign-in tokens and the scheduled tasks. Restore it onto a
second server only when the first is stopped for good. Two installs would
renew the same sign-ins and run the same tasks.

`--db-only` writes the dump, the env file and the manifest.

It honours:

- `OTODOCK_BACKUP_DIR`, the folder it writes into. Without it, the install's
  own `backups/` folder, wherever the script is started from.
- `OTODOCK_BACKUP_RETAIN` (14 runs).
- `OTODOCK_BACKUP_RETAIN_TREES` (the trees of the 3 newest).
- `OTODOCK_COMPOSE_PROJECT`, the compose project, for a stack started under
  another name (`docker compose -p`, `COMPOSE_PROJECT_NAME`). When it is set,
  no container is found by its bare name. It never makes a second install.
  The volumes and the network `otodock` have fixed names, so two projects on
  one Docker host run on the same data.
- `OTODOCK_POSTGRES_CONTAINER`, a Postgres that is not the project's
  `otodock-postgres` service.
- `PLATFORM_DATA_DIR` (bare metal), the folder that holds the trees. Without
  it, the `PLATFORM_DATA_DIR` line of the install's settings, else the
  install folder.
- `OTODOCK_ENV_FILE`, `OTODOCK_AGENTS_DIR`, `OTODOCK_SSH_KEYS_DIR` and
  `OTODOCK_SESSIONS_DIR` (bare metal).

On bare metal the settings come from `OTODOCK_ENV_FILE` or
`$PLATFORM_CONFIG_DIR/config.env` first. Then come the install folder's
`.env` and `config.env`, the current folder's, and `/etc/otodock/config.env`.
A value comes from the first of these files that has its line.

The data folder has two limits. When the install's own file has no
`PLATFORM_DATA_DIR` line, a line in the current folder's file or in
`/etc/otodock/config.env` answers. And a cron run cannot see a data folder
that only the service's unit names. Set `PLATFORM_DATA_DIR` on the cron line.

Retention runs first and touches only directories named like a run, removing
the files the script writes. On Docker the trees are read inside the running
proxy container. When it is stopped, a one-off container on its image reads
them. With no such container at all, the backup stops and says to start
OtoDock once. `--db-only` still runs.

A checkout that runs in Docker counts as a Docker install. Its database is the
stack's `otodock-postgres` service. A checkout without Docker runs the
`postgres` service of `docker-compose.t1.yml`. Its trees are read on this
host.

A file that shrinks while it is copied is named on stderr: "(file) changed
while it was copied. The copy in this backup may be damaged." The run goes on.
A file gone before it was copied is named and left out. On Docker a file is
named by its volume and its path in it (`otodock-agents:helper/notes.md`).
Each archive's line gives its size and how many files and databases it
holds. A part the install does not have is named with the reason.

A SQLite database comes back as one file, without its `-wal` and `-shm`
files. Nothing is lost by that. The copy is made through SQLite, so it holds
every change committed when it was taken, those still in the `-wal` file
included.

Exit codes:

- 0 whole.
- 3 when a file or database could not be copied whole. Each is named on
  stderr, and the archive holds the rest.
- Also 3 when the trees did not fit the output disk. The dump, the env file
  and the manifest are then written alone.
- Also 3 when the env file lacks a key the stored passwords and sign-ins
  need. A key set only in the environment is one. The message names the
  file.
- 1 on any other failure, with the run directory removed.

The flat files of earlier releases are left alone.

### `restore.sh`

It restores one of two:

- A `backup.sh` run directory: the database and every tree the backup holds.
  A tree whose archive the backup lacks stays as it is. A run without
  `sessions.tar.gz` says the connected OAuth accounts need connecting again.
- A bare dump: the database alone.

It is destructive and asks for a confirmation. `--yes` answers it, and so
does `yes` on its input.

In a Docker install's folder the script sits beside `docker-compose.yml`:
run `bash ./restore.sh <the run's folder>`. In a checkout, run
`bash scripts/restore.sh <the run's folder>`.

To restore onto a new server, copy the run's folder there whole, its `env`
file included (`rsync -a` or `scp -rp`). Install OtoDock, start it once so
that its volumes and its server container exist, and stop it. Leave its
setup page as it is: the restore brings the backup's accounts. The new server
keeps its own settings file. Copy from the backup's `env` only the keys the
restore names, as below.

Stop OtoDock first. In a Docker install's folder, run
`docker compose stop otodock-proxy otodock-compute file-tools`. In a checkout
that runs in Docker, run `scripts/compose.sh` with the same words. Without
Docker, run `sudo systemctl stop otodock-proxy otodock-compute`.

Before it changes anything, it refuses:

- An install that runs in Docker with no server container. That is the
  public stack, or a checkout whose database is the stack's
  `otodock-postgres` service. The files go back into its volumes through that container. The
  message gives the commands that start OtoDock once and stop it again:
  `docker compose up -d`, then
  `docker compose stop otodock-proxy otodock-compute file-tools`. In a
  checkout they run `scripts/compose.sh`, which builds the images first:
  about ten minutes, and several GB of free disk.
- On bare metal, an install with no agents folder where it keeps them. The
  message gives the run that names the data folder with `PLATFORM_DATA_DIR`.
- While OtoDock runs, or while any container still writes the files it would
  replace. One message names them all, with the command that stops them. On
  bare metal it also checks the port the env files publish and the compute
  unit.
- A backup from a newer release than the running images. `--allow-newer`
  warns instead.
- A backup older than the oldest release this one restores. On an install
  of that release, the message gives two lines that download its restore
  script and run it here. On a newer install, it says to restore the backup
  on an install of that release, then update that install. It names the two
  lines as the lines to run there, never in this folder.
- A backup whose credentials need keys this install lacks, naming them. The
  steps are below. `--ignore-credential-key` restores anyway, and the
  credentials under those keys stay unreadable.
- A database file that is cut short.
- An archive that fails its check. That is a member under an archived link,
  `..`, a FIFO or a hard link outside the root. It is also a path too long
  for its place, or more bytes than that place has free.

Each refusal ends with "Nothing was changed."

**The keys.** When the backup needs keys this install lacks, add the
backup's keys after this install's own, never in their place:

1. Open the backup's settings file. The message names it: `env` in a run
   directory.
2. Copy the value of each key the message names.
3. In this install's settings file, add each value at the end of the
   `CREDENTIAL_ENCRYPTION_KEY` line, with a comma before it. If it has no
   such line, add `CREDENTIAL_ENCRYPTION_KEY=<the value>`. The message names
   the file: `.env` in a Docker install's folder, `config.env` in a
   checkout.
4. Run the restore again. It reads this install's settings file itself.

Keep this install's own `JWT_SECRET` and `CREDENTIAL_ENCRYPTION_KEY` values
as they are: what it stores now needs them.

It puts back each tree, the sign-in tokens and the SSH keys first. It
keeps each tree's previous files in a `.pre-restore-<time>` folder inside it.
Then it recreates the `public` schema and feeds the dump. `--db-only` leaves
the trees alone.

Once the database is back, it removes the folders it kept. A folder it cannot
remove is named, and the restore still completes.

When it stops part way, it says what is back, what is not and where your
previous files are. Do not start OtoDock yet. A stop in a tree asks you to
run the same restore again. A stop in the database step gives the line to
run, with `--db-only`.

A run never removes the folders an earlier run kept. It names them at its
end, a `--db-only` run too. After a stop in the database step, the trees'
folders stay after the `--db-only` run that finishes it.
`restore.sh --remove-kept` lists them and asks before it deletes them for
good.

It exits 0 when the restore is whole and 1 when it refused or stopped. A
stop in the database step exits with psql's own code, 2 or 3. Each message
says what is back.

A backup's `docker-compose.override.yml` is copied back by hand. The
installer writes a `COMPOSE_FILE` line in `.env`, and Compose then reads only
the files that line lists. Add `:docker-compose.override.yml` at its end.

A backup without `recover-bin.tar.gz` leaves the deleted files on this server
as they are. On bare metal it does not put back the tools and skills, since
they live in the source checkout.

A folder the update script made (`trees=none`) brings back the database only.
The files stay as they are. To go back, copy the compose files from that
folder into the install folder. Keep `.env` as it is and set its
`OTODOCK_VERSION` line to the release the script names.

An `otodock-apps-<TS>.tar.gz` in a backup is restored by hand after its dump,
with the proxy still stopped:

- On bare metal, as the proxy's user:
  `tar -xzf otodock-apps-<TS>.tar.gz -C <agents dir>`.
- On the containerised stack:
  `docker run --rm -i --user 0 -v otodock-agents:/agents --entrypoint sh ghcr.io/otodock/otodock-proxy:<version> -c 'tar -xzf - -C /agents && chown -R 1000:1000 /agents' < otodock-apps-<TS>.tar.gz`.

After a restore no cut turn continues by itself. `restore.sh` deletes the
three `platform_settings` keys that say when the platform was last alive. In
the same statement it writes `platform_restored`, and the key's mark: a start
with no key line makes no key while a restored password or sign-in cannot be
opened.
When that statement fails, nothing of it is written, and the restore names the
`--marks-only` line to run before OtoDock starts. So at the next start:

- A chat asks for a message.
- A task's run fails with its report.
- No one-time task fires for the time that passed.
- The backup's stored results and queued messages are not sent. Each such
  chat gets a line that says the platform was restored from a backup. A card
  keeps the text a person typed.

A database restored by hand, or a disk snapshot brought back, keeps the marks
of its moment. Run `restore.sh --marks-only` before its first start.
Otherwise a copy less than a day old continues its open turns as after a
crash.

### `otodock-admin.sh`

Its commands:

- `user reset-password <email>`: a temporary password printed once, or
  `--password-stdin` to set one, asked without echo at a terminal.
- `user disable-2fa <email> [--passkeys]`.
- `support-info`: versions, counts and the settings, every secret left out.
  It is for a bug report.
- `jobs list` and `jobs run <job>`: the minute jobs that need no server
  state.
- `status`: one line, idle or what is working.
- `drain [--bound SECONDS] [--away SECONDS] [--quiet] [--probe]` holds new
  work at once. It waits for the open work up to the bound,
  `OTODOCK_DRAIN_BOUND_S` or 600 seconds. It goes on holding until the
  platform restarts, 15 minutes at most with no stop. It exits 0 once it
  holds, 1 when the server stays silent for about a minute or refuses the
  key, and 3 when no server runs. It exits 4 from a source checkout older
  than 2.0, 2 on a Docker install older than 2.0, whose command line has no
  such command.
- `resume` calls a drain off.
- `compute [--wait SECONDS]`: whether the compute machine is signed in. Exit
  0 signed in, 1 not.

`status`, `drain`, `resume` and `compute` ask the running server with the
master key on its own address and read no database.

Where it runs:

- On a Docker install it runs `proxy/admin_cli.py` inside the install's own
  running `otodock-proxy` container, so no database password is typed. The
  container is the compose project's, started from this folder
  (`OTODOCK_COMPOSE_PROJECT`).
- In a source checkout it runs it with `proxy/venv`.
- `OTODOCK_ADMIN_MODE=docker|source` forces one.

Each change writes one line to the platform's log naming the command line's
user and host. The password reset is logged in the dashboard's own words, 2FA
and passkeys with the command line as the actor. Before a change it prints the
config file and the database it is about to change (host, port and name,
never the password).

Exit 0 done, 1 refused, 2 usage. For `status`, `drain` and `resume`: 3 no
server runs, 4 older than 2.0.

## Maintainer tooling

| Script | Purpose | Consumed by |
|--------|---------|-------------|
| `sync-satellite-code.sh` | Vendors the shared proxy modules into `satellite/_vendored/` (byte-identical copies) and updates the `SHARED_*_HASH` constants in `satellite/config.py` so the satellite detects drift at import. **Run this after editing any shared module. Never edit the vendored copies directly.** | maintainers |
| `loadtest_sessions.py` | Concurrency load-test + memory/CPU calibration harness for the live-RAM admission gates (`SESSION_EST_*_MB` in `proxy/config_capacity.py`). Spawns K concurrent sessions through the real dashboard WebSocket and measures the proxy process tree. | maintainers (sizing/calibration) |
| `image-boot-check.sh` | Boots the four release images on a throwaway network and proves each one answers its `/health`. Its steps are below the table. | `.github/workflows/release-images.yml` (each architecture, before a version tag points at the images), and maintainers on a local build |
| `build-wasm-kws.sh` | Rebuilds the wake-word WASM keyword-spotting bundle in `proxy/assets/kws/`. sherpa-onnx, emsdk and the GigaSpeech keyword model are pinned in its header. `bpe.model` and `tokens.txt` are also copied for the proxy's keyword encoding. It first applies `kws-no-encoder-reset.patch` to the sherpa-onnx checkout (the spotter's automatic reset keeps the encoder states), and stops when the patch does not apply. A rebuild lands in a new versioned directory, and the dashboard's asset path follows it. | maintainers (a sherpa-onnx, model or patch change) |

### `image-boot-check.sh`

`image-boot-check.sh PROXY_IMAGE FILE_TOOLS_IMAGE PHONE_IMAGE RENDER_IMAGE` boots
the four release images on a throwaway network, with a Postgres at
`VERSIONS.md`'s `POSTGRES_IMAGE`. It proves each one answers its `/health`:

1. The proxy as the compose file runs it, with no security option and no
   device. Its container must not start the sandbox's shape.
2. The same image as the compute service, with the security options and the
   tun device. A host without `/dev/net/tun` stops the check first, naming
   the device. There pasta must be `PASST_VERSION` and must run the sandbox's
   shape, the netns launcher wrapping bwrap. The compute service's own start
   check must answer ok.
3. The phone service, once the proxy has pushed its configuration.
4. The file tools.
5. The browser that draws an app's pictures. Without the right to write its
   firewall it must refuse to start. Started as the compose file starts it, it
   must answer with its browser and its firewall up. It must run as its own
   user with no rights left, see no agent's files and reach only the proxy.

Each image's version label must equal `OTODOCK_VERSION`. The check uses no
host port and random names. The containers and the network are removed on
exit, and the log tails are printed on a failure. `OTODOCK_BOOT_WAIT_S` (900)
and `OTODOCK_BOOT_SERVICE_WAIT_S` (180) set the budgets.
