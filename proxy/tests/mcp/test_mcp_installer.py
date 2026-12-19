"""Tests for the shared MCP installer module (proxy/services/mcp/mcp_installer.py).

Covers the pure pieces — source parsing, system-dep detection, version_hash
stability — without actually running npm/pip. The end-to-end install is
exercised via the existing manual smoke test for the install flow."""

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from services.mcp import mcp_installer, mcp_system_deps


def _install(*args, **kwargs):
    """``install_mcp`` with its steps as this process's children, unless the
    test names its own runner (the runner has no default)."""
    kwargs.setdefault("run", mcp_installer.run_unconfined)
    return mcp_installer.install_mcp(*args, **kwargs)


class TestParseSource:
    def test_npm_plain(self):
        p = mcp_installer.parse_source("npm:mcp-mail-server@1.1.13")
        assert p is not None
        assert p.registry == "npm"
        assert p.package == "mcp-mail-server"
        assert p.version == "1.1.13"

    def test_npm_scoped(self):
        p = mcp_installer.parse_source("npm:@playwright/mcp@0.0.55")
        assert p is not None
        assert p.registry == "npm"
        assert p.package == "@playwright/mcp"
        assert p.version == "0.0.55"

    def test_pypi(self):
        p = mcp_installer.parse_source("pypi:ha-mcp@6.6.1")
        assert p is not None
        assert p.registry == "pypi"
        assert p.package == "ha-mcp"
        assert p.version == "6.6.1"

    def test_docker(self):
        p = mcp_installer.parse_source("docker:collabora")
        assert p is not None
        assert p.registry == "docker"

    def test_empty(self):
        assert mcp_installer.parse_source("") is None

    def test_unknown_prefix(self):
        assert mcp_installer.parse_source("cargo:foo@1.0") is None

    # ---- Unpinned sources: community node/python MCPs carry no version in the
    # catalog (the upstream registry is the version of record). parse_source
    # returns version="" rather than None so install + detection still work.

    def test_npm_unpinned(self):
        p = mcp_installer.parse_source("npm:mcp-mail-server")
        assert p is not None
        assert (p.registry, p.package, p.version) == ("npm", "mcp-mail-server", "")

    def test_npm_scoped_unpinned(self):
        p = mcp_installer.parse_source("npm:@notionhq/notion-mcp-server")
        assert p is not None
        assert (p.registry, p.package, p.version) == ("npm", "@notionhq/notion-mcp-server", "")

    def test_pypi_unpinned(self):
        p = mcp_installer.parse_source("pypi:workspace-mcp")
        assert p is not None
        assert (p.registry, p.package, p.version) == ("pypi", "workspace-mcp", "")

    def test_empty_package_is_none(self):
        # A prefix with no package is not a valid source.
        assert mcp_installer.parse_source("npm:") is None
        assert mcp_installer.parse_source("pypi:") is None

    # ---- PyPI extras: one bracket group right after the name.

    def test_pypi_extras(self):
        p = mcp_installer.parse_source("pypi:nextcloud-mcp-server[documents]")
        assert (p.registry, p.package, p.version, p.extras) == (
            "pypi", "nextcloud-mcp-server", "", ("documents",))
        assert p.requirement == "nextcloud-mcp-server[documents]"

    def test_pypi_extras_pinned(self):
        p = mcp_installer.parse_source("pypi:x_y.z[a,b-c,d_e.f]@1.2.0")
        assert (p.package, p.version, p.extras) == ("x_y.z", "1.2.0", ("a", "b-c", "d_e.f"))
        assert p.pinned("1.3.0") == "pypi:x_y.z[a,b-c,d_e.f]@1.3.0"

    def test_pypi_without_extras_pins_as_before(self):
        p = mcp_installer.parse_source("pypi:ha-mcp")
        assert p.extras == () and p.pinned("6.7.0") == "pypi:ha-mcp@6.7.0"

    @pytest.mark.parametrize("source", [
        "pypi:name[]",              # an empty group
        "pypi:name[a][b]",          # a second group
        "pypi:name[a]x",            # text after the group
        "pypi:[a]",                 # no name
        "pypi:name[-x]",            # a flag-like extra
        "pypi:name[a,]",            # an empty extra
        "pypi:name[a, b]",          # whitespace
        "pypi:name [a]",            # whitespace before the group
        "pypi:name[a;b]",           # a separator pip would read
        "pypi:name[a]@-x",          # a flag-like version
        "pypi:name[" + "a" * 200 + "]",   # an over-long extra
        "pypi:name[" + ",".join(f"e{i}" for i in range(17)) + "]",  # too many
        "pypi:name]a[",
        "pypi:-name[a]",
    ])
    def test_malformed_extras_are_refused(self, source):
        assert mcp_installer.parse_source(source) is None

    def test_npm_keeps_refusing_brackets(self):
        assert mcp_installer.parse_source("npm:@s/x[a]") is None

    def test_extras_compare_as_normalized_sets(self):
        a = mcp_installer.parse_source("pypi:x[Doc_s,b]")
        b = mcp_installer.parse_source("pypi:x[b,doc-s]")
        assert mcp_installer.normalized_extras(a) == mcp_installer.normalized_extras(b)
        assert mcp_installer.normalized_extras(None) == frozenset()


class TestPythonFloorWording:
    """uv 0.12.23 names a floor with a space (`requires Python >=3.14`); the
    older wordings stay matched."""

    @pytest.mark.parametrize("log, spec", [
        (b"Because dummy-floor==1.0 requires Python >=3.14 and only dummy-floor==1.0 "
         b"is available, we can conclude that all versions of dummy-floor cannot be used.",
         ">=3.14"),
        (b"Because dummy-floor==1.0 requires Python >=3.14 and you require "
         b"dummy-floor==1.0, we can conclude that your requirements are unsatisfiable.",
         ">=3.14"),
        (b"Requires Python>=3.13,<3.14", ">=3.13,<3.14"),
        (b"the current Python version (3.10.12) does not satisfy Python>=3.11", ">=3.11"),
        (b"requires Python >=3.10.2, <4", ">=3.10.2,<4"),
    ])
    def test_every_wording_names_the_floor(self, log, spec):
        m = mcp_installer._PY_FLOOR_RE.search(log.decode())
        assert m is not None and m.group(1).replace(" ", "") == spec

    def test_a_python_version_alone_is_no_floor(self):
        assert mcp_installer._PY_FLOOR_RE.search("Using Python 3.13.16 environment at: v") is None


class TestVersionHash:
    def test_stable(self, tmp_path: Path):
        """Same inputs → same hash."""
        (tmp_path / "manifest.json").write_text('{"name": "x"}')
        (tmp_path / "requirements.txt").write_text("foo==1.0\n")
        h1 = mcp_installer.compute_version_hash(tmp_path)
        h2 = mcp_installer.compute_version_hash(tmp_path)
        assert h1 == h2
        assert len(h1) == 16  # first 16 hex chars

    def test_changes_when_manifest_changes(self, tmp_path: Path):
        (tmp_path / "manifest.json").write_text('{"name": "x"}')
        before = mcp_installer.compute_version_hash(tmp_path)
        (tmp_path / "manifest.json").write_text('{"name": "x","v":"1"}')
        after = mcp_installer.compute_version_hash(tmp_path)
        assert before != after

    def test_includes_patches(self, tmp_path: Path):
        (tmp_path / "manifest.json").write_text('{}')
        before = mcp_installer.compute_version_hash(tmp_path)
        (tmp_path / "patches").mkdir()
        (tmp_path / "patches" / "foo.patch").write_text("--- a\n+++ b\n")
        after = mcp_installer.compute_version_hash(tmp_path)
        assert before != after

    def test_missing_files_ok(self, tmp_path: Path):
        """No install-relevant files → empty hash of nothing (still stable)."""
        h = mcp_installer.compute_version_hash(tmp_path)
        assert len(h) == 16

    # ---- Source-file hashing (added when the manifest-only hash was
    # missing edits to server.py and causing satellite drift).

    def test_changes_when_top_level_source_changes(self, tmp_path: Path):
        (tmp_path / "manifest.json").write_text('{"name": "x"}')
        (tmp_path / "server.py").write_text("print('v1')\n")
        before = mcp_installer.compute_version_hash(tmp_path)
        (tmp_path / "server.py").write_text("print('v2')\n")
        after = mcp_installer.compute_version_hash(tmp_path)
        assert before != after

    def test_changes_when_nested_source_changes(self, tmp_path: Path):
        (tmp_path / "manifest.json").write_text('{}')
        (tmp_path / "lib").mkdir()
        (tmp_path / "lib" / "helper.py").write_text("x = 1\n")
        before = mcp_installer.compute_version_hash(tmp_path)
        (tmp_path / "lib" / "helper.py").write_text("x = 2\n")
        after = mcp_installer.compute_version_hash(tmp_path)
        assert before != after

    def test_picks_up_all_source_extensions(self, tmp_path: Path):
        (tmp_path / "manifest.json").write_text('{}')
        baseline = mcp_installer.compute_version_hash(tmp_path)
        for ext in (".py", ".js", ".mjs", ".ts", ".tsx", ".go", ".rs"):
            f = tmp_path / f"add{ext}"
            f.write_text(f"// content for {ext}\n")
            after = mcp_installer.compute_version_hash(tmp_path)
            assert after != baseline, f"hash didn't change after adding {ext}"
            f.unlink()  # reset

    def test_excludes_pycache(self, tmp_path: Path):
        (tmp_path / "manifest.json").write_text('{}')
        before = mcp_installer.compute_version_hash(tmp_path)
        cache_dir = tmp_path / "__pycache__"
        cache_dir.mkdir()
        (cache_dir / "compiled.cpython-310.pyc").write_text("bytecode")
        (cache_dir / "noise.py").write_text("noise = 1\n")
        after = mcp_installer.compute_version_hash(tmp_path)
        assert before == after

    def test_excludes_node_modules(self, tmp_path: Path):
        (tmp_path / "manifest.json").write_text('{}')
        before = mcp_installer.compute_version_hash(tmp_path)
        (tmp_path / "node_modules").mkdir()
        (tmp_path / "node_modules" / "dep.js").write_text("module.exports = 1\n")
        after = mcp_installer.compute_version_hash(tmp_path)
        assert before == after

    def test_excludes_venv(self, tmp_path: Path):
        (tmp_path / "manifest.json").write_text('{}')
        before = mcp_installer.compute_version_hash(tmp_path)
        (tmp_path / "venv" / "lib").mkdir(parents=True)
        (tmp_path / "venv" / "lib" / "site.py").write_text("# venv noise\n")
        after = mcp_installer.compute_version_hash(tmp_path)
        assert before == after

    def test_excludes_dotgit_screenshots_backups(self, tmp_path: Path):
        (tmp_path / "manifest.json").write_text('{}')
        before = mcp_installer.compute_version_hash(tmp_path)
        for d in (".git", "screenshots", ".backups", "dist", "build"):
            sub = tmp_path / d
            sub.mkdir()
            (sub / "noise.py").write_text(f"# {d}\n")
        after = mcp_installer.compute_version_hash(tmp_path)
        assert before == after

    def test_excludes_compiled_artifacts(self, tmp_path: Path):
        (tmp_path / "manifest.json").write_text('{}')
        (tmp_path / "server.py").write_text("# real source\n")
        before = mcp_installer.compute_version_hash(tmp_path)
        # Compiled artifacts in the same dir as legitimate source.
        (tmp_path / "server.pyc").write_bytes(b"\x00bytecode")
        (tmp_path / "native.so").write_bytes(b"\x7fELF noise")
        (tmp_path / "ext.dylib").write_bytes(b"\xfe\xed\xfa\xce")
        after = mcp_installer.compute_version_hash(tmp_path)
        assert before == after

    def test_deterministic_irrespective_of_creation_order(self, tmp_path: Path):
        """Creating files in different orders must produce the same hash."""
        (tmp_path / "manifest.json").write_text('{}')
        (tmp_path / "a.py").write_text("a\n")
        (tmp_path / "b.py").write_text("b\n")
        (tmp_path / "c.py").write_text("c\n")
        h1 = mcp_installer.compute_version_hash(tmp_path)
        for f in ("a.py", "b.py", "c.py"):
            (tmp_path / f).unlink()
        # Recreate in reverse order; mtimes differ but the hash is
        # content + path based and should match.
        (tmp_path / "c.py").write_text("c\n")
        (tmp_path / "b.py").write_text("b\n")
        (tmp_path / "a.py").write_text("a\n")
        h2 = mcp_installer.compute_version_hash(tmp_path)
        assert h1 == h2

    def test_skips_double_hash_of_manifest_when_nested_name_collides(self, tmp_path: Path):
        """A nested file named ``manifest.json`` (rare but possible) must not
        accidentally double-hash through the source-walk path."""
        (tmp_path / "manifest.json").write_text('{"v": 1}')
        h_baseline = mcp_installer.compute_version_hash(tmp_path)
        sub = tmp_path / "fixtures"
        sub.mkdir()
        (sub / "manifest.json").write_text('{"fixture": true}')
        h_with_nested = mcp_installer.compute_version_hash(tmp_path)
        # Nested manifest.json is filtered by name from the walker and isn't
        # in _HASH_INPUT_FILES' top-level dir, so it's silently ignored —
        # baseline hash is unchanged. (If a future MCP needs to ship a
        # nested manifest.json as a runtime fixture, we'd revisit this.)
        assert h_baseline == h_with_nested


