"""The git entries every session carries after its own
(``credential_resolver.settle_git_hosts``), for the tests that compare a
session's environment."""

from services.infra import git_writer
from services.oauth import credential_resolver

_PREFIX = "GIT_CONFIG_"


def with_session_git(env: dict) -> dict:
    """``env`` as a session carries it: its git entries, then the settings
    every session's git runs with, in one numbered list."""
    count = int(env.get(f"{_PREFIX}COUNT") or 0)
    pairs = [(env[f"{_PREFIX}KEY_{i}"], env.get(f"{_PREFIX}VALUE_{i}", "")) for i in range(count)]
    session = [(key, value) for key, _, value in (s.partition("=") for s in git_writer.SESSION_SETTINGS)]
    out = {k: v for k, v in env.items() if not k.startswith(_PREFIX)}
    out.update(credential_resolver._git_config_env([*pairs, *session]))
    return out


def git_keys(env: dict) -> set[str]:
    """The git entry names of ``env`` as a session carries it."""
    return {k for k in with_session_git(env) if k.startswith(_PREFIX)}
