"""One-off Moscow shutdown shared by GIS and the standalone SMB sender."""
from datetime import datetime
from zoneinfo import ZoneInfo

MOSCOW = ZoneInfo('Europe/Moscow')
PAUSE_START = datetime(2026, 12, 31, tzinfo=MOSCOW).timestamp()
RESUME = datetime(2027, 1, 11, tzinfo=MOSCOW)
PAUSE_END = RESUME.timestamp()
FIRST_AUDIT = RESUME.replace(hour=5).timestamp()


def paused(timestamp):
    return PAUSE_START <= timestamp < PAUSE_END
