"""Exec-env v2 — Bash command-policy invariants + deny-regression net.

Covers the rewrite of ``_check_bash`` (dangerous-deny + unwrap-recurse +
unknown→ask + destructive flag). Written as the regression net the pre-impl
audit flagged as MISSING: the catastrophe guard (``_DANGEROUS_PATTERNS``) had
ZERO test coverage, so the rewrite could otherwise silently break it — most
dangerously for wrapped / substituted commands, where quotes/parens defeat a
single raw-string scan (``bash -c "rm -rf /"``, ``$(rm -rf /)``).
"""

import sys

import pytest

from tests._paths import PROXY_DIR as _PROXY_DIR
from tests._timing import bound

if str(_PROXY_DIR) not in sys.path:
    sys.path.insert(0, str(_PROXY_DIR))

from auth.path_policy import SecurityContext, check_tool_access
from core import placement


def _ctx(role="manager", username="alice", agent="personal-assistant",
         is_admin_agent=False) -> SecurityContext:
    return SecurityContext(role=role, username=username, agent=agent,
                           is_admin_agent=is_admin_agent)


def _d(command: str, ctx: SecurityContext | None = None):
    decision, _ = check_tool_access("Bash", {"command": command}, ctx or _ctx())
    return decision


# ===== Catastrophe guard — bare AND wrapped (the BLOCKER-1 regression net) =====

class TestDangerousPatternsSurviveUnwrap:
    BARE = [
        "rm -rf /", "rm -rf ~", ":(){ :|:& };:", "dd if=/dev/zero of=/dev/sda",
        "cat /etc/shadow", "echo x > /dev/sda", "insmod evil.ko",
    ]

    @pytest.mark.parametrize("cmd", BARE)
    def test_bare_dangerous_denied(self, cmd):
        assert not _d(cmd).allowed, f"bare dangerous allowed: {cmd}"

    @pytest.mark.parametrize("inner", [
        "rm -rf /", ":(){ :|:& };:", "dd if=/dev/zero of=/dev/sda",
    ])
    def test_bash_c_wrapped_dangerous_denied(self, inner):
        # The quote defeats the raw rm-rf regex — only unwrap+recurse catches it.
        assert not _d(f'bash -c "{inner}"').allowed, f"bash -c evaded: {inner}"
        assert not _d(f"sh -c '{inner}'").allowed
        assert not _d(f'bash -lc "{inner}"').allowed

    def test_eval_wrapped_dangerous_denied(self):
        assert not _d('eval "rm -rf /"').allowed
        assert not _d("eval rm -rf /").allowed

    def test_timeout_wrapped_dangerous_denied(self):
        assert not _d("timeout 5 rm -rf /").allowed
        assert not _d("timeout 5 bash -c 'rm -rf /'").allowed

    def test_substitution_inner_dangerous_denied(self):
        assert not _d("echo $(rm -rf /)").allowed
        assert not _d("echo `rm -rf /`").allowed

    def test_dangerous_denied_for_admin_role_nonadmin_agent(self):
        # Non-admin AGENT → no fast-path → dangerous applies even to an admin USER.
        assert not _d("rm -rf /", _ctx(role="admin")).allowed

    def test_nesting_depth_capped(self):
        # Pathological nesting → denied (depth cap), never an unbounded recurse.
        # Each `eval` recurses one level; 10 exceeds _MAX_BASH_DEPTH (8).
        assert not _d("eval " * 10 + "echo hi").allowed


# ===== Universal catastrophe floor — applies EVEN to admin-on-admin agents =====

class TestAdminFloorUniversal:
    """The irreversible-catastrophe floor (_DANGEROUS_PATTERNS) applies even to an
    admin-on-admin agent (the highest-value prompt-injection target), recursively
    so wrapped/substituted forms are caught too — while the admin keeps full
    tier / cross-user-path / no-prompt freedom for everything else."""

    def _admin(self):
        return _ctx(role="admin", is_admin_agent=True)

    @pytest.mark.parametrize("cmd", [
        "rm -rf /", ":(){ :|:& };:", "dd if=/dev/zero of=/dev/sda",
        'bash -c "rm -rf /"', "echo $(rm -rf /)", "timeout 5 rm -rf /",
        # Forms the raw scan alone missed: the bare root only exists after
        # the continuation is joined; a newline after the root; a space or a
        # quote before /etc/shadow is not a word boundary.
        "rm -rf \\\n/", "rm -rf /\nls", "cat /etc/shadow", 'cat "/etc/shadow"',
        "cat <<EOF\n$(rm -rf /)\nEOF",
    ])
    def test_catastrophe_denied_for_admin_agent(self, cmd):
        assert not _d(cmd, self._admin()).allowed, f"admin agent ran catastrophe: {cmd}"

    @pytest.mark.parametrize("cmd", [
        "rm -rf /tmp/build", "rm -rf ./dist", "cat /etc/shadowfax",
        "cat /var/lib/etc/shadow", "rm -rf ~/.cache",
        # A heredoc DATA body is inert even when a line of it looks like
        # the catastrophe: the segment scan never sees data lines.
        "cat > /tmp/n.txt <<'EOF'\nrm -rf /\nEOF",
    ])
    def test_floor_lookalikes_still_run_for_admin_agent(self, cmd):
        assert _d(cmd, self._admin()).allowed, f"admin agent blocked on lookalike: {cmd}"

    @pytest.mark.parametrize("cmd", [
        "docker ps",                              # admin-tier — role-gate skipped
        "cat /users/bob/workspace/secret",        # cross-user — path skipped for admin
        "rm /users/alice/workspace/f.txt",        # destructive but NOT catastrophe
        "kubectl get pods",                       # unknown — allowed (not a prompt)
    ])
    def test_normal_ops_unrestricted_for_admin_agent(self, cmd):
        assert _d(cmd, self._admin()).allowed, f"admin agent blocked on normal op: {cmd}"


class TestRecursiveDeleteFloor:
    """The root or home as one operand among others, and the flag spellings
    the first form missed (``rm -rf / x`` reached the tier and asked)."""

    def _admin(self):
        return _ctx(role="admin", is_admin_agent=True)

    @pytest.mark.parametrize("cmd", [
        "rm -rf / x", "rm -Rf /", "rm -fR / x", "rm -rfv /", "rm -frv / x",
        "rm -rf --no-preserve-root /", "rm -rf x /", "rm -rf '/'", 'rm -rf "/" x',
        "rm -rf ~ x", "rm -rf ~/", "rm -rf ~/*", "rm -rf -- /", "sudo rm -rf / x",
        "rm\t-rf\t/\tx", "rm -rf / 2>/dev/null", "bash -c 'rm -rf / x'",
        "rm --recursive --force / x", "rm -rf /*", "rm -rf /*/", "rm -rf /**",
        "rm -rf /*/* x", "rm -rf /*.*", "rm -rf '/*/'", "rm -rf ~/*/",
    ])
    def test_a_root_or_home_operand_is_refused(self, cmd):
        assert not _d(cmd).allowed, cmd
        assert not _d(cmd, self._admin()).allowed, cmd

    @pytest.mark.parametrize("cmd", [
        "rm -rf /tmp/x", "rm -rf ./ x", "rm -rf x/ y", "rm -rf ~/x", "rm -rf ~/.cache",
        "rm -rf ~user", "rm -rf /x y", "farm -rf / x", 'rm -rf "$d" x',
        "rm -rf /tmp/*", "rm -rf ~/.cache/*", "rm -rf ./*/", "rm -rf x/*/",
        "rm -rf build && ls /", "rm -rf build; cd /", "rm -rf x || echo /",
        "rm -rf dist | tee /", "rm -rf build & cd /", "rm -rf node_modules # then cd /",
        "rm -rf x 2>/dev/null; ls ~", "rm -rf a\nls /",
        "cat > /tmp/n.txt <<'EOF'\nrm -rf /\nEOF",
    ])
    def test_the_lookalikes_pass_the_floor(self, cmd):
        assert _d(cmd, self._admin()).allowed, cmd

    def test_a_long_command_is_judged_in_linear_time(self):
        """The gate runs on the event loop: 64 KB of `rm` words must not
        take the quadratic path an unbounded operand run does."""
        import time

        from auth import path_shell
        pattern = path_shell._DANGEROUS_PATTERNS[0][0]
        for text in ("rm -rf " * 9400, "rm -rf x " * 7300):
            t0 = time.monotonic()
            pattern.search(text)
            assert time.monotonic() - t0 < bound(0.5)


class TestSshRemoteFloor:
    """The host-state patterns (a /proc or /sys write, a kernel module) judge
    the host a command runs on: the words an ``ssh`` sends to another host
    ask (destructive) instead of being refused, while every catastrophe,
    and every part this host runs, stays refused."""

    def _admin(self):
        return _ctx(role="admin")

    def test_the_split_names_the_host_state_patterns(self):
        from auth import path_shell
        assert [r for _, r in path_shell._HOST_STATE_PATTERNS] == [
            "Write to /proc blocked", "Write to /sys blocked", "Kernel module operations blocked"]
        assert not set(map(id, path_shell._HOST_STATE_PATTERNS)) & set(
            map(id, path_shell._CATASTROPHE_PATTERNS))

    @pytest.mark.parametrize("cmd", [
        "ssh forge-box 'echo 1 > /sys/class/block/sda/device/rescan'",
        "ssh h -p 2222 'echo 1 > /sys/x'",
        "ssh -i k -J jump user@h 'modprobe nbd'",
        "ssh h 'echo 1 > /proc/sys/vm/drop_caches'",
        "ssh h '$(echo 1 > /sys/x)'",
        "ssh a \"ssh b 'echo 1 > /proc/x'\"",
        "timeout 5 ssh h 'echo 1 > /sys/x'",
        "for h in a b; do ssh $h 'modprobe nbd'; done",
        "ssh -vp 2222 h 'echo 1 > /sys/x'",
    ])
    def test_a_remote_host_state_write_asks(self, cmd):
        d = _d(cmd, self._admin())
        assert d.allowed and d.destructive, (cmd, d.reason)
        assert d.permission_tier == "admin", cmd

    @pytest.mark.parametrize("cmd", [
        'ssh h "echo 1" > /sys/x',
        'ssh h "$(echo 1 > /sys/x)"',
        "ssh h \"`echo 1 > /sys/x`\"",
        "ssh -o 'ProxyCommand=sh -c \"echo 1 > /sys/x\"' h true",
        "ssh -vo 'ProxyCommand=sh -c \"echo 1 > /proc/x\"' h true",
        "ssh h -o 'LocalCommand=echo 1 > /sys/x' true",
        "ssh h bash <<'EOF'\necho 1 > /sys/x\nEOF",
        "ssh h 'rm -rf /'",
        "ssh h 'echo 1 > /dev/sda'",
        "ssh h 'echo 1 > /sys/x",
        "bash -c \"ssh h 'echo 1 > /sys/x'\"",
        "sudo ssh h 'modprobe nbd'",
        "cat <<'EOF' | bash\necho 1 > /sys/x\nEOF",
        "cat <<'EOF' | sh\necho 1 > /proc/x\nEOF",
        "'bash' <<'EOF'\necho 1 > /sys/x\nEOF",
        "$SHELL <<'EOF'\necho 1 > /sys/x\nEOF",
        "cat <<'EOF' | bash\nmodprobe x\nEOF",
        "busybox sh -c 'echo 1 > /sys/x'",
        "echo 1 > /sys/x; ssh h ls",
    ])
    def test_what_this_host_runs_stays_refused(self, cmd):
        assert not _d(cmd, self._admin()).allowed, cmd
        assert not _d(cmd, _ctx(role="admin", is_admin_agent=True)).allowed, cmd

    def test_a_plain_remote_command_is_not_destructive(self):
        for cmd in ("ssh h ls -la /sys", "ssh h cat /proc/cpuinfo", "ssh -t h"):
            d = _d(cmd, self._admin())
            assert d.allowed and not d.destructive and d.permission_tier == "admin", cmd

    def test_ssh_keeps_its_role_gate(self):
        assert not _d("ssh h 'echo 1 > /sys/x'", _ctx(role="manager")).allowed
        d = _d("ssh h 'echo 1 > /sys/x'", _remote_ctx())
        assert d.allowed and d.destructive

    def test_an_admin_agent_runs_it_on_the_floor_alone(self):
        d = _d("ssh h 'echo 1 > /sys/x'", _ctx(role="admin", is_admin_agent=True))
        assert d.allowed and d.permission_tier == "admin"

    def test_a_remote_command_is_not_judged_against_this_machines_paths(self):
        d = _d("ssh other 'cat ~/.oto-dock/satellite.conf'",
               _remote_ctx("admin", "root", "ops", is_admin_agent=True))
        assert d.allowed

    def test_a_joined_line_in_the_remote_command_still_asks(self):
        d = _d("ssh h 'echo 1 >\\\n/sys/x'", self._admin())
        assert d.allowed and d.destructive