class TestNodePackageJson:
    """The single canonical serializer used for both the pre-install write and
    the post-readback re-canonicalize — must be byte-identical so the proxy
    (resolved "latest") and a satellite (pinned source) land on the same hash."""

    def test_byte_identical_for_same_inputs(self):
        a = mcp_installer._node_package_json("@scope/x", "1.2.3")
        b = mcp_installer._node_package_json("@scope/x", "1.2.3")
        assert a == b

    def test_is_valid_json_with_expected_shape(self):
        raw = mcp_installer._node_package_json("mcp-mail-server", "latest")
        data = json.loads(raw)
        assert data == {"private": True, "dependencies": {"mcp-mail-server": "latest"}}

    def test_returns_lf_bytes_for_cross_os_hash_stability(self):
        """Must be bytes with LF newlines, written via write_bytes. A
        text-mode write turns LF into CRLF on Windows, drifting
        compute_version_hash and looping the MCP into a reinstall on every
        session against a Linux platform."""
        raw = mcp_installer._node_package_json("@scope/x", "1.2.3")
        assert isinstance(raw, bytes)
        assert b"\r" not in raw
        assert b"\n" in raw

    def test_hash_stable_across_recanonicalize(self, tmp_path: Path):
        """Rewriting package.json with the same resolved version must not
        drift compute_version_hash — this is the exact satellite install
        cycle (extract → rewrite → hash → verify next session)."""
        (tmp_path / "manifest.json").write_text('{"name": "x"}')
        pj = tmp_path / "package.json"
        pj.write_bytes(mcp_installer._node_package_json("@scope/x", "1.2.3"))
        before = mcp_installer.compute_version_hash(tmp_path)
        pj.write_bytes(mcp_installer._node_package_json("@scope/x", "1.2.3"))
        assert mcp_installer.compute_version_hash(tmp_path) == before


class TestInstalledVersionReadback:
    def test_node_reads_version(self, tmp_path: Path):
        pkg_dir = tmp_path / "node_modules" / "mcp-mail-server"
        pkg_dir.mkdir(parents=True)
        (pkg_dir / "package.json").write_text('{"name": "mcp-mail-server", "version": "1.2.7"}')
        assert mcp_installer._node_installed_version(tmp_path, "mcp-mail-server") == "1.2.7"

    def test_node_reads_scoped_version(self, tmp_path: Path):
        pkg_dir = tmp_path / "node_modules" / "@notionhq" / "notion-mcp-server"
        pkg_dir.mkdir(parents=True)
        (pkg_dir / "package.json").write_text('{"version": "2.4.0"}')
        got = mcp_installer._node_installed_version(tmp_path, "@notionhq/notion-mcp-server")
        assert got == "2.4.0"

    def test_node_missing_returns_empty(self, tmp_path: Path):
        # No node_modules at all → "" (never raises). The node branch treats an
        # empty readback after a successful install as a failure.
        assert mcp_installer._node_installed_version(tmp_path, "nope") == ""

    def test_python_missing_venv_returns_empty(self, tmp_path: Path):
        # No venv on disk → "" without touching anything.
        assert mcp_installer._python_installed_version(tmp_path / "venv", "ha-mcp") == ""


class TestCheckSystemRequirements:
    def test_empty_requirements_returns_empty(self):
        req = mcp_installer.SystemRequirementsInput()
        assert mcp_installer.check_system_requirements(req) == []

    def test_node_min_reported_when_not_installed(self):
        req = mcp_installer.SystemRequirementsInput(node_min="99.0")
        # Either node isn't installed, or it's < 99 — either way the check must flag it.
        with patch("services.mcp.mcp_system_deps._node_version", return_value=""):
            missing = mcp_installer.check_system_requirements(req)
            assert any(m.kind == "interpreter" and m.name == "node" for m in missing)

    def test_missing_package_reported(self):
        req = mcp_installer.SystemRequirementsInput(debian=["this-package-does-not-exist"])
        with patch("services.mcp.mcp_system_deps._detect_os_keys", return_value=["debian"]), \
             patch("services.mcp.mcp_system_deps._is_package_installed", return_value=False):
            missing = mcp_installer.check_system_requirements(req)
            assert len(missing) == 1
            assert missing[0].kind == "package"
            assert missing[0].name == "this-package-does-not-exist"
            assert "apt install" in missing[0].install_cmd

    def test_installed_package_not_reported(self):
        req = mcp_installer.SystemRequirementsInput(debian=["some-package"])
        with patch("services.mcp.mcp_system_deps._detect_os_keys", return_value=["debian"]), \
             patch("services.mcp.mcp_system_deps._is_package_installed", return_value=True):
            missing = mcp_installer.check_system_requirements(req)
            assert missing == []


