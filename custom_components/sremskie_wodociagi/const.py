"""Constants for the Śremskie Wodociągi eBOK integration."""
from __future__ import annotations

from datetime import timedelta

DOMAIN = "sremskie_wodociagi"
MANUFACTURER = "Śremskie Wodociągi"

# Water meters are read infrequently (smart meters push roughly daily), so hourly
# polling is plenty; each poll re-authenticates from scratch (the APEX tokens are
# per-session anyway), so the shorter cadence just refreshes data more promptly.
DEFAULT_SCAN_INTERVAL = timedelta(hours=1)
