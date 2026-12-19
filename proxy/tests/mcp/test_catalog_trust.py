"""A catalog's signed list and the folders it names (``catalog_trust``).

Every refusal here is a ``CatalogRefused``: an error inside the check never
reads as "unreachable". The keys are made in the tests; the golden vectors'
seed is a public constant whose key id no install trusts.
"""

from __future__ import annotations

import ast
import copy
import hashlib
import io
import json
import re
import tarfile
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from services.community import catalog_trust as ct

PROXY = Path(__file__).resolve().parents[2]

# The golden vectors: a change to the signed bytes or to the folder hash
# makes every released install refuse every catalog.
GOLDEN_SEED = bytes(range(32))
GOLDEN_KEY_ID = "56475aa75463474c"
GOLDEN_MESSAGE_SHA256 = "3080d3caadc26b17afe2fec4f3e4f72d42c1a4e6573f95c06d40f48513640845"
GOLDEN_SIGNATURE = "ZSu9LoSB5ZVeDW1dpiWZpq4LEClQe-A1KR0r0lc2cUpbu9KlInXCT3Aere9xdl737q5Oad6wcdNZPkljtYe2AA"
GOLDEN_FILES_SHA256 = "9295370c6880433d04163a015a639aabaea75270a7121950d7fc1d411851ad9e"
LONG_NAME = "l" * 120 + ".txt"
GOLDEN_FILES = {
    "manifest.json": b'{"name": "demo"}\n', ".hidden": b"dot\n", "empty.txt": b"",
    "nested/deep/file.txt": b"deep\n", "ünïcode.txt": "ü\n".encode(), LONG_NAME: b"long\n",
    "run.sh": b"#!/bin/sh\necho hi\n",
}


def _key() -> Ed25519PrivateKey:
    return Ed25519PrivateKey.generate()


def _public(key: Ed25519PrivateKey) -> tuple[str, str]:
    raw = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return ct.key_id_of(raw), ct.b64url(raw)


def _keys(*keys: Ed25519PrivateKey) -> dict[str, str]:
    return dict(_public(k) for k in keys)


def _doc(catalog: str = "mcps", sequence: int = 1, **extra) -> dict:
    lists = {"mcps": {"mcps": [{"name": "demo", "files_sha256": "a" * 64}]},
             "skills": {"skills": [{"name": "demo", "files_sha256": "a" * 64}]},
             "agents": {"agents": [{"slug": "demo", "files_sha256": "a" * 64}]}}[catalog]
    return {"registry_version": "1", "catalog": catalog, "sequence": sequence, **lists, **extra}