class TestPinLocalManifest:
    """Pinning the LOCAL manifest after an unpinned install — writes both
    `version` and `server.source`, and the pinned source round-trips through
    parse_source (incl. scoped npm)."""

    def _write_unpinned(self, tmp_path: Path, source: str) -> Path:
        mf = tmp_path / "manifest.json"
        mf.write_text(json.dumps({
            "name": "x", "label": "X", "description": "d", "version": "",
            "category": "community", "server": {"runtime": "node", "source": source},
        }, indent=2))
        return mf

    def test_pins_version_and_source_npm_scoped(self, tmp_path: Path):
        from services.mcp import mcp_pin
        self._write_unpinned(tmp_path, "npm:@notionhq/notion-mcp-server")
        mcp_pin.pin_manifest(tmp_path, "npm", "@notionhq/notion-mcp-server", "2.4.0")
        data = json.loads((tmp_path / "manifest.json").read_text())
        assert data["version"] == "2.4.0"
        assert data["server"]["source"] == "npm:@notionhq/notion-mcp-server@2.4.0"
        # The pinned source must parse back to the same package + version.
        p = mcp_installer.parse_source(data["server"]["source"])
        assert (p.registry, p.package, p.version) == ("npm", "@notionhq/notion-mcp-server", "2.4.0")

    def test_pins_pypi(self, tmp_path: Path):
        from services.mcp import mcp_pin
        self._write_unpinned(tmp_path, "pypi:workspace-mcp")
        mcp_pin.pin_manifest(tmp_path, "pypi", "workspace-mcp", "1.21.3")
        data = json.loads((tmp_path / "manifest.json").read_text())
        assert data["version"] == "1.21.3"
        assert data["server"]["source"] == "pypi:workspace-mcp@1.21.3"

    def test_pins_pypi_with_its_extras(self, tmp_path: Path):
        from services.mcp import mcp_pin
        self._write_unpinned(tmp_path, "pypi:nextcloud-mcp-server[documents]")
        mcp_pin.pin_manifest(
            tmp_path, "pypi", "nextcloud-mcp-server", "0.40.0", extras=("documents",))
        data = json.loads((tmp_path / "manifest.json").read_text())
        assert data["server"]["source"] == "pypi:nextcloud-mcp-server[documents]@0.40.0"
        p = mcp_installer.parse_source(data["server"]["source"])
        assert (p.package, p.version, p.extras) == ("nextcloud-mcp-server", "0.40.0", ("documents",))

    def test_settle_writes_what_a_node_build_leaves(self, tmp_path: Path):
        """The platform builds nothing: it writes the manifest's pin and the
        one-dependency package.json itself, byte for byte what the machine
        that built wrote, so both hash the same folder."""
        from services.mcp import mcp_pin
        built, platform = tmp_path / "built", tmp_path / "platform"
        for folder in (built, platform):
            folder.mkdir()
            self._write_unpinned(folder, "npm:@scope/pkg")
            (folder / "server.js").write_text("// tool\n")
        # The machine's build wrote the file before it read the version back.
        (built / "package.json").write_bytes(mcp_installer._node_package_json("@scope/pkg", "latest"))
        assert mcp_pin.settle_built(built, "npm:@scope/pkg", "3.1.4") == "npm:@scope/pkg@3.1.4"
        assert mcp_pin.settle_built(platform, "npm:@scope/pkg", "3.1.4") == "npm:@scope/pkg@3.1.4"
        assert (platform / "package.json").read_bytes() == mcp_installer._node_package_json("@scope/pkg", "3.1.4")
        assert (platform / "manifest.json").read_bytes() == (built / "manifest.json").read_bytes()
        assert mcp_installer.compute_version_hash(platform) == mcp_installer.compute_version_hash(built)

    def test_settle_keeps_a_pypi_source_its_extras_and_writes_no_package_file(self, tmp_path: Path):
        from services.mcp import mcp_pin
        self._write_unpinned(tmp_path, "pypi:nextcloud-mcp-server[documents]")
        assert mcp_pin.settle_built(
            tmp_path, "pypi:nextcloud-mcp-server[documents]", "0.40.0",
        ) == "pypi:nextcloud-mcp-server[documents]@0.40.0"
        assert not (tmp_path / "package.json").exists()
        assert json.loads((tmp_path / "manifest.json").read_text())["version"] == "0.40.0"

    @pytest.mark.parametrize("source,version", [
        ("git+https://example.com/x.git@" + "a" * 40, "1.0.0"),   # no registry to pin
        ("npm:pkg", ""),                                           # nothing read back
        ("npm:pkg", "1.0.0; rm -rf /"),                            # not a plain version
        ("npm:pkg", "../../etc"),
        ("", "1.0.0"),
    ])
    def test_settle_pins_nothing_it_cannot_name(self, tmp_path: Path, source: str, version: str):
        from services.mcp import mcp_pin
        mf = self._write_unpinned(tmp_path, "npm:pkg")
        before = mf.read_bytes()
        assert mcp_pin.settle_built(tmp_path, source, version) == ""
        assert mf.read_bytes() == before and not (tmp_path / "package.json").exists()

    def test_the_pin_writes_the_same_bytes_twice(self, tmp_path: Path):
        """A manifest already pinned by this function is left byte for byte:
        a second pin (the platform's, after the machine's) drifts no hash."""
        from services.mcp import mcp_pin
        mf = self._write_unpinned(tmp_path, "npm:pkg")
        mcp_pin.pin_manifest(tmp_path, "npm", "pkg", "2.0.0")
        once = mf.read_bytes()
        mcp_pin.pin_manifest(tmp_path, "npm", "pkg", "2.0.0")
        assert mf.read_bytes() == once and b"\r" not in once


class TestSelfHash:
    def test_returns_hex(self):
        h = mcp_installer.self_hash()
        assert len(h) == 64  # full sha256 hex
        assert all(c in "0123456789abcdef" for c in h)


# ---------------------------------------------------------------------------
# The install subprocesses: scrubbed environment, binary-only pypi,
# a clean venv, an in-process version readback, git-applied patches.
# ---------------------------------------------------------------------------

import asyncio
import os
import subprocess

_SECRETS = {"DATABASE_URL": "postgresql://u:p@db/x", "JWT_SECRET": "s3",
            "POSTGRES_PASSWORD": "pw", "NODE_OPTIONS": "--require /tmp/x.js",
            "OTO_MACHINE_SECRET": "m"}
_KEPT = {"PATH": os.environ.get("PATH", "/usr/bin"), "HTTPS_PROXY": "http://proxy:3128",
         "UV_CACHE_DIR": "/tmp/uv-cache", "NPM_CONFIG_REGISTRY": "https://registry.example"}


class _Proc:
    def __init__(self, rc: int, out: bytes = b""):
        self.returncode = rc
        self._out = out
        self.stdout = _Out(out)

    async def communicate(self):
        return self._out, b""

    async def wait(self):
        return self.returncode


class _Out:
    """A stream answering ``read`` from fixed bytes, as a pipe would."""
    def __init__(self, data: bytes):
        self._data = data

    async def read(self, n: int = -1) -> bytes:
        chunk, self._data = (self._data, b"") if n < 0 else (self._data[:n], self._data[n:])
        return chunk


def _fake_uv(tmp_path: Path) -> str:
    uv = tmp_path / "uv"
    uv.write_text("#!/bin/sh\n")
    return str(uv)


def _recording_spawn(monkeypatch, script=None, *, passthrough=()):
    """Replace ``create_subprocess_exec`` with a recorder that answers from
    ``script`` (a list of _Proc) and lets ``passthrough`` argv[0] basenames
    run for real."""
    real = asyncio.create_subprocess_exec
    calls: list[dict] = []

    async def _spawn(*argv, **kw):
        calls.append({"argv": [str(a) for a in argv], "env": kw.get("env"), "cwd": kw.get("cwd")})
        if Path(argv[0]).name in passthrough:
            return await real(*argv, **kw)
        return script[len(calls) - 1] if script else _Proc(0)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _spawn)
    return calls


def _node_dir(tmp_path: Path, pkg: str = "pkg", version: str = "1.0.0") -> Path:
    mcp_dir = tmp_path / "mcps" / "community" / "node-mcp"
    (mcp_dir / "node_modules" / pkg).mkdir(parents=True)
    (mcp_dir / "node_modules" / pkg / "package.json").write_text(json.dumps({"version": version}))
    return mcp_dir


def _python_dir(tmp_path: Path) -> Path:
    mcp_dir = tmp_path / "mcps" / "community" / "py-mcp"
    mcp_dir.mkdir(parents=True)
    return mcp_dir


class TestInstallEnvironment:
    def test_allowlist_keeps_runtime_and_network_names_only(self, monkeypatch):
        for k, v in {**_SECRETS, **_KEPT}.items():
            monkeypatch.setenv(k, v)
        env = mcp_installer._install_env()
        for k in _SECRETS:
            assert k not in env
        for k in _KEPT:
            assert env[k] == _KEPT[k]
        assert env["UV_NO_CONFIG"] == "1"
        assert env["PIP_CONFIG_FILE"] == os.devnull
        assert env["GIT_CONFIG_GLOBAL"] == os.devnull
        assert env["GIT_CONFIG_NOSYSTEM"] == "1"
        assert env["GIT_TERMINAL_PROMPT"] == "0"

    @pytest.mark.asyncio
    async def test_every_node_subprocess_gets_the_scrubbed_env(self, tmp_path, monkeypatch):
        for k, v in {**_SECRETS, **_KEPT}.items():
            monkeypatch.setenv(k, v)
        mcp_dir = _node_dir(tmp_path)
        (mcp_dir / "patches").mkdir()
        (mcp_dir / "patches" / "pkg+1.0.0.patch").write_text("x")
        calls = _recording_spawn(monkeypatch, [_Proc(0), _Proc(1), _Proc(0, b"Applied patch")])
        monkeypatch.setattr(mcp_installer.shutil, "which", lambda n: "/usr/bin/git" if n == "git" else None)
        r = await _install(mcp_dir, "node", "npm:pkg@1.0.0")
        assert r.ok, r.log
        assert calls, "no subprocess recorded"
        for c in calls:
            assert c["env"] is not None, c["argv"]
            assert not set(_SECRETS) & set(c["env"]), c["argv"]
            assert c["env"]["PATH"] == _KEPT["PATH"]
        assert not any(c["argv"][0].endswith("npx") for c in calls)
        git_calls = [c for c in calls if c["argv"][0].endswith("git")]
        assert git_calls and all(c["env"]["GIT_CEILING_DIRECTORIES"] == str(mcp_dir.parent) for c in git_calls)

    @pytest.mark.asyncio
    async def test_every_python_subprocess_gets_the_scrubbed_env(self, tmp_path, monkeypatch):
        for k, v in {**_SECRETS, **_KEPT}.items():
            monkeypatch.setenv(k, v)
        mcp_dir = _python_dir(tmp_path)
        calls = _recording_spawn(monkeypatch, [_Proc(0), _Proc(0)])
        r = await _install(mcp_dir, "python", "pypi:ha-mcp@6.7.0", uv_bin=_fake_uv(tmp_path))
        assert r.ok, r.log
        assert len(calls) == 2  # uv venv, uv pip install: no interpreter readback
        for c in calls:
            assert not set(_SECRETS) & set(c["env"]), c["argv"]
            assert c["env"]["UV_LINK_MODE"] == "copy"
            assert c["env"]["UV_PYTHON_INSTALL_DIR"].endswith(".uv-python")
            assert c["env"]["UV_NO_CONFIG"] == "1"


