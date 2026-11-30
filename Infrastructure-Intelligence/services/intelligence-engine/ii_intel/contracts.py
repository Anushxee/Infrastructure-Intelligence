"""Back-compat: contracts live in shared/python/ii_shared (shared by engine AND platform)."""
import sys
from ii_shared import contracts as _contracts
sys.modules[__name__] = _contracts