# Spelled from parts: a shell line that names one is refused by the floor
# itself, so a grep for these finds the patterns, never the tests.
_SYSRQ = "/proc/" + "sysrq-" + "trigger"
_POWER = "/sys/power/" + "state"


def _machine(*, full: bool, role="manager", kind=placement.KIND_ADMIN_REMOTE,
             is_admin_agent=False) -> SecurityContext:
    return SecurityContext(
        role=role, username="alice", agent="head", is_admin_agent=is_admin_agent,
        placement=placement.PlacementCapabilities(
            kind=kind, machine_id="office-pc", home_dir="/home/office", os_user="office",
            agents_dir="/home/office/.oto-dock/agents", os="linux", allow_full_fs=full,
            claude_runtime_root="/tmp/claude-1000"),
    )


class TestHostStateOnAFullAccessMachine:
    """A /proc or /sys write and a kernel-module command refuse on the local
    sandbox and on a machine with home-only access; on a machine paired with
    full filesystem access they ask (destructive) for the roles the admin
    tier admits there, and an admin on an admin agent runs them."""

    HOST_STATE = [
        "echo 1 > /sys/class/block/sda/device/rescan",
        "echo 3 > /proc/sys/vm/drop_caches",
        "modprobe nbd",
        "sudo rmmod nbd",
        "bash -c 'echo 1 > /sys/x'",
        "echo $(echo 1 > /sys/x)",
        "cat <<'EOF' | bash\necho 1 > /sys/x\nEOF",
        "echo 1 >\\\n/sys/x",
        "( echo 1 > /proc/x )",
        "find /tmp -name x -exec sh -c 'echo 1 > /sys/x' \\;",
        # Spellings the raw patterns cannot see, judged on the parsed target.
        'echo 1 > "/sys/class/x"',
        "echo 1 > /tmp/../sys/x",
        "echo 1 >& /sys/x",
        "echo 1 >| /sys/x",
        "echo 1 | tee /sys/x",
        "cp /tmp/x /proc/sys/vm/swappiness",
    ]

    @pytest.mark.parametrize("cmd", HOST_STATE)
    @pytest.mark.parametrize("ctx", [
        _ctx(),
        _ctx(role="admin", is_admin_agent=True),
        _machine(full=False),
        _machine(full=False, role="admin", is_admin_agent=True),
        _machine(full=False, kind=placement.KIND_USER_REMOTE, role="editor"),
        _machine(full=True, role="viewer"),
        _machine(full=True, role="contributor"),
    ], ids=["local", "local-admin-agent", "limited", "limited-admin-agent",
            "limited-user-paired", "full-viewer", "full-contributor"])
    def test_it_is_refused_where_it_does_not_ask(self, cmd, ctx):
        d = _d(cmd, ctx)
        assert not d.allowed, (cmd, d)
        assert "blocked" in d.reason, d.reason

    @pytest.mark.parametrize("cmd", HOST_STATE)
    @pytest.mark.parametrize("ctx", [
        _machine(full=True),
        _machine(full=True, role="editor"),
        _machine(full=True, role="admin"),
        _machine(full=True, kind=placement.KIND_USER_REMOTE, role="editor"),
    ], ids=["manager", "editor", "admin", "user-paired-editor"])
    def test_it_asks_on_a_full_access_machine(self, cmd, ctx):
        d = _d(cmd, ctx)
        assert d.allowed and d.destructive, (cmd, d.reason)

    @pytest.mark.parametrize("cmd", HOST_STATE)
    def test_an_admin_agent_runs_it_on_a_full_access_machine(self, cmd):
        d = _d(cmd, _machine(full=True, role="admin", is_admin_agent=True))
        assert d.allowed and d.permission_tier == "admin", (cmd, d.reason)

    def test_the_pairing_toggle_decides_at_the_next_command(self):
        from dataclasses import replace
        on = _machine(full=True)
        assert _d("modprobe nbd", on).allowed
        off = replace(on, placement=replace(on.placement, allow_full_fs=False))
        assert not _d("modprobe nbd", off).allowed

    def test_the_rest_of_the_floor_holds_there(self):
        for cmd in ("rm -rf /", "dd if=/dev/zero of=/dev/sda", "cat /etc/shadow",
                    ":(){ :|:& };:"):
            assert not _d(cmd, _machine(full=True)).allowed, cmd
            assert not _d(cmd, _machine(full=True, role="admin", is_admin_agent=True)).allowed


class TestTheTwoTargetsEndTheHost:
    """A write to the kernel's SysRq trigger or the system power state ends
    the machine or the satellite running the session: refused on every host,
    over ``ssh``, and for an admin on an admin agent."""

    WRITES = [
        f"echo b > {_SYSRQ}",
        f"echo b >{_SYSRQ}",
        f"echo b >> '{_SYSRQ}'",
        f'echo mem >"{_POWER}"',
        f"echo mem >| {_POWER}",
        f"printf b &> {_SYSRQ}",
        f"echo b 1> {_SYSRQ}",
        f"echo b | tee {_SYSRQ}",
        f"echo mem | sudo tee -a /tmp/log {_POWER} > /dev/null",
        f"dd if=/tmp/b of={_SYSRQ}",
        f"cp /tmp/mem {_POWER}",
        f"install -m 644 /tmp/b '{_SYSRQ}'",
        f"mv /tmp/mem {_POWER}; echo done",
        f"rsync /tmp/mem {_POWER}",
        f"echo b > //proc//./{_SYSRQ.rsplit('/', 1)[1]}",
        f"echo b > /proc/1/root{_SYSRQ}",
        "cd /proc && echo b > " + _SYSRQ.rsplit("/", 1)[1],
        "echo mem > /sys/kernel/../power/" + "state",
        "echo mem > /sys//power/./" + "state",
        f"sudo sh -c 'echo b > {_SYSRQ}'",
        f"bash <<'EOF'\necho b > {_SYSRQ}\nEOF",
        f"echo $(echo b > {_SYSRQ})",
        f"ssh h 'echo b > {_SYSRQ}'",
        f"ssh h 'echo mem | sudo tee {_POWER}'",
        f"echo b >& {_SYSRQ}",
        f"echo b >&{_SYSRQ}",
        "echo mem > /tmp/../" + _POWER[1:],
        "cp /tmp/mem /tmp/../" + _POWER[1:],
        "> /s''ys/power/" + "state",
        "echo b > '/proc/'" + _SYSRQ.rsplit("/", 1)[1],
        "echo mem > /sys/pow\\er/" + "state",
    ]

    @pytest.mark.parametrize("cmd", WRITES)
    @pytest.mark.parametrize("ctx", [
        _ctx(role="admin"),
        _ctx(role="admin", is_admin_agent=True),
        _machine(full=False),
        _machine(full=True),
        _machine(full=True, role="admin", is_admin_agent=True),
    ], ids=["local", "local-admin-agent", "limited", "full", "full-admin-agent"])
    def test_a_write_is_refused_everywhere(self, cmd, ctx):
        from auth import path_shell
        d = _d(cmd, ctx)
        assert not d.allowed, (cmd, d)
        assert d.reason.endswith(path_shell._ENDS_THE_HOST_REASON), d.reason

    @pytest.mark.parametrize("cmd", [
        f"cat {_POWER}",
        f"ls -l {_SYSRQ}",
        "grep -rn " + _SYSRQ.rsplit("/", 1)[1] + " docs/",
        f"cp {_POWER} /tmp/state.txt",
        f"ln -s {_SYSRQ} /tmp/trigger-link",
        "echo x > /tmp/power/" + "state",
        f"echo x > {_SYSRQ}.md",
        f"echo x > {_POWER}s",
        "echo x > ~/notes/power-state.md",
        "echo x > ~/notes/" + _SYSRQ.rsplit("/", 1)[1],
        "echo x | tee /proc/self/fd/2",
    ])
    def test_a_read_or_a_lookalike_passes_the_floor(self, cmd):
        d = _d(cmd, _machine(full=True))
        assert d.allowed, (cmd, d.reason)
        # A write under /proc or /sys still asks there.
        assert d.destructive == cmd.startswith(("echo x > /proc/", "echo x > /sys/")), (cmd, d)

    def test_the_target_matcher_is_a_catastrophe(self):
        from auth import path_shell
        reasons = [r for _, r in path_shell._CATASTROPHE_PATTERNS]
        assert reasons.count(path_shell._ENDS_THE_HOST_REASON) == 1
        assert path_shell._DANGEROUS_PATTERNS == (
            path_shell._CATASTROPHE_PATTERNS + path_shell._HOST_STATE_PATTERNS)

    def test_a_long_command_is_judged_in_linear_time(self):
        import time

        from auth import path_shell
        patterns = [p for p, r in path_shell._CATASTROPHE_PATTERNS
                    if r == path_shell._ENDS_THE_HOST_REASON]
        long_token = "a/" * 120 + "b"
        for text in (("cp " + long_token + " ") * 250,
                     ("tee " + long_token + " ") * 250,
                     "> /sys/" * 9000,
                     ("cp /sys" + "/" * 300 + " power ") * 150,
                     ("> /sys/power" + "/" * 900 + "x ") * 60):
            for pattern in patterns:
                t0 = time.monotonic()
                pattern.search(text)
                assert time.monotonic() - t0 < bound(0.5)


_OTHER = "/users/bob/workspace/x"
_SYSCTL_REFUSED = ("Bash denied: sysctl changes the computer's own settings, which this "
                   "session may not change.")


