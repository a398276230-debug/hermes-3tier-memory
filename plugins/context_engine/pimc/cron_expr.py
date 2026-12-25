"""Numeric, five-field wall-clock cron. No host cron jobs or fixed UTC offset."""
import re
from datetime import datetime, timedelta


_LIMITS = ((0, 59), (0, 23), (1, 31), (1, 12), (0, 7))
_PART = re.compile(r'(\*|[0-9]+)(?:-([0-9]+))?(?:/([0-9]+))?')


def local_timestamp(wall):
    try:
        return wall.timestamp()
    except (OSError, OverflowError):
        # Windows CRT cannot round-trip a local midnight near Unix epoch.
        anchor = 3 * 86400
        if abs((wall - datetime(1970, 1, 1)).days) > 3:
            raise
        return anchor + (wall - datetime.fromtimestamp(anchor)).total_seconds()


def _field(text, low, high):
    values = set()
    for part in text.split(','):
        match = _PART.fullmatch(part)
        if not match:
            raise ValueError('invalid cron field')
        first, last, stride = match.groups()
        if first == '*' and last:
            raise ValueError('invalid cron range')
        start = low if first == '*' else int(first)
        end = int(last) if last else high if stride or first == '*' else start
        step = int(stride or 1)
        if not low <= start <= end <= high or step < 1:
            raise ValueError('cron field out of range')
        values.update(range(start, end + 1, step))
    return values


class LocalCronExpr:
    """Use the OS local timezone *at the candidate date*, including DST changes."""

    def __init__(self, expression):
        if not isinstance(expression, str):
            raise ValueError('expected cron string')
        fields = expression.split()
        self.expression = ' '.join(fields)
        self.enabled = self.expression.lower() not in ('', 'off')
        if not self.enabled:
            self.expression = ''
            return
        if len(fields) != 5:
            raise ValueError('expected five cron fields')
        minute, hour, self.dom, self.month, dow = (
            _field(field, *limits) for field, limits in zip(fields, _LIMITS))
        self.minutes = sorted(minute)
        self.hours = sorted(hour)
        self.dow = {day % 7 for day in dow}
        self.either_day = not fields[2].startswith('*') and not fields[4].startswith('*')

    def _day(self, day):
        dom = day.day in self.dom
        dow = day.isoweekday() % 7 in self.dow
        return day.month in self.month and ((dom or dow) if self.either_day else (dom and dow))

    def next_due_after(self, after_ts: float, consumed=None) -> float | None:
        """Strict successor within 366 days. Never replay a consumed fall-back minute."""
        if not self.enabled:
            return None
        # A first tick at epoch seeds the preceding second (-1).
        after = (datetime.fromtimestamp(0) + timedelta(seconds=after_ts)
                 if -60 <= after_ts < 0 else datetime.fromtimestamp(after_ts))
        exclude = (datetime.fromtimestamp(consumed).replace(second=0, microsecond=0)
                   if consumed is not None else None)
        limit = after_ts + 366 * 86400
        day = after.date()
        last = datetime.fromtimestamp(limit).date()
        while day <= last:
            if self._day(day):
                # Walk real minutes on transition days: local times can skip, repeat,
                # or even move by half an hour. Ordinary days can jump to a slot.
                midnight = datetime(day.year, day.month, day.day)
                start = local_timestamp(midnight)
                end = local_timestamp(midnight + timedelta(days=1))
                if end - start != 86400:
                    cursor = max(start, (after_ts // 60 + 1) * 60)
                    while cursor < end and cursor <= limit:
                        local = datetime.fromtimestamp(cursor)
                        if (local.hour in self.hours and local.minute in self.minutes
                                and local != exclude and local.date() == day):
                            return cursor
                        cursor += 60
                else:
                    for hour in self.hours:
                        if day == after.date() and hour < after.hour:
                            continue
                        for minute in self.minutes:
                            candidate = start + 3600 * hour + 60 * minute
                            if after_ts < candidate <= limit:
                                if exclude is None or datetime.fromtimestamp(candidate) != exclude:
                                    return candidate
            day += timedelta(days=1)
        return None