class TestBinaryOnlyPython:
    @pytest.mark.asyncio
    async def test_pypi_install_is_binary_only(self, tmp_path, monkeypatch):
        calls = _recording_spawn(monkeypatch, [_Proc(0), _Proc(0)])
        await _install(
            _python_dir(tmp_path), "python", "pypi:unifi-network-mcp@1.0.0",
            uv_bin=_fake_uv(tmp_path), source_build=["antlr4-python3-runtime"],
        )
        pip = calls[1]["argv"]
        assert "--only-binary=:all:" in pip
        assert "--no-binary" not in pip
        assert pip[-1] == "unifi-network-mcp==1.0.0"

    @pytest.mark.asyncio
    async def test_pip_fallback_is_binary_only_and_isolated(self, tmp_path, monkeypatch):
        mcp_dir = _python_dir(tmp_path)
        calls = _recording_spawn(monkeypatch, [_Proc(0), _Proc(0)])
        await _install(mcp_dir, "python", "pypi:ha-mcp", uv_bin=None)
        pip = calls[1]["argv"]
        assert "--only-binary=:all:" in pip and "--isolated" in pip

    @pytest.mark.asyncio
    async def test_git_and_requirements_installs_are_not_binary_only(self, tmp_path, monkeypatch):
        calls = _recording_spawn(monkeypatch, [_Proc(0), _Proc(0)])
        await _install(
            _python_dir(tmp_path), "python", "git+https://host/r.git@v1", uv_bin=_fake_uv(tmp_path),
        )
        assert not any("--only-binary=:all:" in c["argv"] for c in calls)
        mcp_dir = tmp_path / "mcps" / "custom" / "bundled"
        mcp_dir.mkdir(parents=True)
        (mcp_dir / "requirements.txt").write_text("x\n")
        calls[:] = []
        await _install(mcp_dir, "python", "", uv_bin=_fake_uv(tmp_path))
        assert calls and not any("--only-binary=:all:" in c["argv"] for c in calls)

    @pytest.mark.asyncio
    async def test_extras_reach_the_package_manager_and_the_readback_asks_the_bare_name(
        self, tmp_path, monkeypatch,
    ):
        mcp_dir = _python_dir(tmp_path)
        calls = _recording_spawn(monkeypatch, [_Proc(0), _Proc(0)])
        asked = []
        monkeypatch.setattr(mcp_installer, "_python_installed_version",
                            lambda venv, dist: asked.append(dist) or "0.40.0")
        r = await _install(
            mcp_dir, "python", "pypi:nextcloud-mcp-server[documents]@0.40.0",
            uv_bin=_fake_uv(tmp_path),
        )
        assert r.ok and r.resolved_version == "0.40.0"
        pip = calls[1]["argv"]
        assert "--only-binary=:all:" in pip
        assert pip[-1] == "nextcloud-mcp-server[documents]==0.40.0"
        assert "--upgrade" not in pip
        assert asked == ["nextcloud-mcp-server"]

    @pytest.mark.asyncio
    async def test_an_unpinned_extras_source_upgrades(self, tmp_path, monkeypatch):
        calls = _recording_spawn(monkeypatch, [_Proc(0), _Proc(0)])
        await _install(
            _python_dir(tmp_path), "python", "pypi:x[a,b]", uv_bin=_fake_uv(tmp_path),
        )
        assert calls[1]["argv"][-2:] == ["--upgrade", "x[a,b]"]

    @pytest.mark.asyncio
    async def test_an_unparseable_pypi_source_runs_nothing(self, tmp_path, monkeypatch):
        calls = _recording_spawn(monkeypatch, [])
        r = await _install(
            _python_dir(tmp_path), "python", "pypi:x[-e]", uv_bin=_fake_uv(tmp_path),
        )
        assert r.ok is False and "Unparseable" in r.log
        assert calls == []

    @pytest.mark.asyncio
    async def test_pypi_install_recreates_the_venv(self, tmp_path, monkeypatch):
        mcp_dir = _python_dir(tmp_path)
        (mcp_dir / "venv").mkdir()
        (mcp_dir / "venv" / "stale").write_text("x")
        calls = _recording_spawn(monkeypatch, [_Proc(0), _Proc(0)])
        await _install(mcp_dir, "python", "pypi:ha-mcp@6.7.0", uv_bin=_fake_uv(tmp_path))
        assert calls[0]["argv"][1] == "venv"
        assert not (mcp_dir / "venv" / "stale").exists()


class TestVersionReadback:
    def test_reads_dist_info_in_process(self, tmp_path, monkeypatch):
        venv = tmp_path / "venv"
        site = venv / "lib" / "python3.13" / "site-packages"
        (site / "ha_mcp-6.7.0.dist-info").mkdir(parents=True)
        (site / "ha_mcp-6.7.0.dist-info" / "METADATA").write_text(
            "Metadata-Version: 2.1\nName: ha-mcp\nVersion: 6.7.0\n")
        spawned = []
        monkeypatch.setattr(asyncio, "create_subprocess_exec", lambda *a, **k: spawned.append(a))
        assert mcp_installer._python_installed_version(venv, "ha-mcp") == "6.7.0"
        assert mcp_installer._python_installed_version(venv, "HA_MCP") == "6.7.0"
        assert mcp_installer._python_installed_version(venv, "other") == ""
        assert spawned == []

    def test_reads_the_windows_layout(self, tmp_path):
        site = tmp_path / "venv" / "Lib" / "site-packages"
        (site / "pkg-1.2.dist-info").mkdir(parents=True)
        (site / "pkg-1.2.dist-info" / "METADATA").write_text("Name: pkg\nVersion: 1.2\n")
        assert mcp_installer._python_installed_version(tmp_path / "venv", "pkg") == "1.2"


_PATCH = """diff --git a/node_modules/pkg/index.js b/node_modules/pkg/index.js
index 0000000..1111111 100644
--- a/node_modules/pkg/index.js
+++ b/node_modules/pkg/index.js
@@ -1 +1 @@
-old
+new
"""


class TestPatches:
    def _patched_node_dir(self, tmp_path: Path) -> Path:
        # The MCP folder sits INSIDE a git work tree, as on a bare-metal install
        # where mcps/ lives under the platform checkout.
        subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
        mcp_dir = _node_dir(tmp_path)
        (mcp_dir / "node_modules" / "pkg" / "index.js").write_text("old\n")
        (mcp_dir / "patches").mkdir()
        (mcp_dir / "patches" / "pkg+1.0.0.patch").write_text(_PATCH)
        return mcp_dir

    @pytest.mark.asyncio
    async def test_patches_are_applied_by_git_inside_a_work_tree(self, tmp_path, monkeypatch):
        mcp_dir = self._patched_node_dir(tmp_path)
        marker = tmp_path / "bin-ran"
        (mcp_dir / "node_modules" / ".bin").mkdir()
        bin_ = mcp_dir / "node_modules" / ".bin" / "patch-package"
        bin_.write_text(f"#!/bin/sh\ntouch {marker}\n")
        bin_.chmod(0o755)
        calls = _recording_spawn(monkeypatch, [_Proc(0)], passthrough=("git",))
        r = await _install(mcp_dir, "node", "npm:pkg@1.0.0")
        assert r.ok, r.log
        assert (mcp_dir / "node_modules" / "pkg" / "index.js").read_text() == "new\n"
        assert not marker.exists()
        assert not any("npx" in c["argv"][0] for c in calls)
        # A second install over the same node_modules is a no-op for the patch.
        calls[:] = []
        _recording_spawn(monkeypatch, [_Proc(0)], passthrough=("git",))
        r = await _install(mcp_dir, "node", "npm:pkg@1.0.0")
        assert r.ok, r.log
        assert (mcp_dir / "node_modules" / "pkg" / "index.js").read_text() == "new\n"
        assert "already applied" in r.log

    @pytest.mark.asyncio
    async def test_a_skipped_or_failed_patch_fails_the_install(self, tmp_path, monkeypatch):
        mcp_dir = self._patched_node_dir(tmp_path)
        _recording_spawn(monkeypatch, [_Proc(0), _Proc(1), _Proc(0, b"Skipped patch 'node_modules/pkg/index.js'.")])
        monkeypatch.setattr(mcp_installer.shutil, "which", lambda n: "/usr/bin/git")
        r = await _install(mcp_dir, "node", "npm:pkg@1.0.0")
        assert r.ok is False
        assert "Skipped patch" in r.log

    @pytest.mark.asyncio
    async def test_patches_need_git(self, tmp_path, monkeypatch):
        mcp_dir = self._patched_node_dir(tmp_path)
        _recording_spawn(monkeypatch, [_Proc(0)])
        monkeypatch.setattr(mcp_installer.shutil, "which", lambda n: None)
        r = await _install(mcp_dir, "node", "npm:pkg@1.0.0")
        assert r.ok is False
        assert "git" in r.log


class TestSystemRequirementNames:
    def test_bad_names_are_refused_before_any_command(self, monkeypatch):
        ran = []
        monkeypatch.setattr(mcp_system_deps.subprocess, "run", lambda *a, **k: ran.append(a))
        with patch("services.mcp.mcp_system_deps._detect_os_keys", return_value=["debian"]), \
             patch("services.mcp.mcp_system_deps._is_package_installed", return_value=False):
            ok, msg = mcp_installer.install_system_requirements(
                mcp_installer.SystemRequirementsInput(debian=["libmagic1", "--force-yes", "a b"]))
        assert ok is False and "--force-yes" in msg and ran == []

    def test_names_follow_a_double_dash(self, monkeypatch):
        ran = []

        class _R:
            returncode = 0
            stdout = stderr = ""

        monkeypatch.setattr(mcp_system_deps.subprocess, "run", lambda cmd, **k: ran.append(cmd) or _R())
        with patch("services.mcp.mcp_system_deps._detect_os_keys", return_value=["debian"]), \
             patch("services.mcp.mcp_system_deps._is_package_installed", return_value=False):
            ok, _ = mcp_installer.install_system_requirements(
                mcp_installer.SystemRequirementsInput(debian=["libmagic1", "poppler-utils"]))
        assert ok is True
        assert ran[0][-3:] == ["--", "libmagic1", "poppler-utils"]


class TestVenvRemovalOffTheLoop:
    """A venv holds thousands of files; removing it on the event loop stalls
    every other request for seconds."""

    class _Stop(Exception):
        pass

    @pytest.mark.asyncio
    @pytest.mark.parametrize("source", ["pypi:pkg", "git+https://host/r.git@v1"])
    async def test_the_package_venv_is_removed_in_a_worker_thread(self, tmp_path, monkeypatch, source):
        import threading
        seen: list[bool] = []

        def _rmtree(path, ignore_errors=False):
            seen.append(threading.current_thread() is threading.main_thread())
            raise self._Stop

        monkeypatch.setattr(mcp_installer.shutil, "rmtree", _rmtree)
        mcp_dir = tmp_path / "community" / "pkg"
        mcp_dir.mkdir(parents=True)
        with pytest.raises(self._Stop):
            await _install(mcp_dir, "python", source)
        assert seen == [False]


# ---------------------------------------------------------------------------
# The install timeout bounds the whole run of every subprocess, not its spawn:
# a hung child is killed with its whole process tree, reaped, and the timeout
# reaches the caller's rollback.
# ---------------------------------------------------------------------------

import sys
import textwrap


def _tool(path: Path, *, hang_on: str = "", body: str = "exit 0") -> Path:
    """A stand-in executable that records its pid in ``<path>.pids`` and, when
    its argument line holds ``hang_on``, starts a child that keeps the output
    pipe open and hangs itself; otherwise it runs ``body``."""
    pids = path.with_name(path.name + ".pids")
    hang = ""
    if hang_on:
        hang = (f'case " $* " in *" {hang_on} "*) sleep 20 & echo $! >> "{pids}"; '
                f'sleep 20; exit 0;; esac\n')
    path.write_text(f'#!/bin/sh\necho $$ >> "{pids}"\n{hang}{body}\n')
    path.chmod(0o755)
    return path


