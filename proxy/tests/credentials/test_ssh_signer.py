"""The one SSH signer: the agent protocol answered per session from the
session's own record (live, a context that takes the keys, the agent's keys
read fresh), a signature over a userauth request alone for a user an
instance names, every other message refused, a log without key material;
and the name of the socket a compute machine's satellite opens for it."""

import base64
import logging
import shutil
import struct
import uuid
import warnings
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import dsa, ec, ed25519, padding, rsa
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature

from auth.path_policy import SecurityContext
from core.credentials import ssh_signer
from core.sandbox import session_config_dir
from core.session import session_state

AGENT = "ops-agent"
LOGGER = "otodock.ssh-signer"

FAILURE = bytes([5])
REQUEST_IDENTITIES = bytes([11])
IDENTITIES_ANSWER = 12
SIGN_REQUEST = 13
SIGN_RESPONSE = 14

_OPENSSH = (serialization.Encoding.PEM, serialization.PrivateFormat.OpenSSH)


# --- wire helpers of the tests' own ------------------------------------------


def _u32(n: int) -> bytes:
    return struct.pack(">I", n)


def _s(data: bytes) -> bytes:
    return _u32(len(data)) + data


def _take(buf: bytes) -> tuple[bytes, bytes]:
    n = struct.unpack(">I", buf[:4])[0]
    return buf[4:4 + n], buf[4 + n:]


def _public_blob(private) -> bytes:
    line = private.public_key().public_bytes(
        serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH)
    return base64.b64decode(line.split()[1])


def _public_line(private) -> str:
    return private.public_key().public_bytes(
        serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH).decode()


def _userauth(blob: bytes, user: str, *, kind: int = 50, service: bytes = b"ssh-connection",
              method: bytes = b"publickey", signed: bool = True, pkalg: bytes = b"ssh-ed25519",
              session: bytes = b"\x01" * 32, trailer: bytes = b"") -> bytes:
    return (_s(session) + bytes([kind]) + _s(user.encode()) + _s(service) + _s(method)
            + bytes([1 if signed else 0]) + _s(pkalg) + _s(blob) + trailer)


def _sign_request(blob: bytes, data: bytes, flags: int = 0) -> bytes:
    return bytes([SIGN_REQUEST]) + _s(blob) + _s(data) + _u32(flags)


def _identities(reply: bytes) -> dict[str, bytes]:
    assert reply[0] == IDENTITIES_ANSWER
    count, rest = struct.unpack(">I", reply[1:5])[0], reply[5:]
    out: dict[str, bytes] = {}
    for _ in range(count):
        blob, rest = _take(rest)
        comment, rest = _take(rest)
        out[comment.decode()] = blob
    assert rest == b""
    return out


def _signature(reply: bytes) -> tuple[bytes, bytes]:
    assert reply[0] == SIGN_RESPONSE
    outer, rest = _take(reply[1:])
    assert rest == b""
    algorithm, rest = _take(outer)
    sig, rest = _take(rest)
    assert rest == b""
    return algorithm, sig


def _canonical_mpint(raw: bytes) -> int:
    assert raw, "zero would be the empty string"
    assert raw[0] & 0x80 == 0, "an mpint is positive: the high bit must not be set"
    if raw[0] == 0:
        assert len(raw) > 1 and raw[1] & 0x80, "a leading zero only to clear a set high bit"
    return int.from_bytes(raw, "big")


def _verify(private, reply: bytes, data: bytes) -> str:
    algorithm, sig = _signature(reply)
    public = private.public_key()
    if algorithm == b"ssh-ed25519":
        public.verify(sig, data)
    elif algorithm == b"rsa-sha2-256":
        public.verify(sig, data, padding.PKCS1v15(), hashes.SHA256())
    elif algorithm == b"rsa-sha2-512":
        public.verify(sig, data, padding.PKCS1v15(), hashes.SHA512())
    elif algorithm == b"ssh-rsa":
        public.verify(sig, data, padding.PKCS1v15(), hashes.SHA1())
    elif algorithm == b"ecdsa-sha2-nistp256":
        r_raw, rest = _take(sig)
        s_raw, rest = _take(rest)
        assert rest == b""
        der = encode_dss_signature(_canonical_mpint(r_raw), _canonical_mpint(s_raw))
        public.verify(der, data, ec.ECDSA(hashes.SHA256()))
    else:
        raise AssertionError(f"unexpected algorithm {algorithm!r}")
    return algorithm.decode()