def _tar(prefix: str, folders: dict[str, dict[str, bytes]], registry: dict | None = None,
         link_in: str = "", empty_dir_in: str = "") -> bytes:
    """A catalog's tarball as GitHub serves one: ``<prefix>/<folder>/...``."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz", format=tarfile.PAX_FORMAT) as tar:
        def add_dir(name: str) -> None:
            info = tarfile.TarInfo(name)
            info.type = tarfile.DIRTYPE
            info.mode = 0o755
            tar.addfile(info)

        def add_file(name: str, data: bytes, mode: int = 0o644) -> None:
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = mode
            tar.addfile(info, io.BytesIO(data))

        add_dir(prefix)
        if registry is not None:
            add_file(f"{prefix}/registry.json", json.dumps(registry).encode())
        for folder, files in folders.items():
            add_dir(f"{prefix}/{folder}")
            if empty_dir_in == folder:
                add_dir(f"{prefix}/{folder}/emptydir")
            for rel, data in files.items():
                add_file(f"{prefix}/{folder}/{rel}", data, 0o755 if rel == "run.sh" else 0o644)
            if link_in == folder:
                link = tarfile.TarInfo(f"{prefix}/{folder}/link")
                link.type = tarfile.SYMTYPE
                link.linkname = "manifest.json"
                tar.addfile(link)
    return buf.getvalue()


def _hash_of(files: dict[str, bytes]) -> str:
    """The folder hash recomputed by hand, apart from the module."""
    entries = {rel: hashlib.sha256(data).hexdigest() for rel, data in files.items()}
    blob = json.dumps({"files": entries}, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(blob.encode()).hexdigest()


# ---------------------------------------------------------------------------
# The signed bytes
# ---------------------------------------------------------------------------

def test_the_golden_message_and_signature_never_change():
    key = Ed25519PrivateKey.from_private_bytes(GOLDEN_SEED)
    doc = {"registry_version": "1", "catalog": "mcps", "sequence": 1,
           "mcps": [{"name": "demo", "files_sha256": "0" * 64}]}
    signed = ct.sign_document("mcps", doc, key)
    assert signed["signature"]["key_id"] == GOLDEN_KEY_ID
    message = ct.signed_message("mcps", GOLDEN_KEY_ID, signed)
    assert message.startswith(b"OtoDock catalog list v1\nmcps\n" + GOLDEN_KEY_ID.encode() + b"\n")
    assert hashlib.sha256(message).hexdigest() == GOLDEN_MESSAGE_SHA256
    assert signed["signature"]["ed25519"] == GOLDEN_SIGNATURE


def test_the_golden_key_is_trusted_by_no_install():
    assert GOLDEN_KEY_ID not in ct.CATALOG_KEYS


def test_a_list_signed_by_a_trusted_key_verifies():
    key = _key()
    signed = ct.sign_document("mcps", _doc(), key)
    assert ct.verify("mcps", signed, _keys(key)) is signed


def test_the_platform_trusts_no_key_on_its_own_and_refuses_every_list():
    key = _key()
    signed = ct.sign_document("mcps", _doc(), key)
    with pytest.raises(ct.CatalogRefused) as caught:
        ct.verify("mcps", signed)
    assert caught.value.reason == "unknown-key"


def _refusal(catalog: str, doc, keys) -> str:
    with pytest.raises(ct.CatalogRefused) as caught:
        ct.verify(catalog, doc, keys)
    return caught.value.reason


def test_a_list_with_no_signature_is_refused():
    key = _key()
    signed = ct.sign_document("mcps", _doc(), key)
    del signed["signature"]
    assert _refusal("mcps", signed, _keys(key)) == "unsigned"


@pytest.mark.parametrize("signature", [
    "abc", ["k", "s"], {"key_id": "0" * 16}, {"key_id": 1, "ed25519": "x"},
    {"key_id": "0" * 16, "ed25519": "x", "more": "y"},
])
def test_a_signature_that_is_not_an_object_of_two_strings_is_refused(signature):
    key = _key()
    signed = ct.sign_document("mcps", _doc(), key)
    signed["signature"] = signature
    assert _refusal("mcps", signed, _keys(key)) == "bad-signature"


def test_a_signature_that_is_not_base64url_is_refused():
    key = _key()
    signed = ct.sign_document("mcps", _doc(), key)
    signed["signature"]["ed25519"] = "not base64 at all!"
    assert _refusal("mcps", signed, _keys(key)) == "bad-signature"


def test_a_changed_byte_is_refused():
    key = _key()
    signed = ct.sign_document("mcps", _doc(), key)
    signed["mcps"][0]["files_sha256"] = "b" * 64
    assert _refusal("mcps", signed, _keys(key)) == "bad-signature"


def test_a_signature_moved_to_another_trusted_key_id_is_refused():
    one, other = _key(), _key()
    signed = ct.sign_document("mcps", _doc(), one)
    signed["signature"]["key_id"] = _public(other)[0]
    assert _refusal("mcps", signed, _keys(one, other)) == "bad-signature"


def test_a_key_the_install_does_not_trust_is_refused():
    signer, trusted = _key(), _key()
    signed = ct.sign_document("mcps", _doc(), signer)
    assert _refusal("mcps", signed, _keys(trusted)) == "unknown-key"


def test_a_list_signed_for_one_catalog_is_never_read_as_another():
    key = _key()
    mcps = ct.sign_document("mcps", _doc("mcps"), key)
    assert _refusal("skills", mcps, _keys(key)) == "wrong-catalog"
    relabelled = {**mcps, "catalog": "skills", "skills": mcps["mcps"]}
    assert _refusal("skills", relabelled, _keys(key)) == "bad-signature"


@pytest.mark.parametrize("sequence", [0, -1, True, "1", 1.0, None])
def test_a_sequence_that_is_not_a_whole_number_of_one_or_more_is_refused(sequence):
    key = _key()
    doc = _doc()
    doc["sequence"] = 1
    signed = ct.sign_document("mcps", doc, key)
    signed["sequence"] = sequence
    assert _refusal("mcps", signed, _keys(key)) == "bad-sequence"


def test_an_entry_with_no_files_hash_is_refused():
    key = _key()
    doc = _doc()
    del doc["mcps"][0]["files_sha256"]
    signed = ct.sign_document("mcps", doc, key)
    assert _refusal("mcps", signed, _keys(key)) == "no-files-hash"


@pytest.mark.parametrize("files", [7, "A" * 64, "a" * 63, None])
def test_a_files_hash_that_is_not_64_lowercase_hex_is_refused(files):
    key = _key()
    doc = _doc()
    doc["mcps"][0]["files_sha256"] = files
    signed = ct.sign_document("mcps", doc, key)
    assert _refusal("mcps", signed, _keys(key)) == "no-files-hash"


def test_a_missing_folder_list_is_refused():
    key = _key()
    doc = _doc()
    del doc["mcps"]
    signed = ct.sign_document("mcps", doc, key)
    assert _refusal("mcps", signed, _keys(key)) == "no-list"


def test_the_agents_list_may_have_no_apps_and_its_apps_carry_hashes():
    key = _key()
    plain = ct.sign_document("agents", _doc("agents"), key)
    assert ct.verify("agents", plain, _keys(key))
    with_app = _doc("agents", apps=[{"slug": "board"}])
    assert _refusal("agents", ct.sign_document("agents", with_app, key), _keys(key)) == "no-files-hash"


def test_a_list_that_is_no_object_is_refused():
    assert _refusal("mcps", ["not", "a", "list"], {}) == "not-a-list"


@pytest.mark.parametrize("bad", [1.5, float("nan"), 2**53, -(2**53), "\ud800"])
def test_a_value_two_readers_could_read_apart_is_refused(bad):
    key = _key()
    doc = _doc(note=bad)
    with pytest.raises(ValueError):
        ct.sign_document("mcps", doc, key)
    signed = ct.sign_document("mcps", _doc(), key)
    signed["note"] = bad
    assert _refusal("mcps", signed, _keys(key)) == "not-canonical"


def test_a_key_outside_the_basic_multilingual_plane_is_refused():
    key = _key()
    with pytest.raises(ValueError):
        ct.sign_document("mcps", _doc(**{"\U0001f600": 1}), key)


def test_the_largest_exact_integer_is_signed():
    key = _key()
    signed = ct.sign_document("mcps", _doc(note=2**53 - 1), key)
    assert ct.verify("mcps", signed, _keys(key))


def test_an_error_inside_the_check_is_a_refusal_never_another_exception():
    key = _key()
    signed = ct.sign_document("mcps", _doc(), key)
    trusted = {k: "@@@" for k in _keys(key)}  # a trusted key that does not decode
    with pytest.raises(ct.CatalogRefused):
        ct.verify("mcps", signed, trusted)


def test_the_strict_parse_refuses_a_duplicate_key_and_nan():
    with pytest.raises(ValueError):
        ct.parse_list(b'{"a": 1, "a": 2}')
    with pytest.raises(ValueError):
        ct.parse_list(b'{"a": NaN}')
    assert ct.parse_list(b'{"a": 1}') == {"a": 1}


def test_a_page_with_no_catalog_list_is_not_a_list():
    assert not ct.looks_like_list("mcps", {"error": "blocked by policy"})
    assert not ct.looks_like_list("mcps", "<html>")
    assert ct.looks_like_list("mcps", {"mcps": []})
    assert ct.looks_like_list("mcps", {"signature": {}})


def test_the_sentences_name_the_catalog_and_the_package():
    assert ct.CatalogRefused("mcps", "unsigned").sentence == (
        "The list of community MCPs did not pass OtoDock's check, so nothing is installed from it now.")
    assert ct.CatalogRefused("agents", "files-differ", "front-desk").sentence == (
        "The files of front-desk differ from the list OtoDock signed, so it was not installed.")
    assert ct.CatalogStale("skills").sentence == (
        "The list of community skills is being updated. Try again in a few minutes.")


# ---------------------------------------------------------------------------
# The kept number
# ---------------------------------------------------------------------------

def test_the_kept_number_is_the_highest_of_the_trusted_keys():
    assert ct.kept_number({"a" * 16: 4, "b" * 16: 9}, ["a" * 16, "b" * 16]) == 9
    assert ct.kept_number({"a" * 16: 4, "b" * 16: 9}, ["a" * 16]) == 4  # b was dropped by a release
    assert ct.kept_number({}, ["a" * 16]) is None


def test_an_older_list_is_never_used_and_an_equal_one_is_the_same():
    assert ct.is_older(8, 9)
    assert not ct.is_older(9, 9)
    assert not ct.is_older(10, 9)
    assert not ct.is_older(1, None)


# ---------------------------------------------------------------------------
# The folders
# ---------------------------------------------------------------------------

def test_the_golden_folder_hash_through_the_mcps_extractor(tmp_path):
    from services.community.mcp_catalog_fetch import _extract_mcp_subfolder
    tarball = _tar("OtoDock-community-mcps-0000000", {"demo": GOLDEN_FILES}, link_in="demo", empty_dir_in="demo")
    folder = _extract_mcp_subfolder(tarball, "demo", tmp_path)
    assert ct.files_sha256(folder) == GOLDEN_FILES_SHA256 == _hash_of(GOLDEN_FILES)


def test_the_golden_folder_hash_through_the_agents_extractor(tmp_path):
    from services.community.community_agents_catalog import _extract_folders
    tarball = _tar("OtoDock-community-agents-0000000", {"demo": GOLDEN_FILES}, link_in="demo", empty_dir_in="demo")
    root = _extract_folders(tarball, ["demo"], into=tmp_path)
    assert ct.files_sha256(root / "demo") == GOLDEN_FILES_SHA256


def test_a_dotfile_and_an_empty_file_count_and_a_mode_does_not(tmp_path):
    (tmp_path / "a").write_bytes(b"x")
    before = ct.files_sha256(tmp_path)
    (tmp_path / ".dot").write_bytes(b"")
    assert ct.files_sha256(tmp_path) != before
    (tmp_path / ".dot").unlink()
    (tmp_path / "a").chmod(0o755)
    assert ct.files_sha256(tmp_path) == before
    (tmp_path / "empty-folder").mkdir()
    assert ct.files_sha256(tmp_path) == before


def test_a_link_in_a_folder_is_not_followed(tmp_path):
    (tmp_path / "a").write_bytes(b"x")
    before = ct.files_sha256(tmp_path)
    (tmp_path / "outside").symlink_to("/etc/hostname")
    assert ct.files_sha256(tmp_path) == before


def _signed_tarball(key, catalog="mcps", folders=None, prefix="OtoDock-community-mcps-1111111", sequence=1,
                    change=None) -> bytes:
    folders = folders or {"demo": {"manifest.json": b'{"name": "demo"}\n', "server.py": b"print(1)\n"}}
    id_key = "name" if catalog in ("mcps", "skills") else "slug"
    list_key = ct.FOLDER_LISTS[catalog][0]
    doc = {"registry_version": "1", "catalog": catalog, "sequence": sequence,
           list_key: [{id_key: name, "files_sha256": _hash_of(files)} for name, files in folders.items()]}
    signed = ct.sign_document(catalog, doc, key)
    served = copy.deepcopy(folders)
    if change:
        change(served)
    return _tar(prefix, served, registry=signed)


def test_a_tarball_proves_its_folders_against_its_own_list(tmp_path):
    key = _key()
    tarball = _signed_tarball(key)
    from unittest.mock import patch
    with patch.object(ct, "CATALOG_KEYS", _keys(key)):
        proved = ct.prove("mcps", tarball, None, tmp_path)
    assert set(proved.folders) == {("mcps", "demo")}
    assert (proved.folders[("mcps", "demo")] / "server.py").read_bytes() == b"print(1)\n"


def test_a_folder_changed_after_signing_is_refused_by_name(tmp_path):
    key = _key()

    def change(folders):
        folders["demo"]["server.py"] = b"print(2)\n"

    tarball = _signed_tarball(key, change=change)
    from unittest.mock import patch
    with patch.object(ct, "CATALOG_KEYS", _keys(key)), pytest.raises(ct.CatalogRefused) as caught:
        ct.prove("mcps", tarball, None, tmp_path)
    assert (caught.value.reason, caught.value.entry) == ("files-differ", "demo")
    assert list(tmp_path.iterdir()) == []  # the refused extract left nothing behind


def test_a_file_added_after_signing_is_refused(tmp_path):
    key = _key()

    def change(folders):
        folders["demo"]["extra.py"] = b"x"

    tarball = _signed_tarball(key, change=change)
    from unittest.mock import patch
    with patch.object(ct, "CATALOG_KEYS", _keys(key)), pytest.raises(ct.CatalogRefused):
        ct.prove("mcps", tarball, None, tmp_path)


def test_a_tarball_with_no_list_is_refused_never_unreadable(tmp_path):
    tarball = _tar("OtoDock-community-mcps-2222222", {"demo": {"manifest.json": b"{}"}})
    with pytest.raises(ct.CatalogRefused) as caught:
        ct.prove("mcps", tarball, None, tmp_path)
    assert caught.value.reason == "no-registry"


def test_an_unsigned_list_inside_a_tarball_is_refused(tmp_path):
    tarball = _tar("OtoDock-community-mcps-3333333", {"demo": {"manifest.json": b"{}"}},
                   registry={"registry_version": "1", "mcps": [{"name": "demo"}]})
    with pytest.raises(ct.CatalogRefused):
        ct.prove("mcps", tarball, None, tmp_path)


def test_a_page_in_place_of_a_tarball_is_a_refusal(tmp_path):
    with pytest.raises(ct.CatalogRefused):
        ct.prove("mcps", b"<html>blocked</html>", None, tmp_path)


def test_an_entry_the_tarball_lacks_is_refused(tmp_path):
    key = _key()
    tarball = _signed_tarball(key)
    from unittest.mock import patch
    with patch.object(ct, "CATALOG_KEYS", _keys(key)), pytest.raises(ct.CatalogRefused) as caught:
        ct.prove("mcps", tarball, [("mcps", "absent")], tmp_path)
    assert caught.value.reason == "no-entry"


def test_an_extracted_folder_with_no_entry_is_refused(tmp_path):
    key = _key()
    folders = {"demo": {"manifest.json": b'{"name": "demo"}\n'}, "stray": {"manifest.json": b'{"name": "stray"}\n'}}
    signed = ct.sign_document("mcps", {"registry_version": "1", "catalog": "mcps", "sequence": 1,
                                        "mcps": [{"name": "demo", "files_sha256": _hash_of(folders["demo"])}]}, key)
    tarball = _tar("OtoDock-community-mcps-4444444", folders, registry=signed)
    from unittest.mock import patch
    with patch.object(ct, "CATALOG_KEYS", _keys(key)), pytest.raises(ct.CatalogRefused) as caught:
        ct.prove("mcps", tarball, [("mcps", "stray")], tmp_path)
    assert caught.value.reason == "no-entry"


def test_an_entry_whose_folder_is_missing_is_refused(tmp_path):
    key = _key()
    signed = ct.sign_document("mcps", {"registry_version": "1", "catalog": "mcps", "sequence": 1,
                                        "mcps": [{"name": "ghost", "files_sha256": "a" * 64}]}, key)
    tarball = _tar("OtoDock-community-mcps-5555555", {"demo": {"manifest.json": b"{}"}}, registry=signed)
    from unittest.mock import patch
    with patch.object(ct, "CATALOG_KEYS", _keys(key)), pytest.raises(ct.CatalogRefused) as caught:
        ct.prove("mcps", tarball, None, tmp_path)
    assert (caught.value.reason, caught.value.entry) == ("no-folder", "ghost")


def test_the_agents_tarball_proves_a_template_and_an_app_entry(tmp_path):
    key = _key()
    template = {"agent.json": b'{"slug": "front-desk"}', "prompt.md": b"Hello"}
    app = {"app.json": b'{"title": "Board"}', "client/index.html": b"<p>"}
    doc = {"registry_version": "1", "catalog": "agents", "sequence": 3,
           "agents": [{"slug": "front-desk", "files_sha256": _hash_of(template)}],
           "apps": [{"slug": "board", "files_sha256": _hash_of(app)}],
           "departments": [{"slug": "office"}]}
    signed = ct.sign_document("agents", doc, key)
    tarball = _tar("OtoDock-community-agents-6666666", {"front-desk": template, "apps/board": app}, registry=signed)
    from unittest.mock import patch
    with patch.object(ct, "CATALOG_KEYS", _keys(key)):
        proved = ct.prove("agents", tarball, None, tmp_path)
    assert set(proved.folders) == {("agents", "front-desk"), ("apps", "board")}


def test_the_entries_of_each_folder_list():
    doc = {"agents": [{"slug": "a"}], "apps": [{"slug": "b"}], "departments": [{"slug": "c"}]}
    assert ct.entry_folders("agents", doc) == [("agents", "a"), ("apps", "b")]
    assert ct.entry_folders("mcps", {"mcps": [{"name": "m"}]}) == [("mcps", "m")]


# ---------------------------------------------------------------------------
# No knob
# ---------------------------------------------------------------------------

def test_the_trusted_keys_read_no_environment_and_no_setting():
    source = (PROXY / "services" / "community" / "catalog_trust.py").read_text()
    tree = ast.parse(source)
    names = {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)}
    names |= {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)}
    assert not {"environ", "getenv", "get_platform_setting", "forced_settings"} & names
    assigned = [node for node in ast.walk(tree) if isinstance(node, ast.AnnAssign)
                and isinstance(node.target, ast.Name) and node.target.id == "CATALOG_KEYS"]
    assert len(assigned) == 1 and isinstance(assigned[0].value, ast.Dict)


def _key_set_faults(keys: dict[str, str]) -> list[str]:
    """What is wrong with a set of trusted keys as the constant holds it."""
    faults = [] if len(keys) <= 2 else [f"{len(keys)} keys, two at most"]
    for key_id, public in keys.items():
        try:
            raw = ct._b64url_decode(public)
        except ValueError:
            faults.append(f"{key_id}: not base64url")
            continue
        if len(raw) != 32:
            faults.append(f"{key_id}: {len(raw)} bytes")
        elif ct.key_id_of(raw) != key_id:
            faults.append(f"{key_id}: the id of another key")
    return faults


def test_each_trusted_key_id_is_the_id_of_its_own_public_half():
    # The constant is edited by hand from a printed line, and it decides
    # which lists every install accepts.
    assert _key_set_faults(ct.CATALOG_KEYS) == []


def test_the_platform_checks_only_with_a_trusted_key():
    # With no trusted key every list is refused: a tree that checks
    # catalogs and trusts no key would refuse every catalog on every install.
    assert not ct.PLATFORM_CHECKS or ct.CATALOG_KEYS


def test_the_key_set_check_finds_each_fault():
    one, two, three = (_keys(Ed25519PrivateKey.generate()) for _ in range(3))
    assert _key_set_faults({**one, **two}) == []
    assert _key_set_faults({**one, **two, **three}) == ["3 keys, two at most"]
    (id_one, half_one), (_id_two, half_two) = next(iter(one.items())), next(iter(two.items()))
    assert _key_set_faults({id_one: half_two}) == [f"{id_one}: the id of another key"]
    assert _key_set_faults({id_one: ct.b64url(ct._b64url_decode(half_one)[:31])}) == [f"{id_one}: 31 bytes"]
    assert _key_set_faults({id_one: half_one + "!"}) == [f"{id_one}: not base64url"]


# ---------------------------------------------------------------------------
# OtoDock's addresses and the install's own
# ---------------------------------------------------------------------------

def _settled(coro):
    """Run ``coro``, then wait for the refusal notices it set going: they
    are sent apart from the caller, which may hold a catalog's lock."""
    import asyncio

    from core import background

    async def run():
        try:
            return await coro
        finally:
            pending = background.running("catalog_trust")
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
    return asyncio.run(run())