class TestSudoIsJudgedAsItsCommand:
    """A command run through ``sudo`` is judged as that command (its paths,
    the floor, the role gate), never below "ask"; the ssh reader leaves an
    ssh behind ``sudo`` in this host's text."""

    @pytest.mark.parametrize("cmd", [
        f"sudo cat {_OTHER}", f"sudo -u root cat {_OTHER}", f"sudo -Hu postgres cat {_OTHER}",
        f"sudo --user=postgres cat {_OTHER}", f"sudo --user postgres cat {_OTHER}",
        f"sudo -n -- cat {_OTHER}", f"sudo -g adm -C 5 cat {_OTHER}", f"sudo FOO=1 cat {_OTHER}",
        f"sudo -s cat {_OTHER}", f"sudo -iu postgres cat {_OTHER}", f"sudo -e {_OTHER}",
        f"sudoedit {_OTHER}", f"sudo --edit {_OTHER}",
    ])
    def test_the_inner_command_s_paths_are_checked(self, cmd):
        d = _d(cmd)
        assert not d.allowed and _OTHER in d.reason, (cmd, d)

    def test_an_inner_path_outside_the_home_is_refused_on_a_computer_paired_for_its_home(self):
        home = _machine(full=False, kind=placement.KIND_USER_REMOTE, role="editor")
        d = _d("sudo cat /var/log/syslog", home)
        assert not d.allowed and "outside the OS user's home directory" in d.reason, d
        d = _d("sudo cat /var/log/syslog", _machine(full=True, role="editor"))
        assert d.allowed and d.permission_tier == "ask", d

    @pytest.mark.parametrize("inner", [
        "docker ps", "systemctl restart nginx", "journalctl -u nginx", "apt-get install -y jq",
    ])
    def test_the_role_gate_holds_behind_sudo(self, inner):
        for role in ("viewer", "contributor"):
            d = _d(f"sudo {inner}", _machine(full=True, role=role))
            assert not d.allowed and "restricted to manager / editor / admin" in d.reason, (role, d)
        for role in ("editor", "manager"):
            d = _d(f"sudo -n {inner}", _machine(full=False, role=role))
            assert d.allowed and d.permission_tier == "admin", (role, d)

    @pytest.mark.parametrize("cmd", [
        "sudo ls", "sudo cat f.txt", "sudo -u postgres psql", "sudo -k ls", "sudo -E env",
        "sudo", "sudo -s", "sudo -i", "sudo -l", "sudo -v", "sudo -l cat f.txt",
    ])
    def test_no_form_runs_below_ask(self, cmd):
        from auth import path_shell
        d = _d(cmd)
        assert d.allowed and path_shell._TIER_ORDER[d.permission_tier] >= path_shell._TIER_ORDER["ask"], (cmd, d)

    def test_an_ssh_behind_sudo_stays_this_host_s_text(self):
        from auth import path_shell_remote, path_shell_segments
        assert path_shell_remote.remote_command("sudo ssh h 'modprobe nbd'") is None
        assert path_shell_remote.remote_command("timeout 5 ssh h 'modprobe nbd'") == "modprobe nbd"
        base = path_shell_segments.RUNNER_WRAPPERS
        assert base <= path_shell_remote._PREFIX_WRAPPERS and base <= path_shell_segments._PREFIX_WRAPPERS
        d = _d("sudo ssh h 'modprobe nbd'", _ctx(role="admin"))
        assert not d.allowed and "Kernel module" in d.reason


class TestSysctlWritesTheComputersSettings:
    """A ``sysctl`` that sets a value writes the computer's settings under
    /proc/sys: refused with its own sentence where the floor refuses host
    state, destructive where the host lets it ask; a read keeps "ask"."""

    WRITES = [
        "sysctl -w vm.swappiness=10", "sysctl vm.swappiness=10", "sysctl -w net/ipv4/ip_forward=1",
        "sysctl -q -w a.b=1 c.d=2", "sysctl -p", "sysctl -p /etc/sysctl.d/99-x.conf",
        "sysctl --system", "sysctl --load=/etc/sysctl.conf", "sudo sysctl -w vm.swappiness=10",
        "sudo -n sysctl -w vm.swappiness=10", "/sbin/sysctl -w vm.swappiness=10",
    ]

    @pytest.mark.parametrize("cmd", WRITES)
    @pytest.mark.parametrize("ctx", [
        _ctx(),
        _ctx(role="admin", is_admin_agent=True),
        _machine(full=False),
        _machine(full=False, kind=placement.KIND_USER_REMOTE, role="editor"),
        _machine(full=True, role="contributor"),
        _machine(full=True, role="viewer"),
    ], ids=["local", "local-admin-agent", "limited", "limited-user-paired", "full-contributor",
            "full-viewer"])
    def test_it_is_refused_where_the_floor_refuses_host_state(self, cmd, ctx):
        d = _d(cmd, ctx)
        assert not d.allowed and d.reason == _SYSCTL_REFUSED, (cmd, d)

    @pytest.mark.parametrize("cmd", WRITES)
    def test_it_asks_where_the_host_lets_host_state_ask(self, cmd):
        for ctx in (_machine(full=True), _machine(full=True, role="editor")):
            d = _d(cmd, ctx)
            assert d.allowed and d.destructive, (cmd, d)
        d = _d(cmd, _machine(full=True, role="admin", is_admin_agent=True))
        assert d.allowed and d.permission_tier == "admin", (cmd, d)

    @pytest.mark.parametrize("cmd", ["sysctl -qp", "sysctl -ep /etc/sysctl.d/99-x.conf",
                                     "sudo sysctl -pq"])
    def test_a_cluster_that_holds_p_loads_settings(self, cmd):
        d = _d(cmd)
        assert not d.allowed and d.reason == _SYSCTL_REFUSED, (cmd, d)

    @pytest.mark.parametrize("cmd", [
        "sysctl -n kernel.hostname", "sysctl -a", "sysctl kernel.hostname", "sysctl -r 'vm.*' -a",
    ])
    def test_a_read_keeps_ask(self, cmd):
        for ctx in (_ctx(), _machine(full=False)):
            d = _d(cmd, ctx)
            assert d.allowed and d.permission_tier == "ask" and not d.destructive, (cmd, d)


_TRAP = "trap 'rm -f \"$tmp\"' EXIT"
_CLEANUP = "cleanup() { rm -rf \"$tmp\"; }; trap cleanup EXIT"
_CLEANUP_LINES = "cleanup() {\n  rm -rf \"$tmp\"\n}\ntrap cleanup EXIT"


def _codex(cmd: str) -> str:
    import shlex
    return shlex.join(["/bin/bash", "-lc", cmd])