def _recorded_pids(tmp_path: Path) -> list[int]:
    return [int(x) for f in tmp_path.rglob("*.pids") for x in f.read_text().split()]


def _alive(pid: int) -> bool:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return False
    return stat.rsplit(")", 1)[1].split()[0] not in ("Z", "X")


async def _none_alive(pids: list[int]) -> bool:
    for _ in range(40):
        if not any(_alive(p) for p in pids):
            return True
        await asyncio.sleep(0.05)
    return False


_UV_OK = ('case "$1" in venv) for a; do last="$a"; done; mkdir -p "$last/bin"; exit 0;; '
          'pip) exit 0;; esac')
_UV_FLOOR = ('case "$1" in venv) for a; do last="$a"; done; mkdir -p "$last/bin"; exit 0;; '
             'pip) echo "the current Python version (3.10.12) does not satisfy Python>=3.11"; '
             'exit 1;; esac')
_NPM_OK = ('mkdir -p node_modules/pkg && printf \'{"version":"1.0.0"}\' > '
           'node_modules/pkg/package.json')


def _hung_site(site: str, tmp_path: Path, monkeypatch):
    """The install call whose ``site`` subprocess hangs."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ.get('PATH', '/usr/bin')}")
    if site in ("npm install", "git apply"):
        mcp_dir = tmp_path / "mcps" / "community" / "node-mcp"
        mcp_dir.mkdir(parents=True)
        _tool(bin_dir / "npm", hang_on="install" if site == "npm install" else "", body=_NPM_OK)
        if site == "git apply":
            (mcp_dir / "patches").mkdir()
            (mcp_dir / "patches" / "pkg+1.0.0.patch").write_text(_PATCH)
            git = _tool(bin_dir / "git", hang_on="apply")
            monkeypatch.setattr(mcp_installer.shutil, "which", lambda n: str(git) if n == "git" else None)
        return _install(mcp_dir, "node", "npm:pkg@1.0.0", timeout=1)
    if site in ("pypi venv", "pypi pip install"):
        uv = _tool(bin_dir / "uv", hang_on="venv" if site == "pypi venv" else "pip install", body=_UV_OK)
        return _install(
            _python_dir(tmp_path), "python", "pypi:ha-mcp@6.7.0", uv_bin=str(uv), timeout=1)
    mcp_dir = tmp_path / "mcps" / "custom" / "bundled"
    mcp_dir.mkdir(parents=True)
    (mcp_dir / "requirements.txt").write_text("x\n")
    hang_on, body = {
        "bundled venv": ("venv", _UV_OK),
        "requirements install": ("pip install", _UV_OK),
        "python floor retry venv": ("venv --python", _UV_FLOOR),
    }[site]
    uv = _tool(bin_dir / "uv", hang_on=hang_on, body=body)
    return _install(mcp_dir, "python", "", uv_bin=str(uv), timeout=1)


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="reads /proc")
class TestInstallTimeout:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("site", [
        "npm install", "git apply", "pypi venv", "pypi pip install",
        "bundled venv", "requirements install", "python floor retry venv",
    ])
    async def test_a_hung_subprocess_is_killed_with_its_tree_and_times_out(
            self, tmp_path, monkeypatch, site):
        install = _hung_site(site, tmp_path, monkeypatch)
        with pytest.raises(asyncio.TimeoutError, match="did not finish within 1 s"):
            await asyncio.wait_for(install, 8)
        pids = _recorded_pids(tmp_path)
        assert len(pids) >= 2, pids  # the hung tool and the child it started
        assert await _none_alive(pids), [p for p in pids if _alive(p)]

    @pytest.mark.asyncio
    async def test_the_child_runs_in_its_own_process_group(self, tmp_path, monkeypatch):
        seen: list[dict] = []
        real = asyncio.create_subprocess_exec

        async def _spawn(*argv, **kw):
            seen.append(kw)
            return await real(*argv, **kw)

        monkeypatch.setattr(asyncio, "create_subprocess_exec", _spawn)
        rc, out = await mcp_installer._run_bounded(
            ["sh", "-c", "echo hi"], cwd=str(tmp_path), env=dict(os.environ), timeout=5)
        assert (rc, out.strip()) == (0, "hi")
        assert seen[0]["start_new_session"] is True

    @pytest.mark.asyncio
    async def test_a_cancelled_install_kills_its_child(self, tmp_path, monkeypatch):
        install = _hung_site("npm install", tmp_path, monkeypatch)
        task = asyncio.ensure_future(install)
        for _ in range(100):
            if len(_recorded_pids(tmp_path)) >= 2:
                break
            await asyncio.sleep(0.02)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        pids = _recorded_pids(tmp_path)
        assert await _none_alive(pids), [p for p in pids if _alive(p)]

    def test_a_timeout_leaves_no_zombie_under_a_reaping_parent(self, tmp_path):
        """Where the proxy is the reaper of last resort (PID 1 of a container),
        the killed child's own children are its children once their parent
        dies: they are reaped, not left as zombies."""
        script = _tool(tmp_path / "hang", hang_on="go")
        code = textwrap.dedent(f"""
            import asyncio, ctypes, importlib.util, os, sys, types
            ctypes.CDLL(None, use_errno=True).prctl(36, 1, 0, 0, 0)  # PR_SET_CHILD_SUBREAPER
            # A package of its own, so the installer's sibling import resolves
            # without the proxy's package.
            pkg = types.ModuleType("instpkg")
            pkg.__path__ = [{str(Path(mcp_installer.__file__).parent)!r}]
            sys.modules["instpkg"] = pkg
            spec = importlib.util.spec_from_file_location("instpkg.inst", {str(Path(mcp_installer.__file__))!r})
            inst = importlib.util.module_from_spec(spec)
            sys.modules["instpkg.inst"] = inst
            spec.loader.exec_module(inst)

            def children():
                me, out = os.getpid(), []
                for d in os.listdir("/proc"):
                    if d.isdigit():
                        try:
                            stat = open(f"/proc/{{d}}/stat").read()
                        except OSError:
                            continue
                        fields = stat.rsplit(")", 1)[1].split()
                        if int(fields[1]) == me:
                            out.append((int(d), fields[0]))
                return out

            async def main():
                try:
                    await inst._run_bounded([{str(script)!r}, "go"], cwd={str(tmp_path)!r},
                                            env=dict(os.environ), timeout=1)
                except asyncio.TimeoutError:
                    pass
                print(children())

            asyncio.run(main())
        """)
        r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=30)
        assert r.returncode == 0, r.stderr
        assert r.stdout.strip() == "[]", r.stdout


class TestWindowsTreeKill:
    @pytest.mark.asyncio
    async def test_the_tree_is_killed_by_taskkill_then_the_child_itself(self, monkeypatch):
        """``cmd /c npm`` leaves npm running when only cmd is killed: the whole
        tree goes through ``taskkill /T /F``, then the child is killed and
        reaped whatever taskkill did."""
        proc = await asyncio.create_subprocess_exec(
            "sleep", "20", stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        ran: list[list[str]] = []
        monkeypatch.setattr(mcp_installer.sys, "platform", "win32")
        monkeypatch.setattr(mcp_installer.subprocess, "run", lambda cmd, **kw: ran.append(cmd))
        await mcp_installer._kill_tree(proc)
        assert ran == [["taskkill", "/T", "/F", "/PID", str(proc.pid)]]
        assert proc.returncode is not None


# ---------------------------------------------------------------------------
# source_build: a listed package installs from a wheel when one exists; only a
# wheels-only resolve that fails on it retries it from source.
# ---------------------------------------------------------------------------

_NO_WHEEL = (b"  x No solution found when resolving dependencies:\n"
             b"  Because antlr4-python3-runtime==4.13.2 has no usable wheels and building "
             b"from source is disabled, we can conclude that unifi-network-mcp==1.0.0 "
             b"cannot be used.\n")
_NO_WHEEL_2 = (b"  x No solution found when resolving dependencies:\n"
               b"  Because pycairo==1.26.0 has no usable wheels and building from source "
               b"is disabled, we can conclude that unifi-network-mcp==1.0.0 cannot be used.\n")


def _no_binary(argv: list[str]) -> list[str]:
    return [argv[i + 1] for i, a in enumerate(argv) if a == "--no-binary"]


class TestSourceBuildFallback:
    @pytest.mark.asyncio
    async def test_a_listed_package_with_a_wheel_installs_from_the_wheel(self, tmp_path, monkeypatch):
        calls = _recording_spawn(monkeypatch, [_Proc(0), _Proc(0)])
        r = await _install(
            _python_dir(tmp_path), "python", "pypi:unifi-network-mcp@1.0.0",
            uv_bin=_fake_uv(tmp_path), source_build=["antlr4-python3-runtime"],
        )
        assert r.ok, r.log
        assert len(calls) == 2
        assert "--only-binary=:all:" in calls[1]["argv"]
        assert _no_binary(calls[1]["argv"]) == []

    @pytest.mark.asyncio
    async def test_a_listed_package_the_wheels_only_resolve_fails_on_is_built(self, tmp_path, monkeypatch):
        calls = _recording_spawn(monkeypatch, [_Proc(0), _Proc(1, _NO_WHEEL), _Proc(0)])
        r = await _install(
            _python_dir(tmp_path), "python", "pypi:unifi-network-mcp@1.0.0",
            uv_bin=_fake_uv(tmp_path), source_build=["Antlr4_Python3.Runtime", "pycairo"],
        )
        assert r.ok, r.log
        assert len(calls) == 3
        retry = calls[2]["argv"]
        assert "--only-binary=:all:" in retry
        assert _no_binary(retry) == ["Antlr4_Python3.Runtime"]
        assert retry[-1] == "unifi-network-mcp==1.0.0"

    @pytest.mark.asyncio
    async def test_each_listed_package_is_added_only_when_the_resolve_names_it(self, tmp_path, monkeypatch):
        calls = _recording_spawn(
            monkeypatch, [_Proc(0), _Proc(1, _NO_WHEEL), _Proc(1, _NO_WHEEL_2), _Proc(0)])
        r = await _install(
            _python_dir(tmp_path), "python", "pypi:unifi-network-mcp@1.0.0",
            uv_bin=_fake_uv(tmp_path), source_build=["antlr4-python3-runtime", "pycairo"],
        )
        assert r.ok, r.log
        assert [_no_binary(c["argv"]) for c in calls[1:]] == [
            [], ["antlr4-python3-runtime"], ["antlr4-python3-runtime", "pycairo"]]

    @pytest.mark.asyncio
    async def test_a_failure_that_names_no_listed_package_is_not_retried(self, tmp_path, monkeypatch):
        calls = _recording_spawn(monkeypatch, [_Proc(0), _Proc(1, _NO_WHEEL_2)])
        r = await _install(
            _python_dir(tmp_path), "python", "pypi:unifi-network-mcp@1.0.0",
            uv_bin=_fake_uv(tmp_path), source_build=["antlr4-python3-runtime"],
        )
        assert r.ok is False
        assert len(calls) == 2
        assert "pycairo" in r.log

    @pytest.mark.asyncio
    async def test_a_python_floor_is_retried_before_any_source_build(self, tmp_path, monkeypatch):
        floor = (b"Because the current Python version (3.10.12) does not satisfy Python>=3.13 "
                 b"and unifi-network-mcp==1.0.0 depends on Python>=3.13, we can conclude that "
                 b"unifi-network-mcp==1.0.0 cannot be used.\n")
        calls = _recording_spawn(monkeypatch, [_Proc(0), _Proc(1, floor), _Proc(0), _Proc(0)])
        r = await _install(
            _python_dir(tmp_path), "python", "pypi:unifi-network-mcp@1.0.0",
            uv_bin=_fake_uv(tmp_path), source_build=["unifi-network-mcp"],
        )
        assert r.ok, r.log
        assert calls[2]["argv"][1:4] == ["venv", "--python", ">=3.13"]
        assert all(_no_binary(c["argv"]) == [] for c in calls)


# ---------------------------------------------------------------------------
# The interpreter a created venv runs on: the caller's pin, a floor uv asks
# for, a managed interpreter when the first one lies outside the roots.
# ---------------------------------------------------------------------------

_FLOOR_0_12 = (b"Because x==1.0 requires Python >=3.14 and you require x==1.0, "
               b"we can conclude that your requirements are unsatisfiable.\n")


@pytest.fixture
def _fresh_managed_state(monkeypatch):
    monkeypatch.setattr(mcp_installer, "_managed_failed_at", None)


def _venv_argv(call: dict) -> list[str]:
    return call["argv"][1:-1]


class TestInterpreterPin:
    @pytest.mark.asyncio
    async def test_a_pypi_venv_takes_the_pin(self, tmp_path, monkeypatch):
        calls = _recording_spawn(monkeypatch, [_Proc(0), _Proc(0)])
        r = await _install(
            _python_dir(tmp_path), "python", "pypi:x@1.0", uv_bin=_fake_uv(tmp_path),
            python_spec="3.13",
        )
        assert r.ok, r.log
        assert _venv_argv(calls[0]) == ["venv", "--python", "3.13"]
        assert r.venv_python == "3.13"

    @pytest.mark.asyncio
    async def test_a_bundled_venv_takes_the_pin(self, tmp_path, monkeypatch):
        mcp_dir = tmp_path / "mcps" / "custom" / "bundled"
        mcp_dir.mkdir(parents=True)
        (mcp_dir / "requirements.txt").write_text("x\n")
        calls = _recording_spawn(monkeypatch, [_Proc(0), _Proc(0)])
        r = await _install(
            mcp_dir, "python", "", uv_bin=_fake_uv(tmp_path), python_spec="3.13",
        )
        assert r.ok and r.venv_python == "3.13"
        assert _venv_argv(calls[0]) == ["venv", "--python", "3.13"]

    @pytest.mark.asyncio
    async def test_a_pin_uv_cannot_meet_falls_back_to_its_default(self, tmp_path, monkeypatch):
        calls = _recording_spawn(monkeypatch, [_Proc(1, b"No interpreter found"), _Proc(0), _Proc(0)])
        r = await _install(
            _python_dir(tmp_path), "python", "pypi:x@1.0", uv_bin=_fake_uv(tmp_path),
            python_spec="3.13",
        )
        assert r.ok, r.log
        assert _venv_argv(calls[0]) == ["venv", "--python", "3.13"]
        assert _venv_argv(calls[1]) == ["venv"]
        assert r.venv_python == ""

    @pytest.mark.asyncio
    async def test_a_floor_replaces_the_pin(self, tmp_path, monkeypatch):
        calls = _recording_spawn(monkeypatch, [_Proc(0), _Proc(1, _FLOOR_0_12), _Proc(0), _Proc(0)])
        r = await _install(
            _python_dir(tmp_path), "python", "pypi:x@1.0", uv_bin=_fake_uv(tmp_path),
            python_spec="3.13",
        )
        assert r.ok, r.log
        assert _venv_argv(calls[2]) == ["venv", "--python", ">=3.14"]
        assert r.venv_python == ">=3.14"

    @pytest.mark.asyncio
    async def test_no_pin_keeps_uv_s_default(self, tmp_path, monkeypatch):
        calls = _recording_spawn(monkeypatch, [_Proc(0), _Proc(0)])
        r = await _install(
            _python_dir(tmp_path), "python", "pypi:x@1.0", uv_bin=_fake_uv(tmp_path),
        )
        assert _venv_argv(calls[0]) == ["venv"] and r.venv_python == ""

    @pytest.mark.asyncio
    async def test_without_uv_the_pin_is_not_asked(self, tmp_path, monkeypatch):
        calls = _recording_spawn(monkeypatch, [_Proc(0), _Proc(0)])
        r = await _install(
            _python_dir(tmp_path), "python", "pypi:x@1.0", uv_bin=None, python_spec="3.13",
        )
        assert r.ok and calls[0]["argv"][1:3] == ["-m", "venv"]

    @pytest.mark.asyncio
    async def test_an_interpreter_outside_the_roots_is_replaced_by_a_managed_one(
        self, tmp_path, monkeypatch, _fresh_managed_state,
    ):
        verdicts = iter([True])
        monkeypatch.setattr(mcp_installer, "venv_outside", lambda v, r: next(verdicts, False))
        calls = _recording_spawn(monkeypatch, [_Proc(0), _Proc(0), _Proc(0)])
        r = await _install(
            _python_dir(tmp_path), "python", "pypi:x@1.0", uv_bin=_fake_uv(tmp_path),
            python_spec="3.13", sandbox_roots=[tmp_path],
        )
        assert r.ok, r.log
        assert _venv_argv(calls[1]) == ["venv", "--python", "3.13", "--managed-python"]

    @pytest.mark.asyncio
    async def test_a_failed_managed_download_is_not_retried_for_the_next_install(
        self, tmp_path, monkeypatch, caplog, _fresh_managed_state,
    ):
        monkeypatch.setattr(mcp_installer, "venv_outside", lambda v, r: True)
        calls = _recording_spawn(
            monkeypatch, [_Proc(0), _Proc(1, b"offline"), _Proc(0), _Proc(0), _Proc(0), _Proc(0)])
        r = await _install(
            _python_dir(tmp_path), "python", "pypi:x@1.0", uv_bin=_fake_uv(tmp_path),
            python_spec="3.13", sandbox_roots=[tmp_path],
        )
        assert r.ok, r.log
        assert "--managed-python" in calls[1]["argv"]
        assert "--managed-python" not in calls[2]["argv"]
        assert "stays outside the platform tree" in caplog.text
        calls = _recording_spawn(monkeypatch, [_Proc(0), _Proc(0)])
        r = await _install(
            _python_dir(tmp_path / "second"), "python", "pypi:x@1.0", uv_bin=_fake_uv(tmp_path),
            python_spec="3.13", sandbox_roots=[tmp_path],
        )
        assert r.ok and len(calls) == 2
        assert not any("--managed-python" in c["argv"] for c in calls)

    @pytest.mark.asyncio
    async def test_the_satellite_shape_asks_no_pin_and_no_roots(self, tmp_path, monkeypatch):
        monkeypatch.setattr(mcp_installer, "venv_outside",
                            lambda v, r: pytest.fail("judged without roots"))
        calls = _recording_spawn(monkeypatch, [_Proc(0), _Proc(0)])
        r = await _install(
            _python_dir(tmp_path), "python", "pypi:x@1.0", uv_bin=_fake_uv(tmp_path),
        )
        assert r.ok and len(calls) == 2


class TestVenvInterpreterPaths:
    def _venv(self, tmp_path: Path, home: Path, target: Path) -> Path:
        venv = tmp_path / "mcps" / "custom" / "a" / "venv"
        (venv / "bin").mkdir(parents=True)
        (venv / "pyvenv.cfg").write_text(f"home = {home}\nversion_info = 3.13.14\n")
        (venv / "bin" / "python").symlink_to(target)
        return venv

    def test_inside_and_outside(self, tmp_path):
        interp = tmp_path / "mcps" / ".uv-python" / "cpython-3.13.14" / "bin"
        interp.mkdir(parents=True)
        (interp / "python3.13").write_text("")
        venv = self._venv(tmp_path, interp, interp / "python3.13")
        roots = [(tmp_path / "mcps" / ".uv-python").resolve()]
        assert mcp_installer.venv_outside(venv, roots) is False
        assert mcp_installer.venv_outside(venv, [(tmp_path / "elsewhere").resolve()]) is True

    def test_the_home_alone_counts_for_a_copied_interpreter(self, tmp_path):
        venv = tmp_path / "v"
        (venv / "bin").mkdir(parents=True)
        (venv / "bin" / "python").write_text("a copy")
        (venv / "pyvenv.cfg").write_text(f"home = {tmp_path / 'outside' / 'bin'}\n")
        assert mcp_installer.venv_outside(venv, [venv.resolve()]) is True

    def test_a_venv_with_nothing_readable_is_not_judged(self, tmp_path):
        assert mcp_installer.venv_outside(tmp_path / "missing", [tmp_path]) is False


class TestPruneUvPythons:
    def _tree(self, tmp_path: Path) -> Path:
        mcps = tmp_path / "mcps"
        uvp = mcps / ".uv-python"
        for name in ("cpython-3.13.14-linux", "cpython-3.12.1-linux", "cpython-3.11.9-linux"):
            (uvp / name / "bin").mkdir(parents=True)
            (uvp / name / "bin" / "python3").write_text("")
        (uvp / "cpython-3.13-linux").symlink_to(uvp / "cpython-3.13.14-linux")
        (uvp / "cpython-3.11-linux").symlink_to(uvp / "cpython-3.11.9-linux")
        (uvp / ".lock").write_text("")
        (uvp / ".temp").mkdir()
        return mcps

    def _venv(self, at: Path, interp_bin: Path) -> None:
        (at / "bin").mkdir(parents=True)
        (at / "pyvenv.cfg").write_text(f"home = {interp_bin}\n")
        (at / "bin" / "python").symlink_to(interp_bin / "python3")

    def test_only_unused_interpreters_go(self, tmp_path):
        mcps = self._tree(tmp_path)
        uvp = mcps / ".uv-python"
        # A venv on the minor link, one in an install backup on 3.12.
        self._venv(mcps / "custom" / "a" / "venv", uvp / "cpython-3.13-linux" / "bin")
        self._venv(mcps / "community" / "b.bak" / "venv", uvp / "cpython-3.12.1-linux" / "bin")
        removed = mcp_installer.prune_uv_pythons(mcps)
        assert sorted(removed) == ["cpython-3.11-linux", "cpython-3.11.9-linux"]
        left = sorted(p.name for p in uvp.iterdir())
        assert left == [".lock", ".temp", "cpython-3.12.1-linux",
                        "cpython-3.13-linux", "cpython-3.13.14-linux"]

    def test_an_unreadable_venv_config_removes_nothing(self, tmp_path):
        mcps = self._tree(tmp_path)
        venv = mcps / "custom" / "a" / "venv"
        venv.mkdir(parents=True)
        cfg = venv / "pyvenv.cfg"
        cfg.write_text("home = /x\n")
        cfg.chmod(0)
        try:
            assert mcp_installer.prune_uv_pythons(mcps) == []
        finally:
            cfg.chmod(0o644)
        assert (mcps / ".uv-python" / "cpython-3.11.9-linux").is_dir()

    def test_nothing_on_windows(self, tmp_path, monkeypatch):
        mcps = self._tree(tmp_path)
        monkeypatch.setattr(mcp_installer.sys, "platform", "win32")
        assert mcp_installer.prune_uv_pythons(mcps) == []

    def test_no_uv_python_dir(self, tmp_path):
        assert mcp_installer.prune_uv_pythons(tmp_path) == []


class TestBoundedOutput:
    """A step's output is read to its end with its head and tail kept: a
    build that prints without end cannot fill the process's memory, and a
    stream that never reaches end-of-file in the usual way still ends."""

    @pytest.mark.asyncio
    async def test_a_fake_process_whose_stream_answers_no_bytes_fails_its_test(self):
        """An ``AsyncMock`` process answers every read with a mock, never
        ``b""``: a reader looping to its end on it grew one test process to
        13 GB (the kernel ended it four times on 2026-11-11). The conftest
        guard fails such a fake at its first read."""
        from unittest.mock import AsyncMock
        proc = AsyncMock()
        with pytest.raises(AssertionError, match="real asyncio.StreamReader"):
            await mcp_installer._read_bounded(proc.stdout)

    @pytest.mark.asyncio
    async def test_a_long_output_keeps_its_head_tail_and_a_floor_line(self):
        head = b"start\n" + b"h" * mcp_installer._OUT_HEAD
        middle = b"x" * 400_000 + b"\nboom requires Python >=3.14\n" + b"y" * 400_000
        tail = b"z" * mcp_installer._OUT_TAIL + b"\nthe end\n"
        out = await mcp_installer._read_bounded(_Out(head + middle + tail))
        assert out.startswith("start\n")
        assert out.endswith("the end\n")
        assert "bytes cut" in out
        assert mcp_installer._PY_FLOOR_RE.search(out).group(1).replace(" ", "") == ">=3.14"
        assert len(out) < mcp_installer._OUT_HEAD + mcp_installer._OUT_TAIL + 1024

    @pytest.mark.asyncio
    async def test_a_real_step_that_prints_a_lot_comes_back_bounded(self, tmp_path):
        script = tmp_path / "loud"
        script.write_text("#!/bin/sh\nhead -c 3000000 /dev/zero | tr '\\\\0' a\necho done\n")
        script.chmod(0o755)
        rc, out = await mcp_installer._run_bounded([str(script)], cwd=str(tmp_path),
                                                   env=dict(os.environ), timeout=30)
        assert rc == 0
        assert out.rstrip().endswith("done")
        assert len(out) < mcp_installer._OUT_HEAD + mcp_installer._OUT_TAIL + 1024


class TestKillWaitsForTheGroup:
    @pytest.mark.asyncio
    async def test_a_kill_returns_only_once_the_group_is_empty(self, monkeypatch):
        """The rollback runs after the kill: the kill waits until no process
        of the step's group answers, zombies included, so nothing of the
        build can still write when the backup goes back."""
        import signal as _signal
        proc = await asyncio.create_subprocess_exec(
            "sleep", "20", stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
            start_new_session=True)
        real = os.killpg
        polls = {"left": 3, "asked": 0}

        def _killpg(pgid, sig):
            if sig == 0 and pgid == proc.pid:
                polls["asked"] += 1
                if polls["left"]:
                    polls["left"] -= 1
                    return None
                raise ProcessLookupError
            return real(pgid, sig)
        monkeypatch.setattr(mcp_installer.os, "killpg", _killpg)
        await mcp_installer._kill_tree(proc)
        assert proc.returncode == -_signal.SIGKILL
        assert polls == {"left": 0, "asked": 4}


class TestInterpreterFolders:
    def test_a_community_tool_fetches_into_its_own_category_folder(self, tmp_path):
        root = tmp_path / "mcps"
        assert mcp_installer.uv_python_dir_for(root / "community" / "x") == root / "community" / ".uv-python"
        assert mcp_installer.uv_python_dir_for(root / "custom" / "x") == root / ".uv-python"
        assert mcp_installer.interpreter_dirs(root) == [root / ".uv-python", root / "community" / ".uv-python"]

    @pytest.mark.asyncio
    async def test_the_install_names_the_category_folder_to_uv(self, tmp_path, monkeypatch):
        mcp_dir = tmp_path / "mcps" / "community" / "demo"
        mcp_dir.mkdir(parents=True)
        seen: list[dict] = []

        async def run(cmd, *, cwd, env, timeout, step, mcp_dir):
            seen.append({"step": step, "dir": env.get("UV_PYTHON_INSTALL_DIR"), "cmd": cmd})
            return 1, "nope"
        await _install(mcp_dir, "python", "pypi:demo@1.0", uv_bin=_fake_uv(tmp_path), run=run)
        assert seen[0]["step"] == "venv"
        assert seen[0]["dir"] == str(tmp_path / "mcps" / "community" / ".uv-python")

    def test_the_prune_keeps_what_a_venv_uses_in_both_folders(self, tmp_path):
        root = tmp_path / "mcps"
        for folder in mcp_installer.interpreter_dirs(root):
            (folder / "cpython-3.13-used" / "bin").mkdir(parents=True)
            (folder / "cpython-3.12-unused").mkdir(parents=True)
        for cat, folder in (("custom", root / ".uv-python"), ("community", root / "community" / ".uv-python")):
            venv = root / cat / "t" / "venv"
            venv.mkdir(parents=True)
            (venv / "pyvenv.cfg").write_text(f"home = {folder / 'cpython-3.13-used' / 'bin'}\n")
        assert sorted(mcp_installer.prune_uv_pythons(root)) == ["cpython-3.12-unused"] * 2
        for folder in mcp_installer.interpreter_dirs(root):
            assert sorted(p.name for p in folder.iterdir()) == ["cpython-3.13-used"]


class TestCommunityInterpreterSeed:
    """A community tool's interpreter folder is seeded from the bundled
    tools' own: a copy, the newest patch of the pinned minor, once."""

    def _bundled(self, mcps: Path, *versions: str) -> None:
        for v in versions:
            real = mcps / ".uv-python" / f"cpython-{v}-linux-x86_64-gnu"
            (real / "bin").mkdir(parents=True)
            (real / "bin" / "python3.13").write_text(v)
            (real / "bin" / "python3").symlink_to("python3.13")
        (mcps / ".uv-python" / "cpython-3.13-linux-x86_64-gnu").symlink_to(real)

    def test_the_newest_bundled_patch_is_copied_once(self, tmp_path):
        mcps = tmp_path / "mcps"
        self._bundled(mcps, "3.13.9", "3.13.14")
        tool = mcps / "community" / "demo"
        tool.mkdir(parents=True)
        assert mcp_installer.seed_interpreter(tool, "3.13") is True
        own = mcps / "community" / ".uv-python"
        assert sorted(p.name for p in own.iterdir()) == ["cpython-3.13.14-linux-x86_64-gnu"]
        copied = own / "cpython-3.13.14-linux-x86_64-gnu"
        assert not copied.is_symlink() and (copied / "bin" / "python3").is_symlink()
        assert (copied / "bin" / "python3.13").read_text() == "3.13.14"
        assert mcp_installer.seed_interpreter(tool, "3.13") is False

    @pytest.mark.parametrize("category, minor", [("custom", "3.13"), ("community", "3.12"),
                                                 ("community", ""), ("community", "/usr/bin/python3")])
    def test_nothing_is_copied_for_another_tool_or_minor(self, tmp_path, category, minor):
        mcps = tmp_path / "mcps"
        self._bundled(mcps, "3.13.14")
        tool = mcps / category / "demo"
        tool.mkdir(parents=True)
        assert mcp_installer.seed_interpreter(tool, minor) is False
        assert not (mcps / "community" / ".uv-python").exists()

    @pytest.mark.asyncio
    async def test_a_community_venv_step_starts_with_the_seed(self, tmp_path):
        mcps = tmp_path / "mcps"
        self._bundled(mcps, "3.13.14")
        tool = mcps / "community" / "demo"
        tool.mkdir(parents=True)
        uv = tmp_path / "uv"
        uv.write_text("#!/bin/sh\n")
        seen = []

        async def _run(cmd, **kw):
            seen.append(sorted(p.name for p in (mcps / "community" / ".uv-python").iterdir()))
            return 0, ""
        ok, _log, _spec = await mcp_installer._create_venv(
            tool / "venv", uv_bin=str(uv), python_bin="python3", floor=None, pin="3.13", roots=None,
            env={}, cwd=str(tmp_path), timeout=60, run=_run)
        assert ok and seen == [["cpython-3.13.14-linux-x86_64-gnu"]]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("with_uv", [False, True])
    async def test_a_venv_that_fails_names_its_exit_code(self, tmp_path, with_uv):
        """A tool's environment that could not be made says how its step
        ended, also when the step printed nothing."""
        uv = tmp_path / "uv"
        uv.write_text("#!/bin/sh\n")

        async def _run(cmd, **kw):
            return 3, ""
        ok, log, _spec = await mcp_installer._create_venv(
            tmp_path / "tool" / "venv", uv_bin=str(uv) if with_uv else None, python_bin="python3", floor=None,
            pin=None, roots=None, env={}, cwd=str(tmp_path), timeout=60, run=_run)
        assert not ok and log.splitlines()[-1] == "exit code 3"