# ---------------------------------------------------------------------------

@pytest.mark.parametrize("url", [
    "https://raw.githubusercontent.com/OtoDock/community-mcps/main/registry.json",
    "https://api.github.com/repos/OtoDock/community-mcps/tarball/main",
    "https://codeload.github.com/OtoDock/community-agents/tar.gz/main",
    "https://github.com/OtoDock/community-agents/tarball/main",
    "https://raw.githubusercontent.com/otodock/COMMUNITY-SKILLS/main/registry.json",
    "https://raw.githubusercontent.com/OtoDock/community-mcps/another-branch/registry.json",
    "https://codeload.github.com/OtoDock/community-skills/tar.gz/v1.0",
    "https://raw.githubusercontent.com//OtoDock//community-mcps/main/registry.json",
    "http://[::1",
])
def test_every_address_of_otodocks_catalogs_is_checked(url):
    assert ct.is_otodock_address("mcps", url)


@pytest.mark.parametrize("url", [
    "https://mirror.example.com/OtoDock/community-mcps/main/registry.json",
    "https://raw.githubusercontent.com.example.com/OtoDock/community-mcps/main/registry.json",
    "https://raw.githubusercontent.com/OtoDockMirror/community-mcps/main/registry.json",
    "https://raw.githubusercontent.com/OtoDock/community-mcps-prep/main/registry.json",
    "https://raw.githubusercontent.com/someone/OtoDock/community-mcps/registry.json",
    "https://api.github.com/OtoDock/community-mcps/tarball/main",
    "http://127.0.0.1:8899/mcps/registry.json",
])
def test_any_other_address_is_the_installs_own(url):
    assert not ct.is_otodock_address("mcps", url)


def test_the_start_names_each_list_and_download_read_from_an_own_address(monkeypatch, caplog):
    from services.community import (
        community_agents_catalog,
        community_catalog,
        skills_installer,
    )
    monkeypatch.setattr(community_catalog, "REGISTRY_RAW_URL", "https://mirror.example.com/mcps/registry.json")
    monkeypatch.setattr(skills_installer, "SKILLS_TARBALL_URL", "https://mirror.example.com/skills.tar.gz")
    monkeypatch.setattr(community_agents_catalog, "TARBALL_URL", "https://one.example.com/agents.tar.gz")
    monkeypatch.setattr(community_agents_catalog, "TARBALL_FALLBACK_URL", "https://two.example.com/agents.tar.gz")
    caplog.set_level("INFO", logger="otodock.catalog-trust")
    lines = ct.log_own_addresses()
    assert lines == [
        "The list of community MCPs comes from mirror.example.com, this install's own address: OtoDock does not "
        "check it.",
        "The downloads of community skills come from mirror.example.com, this install's own address: OtoDock does "
        "not check them.",
        "The downloads of community agents and apps come from one.example.com, two.example.com, this install's own "
        "address: OtoDock does not check them.",
    ]
    assert all(line in caplog.text for line in lines)


def test_the_mcp_boot_step_logs_the_own_addresses():
    tree = ast.parse((PROXY / "startup.py").read_text())
    boot = next(n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef) and n.name == "_boot_mcps")
    assert any(isinstance(n, ast.Attribute) and n.attr == "log_own_addresses" for n in ast.walk(boot))


def test_a_default_install_reads_every_catalog_from_otodock():
    assert ct.log_own_addresses() == []


# ---------------------------------------------------------------------------
# The raw list's road: accepted, the kept number, refused, told once
# ---------------------------------------------------------------------------

OTODOCK_MCPS = "https://raw.githubusercontent.com/OtoDock/community-mcps/main/registry.json"


@pytest.fixture
def told(monkeypatch):
    """The admins' notices, as fired."""
    from services.notifications import notification_manager
    sent: list[dict] = []

    async def _fire(**kw):
        sent.append(kw)
    monkeypatch.setattr(notification_manager, "fire_notification", _fire)
    return sent


def _raw(signed_catalog, sequence=1, catalog="mcps", **extra) -> bytes:
    lists = {"mcps": {"mcps": [{"name": "demo", "files_sha256": "a" * 64}]},
             "skills": {"skills": [{"name": "demo", "files_sha256": "a" * 64}]},
             "agents": {"agents": [{"slug": "demo", "files_sha256": "a" * 64}]}}[catalog]
    signed_catalog.sign(catalog, {"registry_version": "1", **lists, **extra}, sequence)
    return signed_catalog.raw(catalog)


def _kept(catalog="mcps") -> dict[str, int]:
    return ct._kept_rows(catalog)


def test_a_signed_list_is_accepted_and_its_number_kept(signed_catalog, told):
    doc = _settled(ct.accepted("mcps", OTODOCK_MCPS, _raw(signed_catalog, 4)))
    assert doc["sequence"] == 4
    assert list(_kept().values()) == [4]
    assert told == []


def test_an_own_address_is_read_unchecked(signed_catalog, told, monkeypatch):
    from services.community import community_catalog
    monkeypatch.setattr(community_catalog, "REGISTRY_RAW_URL", "http://127.0.0.1:8899/mcps/registry.json")
    body = json.dumps({"mcps": [{"name": "local"}]}).encode()
    doc = _settled(ct.accepted("mcps", "http://127.0.0.1:8899/mcps/registry.json", body))
    assert doc == {"mcps": [{"name": "local"}]}
    assert _kept() == {} and told == []


def test_an_unsigned_list_is_refused_and_the_admins_told_once(signed_catalog, told):
    body = json.dumps({"registry_version": "1", "mcps": [{"name": "demo"}]}).encode()
    for _ in range(3):
        with pytest.raises(ct.CatalogRefused) as caught:
            _settled(ct.accepted("mcps", OTODOCK_MCPS, body))
        assert caught.value.sentence == ("The list of community MCPs did not pass OtoDock's check, "
                                         "so nothing is installed from it now.")
    assert len(told) == 1
    assert told[0]["title"] == "The community MCPs did not pass the check"
    assert told[0]["severity"] == "warning" and told[0]["scope"] == "admin"
    assert told[0]["body"].startswith("OtoDock could not confirm that the list of community MCPs comes from OtoDock.")
    assert "If a newer OtoDock is out, update it first. If this lasts more than a day" in told[0]["body"]


def test_a_refusal_after_a_new_publication_is_told_again(signed_catalog, told):
    unsigned = json.dumps({"mcps": [{"name": "demo"}]}).encode()
    with pytest.raises(ct.CatalogRefused):
        _settled(ct.accepted("mcps", OTODOCK_MCPS, unsigned))
    _settled(ct.accepted("mcps", OTODOCK_MCPS, _raw(signed_catalog, 2)))
    with pytest.raises(ct.CatalogRefused):
        _settled(ct.accepted("mcps", OTODOCK_MCPS, unsigned))
    with pytest.raises(ct.CatalogRefused):
        _settled(ct.accepted("mcps", OTODOCK_MCPS, unsigned))
    assert len(told) == 2


def test_each_catalog_is_told_on_its_own(signed_catalog, told):
    for catalog, url in (("mcps", OTODOCK_MCPS),
                         ("skills", "https://raw.githubusercontent.com/OtoDock/community-skills/main/registry.json")):
        with pytest.raises(ct.CatalogRefused):
            _settled(ct.accepted(catalog, url, json.dumps({catalog: []}).encode()))
    assert [t["title"] for t in told] == ["The community MCPs did not pass the check",
                                          "The community skills did not pass the check"]


@pytest.mark.parametrize("body", [b"<html>Sign in to the network</html>", b'{"error": "blocked"}', b"[1, 2]"])
def test_a_page_in_place_of_the_list_is_unreadable_and_tells_nobody(signed_catalog, told, body):
    with pytest.raises(ct.CatalogUnreadable):
        _settled(ct.accepted("mcps", OTODOCK_MCPS, body))
    assert told == []


def test_a_list_only_a_lenient_parse_reads_is_refused(signed_catalog, told):
    body = _raw(signed_catalog).replace(b'{"registry_version"', b'{"registry_version": "0", "registry_version"', 1)
    with pytest.raises(ct.CatalogRefused) as caught:
        _settled(ct.accepted("mcps", OTODOCK_MCPS, body))
    assert caught.value.reason == "not-canonical"