class TestFunctionsAliasesAndWrappersRunWhatTheyName:
    """Whatever shell form names a command (a function's body, an alias's
    value, a wrapper) the command is judged at its own tier, with its paths
    and the role gate; a call of a name the same command defines is judged
    as the word it is. ``trap`` keeps its structural reading, and no body is
    exempt by what it does."""

    ABOVE_THE_ROLE = [
        "f() { docker ps; }; f", "function f { docker ps; }; f", "function f() { docker ps; }; f",
        "f() {\n  docker ps\n}\nf", "f() ( docker ps ); f", "f(){ docker ps; }",
        "alias d='docker ps'; d", "alias d='docker ps'",
        "watch docker ps", "watch -n 5 'docker ps'", "flock /tmp/lock docker ps",
        "flock -n /tmp/lock -c 'docker ps'", "script -q -c 'docker ps' /dev/null",
        "script -q /dev/null docker ps", "busybox sh -c 'docker ps'",
        "timeout -s KILL 5 docker ps", "env -u X docker ps", "exec -a name docker ps",
        "stdbuf -o L docker ps", "ionice -c idle docker ps", "xargs -I X docker ps",
    ]

    @pytest.mark.parametrize("cmd", ABOVE_THE_ROLE)
    def test_a_command_above_the_role_is_refused_in_whatever_form_names_it(self, cmd):
        d = _d(cmd)
        assert not d.allowed and "'docker' requires platform admin role" in d.reason, (cmd, d)
        d = _d(cmd, _machine(full=True, role="viewer"))
        assert not d.allowed and "restricted to manager / editor / admin" in d.reason, (cmd, d)

    @pytest.mark.parametrize("cmd", [
        f"f() {{ cat {_OTHER}; }}; f", f"alias c='cat {_OTHER}'", f"watch -n 1 cat {_OTHER}",
        f"flock /tmp/lock cat {_OTHER}", f"script -c 'cat {_OTHER}' /dev/null",
        f"busybox cat {_OTHER}", f"env -u X cat {_OTHER}", f"timeout -s KILL 5 cat {_OTHER}",
        f"xargs -E END cat {_OTHER}", f"stdbuf -o L cat {_OTHER}", f"ionice -c idle cat {_OTHER}",
        f"time -f %e cat {_OTHER}", f"exec -a name cat {_OTHER}",
    ])
    def test_the_inner_command_s_paths_are_checked(self, cmd):
        d = _d(cmd)
        assert not d.allowed and _OTHER in d.reason, (cmd, d)

    @pytest.mark.parametrize("cmd", [
        "f() { cat f.txt; }", "function f { cat f.txt; }", "function f() { cat f.txt; }",
        "f() {\n  cat f.txt\n}", "f() ( cat f.txt )",
        "timeout -s KILL 5 cat f.txt", "env -u X cat f.txt", "xargs -I X cat X",
    ])
    def test_a_form_that_only_reads_runs_at_read(self, cmd):
        d = _d(cmd)
        assert d.allowed and d.permission_tier == "read", (cmd, d)

    # Calls of names the check knows, each answered by its own rule
    # somewhere in the matrix: a path, the role gate, the checks folder, the
    # machine's own files, the destructive mark, a tier above read; and
    # calls of names it has no tier for, bare, with a word, with an input
    # from a file or a pipe, with its output redirected or piped.
    KNOWN_CALLS = [
        ("cat", f"cat {_OTHER}"), ("cat", "cat /home/office/.oto-dock/satellite.conf"),
        ("head", f"head -n 1 {_OTHER}"), ("grep", f"grep x {_OTHER}"),
        ("ls", "ls /users/bob/workspace"), ("cp", f"cp f.txt {_OTHER}"),
        ("cp", "cp f.txt /home/office/.oto-dock/satellite.conf"), ("mv", f"mv f.txt {_OTHER}"),
        ("tee", f"tee {_OTHER}"), ("touch", "touch /config/checks/c.md"),
        ("rm", "rm -rf /users/alice/workspace/build"), ("chmod", f"chmod 600 {_OTHER}"),
        ("sed", f"sed -i s/a/b/ {_OTHER}"), ("awk", "awk '{print > \"/users/bob/workspace/x\"}' f.txt"),
        ("find", "find /users/bob -delete"), ("docker", "docker ps"),
        ("systemctl", "systemctl restart nginx"), ("journalctl", "journalctl -u nginx"),
        ("apt-get", "apt-get install -y jq"), ("ssh", "ssh deploy@server.lan uptime"),
        ("curl", "curl https://example.com"), ("git", "git push"), ("python3", "python3 x.py"),
        ("cd", "cd /users/bob/workspace"), ("rsync", f"rsync -a f.txt {_OTHER}"),
        ("sort", f"sort -o {_OTHER} f.txt"),
    ]
    UNKNOWN_CALLS = [
        ("deploy", "deploy"), ("perl", "perl"), ("crontab", "crontab"), ("deploy", f"deploy {_OTHER}"),
        ("deploy", "deploy < f.txt"), ("deploy", "cat f.txt | deploy"), ("deploy", "deploy | cat"),
        ("deploy", f"deploy > {_OTHER}"), ("deploy", "./deploy"), ("deploy", "command deploy"),
        ("deploy", "timeout 5 deploy"), ("deploy", "cat f.txt | while read l; do deploy; done"),
    ]
    DEFINITIONS = [
        "{n}() {{ echo hi; }}; ", "{n} () {{ echo hi; }}; ", "function {n} {{ echo hi; }}; ",
        "function {n}() {{ echo hi; }}; ", "{n}() ( echo hi ); ", "{n}() {{\n  echo hi\n}}\n",
        "alias {n}='echo hi'; ",
    ]
    # More ways a command makes or takes back a definition before the call
    # (``{c}``: the name where the command uses it, never renamed).
    OTHER_WAYS = [
        "{n}()\n{{\n  cat f.txt\n}}\n", "{n}() {{ cat f.txt; }} && ", "{n}() {{ cat f.txt; }} || true; ",
        "sleep 1 & {n}() {{ cat f.txt; }}; ", "{n}() {{ cat f.txt; }} | true; ",
        "if true; then {n}() {{ cat f.txt; }}; fi; ", "g() {{ {n}() {{ cat f.txt; }}; }}; g; ",
        "{n}() {{ cat f.txt; }}; unset -f g; ", "{n}() {{ unset -f {c}; cat f.txt; }}; {c}; ",
        "{n}() {{ cat f.txt; }}; eval 'unset -f {c}'; ", "alias {n}='unset -f {c}'; ",
        "{n}() {{ cat f.txt; }}; cat <<EOF\nx\nEOF\n",
    ]

    @pytest.mark.parametrize("definition", DEFINITIONS + OTHER_WAYS)
    def test_a_call_of_a_defined_name_answers_as_the_same_call_undefined(self, definition):
        """The call is judged as the word it is: in every place of the
        matrix and in the admin's floor pass it answers exactly as the same
        command with the definition under another name. The body is judged
        where it stands, as that other name's body is. Only the name the
        definition gives is another; the command's other words stay."""
        from auth import path_shell
        from tests.auth.test_floor_corpus import _matrix
        places = {**_matrix(), "floor": _machine(full=True, role="admin", is_admin_agent=True)}
        compared = 0
        for name, ctx in places.items():
            for word, call in self.KNOWN_CALLS + self.UNKNOWN_CALLS:
                defined = path_shell._check_bash(definition.format(n=word, c=word) + call, ctx)
                other = path_shell._check_bash(definition.format(n="zz_other", c=word) + call, ctx)
                assert (defined.allowed, defined.reason, defined.permission_tier, defined.destructive) == (
                    other.allowed, other.reason, other.permission_tier, other.destructive), (
                    name, definition, call, defined, other)
                compared += 1
        assert compared == len(places) * len(self.KNOWN_CALLS + self.UNKNOWN_CALLS)

    def test_a_defined_known_name_keeps_its_own_refusals(self):
        for definition in self.DEFINITIONS:
            d = _d(definition.format(n="cat") + f"cat {_OTHER}")
            assert not d.allowed and _OTHER in d.reason, (definition, d)
            d = _d(definition.format(n="docker") + "docker ps")
            assert not d.allowed and "'docker' requires platform admin role" in d.reason, (definition, d)
            d = _d(definition.format(n="rm") + "rm -rf /users/alice/workspace/build")
            assert d.allowed and d.destructive, (definition, d)
            floor = _d(definition.format(n="cat") + "cat /home/office/.oto-dock/satellite.conf",
                       _machine(full=True, role="admin", is_admin_agent=True))
            assert not floor.allowed and "satellite.conf" in floor.reason, (definition, floor)

    def test_a_call_of_a_name_with_no_tier_asks_whatever_its_body_does(self):
        # A body that only reads, called with nothing handed to it: the call
        # asks, as the bare word does; the body's own commands are judged
        # where they stand.
        for cmd in ("f() { cat f.txt; }; f", "function f { cat f.txt; }; f", "f() ( cat f.txt ); f",
                    "f()\n{\n  cat f.txt\n}\nf", "f() { cat f.txt; } && f"):
            d = _d(cmd)
            assert d.allowed and d.permission_tier == "ask", (cmd, d)
        d = _d(f"f() {{ cat {_OTHER}; }}")
        assert not d.allowed and _OTHER in d.reason, d

    def test_an_alias_s_call_is_judged_as_the_word_it_is(self):
        # The alias's value is judged where it is defined, and its call as
        # the word it is.
        d = _d("alias ll='ls -la'; ll")
        assert d.allowed and d.permission_tier == "ask", d

    @pytest.mark.parametrize("cmd", [
        "script -qc 'docker ps' /dev/null", "script -qec 'docker ps' /dev/null",
        "script -qcdocker\\ ps /dev/null", "script --command='docker ps' -q /dev/null",
        "watch -tn 1 docker ps", "watch -tn1 'docker ps'", "flock -nw 5 /tmp/lock docker ps",
        "flock -nE 3 /tmp/lock -c 'docker ps'", "timeout -vs KILL 5 docker ps",
        "timeout -vk 5 10 docker ps", "env -iu X docker ps", "ionice -tc idle docker ps",
        "nice -n5 docker ps", "stdbuf -oL -eL docker ps", "xargs -tI X docker ps",
        "xargs -0n 1 docker ps", "time -pf %e docker ps",
    ])
    def test_an_option_cluster_leaves_the_inner_command_judged(self, cmd):
        d = _d(cmd, _machine(full=True, role="contributor"))
        assert not d.allowed and "restricted to manager / editor / admin" in d.reason, (cmd, d)
        inner = cmd.replace("docker ps", f"cat {_OTHER}").replace("docker\\ ps", f"cat\\ {_OTHER}")
        d = _d(inner)
        assert not d.allowed and _OTHER in d.reason, (inner, d)

    def test_one_reader_reads_the_options_as_getopt_does(self):
        from auth.path_shell_segments import Option, getopt_words, sudo_options
        # A value's word and where in it the value starts: the next word's start, or inside the cluster.
        assert getopt_words(["-qc", "ls", "/dev/null"], frozenset({"-c"})) == (
            [Option("-q", None), Option("-c", "ls", 1, 0)], 2)
        assert getopt_words(["-tn1", "ls"], frozenset({"-n"})) == (
            [Option("-t", None), Option("-n", "1", 0, 3)], 1)
        assert getopt_words(["--signal", "KILL", "--", "-x"], frozenset({"--signal"})) == (
            [Option("--signal", "KILL", 1, 0)], 3)
        assert getopt_words(["-ifoo", "x"], frozenset(), frozenset({"-i"})) == (
            [Option("-i", "foo", 0, 2)], 1)
        assert sudo_options(["-Hu", "postgres", "cat", "f"]) == (2, "run")
        assert sudo_options(["-iu", "postgres", "cat"]) == (2, "shell")

    @pytest.mark.parametrize("cmd", [
        "watch -n 5 ls", "flock /tmp/lock cat f.txt", "script -q -c 'ls' /dev/null",
        "script -q /dev/null ls", "busybox ls", "env -C /users/alice/workspace cat f.txt",
        "xargs -a list.txt cat", "time -o out.txt cat f.txt", "script -qc 'ls' /dev/null",
        "watch -tn 1 ls", "env -iC /users/alice/workspace cat f.txt", "xargs -ra list.txt cat",
    ])
    def test_a_wrapper_with_an_effect_the_reader_does_not_judge_never_runs_below_ask(self, cmd):
        d = _d(cmd)
        assert d.allowed and d.permission_tier == "ask", (cmd, d)

    def test_the_command_a_trap_keeps_answers_as_that_command_in_every_place(self):
        from auth import path_shell
        from tests.auth.test_floor_corpus import _matrix
        for name, ctx in _matrix().items():
            for cmd, kept in ((_TRAP, 'rm -f "$tmp"'), (_codex(_TRAP), 'rm -f "$tmp"'),
                              ("trap cleanup EXIT", "cleanup"), ("trap 'docker ps' EXIT", "docker ps")):
                d, own_line = path_shell._check_bash(cmd, ctx), path_shell._check_bash(kept, ctx)
                assert (d.allowed, d.reason, d.permission_tier, d.destructive) == (
                    own_line.allowed, own_line.reason, own_line.permission_tier,
                    own_line.destructive), (name, cmd, d, own_line)

    def test_a_cleanup_function_answers_as_its_body_and_a_call_of_its_name(self):
        # The trap runs the name, judged as the word it is; the body is
        # judged where it is defined.
        from auth import path_shell
        from tests.auth.test_floor_corpus import _matrix
        for name, ctx in _matrix().items():
            own_line = path_shell._check_bash('rm -rf "$tmp"; cleanup', ctx)
            for cmd in (_CLEANUP, _CLEANUP_LINES, _codex(_CLEANUP)):
                d = path_shell._check_bash(cmd, ctx)
                assert (d.allowed, d.reason, d.permission_tier, d.destructive) == (
                    own_line.allowed, own_line.reason, own_line.permission_tier,
                    own_line.destructive), (name, cmd, d, own_line)


class TestRedirectTargets:
    """``>&WORD`` writes both streams to WORD unless WORD is a descriptor or
    ``-``, and ``>|`` is a redirection past noclobber, never a pipe: both
    targets meet the path gate like ``>``'s."""

    @pytest.mark.parametrize("cmd", [
        "echo 1 >& /home/office/.oto-dock/satellite.conf",
        "echo 1 >&/home/office/.oto-dock/satellite.conf",
        "echo 1 >| /home/office/.oto-dock/satellite.conf",
    ])
    def test_the_target_meets_the_path_gate(self, cmd):
        d = _d(cmd, _machine(full=False, role="viewer"))
        assert not d.allowed and "satellite.conf" in d.reason, d.reason

    def test_a_noclobber_target_outside_the_tree_is_refused_locally(self):
        assert not _d("echo 1 >| /home/bob/x").allowed

    @pytest.mark.parametrize("cmd", ["ls 2>&1", "make >&2", "exec 3>&-", "ls >& 2"])
    def test_a_descriptor_is_not_a_file(self, cmd):
        from auth import path_shell
        assert path_shell._extract_redirect_targets(cmd) == []
        assert _d(cmd, _ctx(role="admin")).allowed


