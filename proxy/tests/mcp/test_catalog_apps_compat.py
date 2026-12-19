"""Released installs read the same live catalogs that 2.1 changes.

A 2.0.0 install's readers of app entries are vendored here as the release
commit shipped them, each proved present in that commit's source, and run over
a registry that holds entries: the catalog stays readable, no entry reaches a
2.0.0 install, and nothing it lists changes. Releases 2.0.0 and 1.9.1 then run
their own modules over a signed copy of the three lists."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
RELEASE = "5a8ab405c"
# The prep catalog checked out beside this repository, when it serves an entry
# (``OTODOCK_AGENTS_PREP`` names another checkout, as the release check's tests read it).
PREP = Path(os.environ.get("OTODOCK_AGENTS_PREP") or REPO_ROOT.parent / "otodock-community-agents-prep")

TEMPLATE = {"slug": "front-desk", "version": "1.0.0", "required_mcps": [],
            "apps": [{"slug": "hiring", "title": "Hiring", "visibility": "agent", "app_json": {"title": "Hiring"},
                      "blueprint_json": None, "tree_sha": "t", "sig": "s", "has_server": True}]}
ENTRY = {"slug": "hiring-board", "version": "1.0.0", "kind": "agent", "title": "Hiring board",
         "app_json": {"title": "Hiring board"}, "blueprint_json": None, "tree_sha": "t", "sig": "s2",
         "has_server": True, "required_mcps": []}
REGISTRY = {"registry_version": "1", "platform_min_version": "0.4.0", "agents": [TEMPLATE], "apps": [ENTRY]}

# The loops and the filter, as 2.0.0 shipped them, each with the line its
# source holds.
BROWSE = ("proxy/api/mcp/community.py", 'for entry in registry.get("agents", [])')
INSTALL = ("proxy/services/community/community_agent_installer.py", 'for e in registry.get("agents", [])')
DIALOG = ("proxy/services/community/community_department_sets.py",
          'if not isinstance(a, dict) or not isinstance(a.get("app_json"), dict):')
EXTRACT = ("proxy/services/community/community_agents_catalog.py", 'if not rel or not rel.startswith(f"{template_slug}/"):')


def _browse(registry: dict) -> list[dict]:
    return [{**entry, "installed_as": []} for entry in registry.get("agents", [])]


def _install_lookup(registry: dict, slug: str) -> dict | None:
    return next((e for e in registry.get("agents", []) if e.get("slug") == slug), None)


def _dialog_apps(entry: dict) -> list[str]:
    out = []
    for a in entry.get("apps") or []:
        if not isinstance(a, dict) or not isinstance(a.get("app_json"), dict):
            continue
        out.append(str(a.get("slug") or ""))
    return out


def _extracted(rel: str, template_slug: str) -> bool:
    return bool(rel) and rel.startswith(f"{template_slug}/")


def _released(path: str) -> str:
    out = subprocess.run(["git", "-C", str(REPO_ROOT), "show", f"{RELEASE}:{path}"],
                         capture_output=True, text=True, check=False)
    if out.returncode != 0:
        pytest.skip("the 2.0.0 release commit is not in this checkout")
    return out.stdout


@pytest.mark.parametrize("vendored", [BROWSE, INSTALL, DIALOG, EXTRACT], ids=lambda v: v[0].rsplit("/", 1)[-1])
def test_the_vendored_readers_are_the_released_ones(vendored):
    path, line = vendored
    assert line in _released(path)
    if path == BROWSE[0]:
        # Its answer names four keys of the registry, never "apps".
        assert 'registry.get("apps")' not in _released(path)


def _registries() -> list[dict]:
    out = [REGISTRY]
    if (PREP / "registry.json").is_file():
        served = json.loads((PREP / "registry.json").read_text(encoding="utf-8"))
        if served.get("apps"):
            out.append(served)
    return out


@pytest.mark.parametrize("registry", _registries(), ids=lambda r: f"{len(r.get('apps') or [])} entries")
def test_a_2_0_install_reads_a_registry_with_entries(registry):
    entries = {e["slug"] for e in registry.get("apps") or []}
    assert entries, "the registry holds an entry"
    listed = _browse(registry)
    # Every template it lists is one it listed before; no entry is among them.
    assert [a["slug"] for a in listed] == [a["slug"] for a in registry["agents"]]
    assert not entries & {a["slug"] for a in listed}
    for slug in entries:
        assert _install_lookup(registry, slug) is None
        assert not _extracted(f"apps/{slug}/app/app.json", slug)
    # A template's apps still reach its dialog as they did.
    for template in registry["agents"]:
        assert _dialog_apps(template) == [a["slug"] for a in template.get("apps") or []
                                         if isinstance(a.get("app_json"), dict)]


def test_the_released_tarball_reader_never_takes_the_entries_folder():
    """2.0.0 extracts ``<template slug>/`` alone: a template called ``apps``
    would be the only way in, and the catalog refuses that name."""
    assert not _extracted("apps/hiring-board/app/app.json", "front-desk")
    assert _extracted("front-desk/agent.json", "front-desk")


# ---------------------------------------------------------------------------
# Released installs read the signed lists
# ---------------------------------------------------------------------------
#
# Each release's own modules run in a process of their own (they carry the
# suite's module names), from ``git archive`` of the release commit, over an
# unsigned and a signed copy of each list; what each reader answers must be
# the same apart from the new keys it passes through.

SIGNED_RELEASES = {"2.0.0": "3f8e088bc", "1.9.1": "60e665111"}
PUBLIC = {kind: REPO_ROOT.parent / f"otodock-community-{kind}" for kind in ("mcps", "skills", "agents")}
PREPS = {kind: REPO_ROOT.parent / f"otodock-community-{kind}-prep" for kind in ("mcps", "skills", "agents")}
SAMPLE = {
    "mcps": {"registry_version": "1", "platform_min_version": "1.0.0",
             "mcps": [{"name": "demo", "label": "Demo", "version": "", "source": "npm:demo-mcp",
                       "runtime": "node", "manifest_hash": "0123456789abcdef"}]},
    "skills": {"registry_version": "1", "platform_min_version": "1.2.0",
               "skills": [{"name": "writing", "label": "Writing", "version": "1.0.0", "runtime": "none"}]},
    "agents": REGISTRY,
}

READERS = r'''
import asyncio, json, sys
root, data = sys.argv[1], sys.argv[2]
sys.path.insert(0, root)
from services.community import community_catalog as cc
from services.community import community_agents_catalog as ac
from services.community import community_department_sets as ds
from services.community import mcp_source_swap as ss
lists = json.loads(open(data).read())

async def main():
    out = {}
    for label, docs in lists.items():
        cc._registry_cache.value = None
        cc._skills_registry_cache.value = None
        ac._registry_cache.value = None
        async def served(url, etag, docs=docs):
            kind = "skills" if "skills" in url else "agents" if "agents" in url else "mcps"
            return docs[kind], None, 200
        cc._http_get_json = served
        ac._http_get_json = served
        mcps = await cc.fetch_registry()
        skills = await cc.fetch_skills_registry()
        agents = await ac.fetch_registry()
        out[label] = {
            "mcps": [cc.augment_entry(e, {}, {}) for e in mcps.get("mcps", [])],
            "identities": [ss.entry_identity(e) for e in mcps.get("mcps", []) if isinstance(e, dict)],
            "skills": [cc.augment_entry(e, {}, {}) for e in skills.get("skills", [])],
            "agents": [ac.augment_entry(e, {}) for e in agents.get("agents", [])],
            "templates": [ds.template_entry(agents, e.get("slug")) for e in agents.get("agents", [])],
        }
    print(json.dumps(out, default=str))

asyncio.run(main())
'''


def _list_of(kind: str) -> list[tuple[str, dict]]:
    """The lists a released install meets: the public catalog's as it lies,
    each prep's as its generator wrote it, else a sample."""
    out = []
    for where, folder in (("public", PUBLIC[kind]), ("prep", PREPS[kind])):
        path = folder / "registry.json"
        if path.is_file():
            out.append((where, json.loads(path.read_text(encoding="utf-8"))))
    return out or [("sample", SAMPLE[kind])]