# --- the rig -----------------------------------------------------------------


@pytest.fixture(scope="module")
def material():
    ed = ed25519.Ed25519PrivateKey.generate()
    r = rsa.generate_private_key(65537, 2048)
    e = ec.generate_private_key(ec.SECP256R1())
    pem = ec.generate_private_key(ec.SECP256R1())
    none = serialization.NoEncryption()
    return {
        "ed_key": (ed, ed.private_bytes(*_OPENSSH, none)),
        "rsa_key": (r, r.private_bytes(*_OPENSSH, none)),
        "ec_key": (e, e.private_bytes(*_OPENSSH, none)),
        "pem_key": (pem, pem.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, none)),
    }


def _ctx(role: str = "editor", **kw) -> SecurityContext:
    return SecurityContext(role=role, username="alice", agent=AGENT, is_admin_agent=False, **kw)


class Rig:
    def __init__(self, tmp_path: Path, monkeypatch, material):
        self.material = material
        self.keys_dir = tmp_path / "ssh-hosts" / "keys"
        self.keys_dir.mkdir(parents=True)
        self.authorised: dict[str, Path] = {}
        for name, (_private, data) in material.items():
            path = self.keys_dir / name
            path.write_bytes(data)
            self.authorised[name] = path
        self.instances = [
            {"name": "prod", "host": "10.0.0.5", "username": "root", "key_name": "ed_key"},
            {"name": "db", "host": "10.0.0.6", "username": "deploy", "key_name": "rsa_key"},
            {"name": "edge", "host": "10.0.0.7", "username": "ops", "key_name": "ec_key"},
            {"name": "legacy", "host": "10.0.0.8", "username": "admin", "key_name": "pem_key"},
        ]
        self.live: set[str] = set()
        self.contexts: dict[str, object] = {}
        self.sid = str(uuid.uuid4())
        self.live.add(self.sid)
        self.contexts[self.sid] = _ctx()
        manifest = SimpleNamespace(name="ssh-hosts", mcp_dir=tmp_path / "ssh-hosts")

        def rows():
            return [{"id": i, "field_values": dict(fv), "agents": [AGENT], "assigned_to_all": False}
                    for i, fv in enumerate(self.instances, start=1)]

        monkeypatch.setattr(session_config_dir, "collect_authorized_ssh_keys",
                            lambda agent: dict(self.authorised) if agent == AGENT else {})
        monkeypatch.setattr(session_config_dir, "_authorizing_ssh_instances",
                            lambda agent: (manifest, rows()) if agent == AGENT else (None, []))
        monkeypatch.setattr(session_state, "session_is_live", lambda sid: sid in self.live)
        monkeypatch.setattr(session_state, "get_session_security", self.contexts.get)
        monkeypatch.setattr(ssh_signer, "_unusable_logged", set())

    def private(self, name: str):
        return self.material[name][0]

    def blob(self, name: str) -> bytes:
        return _public_blob(self.private(name))

    def ask(self, message: bytes, sid: str | None = None) -> bytes:
        return ssh_signer.answer(self.sid if sid is None else sid, message)

    def sign(self, name: str, user: str, flags: int = 0, data: bytes | None = None) -> bytes:
        blob = self.blob(name)
        return self.ask(_sign_request(blob, _userauth(blob, user) if data is None else data, flags))


@pytest.fixture
def rig(tmp_path, monkeypatch, material) -> Rig:
    return Rig(tmp_path, monkeypatch, material)


# --- identities --------------------------------------------------------------


def test_identities_list_the_authorised_keys_with_their_names(rig):
    listed = _identities(rig.ask(REQUEST_IDENTITIES))
    assert set(listed) == {"ed_key", "rsa_key", "ec_key", "pem_key"}
    for name, blob in listed.items():
        assert blob == rig.blob(name)


def test_identities_follow_the_contexts_agent_not_a_callers_claim(rig):
    rig.contexts[rig.sid] = SecurityContext(
        role="editor", username="alice", agent="another-agent", is_admin_agent=False)
    assert _identities(rig.ask(REQUEST_IDENTITIES)) == {}


# --- signatures --------------------------------------------------------------