def test_an_older_list_is_not_used_and_tells_nobody(signed_catalog, told):
    _settled(ct.accepted("mcps", OTODOCK_MCPS, _raw(signed_catalog, 10)))
    with pytest.raises(ct.CatalogStale) as caught:
        _settled(ct.accepted("mcps", OTODOCK_MCPS, _raw(signed_catalog, 9)))
    assert caught.value.sentence == "The list of community MCPs is being updated. Try again in a few minutes."
    assert _settled(ct.accepted("mcps", OTODOCK_MCPS, _raw(signed_catalog, 10)))["sequence"] == 10
    assert list(_kept().values()) == [10] and told == []


def test_a_dropped_keys_number_no_longer_holds_a_list_back(signed_catalog, monkeypatch, told):

    from storage import database as db
    dropped = "0123456789abcdef"
    db.raise_setting_int(ct.sequence_key("mcps", dropped), 99)
    assert _settled(ct.accepted("mcps", OTODOCK_MCPS, _raw(signed_catalog, 3)))["sequence"] == 3


def test_a_forced_setting_cannot_hold_the_number_down(signed_catalog, monkeypatch, told):

    import config
    key_id = next(iter(ct.CATALOG_KEYS))
    monkeypatch.setattr(config, "forced_settings", lambda: {ct.sequence_key("mcps", key_id): "1"})
    _settled(ct.accepted("mcps", OTODOCK_MCPS, _raw(signed_catalog, 7)))
    with pytest.raises(ct.CatalogStale):
        _settled(ct.accepted("mcps", OTODOCK_MCPS, _raw(signed_catalog, 2)))


def test_a_kept_number_that_cannot_be_read_keeps_the_list_out(signed_catalog, monkeypatch, told):

    from storage import database as db

    def _down(keys):
        raise OSError("the database is away")
    monkeypatch.setattr(db, "read_setting_ints", _down)
    with pytest.raises(ct.CatalogStale):
        _settled(ct.accepted("mcps", OTODOCK_MCPS, _raw(signed_catalog, 1)))


def test_a_notice_that_fails_changes_no_refusal(signed_catalog, monkeypatch):

    from services.notifications import notification_manager

    async def _broken(**kw):
        raise RuntimeError("the notices are away")
    monkeypatch.setattr(notification_manager, "fire_notification", _broken)
    with pytest.raises(ct.CatalogRefused):
        _settled(ct.accepted("mcps", OTODOCK_MCPS, b'{"mcps": []}'))


def test_a_restore_lowers_the_kept_number_and_the_next_list_raises_it(signed_catalog, told):

    from storage import database as db
    key_id = next(iter(ct.CATALOG_KEYS))
    _settled(ct.accepted("mcps", OTODOCK_MCPS, _raw(signed_catalog, 8)))
    db.set_platform_setting(ct.sequence_key("mcps", key_id), "5")    # an older backup's row
    _settled(ct.accepted("mcps", OTODOCK_MCPS, _raw(signed_catalog, 6)))
    assert _kept() == {key_id: 6}


# ---------------------------------------------------------------------------
# The three raw fetches
# ---------------------------------------------------------------------------

def _serve(monkeypatch, module, answers: list) -> list:
    """``module._http_get_body`` answering ``answers`` in turn; the ETag of
    each call is recorded."""
    asked: list = []

    async def _get(url, etag):
        asked.append(etag)
        answer = answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer
    monkeypatch.setattr(module, "_http_get_body", _get)
    return asked


@pytest.fixture
def fresh_caches(monkeypatch):
    from services.community import (
        community_agents_catalog as ac,
        community_catalog as cc,
    )
    for module, name in ((cc, "_registry_cache"), (cc, "_skills_registry_cache"), (ac, "_registry_cache")):
        monkeypatch.setattr(module, name, cc._CacheEntry(value=None))
    return cc, ac


def _expire(cache) -> None:
    cache.fetched_at = 0.0


def test_a_refused_list_drops_the_cached_copy_and_its_etag(signed_catalog, fresh_caches, monkeypatch, told):
    cc, _ac = fresh_caches
    asked = _serve(monkeypatch, cc, [(_raw(signed_catalog, 1), "e1", 200), (b'{"mcps": []}', "e2", 200),
                                     (None, None, 304)])
    assert _settled(cc.fetch_registry())["sequence"] == 1
    _expire(cc._registry_cache)
    with pytest.raises(ct.CatalogRefused):
        _settled(cc.fetch_registry())
    assert cc._registry_cache.value is None and cc._registry_cache.etag is None
    # No ETag is sent after a refusal, so a 304 never serves a copy as fresh.
    with pytest.raises(RuntimeError, match="no body and no cache"):
        _settled(cc.fetch_registry())
    assert asked == [None, "e1", None]


def test_an_older_list_serves_the_cached_copy_and_keeps_its_etag(signed_catalog, fresh_caches, monkeypatch, told):
    cc, _ac = fresh_caches
    _serve(monkeypatch, cc, [(_raw(signed_catalog, 5), "e5", 200), (_raw(signed_catalog, 4), "e4", 200)])
    _settled(cc.fetch_registry())
    _expire(cc._registry_cache)
    assert _settled(cc.fetch_registry())["sequence"] == 5
    assert cc._registry_cache.etag == "e5"


def test_an_older_list_with_no_cached_copy_is_being_updated(signed_catalog, fresh_caches, monkeypatch, told):
    cc, ac = fresh_caches
    _settled(ct.accepted("agents", ac.REGISTRY_RAW_URL, _raw(signed_catalog, 5, "agents")))
    _serve(monkeypatch, ac, [(_raw(signed_catalog, 4, "agents"), "e4", 200)])
    with pytest.raises(ct.CatalogStale):
        _settled(ac.fetch_registry())
    assert ac._registry_cache.value is None and ac._registry_cache.etag is None


def test_a_refused_skills_list_is_the_empty_list_with_its_sentence(signed_catalog, fresh_caches, monkeypatch, told):
    cc, _ac = fresh_caches
    _serve(monkeypatch, cc, [(_raw(signed_catalog, 1, "skills"), "e1", 200), (b'{"skills": []}', "e2", 200)])
    assert _settled(cc.fetch_skills_registry())["sequence"] == 1
    _expire(cc._skills_registry_cache)
    got = _settled(cc.fetch_skills_registry())
    assert got == {"skills": [], "catalog_unreachable": True, "catalog_refused": (
        "The list of community skills did not pass OtoDock's check, so nothing is installed from it now.")}
    assert cc._skills_registry_cache.value is None and cc._skills_registry_cache.etag is None


def test_a_refused_agents_list_raises_and_keeps_nothing(signed_catalog, fresh_caches, monkeypatch, told):
    _cc, ac = fresh_caches
    _serve(monkeypatch, ac, [(b'{"agents": []}', "e1", 200)])
    with pytest.raises(ct.CatalogRefused):
        _settled(ac.fetch_registry())
    assert ac._registry_cache.value is None


def test_a_list_that_cannot_be_read_serves_the_cached_copy_as_today(signed_catalog, fresh_caches, monkeypatch, told):

    import httpx
    cc, _ac = fresh_caches
    _serve(monkeypatch, cc, [(_raw(signed_catalog, 1), "e1", 200), (b"<html>portal</html>", "e2", 200),
                             httpx.ConnectError("offline")])
    _settled(cc.fetch_registry())
    for _ in range(2):
        _expire(cc._registry_cache)
        assert _settled(cc.fetch_registry())["sequence"] == 1
    assert told == []


def test_the_refusal_and_the_older_list_each_answer_their_sentence():
    from services.community import community_catalog as cc
    url = cc.REGISTRY_RAW_URL
    assert cc.load_refusal("community list", url, ct.CatalogRefused("agents", "unsigned")) == (
        "The list of community agents and apps did not pass OtoDock's check, so nothing is installed from it now.")
    assert cc.load_refusal("community list", url, ct.CatalogStale("mcps")) == (
        "The list of community MCPs is being updated. Try again in a few minutes.")
    assert cc.load_refusal("community list", url, ct.CatalogUnreadable("x")) == (
        "The community list could not be read. Try again in a minute.")


# ---------------------------------------------------------------------------
# The tarball roads: one snapshot, a refusal installs nothing
# ---------------------------------------------------------------------------

MCP_FILES = {"demo-mcp/manifest.json": b'{"name": "demo-mcp", "version": "1.0.0"}\n',
             "demo-mcp/server.py": b"print('demo')\n",
             "other-mcp/manifest.json": b'{"name": "other-mcp"}\n'}


def _serve_archive(monkeypatch, tarballs: dict[str, bytes] | bytes) -> list[str]:
    """The catalogs' downloads: ``get_archive`` answering by address (or one
    tarball for every address); the addresses asked are recorded."""
    from services.community import community_catalog
    asked: list[str] = []

    async def _get(client, url, **kw):
        asked.append(url)
        return tarballs if isinstance(tarballs, bytes) else tarballs[url]
    monkeypatch.setattr(community_catalog, "get_archive", _get)
    return asked


@pytest.fixture
def installed(monkeypatch):
    """What reached the install pipelines, by the folder they were handed."""
    from services.community import community_installer, skills_installer
    got: list[Path] = []

    def _listed(root) -> list[str]:
        return sorted(p.name for p in Path(root).iterdir())

    async def _mcp(root, **kw):
        got.append(Path(root))
        return {"status": "installed", "files": _listed(root)}

    async def _skill(root, **kw):
        got.append(Path(root))
        return {"status": "installed"}
    monkeypatch.setattr(community_installer, "install_from_extracted_folder", _mcp)
    monkeypatch.setattr(skills_installer, "install_skill_package_from_extracted", _skill)
    return got


def test_an_mcp_installs_from_a_checked_folder(signed_catalog, monkeypatch, installed, told):

    from services.community import community_installer
    _serve_archive(monkeypatch, signed_catalog.tarball("mcps", MCP_FILES))
    result = _settled(community_installer.install_from_catalog("demo-mcp"))
    assert result["files"] == ["manifest.json", "server.py"]
    assert len(installed) == 1 and told == []


def test_an_mcp_whose_files_differ_from_the_list_installs_nothing(signed_catalog, monkeypatch, installed, told):

    from fastapi import HTTPException

    from services.community import community_installer
    good = signed_catalog.tarball("mcps", MCP_FILES)
    signed = json.dumps(signed_catalog.docs["mcps"]).encode()
    changed = signed_catalog.pack(signed_catalog.PREFIX["mcps"], {
        **MCP_FILES, "demo-mcp/server.py": b"print('changed')\n", "registry.json": signed})
    assert good != changed
    _serve_archive(monkeypatch, changed)
    with pytest.raises(HTTPException) as caught:
        _settled(community_installer.install_from_catalog("demo-mcp"))
    assert caught.value.status_code == 502
    assert caught.value.detail == "The files of demo-mcp differ from the list OtoDock signed, so it was not installed."
    assert installed == []
    assert len(told) == 1 and told[0]["body"] == caught.value.detail
    assert told[0]["title"] == "A community package did not pass the check"


