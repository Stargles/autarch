"""Eastern time conversion. Keep persisted timestamps in their original formats."""
import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

try:
    EASTERN = ZoneInfo("America/New_York")
except ZoneInfoNotFoundError:
    EASTERN = None

EST = timezone(timedelta(hours=-5), "EST")
EDT = timezone(timedelta(hours=-4), "EDT")
UTC_ISO = re.compile(r"\b[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z\b")


def _sunday(year, month, nth, hour):
    first = datetime(year, month, 1, hour, tzinfo=timezone.utc)
    return first + timedelta(days=(6 - first.weekday()) % 7 + 7 * (nth - 1))


def eastern_local(utc):
    """Convert a UTC datetime to Eastern, even without system zoneinfo data."""
    zone = EASTERN
    if zone is None:
        # Current US rules. At 2 AM local, spring is still EST and fall is still EDT.
        start = _sunday(utc.year, 3, 2, 7)
        end = _sunday(utc.year, 11, 1, 6)
        zone = EDT if start <= utc < end else EST
    return utc.astimezone(zone)


def eastern_instants(wall):
    """Return the UTC instants for a naive Eastern wall time (zero, one or two)."""
    if EASTERN is not None:
        candidates = [wall.replace(tzinfo=EASTERN, fold=fold) for fold in (0, 1)]
    else:
        candidates = [wall.replace(tzinfo=zone) for zone in (EST, EDT)]
    utc = {dt.astimezone(timezone.utc) for dt in candidates}
    return sorted(dt for dt in utc if eastern_local(dt).replace(tzinfo=None) == wall)


def fmt_local(dt_or_epoch, date=False):
    """Format a datetime (naive means UTC) or Unix timestamp in US Eastern time."""
    if isinstance(dt_or_epoch, datetime):
        dt = dt_or_epoch
        utc = dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
    else:
        utc = datetime.fromtimestamp(dt_or_epoch, timezone.utc)
    local = eastern_local(utc)
    clock = local.strftime("%I:%M %p %Z").lstrip("0")
    return f"{local:%b} {local.day}, {clock}" if date else clock


def localize_log(line):
    """Render ISO timestamps in a log preview without changing the saved log."""
    def convert(match):
        try:
            return fmt_local(datetime.fromisoformat(match[0]), date=True)
        except ValueError:
            return match[0]

    return UTC_ISO.sub(convert, line)