@pytest.mark.parametrize("name, user, flags, algorithm", [
    ("ed_key", "root", 0, "ssh-ed25519"),
    ("ed_key", "root", 6, "ssh-ed25519"),
    ("rsa_key", "deploy", 0, "ssh-rsa"),
    ("rsa_key", "deploy", 2, "rsa-sha2-256"),
    ("rsa_key", "deploy", 4, "rsa-sha2-512"),
    ("rsa_key", "deploy", 6, "rsa-sha2-256"),
    ("ec_key", "ops", 0, "ecdsa-sha2-nistp256"),
    ("pem_key", "admin", 0, "ecdsa-sha2-nistp256"),
])
def test_a_signature_per_key_type_verifies_with_the_public_key(rig, name, user, flags, algorithm):
    blob = rig.blob(name)
    data = _userauth(blob, user)
    reply = rig.ask(_sign_request(blob, data, flags))
    assert _verify(rig.private(name), reply, data) == algorithm


def test_ecdsa_signatures_carry_canonical_mpints(rig):
    blob = rig.blob("ec_key")
    for i in range(12):
        data = _userauth(blob, "ops", session=bytes([i]) * 32)
        _verify(rig.private("ec_key"), rig.ask(_sign_request(blob, data)), data)
    assert ssh_signer._mpint(0) == b"\x00\x00\x00\x00"
    assert ssh_signer._mpint(0x7F) == b"\x00\x00\x00\x01\x7f"
    assert ssh_signer._mpint(0x80) == b"\x00\x00\x00\x02\x00\x80"
    assert ssh_signer._mpint(0x1FF) == b"\x00\x00\x00\x02\x01\xff"


def test_the_hostbound_form_of_the_publickey_method_is_signed_too(rig):
    """OpenSSH's default toward a server that offers it: the request ends
    with the server's host key; bytes past it are refused as before."""
    blob = rig.blob("ed_key")
    data = _userauth(blob, "root", method=b"publickey-hostbound-v00@openssh.com", trailer=_s(b"the host key"))
    assert _verify(rig.private("ed_key"), rig.sign("ed_key", "root", data=data), data) == "ssh-ed25519"
    trailing = data + b"\x00"
    assert rig.sign("ed_key", "root", data=trailing) == FAILURE


def test_only_a_userauth_request_over_the_same_key_is_signed(rig):
    blob = rig.blob("ed_key")
    other = rig.blob("rsa_key")
    sshsig = b"SSHSIG" + _s(b"file") + _s(b"") + _s(b"sha512") + _s(b"\x00" * 64)
    commit = b"tree 4b825dc642cb6eb9a060e54bf8d69288fbee4904\nauthor a <a@x> 1 +0000\n\nmsg\n"
    refused = [
        b"",
        b"hello",
        sshsig,
        commit,
        _userauth(blob, "root", kind=51),
        _userauth(blob, "root", method=b"password"),
        _userauth(blob, "root", service=b"ssh-userauth"),
        _userauth(blob, "root", signed=False),
        _userauth(other, "root"),
        _userauth(blob, "root", trailer=b"\x00"),
        _userauth(blob, "root")[:-3],
    ]
    for data in refused:
        assert rig.ask(_sign_request(blob, data)) == FAILURE
    good = _userauth(blob, "root")
    _verify(rig.private("ed_key"), rig.ask(_sign_request(blob, good)), good)


def test_a_user_no_instance_names_for_the_key_is_refused(rig):
    assert rig.sign("ed_key", "nobody") == FAILURE
    assert rig.sign("ed_key", "deploy") == FAILURE  # named for rsa_key, not this one
    assert rig.sign("ed_key", "") == FAILURE
    rig.instances.append({"name": "mirror", "host": "10.0.0.9", "username": "deploy",
                          "key_name": "ed_key"})
    _verify(rig.private("ed_key"), rig.sign("ed_key", "deploy"), _userauth(rig.blob("ed_key"), "deploy"))


def test_an_instance_without_a_username_admits_no_user(rig):
    rig.instances[:] = [{"name": "bare", "host": "10.0.0.5", "username": "", "key_name": "ed_key"}]
    assert rig.sign("ed_key", "") == FAILURE
    assert rig.sign("ed_key", "root") == FAILURE
    assert "ed_key" in _identities(rig.ask(REQUEST_IDENTITIES))


# --- entitlement -------------------------------------------------------------