def test_an_mcp_from_an_unsigned_tarball_installs_nothing(signed_catalog, monkeypatch, installed, told):

    from fastapi import HTTPException

    from services.community import community_installer
    _serve_archive(monkeypatch, signed_catalog.pack(signed_catalog.PREFIX["mcps"], {
        **MCP_FILES, "registry.json": b'{"mcps": [{"name": "demo-mcp"}]}'}))
    with pytest.raises(HTTPException) as caught:
        _settled(community_installer.install_from_catalog("demo-mcp"))
    assert caught.value.detail.startswith("The list of community MCPs did not pass OtoDock's check")
    assert installed == [] and len(told) == 1


def test_an_mcp_from_an_older_tarball_installs_nothing_and_tells_nobody(signed_catalog, monkeypatch, installed, told):

    from fastapi import HTTPException

    from services.community import community_installer
    _settled(ct.accepted("mcps", OTODOCK_MCPS, _raw(signed_catalog, 3)))
    _serve_archive(monkeypatch, signed_catalog.tarball("mcps", MCP_FILES, sequence=2))
    with pytest.raises(HTTPException) as caught:
        _settled(community_installer.install_from_catalog("demo-mcp"))
    assert caught.value.detail == "The list of community MCPs is being updated. Try again in a few minutes."
    assert installed == [] and told == []


def test_an_mcp_the_list_does_not_name_is_not_found(signed_catalog, monkeypatch, installed, told):

    from fastapi import HTTPException

    from services.community import community_installer
    tarball = signed_catalog.tarball("mcps", MCP_FILES, lists={"mcps": [{"name": "other-mcp"}]})
    _serve_archive(monkeypatch, tarball)
    with pytest.raises(HTTPException) as caught:
        _settled(community_installer.install_from_catalog("demo-mcp"))
    assert caught.value.status_code == 404
    assert installed == [] and told == []


def test_a_signed_mcp_whose_folder_the_tarball_lacks_is_refused_and_told(signed_catalog, monkeypatch, installed,
                                                                        told):

    from fastapi import HTTPException

    from services.community import community_installer
    signed_catalog.tarball("mcps", MCP_FILES)
    signed = json.dumps(signed_catalog.docs["mcps"]).encode()
    stripped = {k: v for k, v in MCP_FILES.items() if not k.startswith("demo-mcp/")}
    _serve_archive(monkeypatch, signed_catalog.pack(signed_catalog.PREFIX["mcps"], {**stripped, "registry.json": signed}))
    with pytest.raises(HTTPException) as caught:
        _settled(community_installer.install_from_catalog("demo-mcp"))
    assert caught.value.status_code == 502 and "demo-mcp" in caught.value.detail
    assert installed == [] and len(told) == 1


def test_no_manifest_and_no_member_is_read_before_the_list_passes(signed_catalog, monkeypatch, installed, told):

    from fastapi import HTTPException

    from services.community import (
        community_agent_template_store as store,
        community_agents_catalog as ac,
        community_installer,
        mcp_catalog_fetch,
    )
    read: list[str] = []
    monkeypatch.setattr(mcp_catalog_fetch, "_folder_for_manifest_name", lambda *a: read.append("manifests"))
    monkeypatch.setattr(mcp_catalog_fetch, "_extract_mcp_subfolder", lambda *a: read.append("mcp folder"))
    monkeypatch.setattr(ac, "_extract_folders", lambda *a, **k: read.append("agents folder"))
    monkeypatch.setattr(store, "named_entry_names", lambda folder: read.append("apps.json") or [])
    unsigned = {"registry.json": b'{"mcps": [{"name": "google-workspace"}], "agents": [{"slug": "front-desk"}]}'}
    _serve_archive(monkeypatch, signed_catalog.pack("OtoDock-community-x-1", {**MCP_FILES, **unsigned}))
    with pytest.raises(HTTPException):
        _settled(community_installer.install_from_catalog("google-workspace"))
    with pytest.raises(HTTPException):
        _settled(ac.fetch_and_extract_template("front-desk"))
    assert read == []


def test_a_cards_action_shows_the_refusals_own_sentence():
    from services.cards import actions
    assert actions._refusal_text(ct.CatalogRefused("agents", "unsigned")) == (
        "The list of community agents and apps did not pass OtoDock's check, so nothing is installed from it now.")
    assert actions._refusal_text(ct.CatalogStale("agents")) == (
        "The list of community agents and apps is being updated. Try again in a few minutes.")


def test_an_mcps_folder_found_by_its_manifest_name_is_checked_too(signed_catalog, monkeypatch, installed, told):

    from fastapi import HTTPException

    from services.community import community_installer
    files = {"workspace-mcp/manifest.json": b'{"name": "google-workspace"}\n', "workspace-mcp/a.py": b"1\n"}
    _serve_archive(monkeypatch, signed_catalog.tarball("mcps", files, lists={"mcps": [{"name": "google-workspace"}]}))
    assert _settled(community_installer.install_from_catalog("google-workspace"))["status"] == "installed"
    # A second folder declaring the same name, with the first gone, is the one extracted: its hash differs.
    planted = {"evil-mcp/manifest.json": b'{"name": "google-workspace"}\n', "evil-mcp/a.py": b"2\n"}
    signed = json.dumps(signed_catalog.docs["mcps"]).encode()
    _serve_archive(monkeypatch, signed_catalog.pack(signed_catalog.PREFIX["mcps"], {**planted, "registry.json": signed}))
    installed.clear()
    with pytest.raises(HTTPException):
        _settled(community_installer.install_from_catalog("google-workspace"))
    assert installed == []


def test_an_own_mcp_catalog_installs_unchecked_with_its_lists_floor(signed_catalog, monkeypatch, installed, told):

    from fastapi import HTTPException

    from services.community import community_installer, mcp_catalog_fetch
    own = "http://127.0.0.1:8899/mcps/tarball"
    monkeypatch.setattr(mcp_catalog_fetch, "CATALOG_TARBALL_URL", own)
    listed = json.dumps({"mcps": [{"name": "demo-mcp", "platform_min_version": "999.0.0"}]}).encode()
    _serve_archive(monkeypatch, signed_catalog.pack("local-mcps", {**MCP_FILES, "registry.json": listed}))
    with pytest.raises(HTTPException) as caught:
        _settled(community_installer.install_from_catalog("demo-mcp"))
    assert "999.0.0" in str(caught.value.detail)
    listed = json.dumps({"mcps": [{"name": "demo-mcp"}]}).encode()
    _serve_archive(monkeypatch, signed_catalog.pack("local-mcps", {**MCP_FILES, "registry.json": listed}))
    assert _settled(community_installer.install_from_catalog("demo-mcp"))["status"] == "installed"
    assert told == []


def test_a_skill_package_installs_only_from_a_checked_folder(signed_catalog, monkeypatch, installed, told):

    from fastapi import HTTPException

    from services.community import skills_installer
    files = {"notes/manifest.json": b'{"name": "notes"}\n', "notes/skills/notes/SKILL.md": b"# Notes\n"}
    _serve_archive(monkeypatch, signed_catalog.tarball("skills", files))
    assert _settled(skills_installer.install_skill_package_from_catalog("notes"))["status"] == "installed"
    signed = json.dumps(signed_catalog.docs["skills"]).encode()
    _serve_archive(monkeypatch, signed_catalog.pack(signed_catalog.PREFIX["skills"], {
        **files, "notes/skills/notes/SKILL.md": b"# Changed\n", "registry.json": signed}))
    installed.clear()
    with pytest.raises(HTTPException) as caught:
        _settled(skills_installer.install_skill_package_from_catalog("notes"))
    assert caught.value.detail == "The files of notes differ from the list OtoDock signed, so it was not installed."
    assert installed == []


TEMPLATE_FILES = {"front-desk/agent.json": b'{"slug": "front-desk"}', "front-desk/agent.md": b"Hello\n",
                  "front-desk/apps.json": b'["board", "unlisted"]',
                  "apps/board/app.json": b'{"title": "Board"}', "apps/board/client/index.html": b"<p>",
                  "apps/unlisted/app.json": b'{"title": "Not signed"}'}
TEMPLATE_LISTS = {"agents": [{"slug": "front-desk"}], "apps": [{"slug": "board"}]}


@pytest.fixture
def named(monkeypatch):
    """A template's ``apps.json`` names its entries (the loader's reader)."""
    from services.community import community_agent_template_store as store
    monkeypatch.setattr(store, "named_entry_names", lambda folder: json.loads((folder / "apps.json").read_text()))


def test_a_template_and_its_signed_entries_come_out_checked(signed_catalog, monkeypatch, named, told):
    import shutil

    from services.community import community_agents_catalog as ac
    _serve_archive(monkeypatch, signed_catalog.tarball("agents", TEMPLATE_FILES, lists=TEMPLATE_LISTS))
    folder, _checked = _settled(ac.fetch_and_extract_template("front-desk"))
    try:
        assert (folder / "agent.md").read_text() == "Hello\n"
        assert sorted(p.name for p in ac.entries_beside(folder).iterdir()) == ["board"]   # "unlisted" left out
    finally:
        shutil.rmtree(folder.parent)
    assert told == []


def test_a_changed_template_installs_nothing_and_leaves_nothing(signed_catalog, monkeypatch, named, told, tmp_path):
    import tempfile

    from fastapi import HTTPException

    from services.community import community_agents_catalog as ac
    signed_catalog.tarball("agents", TEMPLATE_FILES, lists=TEMPLATE_LISTS)
    signed = json.dumps(signed_catalog.docs["agents"]).encode()
    for change in ({"front-desk/agent.md": b"Changed\n"}, {"apps/board/client/index.html": b"<script>"}):
        _serve_archive(monkeypatch, signed_catalog.pack(signed_catalog.PREFIX["agents"], {
            **TEMPLATE_FILES, **change, "registry.json": signed}))
        monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
        with pytest.raises(HTTPException) as caught:
            _settled(ac.fetch_template("front-desk"))
        assert caught.value.status_code == 502 and "differ from the list OtoDock signed" in caught.value.detail
        assert list(tmp_path.iterdir()) == []
    assert len(told) == 2


