"""Compatibility import; use meteo_loader.rp5 in new code."""

import sys
from meteo_loader import rp5 as _implementation

sys.modules[__name__] = _implementation