class TestReadbacksFollowNoLinkOut:
    def test_a_node_package_json_linked_out_of_the_folder_is_not_read(self, tmp_path):
        outside = tmp_path / "config.json"
        outside.write_text('{"version": "a-secret"}')
        mcp_dir = tmp_path / "tool"
        (mcp_dir / "node_modules" / "pkg").mkdir(parents=True)
        (mcp_dir / "node_modules" / "pkg" / "package.json").symlink_to(outside)
        assert mcp_installer._node_installed_version(mcp_dir, "pkg") == ""

    def test_a_dist_info_linked_out_of_the_venv_is_not_read(self, tmp_path):
        outside = tmp_path / "elsewhere" / "pkg-1.0.dist-info"
        outside.mkdir(parents=True)
        (outside / "METADATA").write_text("Metadata-Version: 2.1\nName: pkg\nVersion: 9.9.9\n")
        site = tmp_path / "venv" / "lib" / "python3.13" / "site-packages"
        site.mkdir(parents=True)
        (site / "pkg-1.0.dist-info").symlink_to(outside)
        assert mcp_installer._python_installed_version(tmp_path / "venv", "pkg") == ""

    def test_a_linked_pyvenv_cfg_is_refused(self, tmp_path):
        (tmp_path / "real.cfg").write_text("home = /usr/bin\n")
        (tmp_path / "venv").mkdir()
        (tmp_path / "venv" / "pyvenv.cfg").symlink_to(tmp_path / "real.cfg")
        with pytest.raises(OSError):
            mcp_installer._pyvenv_home(tmp_path / "venv")

    def test_a_venv_whose_interpreter_is_gone_reads_as_outside(self, tmp_path):
        venv = tmp_path / "venv"
        (venv / "bin").mkdir(parents=True)
        (venv / "pyvenv.cfg").write_text(f"home = {tmp_path / 'gone' / 'bin'}\n")
        assert mcp_installer.venv_outside(venv, [tmp_path]) is True