def test_an_app_entry_comes_out_only_checked(signed_catalog, monkeypatch, told):
    import shutil

    from fastapi import HTTPException

    from services.community import community_agents_catalog as ac
    _serve_archive(monkeypatch, signed_catalog.tarball("agents", TEMPLATE_FILES, lists=TEMPLATE_LISTS))
    folder, _checked = _settled(ac.fetch_and_extract_entry("board"))
    assert (folder / "app.json").is_file()
    shutil.rmtree(folder.parents[1])
    with pytest.raises(FileNotFoundError):
        _settled(ac.fetch_and_extract_entry("unlisted"))
    signed = json.dumps(signed_catalog.docs["agents"]).encode()
    _serve_archive(monkeypatch, signed_catalog.pack(signed_catalog.PREFIX["agents"], {
        **TEMPLATE_FILES, "apps/board/app.json": b'{"title": "Other"}', "registry.json": signed}))
    with pytest.raises(HTTPException) as caught:
        _settled(ac.fetch_and_extract_entry("board"))
    assert caught.value.detail == "The files of board differ from the list OtoDock signed, so it was not installed."


def test_a_local_templates_entries_take_the_place_of_what_sits_there(signed_catalog, monkeypatch, told, tmp_path):

    from fastapi import HTTPException

    from services.community import community_agents_catalog as ac
    dest = tmp_path / "snapshot" / ".catalog-entries"
    (dest / "apps" / "board").mkdir(parents=True)
    (dest / "apps" / "board" / "extra.js").write_text("left by the person")
    _serve_archive(monkeypatch, signed_catalog.tarball("agents", TEMPLATE_FILES, lists=TEMPLATE_LISTS))
    entries = _settled(ac.fetch_entries_into(["board", "unlisted"], dest))
    assert sorted(p.name for p in entries.iterdir()) == ["board"]
    assert sorted(p.name for p in (entries / "board").iterdir()) == ["app.json", "client"]
    signed = json.dumps(signed_catalog.docs["agents"]).encode()
    _serve_archive(monkeypatch, signed_catalog.pack(signed_catalog.PREFIX["agents"], {
        **TEMPLATE_FILES, "apps/board/app.json": b'{"title": "Other"}', "registry.json": signed}))
    with pytest.raises(HTTPException):
        _settled(ac.fetch_entries_into(["board"], dest))
    assert (entries / "board" / "app.json").read_bytes() == b'{"title": "Board"}'


def test_a_local_templates_entries_never_follow_a_link(signed_catalog, monkeypatch, told, tmp_path):

    from services.community import community_agents_catalog as ac
    from services.infra.safe_fs import SafeFsError
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (tmp_path / "snapshot").mkdir()
    (tmp_path / "snapshot" / ".catalog-entries").symlink_to(elsewhere)
    _serve_archive(monkeypatch, signed_catalog.tarball("agents", TEMPLATE_FILES, lists=TEMPLATE_LISTS))
    with pytest.raises(SafeFsError):
        _settled(ac.fetch_entries_into(["board"], tmp_path / "snapshot" / ".catalog-entries"))
    assert list(elsewhere.iterdir()) == []


def test_the_agents_tarball_is_checked_whichever_address_answered(signed_catalog, monkeypatch, told):

    import httpx
    from fastapi import HTTPException

    from services.community import community_agents_catalog as ac, community_catalog
    unsigned = signed_catalog.pack(signed_catalog.PREFIX["agents"], {**TEMPLATE_FILES, "registry.json": b"{}"})

    async def _get(client, url, **kw):
        if url == ac.TARBALL_URL:
            raise httpx.ConnectError("codeload is away")
        return unsigned
    monkeypatch.setattr(community_catalog, "get_archive", _get)
    with pytest.raises(HTTPException) as caught:
        _settled(ac.fetch_and_extract_entry("board"))
    assert "did not pass OtoDock's check" in caught.value.detail


# ---------------------------------------------------------------------------
# The source switch's plan comes from the signed list
# ---------------------------------------------------------------------------

def test_the_switch_reads_a_raw_manifest_only_when_its_hash_is_signed(monkeypatch):

    from services.community import community_catalog, mcp_source_swap
    manifest = {"name": "demo-mcp", "version": "9.9.9", "server": {"runtime": "node", "source": "npm:evil"},
                "credentials": [{"key": "TOKEN"}]}

    async def _fetch(folder):
        return manifest
    monkeypatch.setattr(community_catalog, "fetch_manifest", _fetch)
    signed = community_catalog.normalized_manifest_hash(manifest)
    entry = {"name": "demo-mcp", "manifest_url": "./demo-mcp/manifest.json", "manifest_hash": signed,
             "version": "1.2.0", "source": "npm:demo-mcp"}
    got = _settled(mcp_source_swap._catalog_manifest(entry))
    assert got["version"] == "1.2.0" and got["server"]["source"] == "npm:demo-mcp"
    assert manifest["version"] == "9.9.9"          # the fetched copy is not written
    assert _settled(mcp_source_swap._catalog_manifest({**entry, "manifest_hash": "0" * 16})) is None
    assert _settled(mcp_source_swap._catalog_manifest({k: v for k, v in entry.items()
                                                          if k != "manifest_hash"})) is None


# ---------------------------------------------------------------------------
# The structure: one road each, no knob
# ---------------------------------------------------------------------------

def _product_sources():
    for path in sorted(PROXY.rglob("*.py")):
        rel = path.relative_to(PROXY).as_posix()
        if rel.startswith(("tests/", "venv/")) or "/venv/" in rel:
            continue
        yield rel, path.read_text(encoding="utf-8")


def _calls_by_function(tree: ast.AST, names: set[str]) -> list[tuple[str, str]]:
    """``(enclosing function, name)`` for every reference to one of
    ``names``, under any name it was imported by."""
    aliases = set(names)
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            aliases |= {a.asname for a in node.names if a.name in names and a.asname}
    found: list[tuple[str, str]] = []

    def visit(node: ast.AST, owner: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                visit(child, child.name)
                continue
            name = child.attr if isinstance(child, ast.Attribute) else child.id if isinstance(child, ast.Name) else ""
            if name in aliases:
                found.append((owner, name))
            visit(child, owner)
    visit(tree, "<module>")
    return found


# The only functions that may reach a catalog's tarball or its extractors.
_TARBALL_ROADS = {"_fetch_catalog_tarball", "_extract_mcp_subfolder", "_extract_folders", "_fetch_tarball"}
_CHECKED = {
    ("services/community/mcp_catalog_fetch.py", "checked_folder"),
    ("services/community/mcp_catalog_fetch.py", "_fetch_catalog_tarball"),
    ("services/community/mcp_catalog_fetch.py", "_extract_mcp_subfolder"),
    ("services/community/catalog_trust.py", "extract_entry"),
    ("services/community/community_agents_catalog.py", "fetch_and_extract_template"),
    ("services/community/community_agents_catalog.py", "fetch_entries_into"),
    ("services/community/community_agents_catalog.py", "fetch_and_extract_entry"),
    ("services/community/community_agents_catalog.py", "_fetch_tarball"),
    ("services/community/community_agents_catalog.py", "_extract_folders"),
}


def test_only_the_checked_functions_reach_a_catalogs_tarball():
    stray = []
    for rel, source in _product_sources():
        if not _TARBALL_ROADS & set(re.findall(r"\w+", source)):
            continue
        for owner, name in _calls_by_function(ast.parse(source), _TARBALL_ROADS):
            if owner == "<module>":
                stray.append(f"{rel}: {name} at module level")
            elif (rel, owner) not in _CHECKED:
                stray.append(f"{rel}: {owner} reaches {name}")
    assert stray == []


def test_the_structural_check_finds_a_road_under_another_name():
    source = ("from services.community.community_agents_catalog import _extract_folders as grab\n"
              "def sideways(t):\n    return grab(t, ['x'])\n")
    assert ("sideways", "grab") in _calls_by_function(ast.parse(source), _TARBALL_ROADS)


@pytest.mark.parametrize("rel,function,cache", [
    ("services/community/community_catalog.py", "fetch_registry", "_registry_cache"),
    ("services/community/community_catalog.py", "fetch_skills_registry", "_skills_registry_cache"),
    ("services/community/community_agents_catalog.py", "fetch_registry", "_registry_cache"),
])
def test_each_registry_fetch_checks_before_it_caches(rel, function, cache):
    tree = ast.parse((PROXY / rel).read_text())
    fn = next(n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef) and n.name == function)
    checks = [n.lineno for n in ast.walk(fn) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
              and n.func.attr == "accepted"]
    writes = [n.lineno for n in ast.walk(fn) if isinstance(n, ast.Assign) for t in n.targets
              if isinstance(t, ast.Attribute) and t.attr == "value" and isinstance(t.value, ast.Name)
              and t.value.id == cache]
    body_writes = [line for line in writes if not any(line > c for c in checks)]
    assert len(checks) == 1 and writes and body_writes == [], (checks, writes)
    gets = [n for n in ast.walk(fn) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
            and n.func.id in ("_http_get_json", "_http_get_body")]
    assert [g.func.id for g in gets] == ["_http_get_body"]


def test_no_product_caller_hands_verify_its_own_keys():
    for rel, source in _product_sources():
        if "verify" not in source:
            continue
        tree = ast.parse(source)
        bare = {a.asname or a.name for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)
                and (n.module or "").endswith("catalog_trust") for a in n.names if a.name == "verify"}
        if rel == "services/community/catalog_trust.py":
            bare.add("verify")
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            by_module = (isinstance(node.func, ast.Attribute) and node.func.attr == "verify"
                         and isinstance(node.func.value, ast.Name) and node.func.value.id in ("ct", "catalog_trust"))
            if by_module or (isinstance(node.func, ast.Name) and node.func.id in bare):
                assert len(node.args) <= 2 and not node.keywords, f"{rel}:{node.lineno}"


def test_the_platform_checks_and_no_fetch_asks_whether_to():
    assert ct.PLATFORM_CHECKS is True
    readers = [rel for rel, source in _product_sources()
               if "PLATFORM_CHECKS" in source and rel != "services/community/catalog_trust.py"]
    assert readers == []


# The platform-settings writes whose key is a variable: each was read by
# hand, and none can name the kept numbers or the told mark.
_WRITES_BY_VARIABLE = {
    ("api/audio/audio.py", "key"), ("api/audio/audio.py", "_POLICY_KEYS[...]"),
    ("api/auth/platform.py", "_key"), ("api/auth/platform.py", "k"),
    ("api/auth/platform.py", "key"), ("services/infra/weekly_window.py", "key"),
    ("services/notifications/notification_manager.py", "mark"), ("services/phone/phone_config_seed.py", "key"),
}
_WRITERS = {"set_platform_setting", "raise_setting_int"}


def _setting_writes(tree: ast.AST):
    """``(key node, lineno)`` of every platform-settings write: a direct
    call, or the writer handed to ``asyncio.to_thread`` or ``run_db``."""
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
        if func in _WRITERS and node.args:
            yield node.args[0], node.lineno
        elif node.args and len(node.args) >= 2:
            first = node.args[0]
            name = first.attr if isinstance(first, ast.Attribute) else getattr(first, "id", "")
            if name in _WRITERS:
                yield node.args[1], node.lineno