def _refusals(rig: Rig) -> dict[str, object]:
    return {
        "viewer": _ctx("viewer"),
        "external": _ctx("editor", principal="external"),
        "judge": _ctx("editor", read_only=True),
        "no-context": None,
    }


@pytest.mark.parametrize("who", ["viewer", "external", "judge", "no-context", "dead"])
def test_a_session_without_the_entitlement_is_refused_both_messages(rig, who):
    if who == "dead":
        rig.live.discard(rig.sid)
    else:
        rig.contexts[rig.sid] = _refusals(rig)[who]
    assert rig.ask(REQUEST_IDENTITIES) == FAILURE
    assert rig.sign("ed_key", "root") == FAILURE


@pytest.mark.parametrize("role", ["editor", "manager", "admin"])
def test_the_editor_tier_is_served(rig, role):
    rig.contexts[rig.sid] = _ctx(role)
    assert "ed_key" in _identities(rig.ask(REQUEST_IDENTITIES))
    _verify(rig.private("ed_key"), rig.sign("ed_key", "root"), _userauth(rig.blob("ed_key"), "root"))


def test_the_entitlement_is_read_through_the_shared_predicate(rig, monkeypatch):
    seen = []

    def takes(ctx):
        seen.append(ctx)
        return False
    monkeypatch.setattr(session_config_dir, "session_takes_ssh_keys", takes)
    assert rig.ask(REQUEST_IDENTITIES) == FAILURE
    assert rig.sign("ed_key", "root") == FAILURE
    assert seen == [rig.contexts[rig.sid]] * 2


def test_a_key_no_instance_authorises_is_refused_and_logged(rig, caplog):
    foreign = ed25519.Ed25519PrivateKey.generate()
    blob = _public_blob(foreign)
    with caplog.at_level(logging.INFO, logger=LOGGER):
        assert rig.ask(_sign_request(blob, _userauth(blob, "root"))) == FAILURE
    assert ssh_signer.fingerprint(blob) in caplog.text
    assert "refused" in caplog.text


def test_a_key_removed_between_two_requests_is_refused_at_the_second(rig):
    data = _userauth(rig.blob("ed_key"), "root")
    _verify(rig.private("ed_key"), rig.sign("ed_key", "root", data=data), data)
    rig.authorised.pop("ed_key")
    assert rig.sign("ed_key", "root", data=data) == FAILURE
    assert "ed_key" not in _identities(rig.ask(REQUEST_IDENTITIES))


def test_a_key_file_gone_answers_failure(rig, caplog):
    rig.authorised["ed_key"].unlink()
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        assert rig.sign("ed_key", "root") == FAILURE
        assert "ed_key" not in _identities(rig.ask(REQUEST_IDENTITIES))
    assert sum("ed_key" in r.getMessage() for r in caplog.records if r.levelno == logging.WARNING) == 1


# --- every other message -----------------------------------------------------


@pytest.mark.parametrize("message", [
    bytes([17]) + _s(b"ssh-ed25519") + b"\x00" * 64 + _s(b"comment"),
    bytes([25]) + _s(b"ssh-ed25519") + b"\x00" * 64 + _s(b"comment") + b"\x01",
    bytes([18]) + _s(b"\x00" * 51),
    bytes([19]),
    bytes([22]) + _s(b"passphrase"),
    bytes([23]) + _s(b"passphrase"),
    bytes([27]) + _s(b"session-bind@openssh.com") + _s(b"\x00" * 51) + _s(b"\x00" * 32) + _s(b"\x00" * 64) + b"\x00",
    bytes([27]) + _s(b"query"),
    bytes([200]),
    bytes([6]),
    b"",
    bytes([SIGN_REQUEST]) + _s(b"\x00" * 10),
    bytes([SIGN_REQUEST]) + _s(b"\x00" * 10) + _s(b"data") + _u32(0) + b"\x00",
], ids=["add", "add-constrained", "remove", "remove-all", "lock", "unlock", "session-bind",
        "extension", "unknown", "success", "empty", "truncated-sign", "sign-trailer"])
def test_every_other_message_answers_failure(rig, message):
    assert rig.ask(message) == FAILURE