class TestALoneAmpersandEndsACommand:
    """A lone ``&`` sends the command before it to the background and ends
    it, as ``;`` does: the command after it is judged on its own. The ``&``
    of ``&&``, ``|&`` or a redirection, and one inside quotes, an unquoted
    ``${…}`` or a substitution, ends nothing; one inside arithmetic ends the
    command too."""

    FORMS = [
        "echo hi & docker ps", f"echo hi & cat {_OTHER}", "true & rm -rf /users/alice/workspace/build",
        "sleep 1 & curl https://example.com", "sleep 1 & wait", "ls & ls", "cat f.txt & cat g.txt",
        "npm run dev &", "make > /dev/null 2>&1 &", f"sleep 1 &cat {_OTHER}",
    ]

    @pytest.mark.parametrize("cmd", FORMS)
    def test_it_answers_as_a_semicolon_in_every_place(self, cmd):
        from auth import path_shell
        from tests.auth.test_floor_corpus import _matrix
        as_semicolon = cmd.replace(" & ", "; ").replace(" &cat", "; cat").removesuffix(" &")
        for name, ctx in _matrix().items():
            assert path_shell._check_bash(cmd, ctx) == path_shell._check_bash(as_semicolon, ctx), (name, cmd)

    def test_the_command_after_it_meets_its_own_rule(self):
        d = _d("echo hi & docker ps")
        assert not d.allowed and "'docker' requires platform admin role" in d.reason, d
        d = _d(f"echo hi & cat {_OTHER}")
        assert not d.allowed and _OTHER in d.reason, d
        d = _d("true & rm -rf /users/alice/workspace/build")
        assert d.allowed and d.destructive, d

    @pytest.mark.parametrize("cmd, segments", [
        ("npm run dev &", ["npm run dev"]), ("sleep 1 & wait", ["sleep 1", "wait"]),
        ("cat f.txt > out.txt 2>&1 &", ["cat f.txt > out.txt 2>&1"]), ("ls &> /dev/null", ["ls &> /dev/null"]),
        ("ls &>> log.txt", ["ls &>> log.txt"]), ("echo x >&2", ["echo x >&2"]), ("cat <&3", ["cat <&3"]),
        ("ls |& grep x", ["ls", "grep x"]), ("ls && pwd", ["ls", "pwd"]),
        ("(( x = 5 & 3 ))", ["(( x = 5", "3 ))"]), ('echo "a & b"', ['echo "a & b"']),
        ("echo 'a & b'", ["echo 'a & b'"]), ("echo a\\&b", ["echo a\\&b"]),
        ("echo $(ls & wait)", ["echo $(ls & wait)"]), ("echo ${x/a/&}", ["echo ${x/a/&}"]),
    ])
    def test_the_splitter_ends_a_segment_only_at_a_lone_ampersand(self, cmd, segments):
        from auth import path_shell
        assert path_shell._split_command_segments(cmd) == segments


# ===== Unknown command → "ask" (no more hard-deny) =====

class TestUnknownAsk:
    @pytest.mark.parametrize("cmd", [
        "kubectl get pods", "aws s3 ls", "terraform plan",
        "ffmpeg -i a.mp4 b.mkv", "ruby script.rb", "perl -e 'print 1'",
        "java -version", "helm list", "gcloud auth list",
    ])
    def test_unknown_is_ask_not_denied(self, cmd):
        d = _d(cmd)
        assert d.allowed, f"unknown hard-denied: {cmd}"
        assert d.permission_tier == "ask", f"{cmd} -> {d.permission_tier}"


_PLAIN_LINES = [
    "echo hi",
    "cat /users/alice/workspace/notes.md",
    "python3 -c pass < /dev/null",
    "echo hi > /users/alice/workspace/out.txt",
]
_DENIED_LINES = [
    "cat /users/bob/workspace/secret",
    'cat "/users/bob/workspace/secret"',
    "echo x > /users/bob/workspace/out.txt",
    "sort < /users/bob/workspace/secret",
]


class TestUnparsableAsk:
    """An ANSI-C string that holds an escaped quote is refused: the check's
    other quote readers end it where bash does not. A segment the check
    still cannot split is an unknown command: it asks instead of being
    refused, after every path-looking token and redirect target in it is
    checked as a write. A backslash at the command's very end is no such
    segment: bash hands it to the command as one more word, and so does the
    check."""

    _OPEN = " $'a\\'b' '"

    @staticmethod
    def _unparsed(cmd, ctx):
        from auth import path_shell
        check = path_shell._CommandCheck(ctx, native_paths=False, depth=0, dangerous_only=False,
                                         remote_host=False, host_asks=False, names=path_shell._Names())
        return check.unparsed(cmd)

    @pytest.mark.parametrize("cmd", _PLAIN_LINES + _DENIED_LINES)
    def test_an_ansi_c_string_with_an_escaped_quote_is_refused(self, cmd):
        d = _d(cmd + self._OPEN, _ctx(role="manager"))
        assert not d.allowed and "holds an escaped quote" in d.reason, (cmd, d.reason)

    @pytest.mark.parametrize("cmd", _PLAIN_LINES)
    def test_unparsable_asks(self, cmd):
        d = self._unparsed(cmd + self._OPEN, _ctx(role="manager"))
        assert d.allowed, (cmd, d.reason)
        assert d.permission_tier == "ask"

    @pytest.mark.parametrize("cmd", _DENIED_LINES)
    def test_unparsable_still_denies_a_denied_path(self, cmd):
        d = self._unparsed(cmd + self._OPEN, _ctx(role="manager"))
        assert not d.allowed, cmd
        assert "could not parse" in d.reason and "/users/bob/workspace/" in d.reason

    def test_unparsable_path_is_checked_as_a_write(self):
        # The direction is unknown: a viewer's unparsable line naming a
        # read-only tree is denied, where the parsable read would pass.
        assert _d("cat /knowledge/faq.md", _ctx(role="viewer")).allowed
        d = self._unparsed("cat /knowledge/faq.md" + self._OPEN, _ctx(role="viewer"))
        assert not d.allowed and "/knowledge/faq.md" in d.reason

    @pytest.mark.parametrize("cmd", _PLAIN_LINES + _DENIED_LINES + ["cat /knowledge/faq.md"])
    @pytest.mark.parametrize("role", ["manager", "viewer"])
    def test_a_final_backslash_is_one_more_word(self, cmd, role):
        d, plain = _d(cmd + " \\", _ctx(role=role)), _d(cmd + " '\\'", _ctx(role=role))
        assert (d.allowed, d.reason, d.permission_tier, d.destructive) == (
            plain.allowed, plain.reason, plain.permission_tier, plain.destructive), (cmd, d, plain)

    def test_unclosed_quote_stays_a_deny(self):
        d = _d('echo "hi', _ctx(role="manager"))
        assert not d.allowed and "Unclosed quote" in d.reason


# ===== Read long-tail auto-approves (the UX win) =====

class TestReadLongTail:
    @pytest.mark.parametrize("cmd", [
        "ps aux", "df -h", "free -m", "uname -a", "uptime", "dig example.com",
        "lsblk", "nproc", "host example.com", "printenv PATH",
    ])
    def test_introspection_is_read(self, cmd):
        d = _d(cmd)
        assert d.allowed and d.permission_tier == "read", f"{cmd} -> {d.permission_tier}"


# ===== Wrapper unwrap (UX + correctness) =====

class TestWrapperUnwrap:
    def test_timeout_wraps_inner_read(self):
        d = _d("timeout 60 cat /users/alice/workspace/f.txt")
        assert d.allowed and d.permission_tier == "read"

    def test_timeout_duration_suffix(self):
        d = _d("timeout 5s ls /users/alice/workspace")
        assert d.allowed and d.permission_tier == "read"

    def test_nohup_wraps_inner(self):
        d = _d("nohup cat /users/alice/workspace/f.txt")
        assert d.allowed and d.permission_tier == "read"

    def test_xargs_wraps_inner_read(self):
        d = _d("echo x | xargs cat /users/alice/workspace/f.txt")
        assert d.allowed and d.permission_tier == "read"

    def test_timeout_wraps_inner_extended(self):
        d = _d("timeout 30 python3 /users/alice/workspace/s.py")
        assert d.allowed and d.permission_tier == "extended"

    def test_wrapper_inner_cross_user_denied(self):
        d = _d("timeout 5 cat /users/bob/workspace/secret", _ctx(role="viewer"))
        assert not d.allowed


# ===== Destructive flag (prompts even in acceptEdits) =====

class TestDestructiveFlag:
    @pytest.mark.parametrize("cmd", [
        "rm /users/alice/workspace/f.txt",
        "rm -rf /users/alice/workspace/dir",
        "shred /users/alice/workspace/f.txt",
        "truncate -s 0 /users/alice/workspace/f.txt",
    ])
    def test_destructive_sets_flag(self, cmd):
        d = _d(cmd)
        assert d.allowed, f"{cmd} -> {d.reason}"   # own-dir write allowed at path level
        assert d.destructive is True, f"{cmd} not flagged destructive"

    def test_non_destructive_write_not_flagged(self):
        d = _d("touch /users/alice/workspace/f.txt")
        assert d.allowed and not d.destructive

    def test_destructive_in_pipeline_not_masked_by_extended(self):
        # curl is "extended" (higher tier) — destructive must STILL be flagged
        # so Pass-2 prompts in acceptEdits. (The audit's pipeline-mask bug.)
        d = _d("rm /users/alice/workspace/f.txt && curl https://example.com")
        assert d.allowed and d.destructive is True

    def test_find_delete_destructive(self):
        d = _d("find /users/alice/workspace -name '*.tmp' -delete")
        assert d.allowed and d.destructive is True

    def test_find_exec_rm_destructive(self):
        d = _d("find /users/alice/workspace -name '*.tmp' -exec rm {} \\;")
        assert d.allowed and d.destructive is True

    def test_find_exec_rm_rf_root_denied(self):
        d = _d("find . -exec rm -rf / \\;")
        assert not d.allowed


# ===== Shell features no longer hard-denied =====

class TestShellFeatures:
    def test_command_substitution_allowed(self):
        d = _d("echo $(date)")
        assert d.allowed  # was bypass-denied; now ask (inner `date` checked)

    def test_pipeline_of_reads_is_read(self):
        d = _d("cat /users/alice/workspace/a | grep x | sort | uniq -c | head")
        assert d.allowed and d.permission_tier == "read"

    def test_for_loop_keywords_not_unknown(self):
        d = _d("for f in a b c; do echo $f; done")
        assert d.allowed  # for/do/done are structural, not unknown→ask-spam

    def test_pipe_to_shell_no_longer_hard_denied(self):
        d = _d("echo ls | sh")
        assert d.allowed  # `sh` segment → ask (prompt), not bypass-hard-deny


# ===== Input redirect cross-user (new extraction) =====

class TestInputRedirect:
    def test_input_redirect_cross_user_denied(self):
        d = _d("cat < /users/bob/workspace/secret", _ctx(role="viewer"))
        assert not d.allowed

    def test_input_redirect_own_allowed(self):
        d = _d("cat < /users/alice/workspace/f.txt", _ctx(role="viewer"))
        assert d.allowed


class TestPseudoPaths:
    """The null device, the standard streams and ``/dev/fd/N`` are not files:
    neither redirect direction sends them through the path gate, so they work
    on every target (a satellite's home band would otherwise deny them)."""

    LOCAL = _ctx(role="viewer")
    REMOTE = SecurityContext(
        role="manager", username="dave", agent="my-agent", is_admin_agent=False,
        placement=placement.PlacementCapabilities(kind=placement.KIND_USER_REMOTE, home_dir="/home/dave", agents_dir="/home/dave/.oto-dock/agents", machine_id="m1"),
        )

    @pytest.mark.parametrize("cmd", [
        "python3 -c pass < /dev/null",
        "cat < /dev/stdin",
        "read -r line < /dev/fd/3",
        "echo x > /dev/stderr",
        "echo x >> /dev/stdout",
        "echo x > /dev/null 2> /dev/null",
    ])
    @pytest.mark.parametrize("ctx", [LOCAL, REMOTE])
    def test_pseudo_redirects_allowed_everywhere(self, cmd, ctx):
        d = _d(cmd, ctx)
        assert d.allowed, (cmd, d.reason)

    def test_pseudo_output_redirect_does_not_bump_tier(self):
        assert _d("echo x > /dev/stderr", self.LOCAL).permission_tier == "read"

    @pytest.mark.parametrize("cmd", [
        "cat < /dev/sda",
        "cat < /devnull",
        "cat < /dev/null/../shadow",
    ])
    def test_lookalikes_still_go_through_the_path_gate(self, cmd):
        assert not _d(cmd, self.LOCAL).allowed, cmd


