"""Fixtures of the remote tests that more than one module uses."""

import sys

from tests._paths import REPO_ROOT

# The rig runs the paired computer's own program (``satellite``), a package of
# the repository root. A run from ``proxy/`` has only ``proxy/`` on the path.
if str(REPO_ROOT) not in sys.path:
    sys.path.append(str(REPO_ROOT))

from tests.remote.sync_rig import (
    sync_world,  # noqa: F401  # a fixture, found here by name
)
