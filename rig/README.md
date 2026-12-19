# The test rig

The rig installs a candidate of OtoDock fresh on a machine of its own. It drives it as
a person and as an outside program, and says pass or fail. Nothing else tests a
running install.

**It removes installs. It belongs on a machine that holds nothing else.** Every
`.sh` script under `install/` refuses to run unless the machine's own home holds a marker
naming that machine. Nothing here writes the marker for you. To run the rig on a
virtual machine of your own, with Docker, `sudo` without a password and Python 3.10:

```bash
mkdir -p ~/.otodock-rig && echo "$(uname -n) $(cat /etc/machine-id)" > ~/.otodock-rig/this-host-is-a-rig
# The candidate is a tree without git history: the build refuses a clone.
mkdir ~/candidate && git archive HEAD | tar -x -C ~/candidate
bash ~/candidate/rig/install/vm-run.sh --run-dir ~/rig-run --candidate ~/candidate --public-url http://<this machine>:8400 --tag <version>
```

`vm-run.sh` also takes:

- `--layer scripted|live|all|upgrade|standup`. `all` runs the scripted layer, then the live
  layer, on one install. `upgrade` needs `--from-version <the release before>`. `standup`
  installs as a person gets it and runs no scenario.
- `--only a,b`, `--no-wipe` and `--no-build`.
- `--ref <a tag or commit of the public repository>`: install.sh from that ref and its
  images under `--tag`, nothing built.
- `--inject model-error|broken-check|satellite-down`: a failure on purpose. The report must
  turn red.
- `--floor-script <file>`: after the wipe, a script that boots the images on the oldest
  Docker Compose the install scripts accept. A pass is kept per build. A run with `--ref`
  or `--no-wipe`, or the upgrade, boots none.

`python3 rig/run.py --base-url <url> --run-dir <dir> --layer scripted|live|upgrade --list`
prints a layer's scenarios, with the claims that layer runs.

## The layers

- **Scripted** (`scenarios/`). The real engines against `models/server.py`, which
  speaks the vendors' public model APIs and answers from a script that rides in the
  prompt. Free, repeatable, no account, and no test code in the product.
- **Live** (`live/`). The real engines on their cheapest models, with keys you put in
  `~/.otodock-rig/accounts` (`ANTHROPIC_API_KEY=...`, `OPENAI_API_KEY=...`, mode 0600).
  It asks an engine only for what it declares. With no keys it runs against the
  scripted server and says so.
- **Claims** (`claims/`). The docs' security claims, each a probe. They count with the
  scripted model alone.
  - A real model does not always do the step a claim asks for. So a release reads the
    claims of the scripted layer, and the live layer's verdict counts its behaviours.
  - In the live layer the other claims run too and show what a real model did. An install
    lost at a claim still stops a release.
  - Five claims run in the scripted layer only (`scripted_only=True`). They hand a model
    the scripted marker or read the model server's log: `claim-card-by-key`,
    `claim-wrapup-carries-out-nothing`, `claim-link-visitor-is-external`, `claim-tools-idle`
    and `claim-tools-idle-long-call`.
  - The scripted model drives a claim and never judges it.
    `claim-hosted-no-private-address` asks the install's own routes and no model.
  - In `claim-outside-nothing-unpicked` each probe tells the model to start a tool a caller
    must not get. The model server starts any tool the request offers. So its words that a
    tool is missing come only from the request the product built.
  - Its read of the shared folders is a `Read` the sandbox refuses. Its picked reading
    function is the control that must start.
  - `claim-compute-on-another-host` (`claims/c50_compute_remote.py`) runs the add's one
    command on the VM, as an admin pastes it on another server. It checks that the removal
    leaves nothing there. Written in 2.0 and not yet run.
  - `claim-google-no-refresh-token-in-the-session` has a Codex twin (`-codex`).
  - `claim-proxy-starts-no-sandbox` (`claims/c40_direct_compute.py`) asks for the session's
    shape twice. It must not start in the proxy's container and must start in the compute
    service's. It also reads the proxy container's security options, devices and
    capabilities. Written in 2.0 and not yet run.
  - `claim-installs-cannot-read-secrets` (`claims/c60_installer.py`) uploads a planted
    package whose build records what it can reach. An index container on the install's
    network serves the package. An override file names that container to the proxy for the
    claim's window. Written in 2.0 and not yet run.
  - `claim-tools-idle`, `-long-call` and `-docker-restart` (`claims/c70_tools_idle.py`): the
    catalog's video tools sleep after a one-minute spell and a call wakes them. Two calls
    start them once. A call longer than the spell is not cut, nor one longer than the link's
    reap. Collabora and the phone service keep running. A sleeping tool's container scores
    500 and stays asleep across a restart of Docker. Written in 2.0 and not yet run.
  - `claim-answers-say-private` (`claims/c80_cache_rule.py`) reads who may keep an answer,
    through the install's own address. Data, pages, a link that is not there and addresses
    with nothing behind them say `private`. One wake word file keeps its year, and one file
    of the app kit keeps its own rule. Written in 2.1 and not yet run.
- **Upgrade** (`upgrade/`). The previous release by the README, data put in,
  `scripts/upgrade.sh` to the candidate, then turns on the old chats.

Written for 2.0 and not yet run on an install:

- Scripted: `fresh-start-builds-nothing` (`scenarios/s10_install.py`),
  `member-without-an-engine` and `template-task-pins` (`s37_people_and_templates.py`),
  `upload-age-survives-up` and `delete-stays-deleted` (`s58_data_life.py`),
  `compute-app-listener` and `compute-app-forgets-copies` (`s71_compute_apps.py`),
  `tools-first-call-claude`, `-codex`, `-direct`, `-machine`, `tools-start-refused-full-box`
  and `direct-tools-leave-no-orphan` (`s73_tools_on_demand.py`), `memory-order`
  (`s74_memory_order.py`), `session-caps` and `session-caps-machine` (`s75_session_caps.py`).
- Upgrade: `old-collabora`, `old-working-files`, `after-tools-first-chat`,
  `after-start-builds-nothing`, `after-working-files-wait`, `after-machine-exit-packages`,
  `after-collabora` and `after-direct-tools-on-compute`.
  - `old-trigger-key` and `after-trigger-key`: an old key still fires its trigger and keeps
    the expiry the previous release gave it.
  - Then `after-no-host-waits` and the three exit claims on the upgraded install
    (`after-exit-in-the-session`, `-on-compute`, `-on-the-machine`).
- Live: `live-message-to-person-codex`, a message from Codex's newest model in Ask, with no
  card.

`claim-proxy-starts-no-sandbox` also finds the sandbox's privileges on the compute service
alone.

Written for 2.1 and not yet run on an install, all in the scripted layer:

- `tool-job-hands-on` and `tool-job-across-a-restart` (`scenarios/s77_tool_jobs.py`), with the
  stand-in tool `fixtures/tool-job-stub` (no vendor, a cent a wait), installed by the admin's upload.
  - A call that waits forty seconds answers that it goes on as a job after twenty.
  - The chat gets the job's own line once, and the agent's next reply answers it.
  - The same with a restart of the proxy while the job runs, its session on the compute machine.
- `shared-chat-one-turn` (`scenarios/s38_shared_chat.py`). The agent is Shared only for
  the row's window, with the creator and the member as editors.
  - While the creator's turn runs, the member's page names the creator.
  - The member's message and Stop are refused with the platform's sentences, and the
    message leaves no row.
  - An admin's Stop ends the turn, and the member's next message is theirs.
- `own-rows-stay-theirs` and `connection-needs-editor` (`scenarios/s39_rights.py`). No turn
  runs.
  - The admin's pages offer no Run and no Test on a member's own task and trigger. The
    admin's run, edit and test fire are refused, and the admin may pause both.
  - A person who manages one agent and views another is refused a delegation connection
    between them, and is not offered it. With the editor role there it is saved.
- `picture-cut-in-a-box`, `picture-tool-options`, `picture-tool-earlier-option` and
  `workbook-name-refused` (`scenarios/s76_pictures_and_workbooks.py`). Each answer comes
  from the tool, so no vendor is asked.
  - A background removed inside a box keeps the photo's size and is see-through outside
    the box. `lib/png.py` reads the picture back.
  - The picture tool's answer to a model it does not have lists `nano-banana-3`.
  - A call that names `nano-banana`, the option released installs hold, is taken. Both picture calls
    also name an aspect ratio no list has, so the tool refuses them before any vendor
    is asked, with a key or without one.
  - A new workbook named `.xls` is refused with the name to use, and nothing is saved.

## Adding a scenario

A file under `scenarios/`, or a function in one. It takes the run's context and drives
the install through one of these:

- `ctx.owner`, a signed-in person: routes and the dashboard's socket.
- A `Key`, a person's API key: a headless turn, a task, files and notifications, nothing
  else.

It checks structure, never a model's words:

```python
from lib.chat import script
from lib.scenario import check, scenario
from run import ENGINES

@scenario("my-behaviour", needs=("turn-claude",))
def my_behaviour(ctx):
    """One line: what a person gets."""
    engine, model = ENGINES["claude"]
    prompt = "Run it. " + script({"tool": "shell", "input": {"command": "echo hi"}}, {"text": "Done."})
    chat = ctx.owner.chat(ctx.agent, engine=engine, model=model, text=prompt)
    try:
        chat.wait_done()
        rows = chat.rows()
    finally:
        chat.close()
    check(rows[-1]["role"] == "assistant", "the turn ended with an answer")
```

- `needs` skips it when what it builds on did not pass.
- `known="..."` with `known_match="<the failure's text>"` marks a product bug known here.
  A failure carrying that text reports `known` and stops a release. Any other failure stays
  `fail`, and a pass reports `fixed`.
- `changes_with="<the planned change>"` names what will change the expectation.
- `needs_rig=True` is for anything that installs or restarts something on the machine.

To iterate, run only yours against the install that is up: `--no-wipe --only my-behaviour`.

A check shows it can fail through a `broken` argument, run under `--no-wipe --only <name>
--inject broken-check` on an install whose scripted layer passed. Without `--only`, a check
that passed is carried, and one whose needs have no pass is skipped. So the report turns red
with no broken form run. A broken run records no pass.

A form that makes the setup wrong (a bound of 0, an engine ended) needs nothing else. One
that must make the product wrong edits the server's own code in its container
(`ctx.break_product`). `ctx.mend_product` recreates the container from its image.

`script(..., after_cut=[...])` gives a model steps for after the platform told it its turn
was cut. The steps are counted from those words. So the model does what the words ask and
repeats no call by itself.

## What runs where

`install/` runs on the machine under test, and every `.sh` script there sources `guard.sh`
before anything else. A test of these scripts fakes every command that acts on a host:
`docker`, `systemctl`, `loginctl`, `sudo`, `fuser` and `ip`. A fake `HOME` isolates
nothing from a service manager or a container engine.