# ===== Network pseudo-devices are sockets, not files — never floor-denied =====

class TestNetworkPseudoDevices:
    """``/dev/tcp/…`` / ``/dev/udp/…`` left the catastrophe floor: the sandbox
    netns (local) and the pairing decision (remote) govern network reach, so
    the gate neither denies the pattern nor treats the pseudo-path as a file
    that must fall inside the role's read/write scope."""

    CMDS = [
        "exec 3<>/dev/tcp/example.com/80",
        "cat </dev/tcp/example.com/80",
        "echo ping > /dev/udp/192.168.1.1/53",
        "bash -c 'exec 3<>/dev/tcp/example.com/443'",
    ]

    @pytest.mark.parametrize("cmd", CMDS)
    def test_allowed_for_viewer_local(self, cmd):
        assert _d(cmd, _ctx(role="viewer")).allowed, cmd

    @pytest.mark.parametrize("cmd", CMDS)
    def test_allowed_for_admin_on_admin_agent(self, cmd):
        assert _d(cmd, _ctx(role="admin", is_admin_agent=True)).allowed, cmd

    @pytest.mark.parametrize("cmd", CMDS)
    def test_allowed_on_home_restricted_satellite(self, cmd):
        ctx = SecurityContext(
            role="editor", username="alice", agent="personal-assistant",
            is_admin_agent=False,
            placement=placement.PlacementCapabilities(kind=placement.KIND_ADMIN_REMOTE, home_dir="/home/alice", allow_full_fs=False),
            )
        assert _d(cmd, ctx).allowed, cmd

    def test_real_device_writes_stay_denied(self):
        assert not _d("echo x > /dev/sda").allowed
        assert not _d("cat /dev/tcp/example.com/80 > /dev/sdb").allowed


# ===== Backstop survives wrapping (agent-config; raw-string regex) =====
# Proves the raw-command backstops still fire when the reference is hidden in a
# `bash -c "…"` / `$(…)` wrapper (the backstop runs on the raw command BEFORE
# any unwrap, so the literal path is a substring and still matched). The OAuth
# credential-dir backstop uses the same raw-string mechanism but its protected
# subpath set is registry-derived (populated in prod, empty in the bare unit-test
# env) — that path is covered by tests/auth/test_oauth_token_protection.py.

class TestBackstopsSurviveWrapping:
    @pytest.mark.parametrize("cmd", [
        "cat /users/alice/.codex/auth.json",
        "bash -c 'cat /users/alice/.codex/auth.json'",
        "cat $(echo /users/alice/.claude/x.json)",
    ])
    def test_agent_config_read_denied_wrapped(self, cmd):
        assert not _d(cmd, _ctx(role="admin")).allowed, cmd


# ===== Newline statement-separator (H1 bypass regression) =====
# A newline must split a multi-line command so each line is classified on its
# own. Before the fix the splitter ignored '\n' (shlex collapses it to
# whitespace), so a path-less first command (echo/true/printf) hid every later
# line under its lenient tier — a tier / cross-user-path / destructive-prompt
# bypass, and on remote/no-bwrap satellites a real privilege escape.

class TestNewlineSeparatorBypass:
    def _mgr(self):
        return _ctx(role="manager", username="alice")

    def test_hidden_admin_command_classified_like_solo(self):
        # `echo` alone is read-tier auto-allow; the second line is admin-tier.
        # The hidden form must get the SAME decision as the command run alone.
        solo = _d("docker ps", self._mgr())
        hidden = _d("echo ok\ndocker ps", self._mgr())
        assert hidden.allowed == solo.allowed
        assert hidden.permission_tier == solo.permission_tier
        assert not hidden.allowed, "admin-tier command hidden behind a newline was allowed"

    def test_hidden_crossuser_read_denied(self):
        assert not _d("echo ok\ncat /users/bob/workspace/secret", self._mgr()).allowed

    def test_hidden_crossuser_read_denied_crlf(self):
        assert not _d("echo ok\r\ncat /users/bob/workspace/secret", self._mgr()).allowed

    def test_hidden_dangerous_denied(self):
        assert not _d("echo ok\nrm -rf /", self._mgr()).allowed

    def test_hidden_destructive_flagged(self):
        # The destructive flag must come from the second line, not be skipped.
        d = _d("echo ok\nrm /users/alice/workspace/f.txt", self._mgr())
        assert d.destructive

    def test_newline_inside_quotes_is_data_not_separator(self):
        # A newline within a quoted string is literal data — still one `echo`.
        d = _d('echo "line1\nline2"', self._mgr())
        assert d.allowed and d.permission_tier == "read"

    def test_escaped_newline_is_line_continuation(self):
        # A backslash-newline continues the line — `echo` + its argument, one cmd.
        d = _d("echo foo\\\nbar", self._mgr())
        assert d.allowed and d.permission_tier == "read"


# Heredoc bodies are stdin DATA — before the fix the splitter classified every
# body line as its own command, so code-bearing heredocs (`cat > f.py <<'EOF'`)
# hard-denied on unparseable lines ("could not parse command"). Bodies fed to a
# SHELL (`bash <<EOF` executes its stdin) keep per-line classification so the
# dangerous floor still sees them.

_REPORTED_SCRIPT = r'''PN=$(curl -s --max-time 25 "https://api.ted.europa.eu/v3/notices/search" -X POST -H "Content-Type: application/json" \
 -d '{"query":"buyer-country=\"GRC\" AND notice-type=\"can-standard\" AND publication-date>=20260601","limit":1,"page":1,"fields":["publication-number"]}' \
 | python3 -c "import sys,json;print(json.load(sys.stdin)['notices'][0]['publication-number'])")
echo "Greek award notice: $PN"
curl -s --max-time 30 "https://ted.europa.eu/en/notice/$PN/xml" -o /tmp/n.xml
echo "XML bytes: $(wc -c < /tmp/n.xml)"
echo ""
echo "=== submission statistics found in notice XML ==="
grep -oE '<efac:ReceivedSubmissionsStatistics>.*?</efac:ReceivedSubmissionsStatistics>' /tmp/n.xml | head -c 800
echo ""
grep -oE 'StatisticsCode[^>]*>[^<]*|StatisticsNumeric[^>]*>[^<]*' /tmp/n.xml | head -20'''


class TestLocalTmp:
    """The sandbox's /tmp is a private tmpfs and the agent's HOME: on a local
    target every path under it is admitted both ways, the CLI state that
    could live there excepted. A satellite keeps its home band, where the
    session's own runtime tree is the only carve."""

    LOCAL = _ctx(role="manager")
    VIEWER = _ctx(role="viewer")
    REMOTE = SecurityContext(
        role="manager", username="dave", agent="my-agent", is_admin_agent=False,
        placement=placement.PlacementCapabilities(kind=placement.KIND_USER_REMOTE, home_dir="/home/dave", agents_dir="/home/dave/.oto-dock/agents", machine_id="m1"),
        )
    FULL = SecurityContext(
        role="manager", username="dave", agent="my-agent", is_admin_agent=False,
        placement=placement.PlacementCapabilities(kind=placement.KIND_USER_REMOTE, home_dir="/home/dave", agents_dir="/home/dave/.oto-dock/agents", machine_id="m1", allow_full_fs=True),
        )

    @pytest.mark.parametrize("cmd, tier", [
        ("cat /tmp/n.xml", "read"),
        ("wc -c < /tmp/n.xml", "read"),
        ("echo hi > /tmp/x.txt", "edit"),
        ("mkdir -p /tmp/foo", "edit"),
        ("cp /tmp/a /tmp/b", "edit"),
        ("curl -o /tmp/n.xml https://example.test", "extended"),
        ("echo hi > ~/x.txt", "edit"),
        ("cat ~/x.txt", "read"),
    ])
    @pytest.mark.parametrize("ctx", [LOCAL, VIEWER])
    def test_tmp_is_admitted_both_ways_locally(self, cmd, tier, ctx):
        d = _d(cmd, ctx)
        assert d.allowed, (cmd, d.reason)
        assert d.permission_tier == tier, cmd

    def test_reported_script_passes_as_one_call(self):
        d = _d(_REPORTED_SCRIPT, self.LOCAL)
        assert d.allowed, d.reason
        assert d.permission_tier == "ask"

    @pytest.mark.parametrize("cmd", [
        "cat /tmp/n.xml", "echo hi > /tmp/x.txt", "mkdir -p /tmp/foo",
    ])
    def test_satellite_home_band_unchanged(self, cmd):
        d = _d(cmd, self.REMOTE)
        assert not d.allowed and "home" in d.reason, cmd
        assert _d(cmd, self.FULL).allowed, cmd

    @pytest.mark.parametrize("cmd", [
        "cat /tmp/.claude/x.json",
        "cat /tmp/.claude.json",
        "echo x > /tmp/.codex/config.toml",
        "cp x /tmp/.claude/permission_gate.py",
        "echo x > ~/.codex/hooks.json",
    ])
    def test_cli_state_under_tmp_stays_protected(self, cmd):
        d = _d(cmd, self.LOCAL)
        assert not d.allowed and "protected" in d.reason, cmd


class TestLineContinuations:
    """A backslash-newline pair is a line continuation: the shell removes it,
    so the splitter joins the two lines into one segment. Keeping the pair
    left a dangling backslash at the end of a segment whenever the next line
    opened with a pipe, and every later shlex pass failed on it."""

    def _mgr(self):
        return _ctx(role="manager", username="alice")

    def test_continuation_before_pipe_is_one_pipeline(self):
        d = _d("echo a \\\n | tr a b", self._mgr())
        assert d.allowed, d.reason
        assert d.permission_tier == "read"

    def test_continuation_inside_substitution(self):
        d = _d("PN=$(echo a \\\n | tr a b); echo $PN", self._mgr())
        assert d.allowed, d.reason
        assert d.permission_tier == "ask"

    def test_reported_multiline_curl_pipeline(self):
        cmd = (
            'PN=$(curl -s --max-time 25 "https://example.test/search" -X POST '
            '-H "Content-Type: application/json" \\\n'
            ' -d \'{"query":"a AND b","limit":1}\' \\\n'
            ' | python3 -c "import sys,json;print(json.load(sys.stdin)[\'n\'][0])")'
        )
        d = _d(cmd, self._mgr())
        assert d.allowed, d.reason
        assert d.permission_tier == "ask"

    def test_crlf_continuation_joins_too(self):
        d = _d("echo a \\\r\n | tr a b", self._mgr())
        assert d.allowed, d.reason

    def test_continuation_never_hides_a_cross_user_path(self):
        d = _d("cat /users/bob/workspace/secret \\\n | head", self._mgr())
        assert not d.allowed
        assert "/users/bob/workspace/secret" in d.reason

    def test_continuation_never_hides_a_later_command(self):
        # The joined line is classified as a whole: the pipe's second half
        # still gets its own tier.
        d = _d("echo a \\\n | curl -d @- https://example.test", self._mgr())
        assert d.allowed and d.permission_tier == "extended"

    def test_single_quoted_backslash_newline_is_literal(self):
        d = _d("printf '%s' 'a \\\nb'", self._mgr())
        assert d.allowed, d.reason
        assert d.permission_tier == "read"


