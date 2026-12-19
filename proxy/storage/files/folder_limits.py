"""The storage limits of an agent's folders as an admin set them (Setup, System
Settings): the one reader of the ``quota_*`` settings, for the quotas and for
the Recover bin, which holds as much an agent as its shared folder may."""

import config


def _setting_mb(key: str, default_mb: int) -> int:
    """A quota platform setting in MB. Unset → default; ``0`` → unlimited."""
    from storage import database
    raw = database.get_platform_setting(key)
    if raw == "":
        return default_mb
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return default_mb


def _setting_inodes(key: str, default_inodes: int) -> int:
    from storage import database
    raw = database.get_platform_setting(key)
    if raw == "":
        return default_inodes
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return default_inodes


def shared_folder() -> tuple[int, int]:
    """``(limit_bytes, inode_limit)`` of an agent's shared folder, ``0`` for no limit."""
    return (_setting_mb("quota_shared_folder_mb", config.QUOTA_SHARED_FOLDER_MB_DEFAULT) * 1024 * 1024,
            _setting_inodes("quota_shared_folder_inodes", config.QUOTA_SHARED_FOLDER_INODES_DEFAULT))


def external_folder() -> tuple[int, int]:
    """The same of an agent's external callers' tree."""
    return (_setting_mb("quota_external_folder_mb", config.QUOTA_EXTERNAL_FOLDER_MB_DEFAULT) * 1024 * 1024,
            _setting_inodes("quota_user_folder_inodes", config.QUOTA_USER_FOLDER_INODES_DEFAULT))


def user_folder() -> tuple[int, int]:
    """The same of one person's folder."""
    return (_setting_mb("quota_user_folder_mb", config.QUOTA_USER_FOLDER_MB_DEFAULT) * 1024 * 1024,
            _setting_inodes("quota_user_folder_inodes", config.QUOTA_USER_FOLDER_INODES_DEFAULT))
