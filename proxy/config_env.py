"""config.env as loaded once, after its guards, and the readers every setting goes through: the
environment first, the file next, the default last; each key read is noted for the unknown-key
warning config.py prints last."""

import os

from dotenv import dotenv_values

from config_paths import _config_env
from configuration.readers import (
    _parse_bool as _parse_bool,
    _parse_float as _parse_float,
    _parse_int as _parse_int,
)

_file_cfg = dotenv_values(_config_env) if _config_env.exists() else {}


# Every key read through _cfg at import: the unknown-key warning at the end
# of config.py compares config.env's keys against it.
_CFG_KEYS_READ: set[str] = set()


def _cfg(key: str, default: str = "") -> str:
    """Read config: os.environ (Docker/systemd override) > config.env file > default."""
    _CFG_KEYS_READ.add(key)
    return os.environ.get(key) or _file_cfg.get(key) or default


def _cfg_bool(key: str, default: bool | None) -> bool | None:
    return _parse_bool(key, _cfg(key, ""), default)


def _cfg_int(key: str, default: int, *, minimum: int | None = None) -> int:
    return _parse_int(key, _cfg(key, ""), default, minimum)


def _cfg_float(key: str, default: float, *, minimum: float | None = None) -> float:
    return _parse_float(key, _cfg(key, ""), default, minimum)