def _signed_copy(kind: str, doc: dict) -> dict:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from services.community import catalog_trust
    copy_ = json.loads(json.dumps(doc))
    for list_key in catalog_trust.FOLDER_LISTS[kind]:
        for entry in copy_.get(list_key) or []:
            entry["files_sha256"] = "0" * 64
    copy_["catalog"] = kind
    copy_["sequence"] = 1
    return catalog_trust.sign_document(kind, copy_, Ed25519PrivateKey.generate())


def _without_new_keys(value):
    if isinstance(value, dict):
        return {k: _without_new_keys(v) for k, v in value.items() if k != "files_sha256"}
    if isinstance(value, list):
        return [_without_new_keys(v) for v in value]
    return value


def _unsigned_copy(doc: dict) -> dict:
    """The list without what signing adds: a public list lies signed on disk
    since its catalog's first signed publication."""
    return _without_new_keys({k: v for k, v in doc.items() if k not in ("catalog", "sequence", "signature")})


@pytest.fixture(scope="module", params=sorted(SIGNED_RELEASES.items()), ids=lambda r: r[0])
def released(request, tmp_path_factory):
    """A release's own ``proxy/``, exported into a folder of its own."""
    version, commit = request.param
    known = subprocess.run(["git", "-C", str(REPO_ROOT), "cat-file", "-e", f"{commit}^{{commit}}"],
                           capture_output=True, check=False)
    if known.returncode != 0:
        pytest.skip(f"release {version} ({commit}) is not in this checkout: the release gate runs this test "
                    "where both release commits are, and fails on this skip")
    root = tmp_path_factory.mktemp(f"release-{version}")
    archive = subprocess.run(["git", "-C", str(REPO_ROOT), "archive", commit, "proxy",
                              ":(exclude)proxy/tests", ":(exclude)proxy/docs"], capture_output=True, check=True)
    subprocess.run(["tar", "-x", "-C", str(root)], input=archive.stdout, check=True)
    return version, root / "proxy"