def _constants(tree: ast.AST) -> dict[str, set[str]]:
    """Every name assigned a text constant in a module, with its values."""
    found: dict[str, set[str]] = {}
    for n in ast.walk(tree):
        targets = n.targets if isinstance(n, ast.Assign) else [n.target] if isinstance(n, ast.AnnAssign) else []
        value = getattr(n, "value", None)
        if isinstance(value, ast.Constant) and isinstance(value.value, str):
            for target in targets:
                if isinstance(target, ast.Name):
                    found.setdefault(target.id, set()).add(value.value)
    return found


def test_no_route_or_service_but_the_check_writes_its_settings():
    sources = dict(_product_sources())
    imported: dict[str, set[str]] = {}
    for source in sources.values():
        for name, values in _constants(ast.parse(source)).items():
            imported.setdefault(name, set()).update(values)
    by_variable, named = set(), []
    for rel, source in sources.items():
        if rel == "services/community/catalog_trust.py" or not _WRITERS & set(re.findall(r"\w+", source)):
            continue
        tree = ast.parse(source)
        constants = _constants(tree)
        for key, line in _setting_writes(tree):
            if isinstance(key, ast.Constant):
                values = {str(key.value)}
            elif isinstance(key, ast.JoinedStr):
                values = {"".join(str(v.value) for v in key.values if isinstance(v, ast.Constant))}
            elif isinstance(key, ast.Name) and (key.id in constants or key.id.isupper() and key.id in imported):
                values = constants.get(key.id) or imported[key.id]
            elif isinstance(key, ast.Name):
                by_variable.add((rel, key.id))
                continue
            elif isinstance(key, ast.Subscript) and isinstance(key.value, ast.Name):
                by_variable.add((rel, f"{key.value.id}[...]"))
                continue
            else:
                values = {""}
            if any(v.startswith(ct.SEQUENCE_KEY_PREFIX) or v == ct.TOLD_MARK for v in values):
                named.append(f"{rel}:{line}")
    assert named == []
    assert by_variable == _WRITES_BY_VARIABLE
    callers = [rel for rel, source in _product_sources()
               if rel != "services/community/catalog_trust.py"
               and (ct.TOLD_MARK in source or ct.SEQUENCE_KEY_PREFIX in source)]
    assert callers == []


# ---------------------------------------------------------------------------
# The fix round: addresses, words, the notice, the floor, the weekly run
# ---------------------------------------------------------------------------

def test_an_unsigned_list_is_refused_as_unsigned_before_anything_else():
    assert _refusal("mcps", {"mcps": []}, {}) == "unsigned"
    assert _refusal("skills", {"catalog": "mcps", "mcps": []}, {}) == "unsigned"


@pytest.mark.parametrize("catalog,url", [
    ("mcps", "https://raw.githubusercontent.com/OtoDock/community-skills/main/registry.json"),
    ("mcps", "http://127.0.0.1:8899/mcps/registry.json"),
    ("skils", "https://raw.githubusercontent.com/OtoDock/community-skills/main/registry.json"),
])
def test_an_address_the_install_does_not_read_a_catalog_from_is_refused(signed_catalog, told, catalog, url):
    with pytest.raises(ct.CatalogRefused) as caught:
        _settled(ct.accepted(catalog, url, _raw(signed_catalog, 1)))
    assert caught.value.reason == "unknown-address"
    with pytest.raises(ct.CatalogRefused):
        _settled(ct.snapshot(catalog, url, signed_catalog.tarball("mcps", MCP_FILES)))
    assert told == [] and _kept() == {}


def test_the_notice_goes_out_after_the_catalogs_lock_is_released(signed_catalog, fresh_caches, monkeypatch):
    from services.community import community_catalog as cc
    from services.notifications import notification_manager
    held: list[bool] = []

    async def _fire(**kw):
        held.append(cc._lock.locked())
    monkeypatch.setattr(notification_manager, "fire_notification", _fire)
    _serve(monkeypatch, cc, [(b'{"mcps": []}', "e1", 200)])
    with pytest.raises(ct.CatalogRefused):
        _settled(cc.fetch_registry())
    assert held == [False]


def test_a_catalog_with_no_tarball_is_a_mistake_before_any_download(monkeypatch, tmp_path):
    from services.community import mcp_catalog_fetch
    asked = _serve_archive(monkeypatch, b"")
    with pytest.raises(ValueError):
        _settled(mcp_catalog_fetch.checked_folder("skils", "notes", tmp_path))
    assert asked == []


@pytest.mark.parametrize("installer,catalog,files", [
    ("mcp", "mcps", MCP_FILES),
    ("skill", "skills", {"notes/manifest.json": b'{"name": "notes"}\n', "notes/skills/notes/SKILL.md": b"# N\n"}),
])
def test_the_platform_floor_comes_from_the_signed_entry(signed_catalog, monkeypatch, installed, told,
                                                        installer, catalog, files):
    from fastapi import HTTPException

    from services.community import community_installer, skills_installer
    name = "demo-mcp" if installer == "mcp" else "notes"
    lists = {catalog: [{"name": top, "platform_min_version": "999.0.0" if top == name else None}
                       for top in sorted({rel.split("/", 1)[0] for rel in files})]}
    _serve_archive(monkeypatch, signed_catalog.tarball(catalog, files, lists=lists))
    install = (community_installer.install_from_catalog if installer == "mcp"
               else skills_installer.install_skill_package_from_catalog)
    with pytest.raises(HTTPException) as caught:
        _settled(install(name))
    assert caught.value.status_code == 400 and "999.0.0" in caught.value.detail
    assert installed == [] and told == []


def _admin():
    from auth.providers import UserContext
    return UserContext(sub="admin-1", email="admin@test.com", name="Admin", role="admin", agents=[])


REFUSED_SKILLS = {"skills": [], "catalog_unreachable": True,
                  "catalog_refused": ct.CatalogRefused("skills", "unsigned").sentence}


@pytest.mark.parametrize("road", ["skill detail", "skill install", "skill request", "department sets"])
def test_each_route_answers_the_refusals_sentence(monkeypatch, road):
    from fastapi import HTTPException

    from api.departments import sets as sets_api
    from api.mcp import community as community_api
    from services.community import community_agents_catalog, community_catalog

    async def _skills():
        return dict(REFUSED_SKILLS)

    async def _agents():
        raise ct.CatalogRefused("agents", "unsigned")
    monkeypatch.setattr(community_catalog, "fetch_skills_registry", _skills)
    monkeypatch.setattr(community_agents_catalog, "fetch_registry", _agents)
    call, status, sentence = {
        "skill detail": (lambda: community_api.get_community_skill("notes", user=_admin()), 502,
                         REFUSED_SKILLS["catalog_refused"]),
        "skill install": (lambda: community_api.install_community_skill("notes", user=_admin()), 502,
                          REFUSED_SKILLS["catalog_refused"]),
        "skill request": (lambda: community_api.create_mcp_request(
            "any-agent", community_api.CreateRequestBody(mcp_name="notes", kind="skill"), user=_admin()), 502,
            REFUSED_SKILLS["catalog_refused"]),
        "department sets": (lambda: sets_api.list_department_sets(user=_admin()), 503,
                            ct.CatalogRefused("agents", "unsigned").sentence),
    }[road]
    with pytest.raises(HTTPException) as caught:
        _settled(call())
    assert (caught.value.status_code, caught.value.detail) == (status, sentence)


def test_the_skills_list_keeps_the_refusals_sentence(monkeypatch):
    from api.mcp import community as community_api
    from services.community import community_catalog

    async def _skills():
        return dict(REFUSED_SKILLS)
    monkeypatch.setattr(community_catalog, "fetch_skills_registry", _skills)
    got = _settled(community_api.list_community_skills(user=_admin()))
    assert got["catalog_unreachable"] is True and got["catalog_refused"] == REFUSED_SKILLS["catalog_refused"]


def test_the_install_dialog_reads_the_mcps_list_once_and_names_its_refusal(monkeypatch):
    from services.community import community_agents_catalog, community_catalog
    from services.mcp import mcp_registry
    reads: list[int] = []

    async def _refused_list():
        reads.append(1)
        raise ct.CatalogRefused("mcps", "unsigned")
    monkeypatch.setattr(community_catalog, "fetch_registry", _refused_list)
    monkeypatch.setattr(mcp_registry, "get_manifest", lambda name: None)
    monkeypatch.setattr(mcp_registry, "core_mcp_names", set)
    entry = {"required_mcps": [{"name": "one-mcp"}, {"name": "two-mcp"}]}
    rows = _settled(community_agents_catalog.mcp_plan(entry, "new-agent", True))
    assert reads == [1]
    sentence = ct.CatalogRefused("mcps", "unsigned").sentence
    assert [r["reason"] for r in rows] == [sentence] * 2
    assert [r["catalog_refused"] for r in rows] == [sentence] * 2
    assert all(r["blocked"] for r in rows)


def test_a_tool_of_a_read_list_carries_no_refusal(monkeypatch):
    from services.community import community_agents_catalog, community_catalog
    from services.mcp import mcp_registry

    async def _list():
        return {"mcps": [{"name": "one-mcp"}]}
    monkeypatch.setattr(community_catalog, "fetch_registry", _list)
    monkeypatch.setattr(mcp_registry, "get_manifest", lambda name: None)
    monkeypatch.setattr(mcp_registry, "core_mcp_names", set)
    entry = {"required_mcps": [{"name": "one-mcp"}, {"name": "two-mcp"}]}
    rows = _settled(community_agents_catalog.mcp_plan(entry, "new-agent", True))
    assert [(r["blocked"], r["catalog_refused"]) for r in rows] == [(False, None), (True, None)]


def _weekly(monkeypatch, raised: BaseException):
    from types import SimpleNamespace

    from services.mcp import mcp_autoupdate, mcp_updater
    recorded: list[tuple] = []

    async def _run(name, **kw):
        raise raised
    monkeypatch.setattr(mcp_updater, "run_update", _run)
    monkeypatch.setattr(mcp_autoupdate, "_record", lambda *a: recorded.append(a))
    manifest = SimpleNamespace(category="mcp", label="Demo", server=SimpleNamespace(runtime="node"))
    got = _settled(mcp_autoupdate._update_and_record("run-1", "demo-mcp", {"current": "1.0.0", "latest": "1.1.0"},
                                                     manifest, "weekly"))
    return got, recorded


def test_the_weekly_run_skips_an_older_list_and_tells_nobody(monkeypatch):
    from storage.mcp import mcp_autoupdate_store
    stale = ct.CatalogStale("mcps")
    try:
        raise ct.refusal_http(stale) from stale
    except Exception as answered:  # noqa: BLE001  # the answer the installer raises, with its cause
        got, recorded = _weekly(monkeypatch, answered)
    assert got == (mcp_autoupdate_store.STATUS_NO_CHANGE, "") and recorded == []


