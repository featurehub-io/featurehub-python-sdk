# Date-times as every FeatureHub SDK reads and writes them (rollout-strategies.yaml js_conversions.iso_date_time,
# featurehub-protocol.yaml encoding.evaluation_context.wire_value): UTC always, never the machine's local time, ISO-8601
# only, and compared to the second.
import datetime
import re
from typing import Any, Callable, Optional

UTC = datetime.timezone.utc

Clock = Callable[[], datetime.datetime]

_ISO = re.compile(r'(\d{4})-(\d{2})-(\d{2})(?:T(\d{2}):(\d{2})(?::(\d{2})(?:\.(\d+))?)?(Z|[+-]\d{2}:?\d{2})?)?',
                  re.IGNORECASE | re.ASCII)


def utc_now() -> datetime.datetime:
    return datetime.datetime.now(UTC)


# None if the instant is before year 1 or after year 9999 in UTC, which datetime can't hold
def _to_utc(instant: datetime.datetime) -> Optional[datetime.datetime]:
    try:
        return instant.astimezone(UTC)
    except OverflowError:
        return None


# a date-time in UTC: a native datetime is its instant (a naive one is UTC, never local time), a date is midnight UTC,
# and a string must be ISO-8601 (a date alone is midnight UTC, no offset is UTC). anything else, a number included, is
# None
def parse_instant(value: Any) -> Optional[datetime.datetime]:
    if isinstance(value, datetime.datetime):
        return value.replace(tzinfo=UTC) if value.tzinfo is None else _to_utc(value)
    if isinstance(value, datetime.date):
        return datetime.datetime(value.year, value.month, value.day, tzinfo=UTC)
    if not isinstance(value, str):
        return None
    match = _ISO.fullmatch(value.strip())
    if not match:
        return None
    year, month, day, hour, minute, second, fraction, offset = match.groups()
    try:
        micros = int((fraction or '0')[:6].ljust(6, '0'))
        tz = UTC
        if offset and offset.upper() != 'Z':
            digits = offset[1:].replace(':', '')
            if int(digits[2:]) > 59:
                return None
            delta = datetime.timedelta(hours=int(digits[:2]), minutes=int(digits[2:]))
            tz = datetime.timezone(delta if offset[0] == '+' else -delta)
        instant = datetime.datetime(int(year), int(month), int(day), int(hour or 0), int(minute or 0),
                                    int(second or 0), micros, tzinfo=tz)
    except ValueError:  # e.g. month 13
        return None
    return _to_utc(instant)


def to_second(instant: datetime.datetime) -> datetime.datetime:
    return instant.replace(microsecond=0)


# YYYY-MM-DDTHH:MM:SSZ: UTC, any fraction of a second dropped (truncated, not rounded)
def format_date_time(instant: datetime.datetime) -> str:
    # not strftime, whose %Y has fewer than 4 digits for an early year on some platforms
    return instant.astimezone(UTC).replace(tzinfo=None).isoformat(timespec='seconds') + 'Z'