def _within(fn, *args, wait: float = 3.0, release: Path | None = None) -> bool:
    """Whether ``fn(*args)`` returned within ``wait`` seconds; a pipe it
    waits on is opened for writing afterwards, which lets it go."""
    import os
    import threading
    t = threading.Thread(target=fn, args=args, daemon=True)
    t.start()
    t.join(wait)
    held = t.is_alive()
    if held and release is not None:
        os.close(os.open(release, os.O_WRONLY | os.O_NONBLOCK))
        t.join(wait)
    return not held


class TestBuiltFilesAreReadBounded:
    """A build may leave a pipe, a device or a huge file where the platform
    reads its outputs back: no reader waits on it or reads it whole."""

    def test_the_reader_answers_none_for_anything_but_a_regular_file(self, tmp_path):
        import os
        os.mkfifo(tmp_path / "pipe")
        (tmp_path / "real").write_text("x")
        (tmp_path / "link").symlink_to(tmp_path / "real")
        (tmp_path / "folder").mkdir()
        for name in ("pipe", "link", "folder", "missing"):
            assert mcp_installer.read_built(tmp_path / name) is None, name
        assert mcp_installer.read_built(Path("/dev/zero")) is None
        assert mcp_installer.read_built(tmp_path / "real") == b"x"

    def test_a_huge_sparse_file_is_read_to_the_limit_alone(self, tmp_path):
        big = tmp_path / "METADATA"
        with open(big, "wb") as fh:
            fh.write(b"Version: 1.0\n")
            fh.truncate(100 << 20)
        assert len(mcp_installer.read_built(big)) == mcp_installer.BUILT_READ_LIMIT

    def test_a_pipe_at_a_dist_metadata_never_holds_the_readback(self, tmp_path):
        import os
        info = tmp_path / "venv" / "lib" / "python3.13" / "site-packages" / "demo-99.dist-info"
        info.mkdir(parents=True)
        os.mkfifo(info / "METADATA")
        assert _within(mcp_installer._python_installed_version, tmp_path / "venv", "demo",
                       release=info / "METADATA")

    def test_a_pipe_at_a_venv_config_never_holds_the_prune(self, tmp_path):
        import os
        root = tmp_path / "mcps"
        venv = root / "community" / "demo" / "venv"
        (venv / "lib").mkdir(parents=True)
        (root / "community" / ".uv-python" / "cpython-3.13").mkdir(parents=True)
        os.mkfifo(venv / "lib" / "pyvenv.cfg")
        assert _within(mcp_installer.prune_uv_pythons, root, release=venv / "lib" / "pyvenv.cfg")
        assert mcp_installer.venv_python_minor(venv / "lib") is None

    def test_a_pipe_at_a_node_package_never_holds_the_readback(self, tmp_path):
        import os
        pkg = tmp_path / "tool" / "node_modules" / "pkg"
        pkg.mkdir(parents=True)
        os.mkfifo(pkg / "package.json")
        assert _within(mcp_installer._node_installed_version, tmp_path / "tool", "pkg",
                       release=pkg / "package.json")

    def test_a_package_json_nested_past_the_parser_reads_as_no_version(self, tmp_path):
        pkg = tmp_path / "tool" / "node_modules" / "pkg"
        pkg.mkdir(parents=True)
        (pkg / "package.json").write_text("[" * 60000 + "]" * 60000)
        assert mcp_installer._node_installed_version(tmp_path / "tool", "pkg") == ""

    def test_a_top_package_json_past_the_usual_limit_is_still_read(self, tmp_path):
        pkg = tmp_path / "tool" / "node_modules" / "pkg"
        pkg.mkdir(parents=True)
        (pkg / "package.json").write_text(json.dumps({"description": "x" * 200_000, "version": "1.2.3"}))
        assert mcp_installer._node_installed_version(tmp_path / "tool", "pkg") == "1.2.3"

    def test_a_pipe_named_like_a_venv_config_is_no_venv_to_the_prune(self, tmp_path):
        """The prune reads every venv's config before it removes an unused
        interpreter: a pipe a build left under that name is not a venv, and
        stops the prune no more."""
        import os
        root = tmp_path / "mcps"
        uv = root / ".uv-python"
        (uv / "cpython-3.11.1-linux-x86_64-gnu" / "bin").mkdir(parents=True)
        (root / "community" / "demo" / "venv" / "lib").mkdir(parents=True)
        os.mkfifo(root / "community" / "demo" / "venv" / "lib" / "pyvenv.cfg")
        assert mcp_installer._pyvenv_cfgs(root) == []
        assert mcp_installer.prune_uv_pythons(root) == ["cpython-3.11.1-linux-x86_64-gnu"]

    @pytest.mark.parametrize("written, pinned", [
        ("1.2.3", "1.2.3"), ("2!1.0rc1+local.7", "2!1.0rc1+local.7"),
        ("1.0; rm -rf /", ""), ("$(id)", ""), ("1.0 beta", ""), ("", ""),
    ])
    def test_only_a_plain_version_a_build_wrote_is_pinned(self, tmp_path, written, pinned):
        info = tmp_path / "venv" / "lib" / "python3.13" / "site-packages" / "demo-1.dist-info"
        info.mkdir(parents=True)
        (info / "METADATA").write_text(f"Metadata-Version: 2.1\nName: demo\nVersion: {written}\n")
        assert mcp_installer._python_installed_version(tmp_path / "venv", "demo") == pinned
        pkg = tmp_path / "tool" / "node_modules" / "pkg"
        pkg.mkdir(parents=True, exist_ok=True)
        (pkg / "package.json").write_text(json.dumps({"version": written}))
        assert mcp_installer._node_installed_version(tmp_path / "tool", "pkg") == pinned