def test_answer_never_raises(rig, monkeypatch, caplog):
    def boom(_sid):
        raise RuntimeError("registry down")
    monkeypatch.setattr(session_state, "session_is_live", boom)
    with caplog.at_level(logging.ERROR, logger=LOGGER):
        assert rig.ask(REQUEST_IDENTITIES) == FAILURE
        assert rig.sign("ed_key", "root") == FAILURE
    assert "failed to answer" in caplog.text


# --- unusable keys -----------------------------------------------------------


def test_unusable_keys_are_skipped_and_logged_once(rig, caplog):
    ed = ed25519.Ed25519PrivateKey.generate()
    encrypted = ed.private_bytes(*_OPENSSH, serialization.BestAvailableEncryption(b"secret"))
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        dsa_key = dsa.generate_private_key(1024).private_bytes(*_OPENSSH, serialization.NoEncryption())
    for name, data in [("enc_key", encrypted), ("dsa_key", dsa_key), ("junk_key", b"not a key\n")]:
        path = rig.keys_dir / name
        path.write_bytes(data)
        rig.authorised[name] = path
        rig.instances.append({"name": name, "host": "h", "username": "root", "key_name": name})
    with caplog.at_level(logging.WARNING, logger=LOGGER), warnings.catch_warnings():
        warnings.simplefilter("ignore")  # the loader warns that DSA is deprecated; the skip is the point
        for _ in range(3):
            listed = _identities(rig.ask(REQUEST_IDENTITIES))
            assert set(listed) == {"ed_key", "rsa_key", "ec_key", "pem_key"}
        assert rig.ask(_sign_request(_public_blob(ed), _userauth(_public_blob(ed), "root"))) == FAILURE
    warned = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    for name in ("enc_key", "dsa_key", "junk_key"):
        assert sum(name in m for m in warned) == 1
    assert any("enc_key" in m and "encrypted" in m for m in warned)


# --- the log -----------------------------------------------------------------


def test_the_signature_log_holds_the_fingerprint_and_no_key_material(rig, caplog):
    blob = rig.blob("ed_key")
    data = _userauth(blob, "root", session=b"MARKER-SESSION-7f3a9c2e" + b"\x00" * 9)
    with caplog.at_level(logging.INFO, logger=LOGGER):
        reply = rig.ask(_sign_request(blob, data))
    _verify(rig.private("ed_key"), reply, data)
    signed = [r.getMessage() for r in caplog.records if "signed" in r.getMessage()]
    assert len(signed) == 1
    line = signed[0]
    assert rig.sid[:8] in line and rig.sid not in line
    for piece in (AGENT, "ed_key", ssh_signer.fingerprint(blob), "root", str(len(data))):
        assert piece in line
    text = caplog.text
    private_b64 = b"".join(
        l for l in rig.material["ed_key"][1].splitlines() if not l.startswith(b"-----")).decode()
    for start in range(0, len(private_b64) - 16, 16):
        assert private_b64[start:start + 16] not in text
    raw_seed = rig.private("ed_key").private_bytes(
        serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption())
    assert base64.b64encode(raw_seed).decode()[:16] not in text and raw_seed.hex()[:16] not in text
    assert "MARKER-SESSION" not in text and data.hex()[:24] not in text
    _algorithm, sig = _signature(reply)
    assert base64.b64encode(sig).decode()[:16] not in text and sig.hex()[:16] not in text


@pytest.mark.skipif(shutil.which("ssh-keygen") is None, reason="ssh-keygen absent")
def test_the_fingerprint_is_openssh_spelling(rig, tmp_path):
    import subprocess
    pub = tmp_path / "k.pub"
    pub.write_text(_public_line(rig.private("ed_key")))
    out = subprocess.run(["ssh-keygen", "-lf", str(pub)], capture_output=True, text=True,
                         check=True, timeout=10).stdout
    assert ssh_signer.fingerprint(rig.blob("ed_key")) in out


# --- the socket's name -------------------------------------------------------


def test_the_socket_name_is_the_ids_first_twelve_hex_characters():
    """The compute machine's satellite opens the session's socket under this
    name: hex characters alone, the first twelve; none for an id with none."""
    assert ssh_signer.socket_name("0a1b2c3d-4e5f-6a7b-8c9d-0e1f2a3b4c5d") == "0a1b2c3d4e5f.sock"
    assert ssh_signer.socket_name("zz-0a1b") == "0a1b.sock"
    assert ssh_signer.socket_name("---") == ""