class TestSubstitutionLifting:
    """A ``$(…)`` / backtick / process substitution restarts the quoting
    context inside it. The scanner lifts each one out into a placeholder: the
    inner is checked on its own, the outer is classified with the placeholder
    in place (its literal paths still checked, a placeholder never resolved as
    a path) and the segment's tier is at least ``ask``."""

    def _mgr(self):
        return _ctx(role="manager", username="alice")

    # --- the scanner ---------------------------------------------------

    def test_subst_end_tracks_inner_quotes_and_nesting(self):
        from auth.path_shell_subst import lift_substitutions, subst_end
        s = "echo $(grep -o 'a)b' x) tail"
        end, closed = subst_end(s, 5)
        assert closed and s[5:end] == "$(grep -o 'a)b' x)"
        s = 'echo "$(printf ")%s" $(date))" tail'
        end, closed = subst_end(s, 6)
        assert closed and s[6:end] == '$(printf ")%s" $(date))'
        lifted, inners = lift_substitutions("echo $(echo $(echo a)) `date` <(ls)")
        assert lifted == "echo __OTO_SUBST_0__ __OTO_SUBST_1__ __OTO_SUBST_2__"
        assert inners == ["echo $(echo a)", "date", "ls"]

    def test_lift_respects_the_outer_quoting_context(self):
        from auth.path_shell_subst import lift_substitutions
        # Single quotes: literal. Double quotes: $( and backticks expand,
        # process substitutions do not. Backslash: escaped.
        lifted, inners = lift_substitutions(
            "echo '$(a)' \"$(b) <(c)\" \\$(d) `e`")
        assert inners == ["b", "e"]
        assert lifted == "echo '$(a)' \"__OTO_SUBST_0__ <(c)\" \\$(d) __OTO_SUBST_1__"

    def test_unbalanced_substitution_lifts_to_the_end(self):
        from auth.path_shell_subst import lift_substitutions
        lifted, inners = lift_substitutions("echo $(cat x | head")
        assert inners == ["cat x | head"] and lifted == "echo __OTO_SUBST_0__"

    # --- the gate ------------------------------------------------------

    def test_nested_quotes_inside_substitution_parse(self):
        # The phrase from the installs' transcripts: valid bash that shlex
        # cannot parse because the quoting restarts inside the substitution.
        cmd = ("echo \"stamp: $(curl -s $B/ | grep -o "
               "'otodock-build\" content=\"[0-9a-f]*\"')\"")
        d = _d(cmd, self._mgr())
        assert d.allowed, d.reason
        assert d.permission_tier == "ask"

    @pytest.mark.parametrize("cmd", [
        "X=$(cd /tmp; ls); echo $X",
        "echo $(echo $(echo a))",
        "PN=$(echo a | tr a b); echo $PN",
        'bash -c "$(printf ls)"',
        "cat $(dirname x)/y",
    ])
    def test_substituted_segments_are_ask(self, cmd):
        d = _d(cmd, self._mgr())
        assert d.allowed, (cmd, d.reason)
        assert d.permission_tier == "ask", cmd

    def test_inner_tier_and_destructive_flag_propagate(self):
        d = _d("X=$(curl -s https://example.test); echo $X", self._mgr())
        assert d.allowed and d.permission_tier == "ask"
        d = _d("echo $(rm -f /users/alice/workspace/x)", self._mgr())
        assert d.allowed and d.destructive

    @pytest.mark.parametrize("cmd", [
        # An apostrophe inside double quotes used to flip the scanner's
        # single-quote state and hide the whole substitution.
        "echo \"it's $(cat /users/bob/workspace/secret)\"",
        "echo \"it's $(cat /users/bob/workspace/secret)\" > /users/alice/workspace/out.txt",
        "echo \"it's `cat /users/bob/workspace/secret`\"",
        # The outer command's literal paths are checked with the
        # substitution lifted out.
        "cat $(echo x) /users/bob/workspace/secret",
        "echo $(true) > /users/bob/workspace/out.txt",
        # A pipe inside the substitution: the inner is a pipeline of its own.
        "X=$(cat /users/bob/workspace/secret | head); echo $X",
    ])
    def test_cross_user_paths_inside_and_around_substitutions_denied(self, cmd):
        d = _d(cmd, self._mgr())
        assert not d.allowed, cmd
        assert "/users/bob/workspace/secret" in d.reason or "/users/bob/workspace/out.txt" in d.reason

    def test_dangerous_inner_inside_double_quotes_denied(self):
        # The raw scan misses `rm -rf /)"`; only the lifted inner catches it.
        assert not _d('echo "$(rm -rf /)"', self._mgr()).allowed
        assert not _d('echo "`rm -rf /`"', self._mgr()).allowed

    def test_typed_placeholder_never_buys_an_auto_allow(self):
        d = _d("cat __OTO_SUBST_0__/../x", self._mgr())
        assert d.allowed and d.permission_tier == "ask"

    def test_single_quoted_substitution_is_literal(self):
        d = _d("echo '$(rm -f x)'", self._mgr())
        assert d.allowed and d.permission_tier == "read" and not d.destructive


class TestHeredocBodies:
    def _mgr(self):
        return _ctx(role="manager", username="alice")

    # --- an unquoted delimiter: the shell expands the body -------------

    @pytest.mark.parametrize("body", [
        "$(cat /users/bob/workspace/secret)",
        "`cat /users/bob/workspace/secret`",
        "value: \"$(cat /users/bob/workspace/secret)\"",
        "it's $(cat /users/bob/workspace/secret)",
    ])
    def test_expanded_body_substitutions_are_classified(self, body):
        d = _d(f"cat <<EOF\n{body}\nEOF", self._mgr())
        assert not d.allowed, body
        assert "/users/bob/workspace/secret" in d.reason

    def test_expanded_body_substitution_makes_the_pipeline_ask(self):
        d = _d("cat > /users/alice/workspace/n.txt <<EOF\ntoday: $(date)\nEOF", self._mgr())
        assert d.allowed, d.reason
        assert d.permission_tier == "ask"

    @pytest.mark.parametrize("delim", ["'EOF'", '"EOF"', "\\EOF"])
    def test_quoted_delimiter_keeps_the_body_literal(self, delim):
        d = _d(f"cat <<{delim}\n$(cat /users/bob/workspace/secret)\nEOF", self._mgr())
        assert d.allowed, d.reason
        assert d.permission_tier == "read"

    def test_expanded_body_dangerous_substitution_denied(self):
        assert not _d("cat <<EOF\n$(rm -rf /)\nEOF", self._mgr()).allowed

    # --- bodies are data otherwise ---------------------------------------

    def test_code_body_is_data_not_commands(self):
        # Python-ish body lines (colons, braces, odd quotes) must not classify.
        cmd = (
            "cat >> /users/alice/workspace/t.py << 'EOF'\n"
            "class TestFoo:\n"
            "    captured: dict = {}\n"
            "    s = \"it's fine\"\n"
            "EOF\n"
            "echo appended"
        )
        d = _d(cmd, self._mgr())
        assert d.allowed, d.reason

    def test_stdin_interpreter_body_is_data(self):
        cmd = "python3 - <<'PYEOF'\nimport json\nprint('hi')\nPYEOF"
        d = _d(cmd, self._mgr())
        assert d.allowed, d.reason

    def test_unquoted_delimiter_body_is_data(self):
        cmd = "cat > /users/alice/workspace/n.txt <<EOF\ndon't parse me\nEOF"
        d = _d(cmd, self._mgr())
        assert d.allowed, d.reason

    def test_tab_indented_terminator_with_dash(self):
        cmd = "cat > /users/alice/workspace/n.txt <<-EOF\n\tdata line\n\tEOF\necho done"
        d = _d(cmd, self._mgr())
        assert d.allowed, d.reason

    def test_command_after_terminator_still_classified(self):
        cmd = "cat > /users/alice/workspace/n.txt <<'EOF'\ndata\nEOF\nrm -rf /"
        assert not _d(cmd, self._mgr()).allowed

    def test_dangerous_body_hidden_from_floor_only_when_data(self):
        # Body fed to `cat` is inert data — a dangerous-LOOKING line in it
        # must not deny the write.
        cmd = "cat > /users/alice/workspace/n.txt <<'EOF'\nrm -rf /\nEOF"
        d = _d(cmd, self._mgr())
        assert d.allowed, d.reason

    def test_shell_stdin_body_keeps_dangerous_floor(self):
        # `bash <<EOF` EXECUTES its stdin — the body must stay classified.
        cmd = "bash <<'EOF'\nrm -rf /\nEOF"
        assert not _d(cmd, self._mgr()).allowed

    def test_herestring_is_not_a_heredoc(self):
        cmd = "cat <<< 'inline data'\nrm -rf /"
        assert not _d(cmd, self._mgr()).allowed

    def test_arithmetic_shift_is_not_a_heredoc(self):
        # `$((x<<y))` must not queue a heredoc and swallow the next line.
        cmd = "echo $((x<<2))\nrm -rf /"
        assert not _d(cmd, self._mgr()).allowed
        cmd2 = "echo $((x<<y))\nrm -rf /"
        assert not _d(cmd2, self._mgr()).allowed

    def test_unterminated_body_consumes_to_end(self):
        # bash runs an unterminated heredoc to EOF — nothing after it to
        # classify, and the body stays data.
        cmd = "cat > /users/alice/workspace/n.txt <<'EOF'\nclass X:\n    pass"
        d = _d(cmd, self._mgr())
        assert d.allowed, d.reason

    def test_two_heredocs_one_line_consume_in_order(self):
        cmd = (
            "cat <<'A' <<'B'\n"
            "first body\n"
            "A\n"
            "second: body!\n"
            "B\n"
            "rm -rf /"
        )
        assert not _d(cmd, self._mgr()).allowed


# ===== Session-cwd relative anchor (local sessions) =====

class TestRelativePathSessionAnchor:
    """Relative Bash path args resolve like the TOOL will — against the
    sandbox session cwd (/users/{u}, or /workspace for agent scope) — while
    the historical agents-relative anchor keeps display-form paths working.
    The old sole AGENTS_DIR anchor denied every honest workspace-relative
    read (`base64 workspace/downloads/x`)."""

    def test_user_scope_workspace_relative_read_allowed(self):
        d = _d("base64 workspace/downloads/invoice.png")
        assert d.allowed, d.reason

    def test_agent_scope_workspace_relative_read_allowed(self):
        d = _d("base64 downloads/invoice.png", _ctx(username=""))
        assert d.allowed, d.reason

    def test_agents_relative_display_form_still_resolves(self):
        d = _d("base64 personal-assistant/users/alice/workspace/x.png")
        assert d.allowed, d.reason

    def test_relative_cross_user_denied(self):
        d = _d("cat ../bob/workspace/secret.txt")
        assert not d.allowed

    def test_absolute_escape_still_denied(self):
        d = _d("cat /etc/sudoers")
        assert not d.allowed


# ===== Assignment-only segments are shell structure, not a parse failure =====
# (2026-09-05: `F=/x`, `x=1 y=2`, `F=a && grep … $F` were hard-denied "could
# not parse command" — the parse-deny now covers only genuinely unparseable
# text such as a dangling backslash.)