@pytest.mark.parametrize("pick", [0, 1], ids=["first", "second"])
def test_a_released_install_reads_a_signed_list_as_it_read_the_unsigned_one(released, pick, tmp_path):
    version, root = released
    lists: dict[str, dict] = {"unsigned": {}, "signed": {}, "as it lies": {}}
    for kind in ("mcps", "skills", "agents"):
        found = _list_of(kind)
        _where, doc = found[min(pick, len(found) - 1)]
        unsigned = _unsigned_copy(doc)
        lists["unsigned"][kind] = unsigned
        lists["signed"][kind] = _signed_copy(kind, unsigned)
        lists["as it lies"][kind] = doc
    data = tmp_path / "lists.json"
    data.write_text(json.dumps(lists))
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    env = {"PATH": os.environ.get("PATH", ""), "HOME": str(scratch), "PLATFORM_CONFIG_DIR": str(scratch),
           "PLATFORM_DATA_DIR": str(scratch)}
    ran = subprocess.run([sys.executable, "-I", "-c", READERS, str(root), str(data)], capture_output=True,
                         text=True, env=env, cwd=str(root), check=False, timeout=180)
    assert ran.returncode == 0, f"release {version}'s readers failed:\n{ran.stderr[-3000:]}"
    read = json.loads(ran.stdout.strip().splitlines()[-1])
    assert read["unsigned"]["mcps"] or read["unsigned"]["agents"], "the lists hold entries"
    assert _without_new_keys(read["signed"]) == read["unsigned"]
    assert _without_new_keys(read["as it lies"]) == read["unsigned"]
