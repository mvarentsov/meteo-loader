"""Compatibility import; use meteo_loader.weaclim in new code."""

import sys
from meteo_loader import weaclim as _implementation

sys.modules[__name__] = _implementation