class TestAssignmentOnlySegments:
    @pytest.mark.parametrize("cmd", [
        "F=/tmp/x",
        "x=1 y=2",
        "F=engineering-status.html && grep -c x $F",
        "CLI=/usr/lib/node_modules/cli.js; ls -la \"$CLI\"",
        "OUT=out.txt\necho $OUT",
    ])
    def test_assignment_only_is_read_structure(self, cmd):
        d = _d(cmd)
        assert d.allowed, d.reason
        assert not d.destructive

    def test_assignment_with_own_redirect_is_edit(self):
        d = _d("F=x > /users/alice/workspace/out.txt")
        assert d.allowed and d.permission_tier == "edit"

    def test_assignment_with_cross_user_redirect_denied(self):
        d = _d("F=x > /users/bob/workspace/out.txt")
        assert not d.allowed

    def test_bare_redirect_truncate_is_edit_and_path_checked(self):
        assert _d(": > /users/alice/workspace/log").permission_tier == "edit"
        assert not _d(": > /users/bob/workspace/log").allowed

    def test_assignment_with_substitution_still_recurses(self):
        assert not _d("F=$(rm -rf /)").allowed          # dangerous inner
        assert _d("F=$(date)").permission_tier == "ask"  # unanalyzable outer

    def test_a_final_backslash_is_a_word_not_an_assignment(self):
        # Bash hands echo the backslash as a word: a command, not command-less.
        d, plain = _d("echo \\"), _d("echo '\\'")
        assert d.allowed and d.permission_tier == "read"
        assert (d.allowed, d.permission_tier, d.destructive) == (plain.allowed, plain.permission_tier, plain.destructive)

    def test_admin_floor_unchanged(self):
        d = _d("F=/x; x=1 y=2", _ctx(role="admin", is_admin_agent=True))
        assert d.allowed and d.permission_tier == "admin"


# ===== Shell structure is peeled off so the wrapped command is classified =====
# (2026-09-05: `do rm -rf x`, `then cat /users/bob/x`, `{ rm x`, `! grep`,
# `( mv a b )`, `done < f` all classified as the KEYWORD (read tier) — the
# command behind it never reached the tier / path / destructive checks.)

class TestShellStructureIsStripped:
    def test_loop_body_destructive_is_flagged(self):
        d = _d("for f in x; do rm -rf /users/alice/workspace/y; done")
        assert d.allowed and d.destructive and d.permission_tier == "edit"

    def test_brace_group_destructive_is_flagged(self):
        d = _d("{ rm -rf /users/alice/workspace/z; }")
        assert d.allowed and d.destructive

    @pytest.mark.parametrize("cmd", [
        "then cat /users/bob/workspace/secret.txt",
        "if grep -q x /users/bob/workspace/f; then echo y; fi",
        "! grep -q x /users/bob/workspace/f",
        "( mv a /users/bob/workspace/x )",
        "done < /users/bob/workspace/secret.txt",
        "while read -r l; do echo $l; done < /users/bob/workspace/secret.txt",
        "case $x in a) cat /users/bob/workspace/f ;; esac",
        "if ! timeout 5 cat /users/bob/workspace/f; then echo no; fi",
        "elif [ -f x ]; then\n  cat /users/bob/workspace/f\nfi",
    ])
    def test_cross_user_paths_behind_structure_denied(self, cmd):
        assert not _d(cmd).allowed

    @pytest.mark.parametrize("cmd", ["( cd a && make )", "(cd a && make)",
                                     "( (cd a; make) )"])
    def test_subshell_takes_the_inner_tier(self, cmd):
        d = _d(cmd)
        assert d.allowed and d.permission_tier == "extended"  # make, not "ask"

    def test_loop_body_extended_takes_its_tier(self):
        d = _d("for u in a b; do curl $u; done")
        assert d.allowed and d.permission_tier == "extended"

    @pytest.mark.parametrize("cmd", [
        "while read -r l; do echo $l; done",
        "while :; do sleep 1; done",
        "if [ -f x ]; then echo y; else echo n; fi",
        "if [[ \"$a\" > \"$b\" ]]; then echo gt; fi",   # [[ ]] compares, no redirect
        "((i++))",
        "do", "then", "(", "{", "! true",
        "mapfile -t arr < <(echo a)",
    ])
    def test_quiet_structure_stays_read(self, cmd):
        d = _d(cmd)
        assert d.allowed, d.reason
        assert d.permission_tier in ("read", "ask"), (cmd, d.permission_tier)
        if cmd != "mapfile -t arr < <(echo a)":      # process subst → ask (unchanged)
            assert d.permission_tier == "read", (cmd, d.permission_tier)

    def test_single_bracket_redirect_is_real(self):
        # `[ a > b ]` DOES create b in bash — checked, unlike [[ ]].
        assert not _d("[ \"$a\" > /users/bob/workspace/b ]").allowed

    def test_trailing_paren_strip_is_quote_and_escape_aware(self):
        assert _d("echo \")\"").permission_tier == "read"
        assert _d("echo \\)").permission_tier == "read"

    def test_command_builtin_unwraps(self):
        assert _d("command -v python3").permission_tier == "read"
        assert _d("command -pv python3").permission_tier == "read"
        d = _d("command rm -rf /users/alice/workspace/x")
        assert d.allowed and d.destructive
        d = _d("builtin cd /users/alice/workspace")
        assert d.allowed and d.permission_tier == "read"
        assert not _d("command cat /users/bob/workspace/f").allowed

    def test_dangerous_floor_still_universal_behind_structure(self):
        assert not _d("do rm -rf /").allowed
        assert not _d("( rm -rf / )", _ctx(role="admin", is_admin_agent=True)).allowed

    def test_heredoc_and_newline_behaviour_unchanged(self):
        d = _d("cat > workspace/x.py <<'EOF'\ndo_something()\nEOF")
        assert d.allowed and d.permission_tier == "edit"
        d = _d("echo a\nthen cat /users/bob/workspace/f")
        assert not d.allowed


# ===== The machine's own state on a remote, and find's exec clauses =====

def _remote_ctx(role="manager", username="alice", agent="head", *, is_admin_agent=False,
                allow_full_fs=False):
    return SecurityContext(
        role=role, username=username, agent=agent, is_admin_agent=is_admin_agent,
        placement=placement.PlacementCapabilities(
            kind=placement.KIND_ADMIN_REMOTE, machine_id="office-pc", home_dir="/home/office",
            os_user="office", agents_dir="/home/office/.oto-dock/agents", os="linux",
            allow_full_fs=allow_full_fs, claude_runtime_root="/tmp/claude-1000"),
        session_scope="user" if username else "agent",
    )


class TestRemoteShellIsRefusedTheMachinesOwnState:
    @pytest.mark.parametrize("cmd", [
        "cat /home/office/.oto-dock/satellite.conf",
        "cat ~/.oto-dock/satellite.conf",
        "grep -r machine_secret ~/.oto-dock",
        "cp ~/.oto-dock/agents/other/workspace/x.md /tmp/x.md",
        "echo x > ~/.oto-dock/mcps/workspace-mcp/run.sh",
        "sort < ~/.oto-dock/satellite.conf",
    ])
    def test_a_manager_is_refused(self, cmd):
        d = _d(cmd, _remote_ctx())
        assert not d.allowed and "OtoDock folder" in d.reason

    @pytest.mark.parametrize("cmd", [
        "cat ~/.oto-dock/satellite.conf",
        "grep -r machine_secret ~/.oto-dock",
        "echo x > ~/.oto-dock/mcps/workspace-mcp/run.sh",
        "sort < ~/.oto-dock/satellite.conf",
        "timeout 5 cat ~/.oto-dock/satellite.conf",
        "bash -c 'cat ~/.oto-dock/satellite.conf'",
    ])
    def test_an_admin_on_an_admin_agent_is_refused_on_every_pairing(self, cmd):
        for full in (False, True):
            d = _d(cmd, _remote_ctx("admin", "root", "ops", is_admin_agent=True, allow_full_fs=full))
            assert not d.allowed and "OtoDock folder" in d.reason, (cmd, full)

    def test_an_admin_on_an_admin_agent_keeps_the_admin_tier_elsewhere(self):
        d = _d("cat ~/Desktop/notes.txt && systemctl status nginx",
               _remote_ctx("admin", "root", "ops", is_admin_agent=True))
        assert d.allowed and d.permission_tier == "admin"
        d = _d("cat /home/office/.oto-dock/agents/ops/workspace/x.md",
               _remote_ctx("admin", "root", "ops", is_admin_agent=True))
        assert d.allowed and d.permission_tier == "admin"

    def test_the_sessions_own_tree_and_the_home_band_work(self):
        d = _d("cat /home/office/.oto-dock/agents/head/workspace/report.md", _remote_ctx())
        assert d.allowed and d.permission_tier == "read"
        assert _d("cat ~/Desktop/notes.txt", _remote_ctx()).allowed


class TestFindExecClausesCarryTheirTier:
    _ORDER = {"": 0, "read": 1, "edit": 2, "extended": 3, "ask": 3, "admin": 4}

    def _tier(self, cmd, ctx=None):
        d = _d(cmd, ctx)
        assert d.allowed, (cmd, d)
        return d.permission_tier or "read"

    @pytest.mark.parametrize("ctx", [None, "remote"])
    @pytest.mark.parametrize("cmd", [
        'find . -maxdepth 0 -exec python3 -c "print(1)" \\;',
        "find . -maxdepth 0 -exec curl -s https://x.example \\;",
        "find . -maxdepth 0 -exec cat {} \\; -exec python3 -c 1 \\;",
        "find . -maxdepth 0 -execdir node -e 1 \\; -exec cat {} +",
        "find . -maxdepth 0 -ok sh -c 'python3 -c 1' \\;",
    ])
    def test_an_inner_interpreter_or_downloader_lifts_the_segment(self, cmd, ctx):
        c = _remote_ctx() if ctx else None
        assert self._tier('python3 -c "print(1)"', c) == "extended"
        assert self._ORDER[self._tier(cmd, c)] >= self._ORDER["extended"], cmd

    def test_a_read_inner_keeps_find_at_read(self):
        assert self._tier("find . -name '*.md' -exec cat {} +") == "read"
        assert self._tier("find . -name '*.md' -exec cat {} \\; -exec wc -l {} \\;") == "read"
        d = _d("find /users/alice/workspace -name '*.tmp' -exec rm {} \\; -exec cat {} +")
        assert d.allowed and d.destructive is True


def test_powershell_admin_floor_refuses_the_machines_own_state():
    ctx = SecurityContext(
        role="admin", username="root", agent="ops", is_admin_agent=True,
        placement=placement.PlacementCapabilities(
            kind=placement.KIND_ADMIN_REMOTE, machine_id="pc", home_dir="C:/Users/eve",
            os_user="eve", agents_dir="C:/Users/eve/OtoDock/agents", os="windows"),
    )
    d, _ = check_tool_access("PowerShell", {"command": "Get-Content C:\\Users\\eve\\OtoDock\\satellite.conf"}, ctx)
    assert not d.allowed and "OtoDock folder" in d.reason
    d, _ = check_tool_access("PowerShell", {"command": "Get-Content C:\\Users\\eve\\Documents\\plan.txt"}, ctx)
    assert d.allowed and d.permission_tier == "admin"


# The rows whose lines the check of a supported release does not read in a
# straight line: the command check's private kit holds each line with its
# seconds and its answer (tests/auth/test_check_time.py ``floor_check``), and
# each row skips without the kit.
@pytest.mark.parametrize("index", range(2))
def test_a_line_the_private_kit_holds_answers_in_its_time(index):
    from tests.auth.test_check_time import floor_check
    floor_check("test_bash_policy_v2", index, 2)