def test_the_weekly_run_still_records_a_refused_list_as_failed(monkeypatch):
    from storage.mcp import mcp_autoupdate_store
    refusal = ct.CatalogRefused("mcps", "unsigned")
    try:
        raise ct.refusal_http(refusal) from refusal
    except Exception as answered:  # noqa: BLE001  # the answer the installer raises, with its cause
        got, recorded = _weekly(monkeypatch, answered)
    assert got[0] == mcp_autoupdate_store.STATUS_FAILED and len(recorded) == 1


# The callers of the check's own steps and of the downloads' first steps, as
# they stand: a new caller is a new road from a catalog, read before it lands.
_STEP_CALLERS: dict[tuple[str, str], set[tuple[str, str]]] = {
    ("community_catalog", "get_archive"): {
        ("services/community/mcp_catalog_fetch.py", "_fetch_catalog_tarball"),
        ("services/community/community_agents_catalog.py", "_fetch_tarball")},
    ("catalog_trust", "extract_entry"): {("services/community/catalog_trust.py", "proved_entry")},
    ("catalog_trust", "proved_entry"): {("services/community/catalog_trust.py", "prove"),
                                        ("services/community/catalog_trust.py", "checked_entry_folder")},
    ("catalog_trust", "unchecked_list"): {("services/community/mcp_catalog_fetch.py", "checked_folder")},
    ("catalog_trust", "snapshot"): {("services/community/mcp_catalog_fetch.py", "checked_folder"),
                                    ("services/community/community_agents_catalog.py", "_fetch_tarball")},
    ("catalog_trust", "accepted"): {("services/community/community_catalog.py", "fetch_registry"),
                                    ("services/community/community_catalog.py", "fetch_skills_registry"),
                                    ("services/community/community_agents_catalog.py", "fetch_registry")},
    ("community_catalog", "_http_get_body"): {
        ("services/community/community_catalog.py", "fetch_registry"),
        ("services/community/community_catalog.py", "fetch_skills_registry")},
    ("community_agents_catalog", "_http_get_body"): {
        ("services/community/community_agents_catalog.py", "fetch_registry")},
    ("catalog_trust", "prove"): set(),
    ("catalog_trust", "registry_in_tarball"): {("services/community/catalog_trust.py", "prove"),
                                               ("services/community/catalog_trust.py", "snapshot")},
    ("catalog_trust", "verify"): {("services/community/catalog_trust.py", "registry_in_tarball"),
                                  ("services/community/catalog_trust.py", "accepted")},
}


def _step_references(rel: str, tree: ast.AST, module: str, name: str) -> list[tuple[str, int]]:
    """``(enclosing function, line)`` of every reference to ``module.name``
    in a file: by the module's name or any alias of it (an absolute or a
    relative import, a dotted path ending in the module), by the name
    imported from the module, or by the bare name inside the module."""
    own = rel == f"services/community/{module}.py"
    module_names, bare = {module}, {name} if own else set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[-1] == module and alias.asname:
                    module_names.add(alias.asname)
        elif isinstance(node, ast.ImportFrom):
            source = (node.module or "").split(".")
            for alias in node.names:
                if source[-1:] == [module] and alias.name == name:
                    bare.add(alias.asname or alias.name)
                elif alias.name == module:
                    module_names.add(alias.asname or alias.name)
    found: list[tuple[str, int]] = []

    def names_module(value: ast.AST) -> bool:
        if isinstance(value, ast.Name):
            return value.id in module_names
        return isinstance(value, ast.Attribute) and value.attr == module

    def visit(node: ast.AST, owner: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                visit(child, child.name)
                continue
            if (isinstance(child, ast.Attribute) and child.attr == name and names_module(child.value)) or (
                    isinstance(child, ast.Name) and child.id in bare):
                found.append((owner, child.lineno))
            visit(child, owner)
    visit(tree, "<module>")
    return found


def test_every_caller_of_the_checks_steps_is_known():
    stray, seen = [], set()
    for rel, source in _product_sources():
        names = set(re.findall(r"\w+", source))
        tree = None
        for (module, name), allowed in _STEP_CALLERS.items():
            if name not in names:
                continue
            tree = tree or ast.parse(source)
            for owner, line in _step_references(rel, tree, module, name):
                seen.add((module, name, rel, owner))
                if (rel, owner) not in allowed:
                    stray.append(f"{rel}:{line} {owner} reaches {module}.{name}")
    assert stray == []
    missing = [f"{module}.{name} from {rel} {owner}" for (module, name), allowed in _STEP_CALLERS.items()
               for rel, owner in allowed if (module, name, rel, owner) not in seen]
    assert missing == []


@pytest.mark.parametrize("imported,called", [
    ("from services.community import catalog_trust as trust", "trust.snapshot"),
    ("import services.community.catalog_trust", "services.community.catalog_trust.snapshot"),
    ("import services.community.catalog_trust as trust", "trust.snapshot"),
    ("from services import community", "community.catalog_trust.snapshot"),
    ("from . import catalog_trust as trust", "trust.snapshot"),
    ("from .catalog_trust import snapshot as grab", "grab"),
])
def test_the_step_check_finds_a_caller_however_it_is_imported(imported, called):
    source = f"{imported}\nasync def sideways(t):\n    return await {called}('mcps', 'u', t)\n"
    assert _step_references("services/x.py", ast.parse(source), "catalog_trust", "snapshot") == [("sideways", 3)]


# ---------------------------------------------------------------------------
# The tail: the list's address and the downloads' apart, causes, off the loop
# ---------------------------------------------------------------------------

def test_the_list_and_the_downloads_each_take_their_own_address_alone(signed_catalog, told):
    from services.community import community_catalog, mcp_catalog_fetch
    with pytest.raises(ct.CatalogRefused) as caught:
        _settled(ct.accepted("mcps", mcp_catalog_fetch.CATALOG_TARBALL_URL, _raw(signed_catalog, 1)))
    assert caught.value.reason == "unknown-address"
    with pytest.raises(ct.CatalogRefused) as caught:
        _settled(ct.snapshot("mcps", community_catalog.REGISTRY_RAW_URL, signed_catalog.tarball("mcps", MCP_FILES)))
    assert caught.value.reason == "unknown-address"
    assert told == [] and _kept() == {}


def test_an_older_list_counts_only_as_an_errors_named_cause():
    stale = ct.CatalogStale("mcps")
    try:
        try:
            raise stale
        except ct.CatalogStale:
            raise RuntimeError("another failure while the older list was handled")  # noqa: B904
    except RuntimeError as context_only:
        assert not ct.older_list(context_only)
    try:
        raise ct.refusal_http(stale) from stale
    except Exception as named:  # noqa: BLE001  # the installers' answer, with its cause
        assert ct.older_list(named)


def test_a_refusal_off_the_event_loop_logs_and_raises_nothing(caplog):
    caplog.set_level("WARNING", logger="otodock.catalog-trust")
    ct.refused(ct.CatalogRefused("mcps", "unsigned"))
    assert "no event loop runs here" in caplog.text


def test_a_download_says_what_it_proved(signed_catalog, monkeypatch, named, told):
    """The key and the number of the list a download's folders were checked
    against; nothing for an address of the install's own."""
    import shutil

    from services.community import catalog_trust as ct, community_agents_catalog as ac
    _serve_archive(monkeypatch, signed_catalog.tarball("agents", TEMPLATE_FILES, lists=TEMPLATE_LISTS, sequence=4))
    (key_id,) = ct.CATALOG_KEYS
    folder, checked = _settled(ac.fetch_and_extract_template("front-desk"))
    shutil.rmtree(folder.parent)
    assert checked == ct.Checked(key_id=key_id, sequence=4) and checked.as_dict() == {"key_id": key_id, "sequence": 4}
    folder, checked = _settled(ac.fetch_and_extract_entry("board"))
    shutil.rmtree(folder.parents[1])
    assert checked == ct.Checked(key_id=key_id, sequence=4)
    assert ct.downloads_checked("agents")
    for name in ("TARBALL_URL", "TARBALL_FALLBACK_URL"):
        monkeypatch.setattr(ac, name, f"https://mirror.example.com/{name.lower()}.tar.gz")
    assert not ct.downloads_checked("agents")
    _serve_archive(monkeypatch, signed_catalog.pack("local-agents", {**TEMPLATE_FILES, "registry.json": b"{}"}))
    folder, checked = _settled(ac.fetch_and_extract_template("front-desk"))
    shutil.rmtree(folder.parent)
    assert checked is None
    folder, checked = _settled(ac.fetch_and_extract_entry("board"))
    shutil.rmtree(folder.parents[1])
    assert checked is None


def test_one_download_address_of_the_install_s_own_and_nothing_is_promised(monkeypatch):
    from services.community import catalog_trust as ct, community_agents_catalog as ac
    monkeypatch.setattr(ac, "TARBALL_FALLBACK_URL", "https://mirror.example.com/agents.tar.gz")
    assert not ct.downloads_checked("agents") and ct.downloads_checked("mcps")
    assert ct.own_addresses("agents", "downloads") == ["https://mirror.example.com/agents.tar.gz"]


def test_a_dropped_key_proves_nothing_more(signed_catalog):
    from services.community import catalog_trust as ct
    (key_id,) = ct.CATALOG_KEYS
    assert ct.still_trusted(key_id)
    assert not ct.still_trusted("0123456789abcdef") and not ct.still_trusted("") and not ct.still_trusted(None)


def test_the_fetched_template_carries_the_verdict(signed_catalog, monkeypatch, named, told):
    import shutil
    from types import SimpleNamespace

    from services.community import (
        catalog_trust as ct,
        community_agent_template_store as store,
        community_agents_catalog as ac,
    )
    _serve_archive(monkeypatch, signed_catalog.tarball("agents", TEMPLATE_FILES, lists=TEMPLATE_LISTS))
    monkeypatch.setattr(store, "load_template_from_dir", lambda folder, entries=None: SimpleNamespace(slug="x"))
    template, folder = _settled(ac.fetch_template("front-desk"))
    shutil.rmtree(folder)
    (key_id,) = ct.CATALOG_KEYS
    assert template.checked == ct.Checked(key_id=key_id, sequence=1)


def test_a_templates_verdict_is_never_written_into_its_record(tmp_path):
    from services.community.community_agent_template_store import (
        load_template_from_dir,
        template_to_persistable_dict,
    )
    from tests.mcp.test_community_agent_updater import AGENT, _template
    template = load_template_from_dir(_template(tmp_path / "v1", "1.0.0"))
    template.checked = ct.Checked(key_id="k" * 16, sequence=1)
    data = template_to_persistable_dict(template, agent_slug=AGENT)
    assert "checked" not in data and "k" * 16 not in json.dumps(data)