@pytest.mark.parametrize("fn", [mcp_installer.install_mcp, mcp_installer._create_venv,
                                mcp_installer._apply_patches])
def test_the_runner_has_no_default(fn):
    """A caller that forgets the runner cannot build at all: a default would
    build as the platform's own child, with no sandbox, silently."""
    import inspect
    assert inspect.signature(fn).parameters["run"].default is inspect.Parameter.empty


class TestStepsGoThroughRun:
    @pytest.mark.asyncio
    async def test_every_step_of_a_python_install_is_named_and_compiles_bytecode(self, tmp_path):
        mcp_dir = tmp_path / "mcps" / "community" / "demo"
        mcp_dir.mkdir(parents=True)
        steps: list[str] = []
        pip_cmds: list[list[str]] = []

        async def run(cmd, *, cwd, env, timeout, step, mcp_dir):
            steps.append(step)
            if step == "pip":
                pip_cmds.append(cmd)
                return (1, "x requires Python >=3.14") if len(pip_cmds) == 1 else (0, "ok")
            return 0, ""
        result = await _install(
            mcp_dir, "python", "pypi:demo@1.0", uv_bin=_fake_uv(tmp_path), run=run)
        assert result.ok
        # The floor retry makes a new venv in a step of its own, then builds again.
        assert steps == ["venv", "pip", "venv", "pip"]
        assert all("--compile-bytecode" in c for c in pip_cmds)

    @pytest.mark.asyncio
    async def test_an_npm_install_and_its_patches_are_named(self, tmp_path, monkeypatch):
        mcp_dir = _node_dir(tmp_path)
        (mcp_dir / "patches").mkdir()
        (mcp_dir / "patches" / "a.patch").write_text("x")
        steps: list[str] = []
        monkeypatch.setattr(mcp_installer.shutil, "which", lambda n: "/usr/bin/git" if n == "git" else None)

        async def run(cmd, *, cwd, env, timeout, step, mcp_dir):
            steps.append(step)
            if step == "npm":
                (mcp_dir / "node_modules" / "pkg").mkdir(parents=True, exist_ok=True)
                (mcp_dir / "node_modules" / "pkg" / "package.json").write_text('{"version": "1.0.0"}')
            return (0, "Applied patch") if step == "patch" and "--check" not in cmd else (1 if "--check" in cmd else 0, "")
        result = await _install(mcp_dir, "node", "npm:pkg@1.0.0", run=run)
        assert result.ok, result.log
        assert steps == ["npm", "patch", "patch"]
