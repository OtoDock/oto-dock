"""Fixtures every MCP test shares."""

import pytest


@pytest.fixture(autouse=True)
def _no_update_jobs():
    """The update jobs live in the updater's memory for the process: a job one
    test registered (the weekly run, the update route) must not show in the
    next test's update state on the same worker."""
    from services.mcp import mcp_updater
    mcp_updater._jobs.clear()
    yield
    mcp_updater._jobs.clear()


class SignedCatalog:
    """Signs what a test serves with a key the install trusts in place of
    OtoDock's, as a publish signs a catalog: each folder entry's hash taken
    through the platform's own extractors, the list signed and packed at the
    tarball's root."""

    PREFIX = {"mcps": "OtoDock-community-mcps-0a1b2c3", "skills": "OtoDock-community-skills-0a1b2c3",
              "agents": "OtoDock-community-agents-0a1b2c3"}

    def __init__(self, key):
        self.key = key
        self.docs: dict[str, dict] = {}

    @staticmethod
    def pack(prefix: str, files: dict[str, bytes]) -> bytes:
        import io
        import tarfile
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            for rel, data in sorted(files.items()):
                info = tarfile.TarInfo(f"{prefix}/{rel}")
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
        return buf.getvalue()

    @staticmethod
    def entries_of(catalog: str, files: dict[str, bytes]) -> dict[str, list[dict]]:
        """One entry per top-level folder: an MCP or a skill package by
        name, a template by slug, an app entry (``apps/<slug>``) by slug."""
        tops = sorted({rel.split("/", 1)[0] for rel in files if "/" in rel})
        if catalog != "agents":
            return {catalog: [{"name": top} for top in tops]}
        apps = sorted({rel.split("/")[1] for rel in files if rel.startswith("apps/") and rel.count("/") >= 2})
        return {"agents": [{"slug": top} for top in tops if top != "apps"], "apps": [{"slug": a} for a in apps]}

    def sign(self, catalog: str, doc: dict, sequence: int = 1) -> dict:
        from services.community import catalog_trust as ct
        signed = ct.sign_document(catalog, {**doc, "catalog": catalog, "sequence": sequence}, self.key)
        self.docs[catalog] = signed
        return signed

    def tarball(self, catalog: str, files: dict[str, bytes], *, lists: dict[str, list[dict]] | None = None,
                sequence: int = 1, doc: dict | None = None) -> bytes:
        """``files`` (``<folder>/<path>``: bytes) packed with a signed
        ``registry.json`` at the root. ``lists`` gives the entries (default:
        one per folder); every entry naming a folder of ``files`` gets its
        hash. ``doc`` carries other top-level keys."""
        import tempfile
        from pathlib import Path

        from services.community import catalog_trust as ct
        bare = self.pack(self.PREFIX[catalog], files)
        lists = {k: [dict(e) for e in v] for k, v in (lists or self.entries_of(catalog, files)).items()}
        id_key = "name" if catalog in ("mcps", "skills") else "slug"
        with tempfile.TemporaryDirectory() as tmp:
            for list_key, entries in lists.items():
                for entry in entries:
                    if ct.FILES_KEY in entry:
                        continue
                    sub = Path(tempfile.mkdtemp(dir=tmp))
                    folder = ct.extract_entry(catalog, bare, list_key, entry[id_key], sub)
                    entry[ct.FILES_KEY] = ct.files_sha256(folder) if folder is not None else "0" * 64
        signed = self.sign(catalog, {"registry_version": "1", **(doc or {}), **lists}, sequence)
        import json
        return self.pack(self.PREFIX[catalog], {**files, "registry.json": json.dumps(signed).encode()})

    def raw(self, catalog: str) -> bytes:
        """The raw list of the last tarball or list signed for ``catalog``."""
        import json
        return json.dumps(self.docs[catalog]).encode()


@pytest.fixture
def signed_catalog(monkeypatch):
    """A catalog key this install trusts in place of OtoDock's, and the
    helpers that sign what a test serves (``SignedCatalog``)."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from services.community import catalog_trust as ct
    key = Ed25519PrivateKey.generate()
    raw = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    monkeypatch.setattr(ct, "CATALOG_KEYS", {ct.key_id_of(raw): ct.b64url(raw)})
    return SignedCatalog(key)
