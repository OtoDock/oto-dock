"""The install's deployment: self-hosted or the hosted cloud, the keys an internal build read and
no release does, and the install's own compute service (its link and the images its machines run)."""

from config_env import _cfg, _cfg_bool

# --- OtoDock relay + deployment ---
# Deployment axis: false = self-hosted (the fair-source product), true =
# OtoDock-operated cloud SaaS. Drives the deployment-aware licensing
# enforcement model and hosted-OAuth security.
OTODOCK_CLOUD = _cfg_bool("OTODOCK_CLOUD", False)

# The key OtoDock's controller sends a hosted install's licence with
# (``api/auth/license_push.py``): read only on a hosted install, and dropped
# by ``config`` when another key could pass for it.
OTODOCK_LICENSE_PUSH_TOKEN = _cfg("OTODOCK_LICENSE_PUSH_TOKEN", "").strip()


# Keys an internal build of 2.0 read and no release ever did, still set in
# this install's config: each does nothing now, and the boot says so once
# (``startup.UNREAD_KEY_SENTENCES``). ``OTODOCK_COMPUTE_SESSIONS`` chose
# between a compute machine and the platform's own sandbox, which runs no
# session any more; ``OTODOCK_CREDENTIAL_EXIT`` could turn the credential
# exit off, and the exit always runs.
UNREAD_KEYS_SET = tuple(key for key, word in (
    ("OTODOCK_COMPUTE_SESSIONS", _cfg("OTODOCK_COMPUTE_SESSIONS", "")),
    ("OTODOCK_CREDENTIAL_EXIT", _cfg("OTODOCK_CREDENTIAL_EXIT", "")),
) if word.strip())


# The address the install's own compute service links from on a compose
# install (its pinned address on the compute network, set by the compose
# file); empty on bare metal, where the unit links over loopback.
OTODOCK_COMPUTE_LINK_FROM = _cfg("OTODOCK_COMPUTE_LINK_FROM", "").strip()


# The folder the proxy writes its own compute machine's credential into (set
# by the compose file and by the bare-metal setup that installs the unit):
# empty, the install runs no compute service of its own.
OTODOCK_COMPUTE_LINK_DIR = _cfg("OTODOCK_COMPUTE_LINK_DIR", "").strip()


# The image a compute machine on another server runs (``repository:tag``):
# empty, the image this proxy runs (OTODOCK_PROXY_IMAGE, which the compose
# file sets and its build overlay leaves empty). An install built from source
# names the image it loads on those servers, with a new tag for each build:
# the machines follow its tag.
OTODOCK_REMOTE_COMPUTE_IMAGE = _cfg("OTODOCK_REMOTE_COMPUTE_IMAGE", "").strip()


OTODOCK_PROXY_IMAGE = _cfg("OTODOCK_PROXY_IMAGE", "").strip()
