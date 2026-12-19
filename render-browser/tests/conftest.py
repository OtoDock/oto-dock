"""The render browser's modules import from the folder itself, as the image
runs them (``/app``)."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
