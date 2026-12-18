import datetime
import subprocess
from itertools import chain

from plain.utils import timezone

from .jobs import Job
from .registry import jobs_registry, register_job

__all__ = ["Schedule", "ScheduledCommand"]

_MONTH_NAMES = {
    "JAN": 1,
    "FEB": 2,
    "MAR": 3,
    "APR": 4,
    "MAY": 5,
    "JUN": 6,
    "JUL": 7,
    "AUG": 8,
    "SEP": 9,
    "OCT": 10,
    "NOV": 11,
    "DEC": 12,
}
_DAY_NAMES = {
    "SUN": 0,
    "MON": 1,
    "TUE": 2,
    "WED": 3,
    "THU": 4,
    "FRI": 5,
    "SAT": 6,
}


class _ScheduleComponent:
    def __init__(self, values: list[int], raw: str | int = "") -> None:
        self.values = sorted(values)
        self._raw = raw

    def __str__(self) -> str:
        if self._raw:
            return str(self._raw)
        return ",".join(str(v) for v in self.values)

    def __eq__(self, other: object) -> bool:
        return isinstance(other, _ScheduleComponent) and self.values == other.values

    @property
    def is_wildcard(self) -> bool:
        """Whether this field contains a ``*``.

        Cron's day-of-month/day-of-week OR rule treats a field as restricted
        only when it has no ``*``, so a stepped wildcard like ``*/2`` counts as
        unrestricted here too.
        """
        return "*" in str(self._raw)

    @classmethod
    def parse(
        cls,
        value: int | str,
        min_allowed: int,
        max_allowed: int,
        str_conversions: dict[str, int] | None = None,
    ) -> _ScheduleComponent:
        if str_conversions is None:
            str_conversions = {}

        def _check_bounds(number: int) -> int:
            if number < min_allowed or number > max_allowed:
                raise ValueError(
                    f"Schedule component should be between {min_allowed} and {max_allowed}, not {number}"
                )
            return number

        if isinstance(value, int):
            return cls([_check_bounds(value)], raw=value)

        if not isinstance(value, str):
            raise TypeError("Schedule component should be an int or str")

        # First split any subcomponents and re-parse them
        if "," in value:
            return cls(
                list(
                    chain.from_iterable(
                        cls.parse(
                            sub_value, min_allowed, max_allowed, str_conversions
                        ).values
                        for sub_value in value.split(",")
                    )
                ),
                raw=value,
            )

        if value == "*":
            return cls(list(range(min_allowed, max_allowed + 1)), raw=value)

        def _convert(value: str) -> int:
            result = str_conversions.get(value.upper(), value)
            return _check_bounds(int(result))

        if "/" in value:
            # A step counts from the start of its range, not from zero:
            # `*/3` in months is 1,4,7,10 and `5-59/15` in minutes is 5,20,35,50.
            # A single start value (`5/15`) runs to the end of the field.
            base, step_str = value.split("/")
            step = int(step_str)
            if step < 1:
                raise ValueError("Schedule step should be 1 or greater")
            if base != "*" and "-" not in base:
                base = f"{base}-{max_allowed}"
            values = cls.parse(base, min_allowed, max_allowed, str_conversions)
            return cls(values.values[::step], raw=value)

        if "-" in value:
            start_str, end_str = value.split("-")
            start, end = _convert(start_str), _convert(end_str)
            if start > end:
                raise ValueError(f"Schedule range start is after its end: {value}")
            return cls(list(range(start, end + 1)), raw=value)

        return cls([_convert(value)], raw=value)


class Schedule:
    def __init__(
        self,
        *,
        minute: int | str = "*",
        hour: int | str = "*",
        day_of_month: int | str = "*",
        month: int | str = "*",
        day_of_week: int | str = "*",
        combine_days_with_or: bool = False,
        raw: str = "",
    ) -> None:
        self.minute = _ScheduleComponent.parse(minute, min_allowed=0, max_allowed=59)
        self.hour = _ScheduleComponent.parse(hour, min_allowed=0, max_allowed=23)
        self.day_of_month = _ScheduleComponent.parse(
            day_of_month, min_allowed=1, max_allowed=31
        )
        self.month = _ScheduleComponent.parse(
            month,
            min_allowed=1,
            max_allowed=12,
            str_conversions=_MONTH_NAMES,
        )
        # Cron numbers weekdays Sunday=0..Saturday=6 and also accepts 7 as an
        # alias for Sunday. Parse over 0..7, then fold 7 into 0 so the values
        # line up with the cron weekday computed in next().
        parsed_days = _ScheduleComponent.parse(
            day_of_week,
            min_allowed=0,
            max_allowed=7,
            str_conversions=_DAY_NAMES,
        )
        self.day_of_week = _ScheduleComponent(
            sorted({0 if value == 7 else value for value in parsed_days.values}),
            raw=day_of_week,
        )

        # Standard cron runs a job when *either* the day-of-month or the
        # day-of-week matches, but only when both fields are restricted. That
        # quirk is faithful to cron strings; the keyword API keeps the more
        # obvious AND semantics unless you opt in here.
        self.combine_days_with_or = combine_days_with_or

        self._raw = raw

    def __str__(self) -> str:
        if self._raw:
            return self._raw
        return f"{self.minute} {self.hour} {self.day_of_month} {self.month} {self.day_of_week}"

    def __repr__(self) -> str:
        return f"<Schedule {self}>"

    @classmethod
    def from_cron(cls, cron: str) -> Schedule:
        raw = cron

        if cron == "@yearly" or cron == "@annually":
            cron = "0 0 1 1 *"
        elif cron == "@monthly":
            cron = "0 0 1 * *"
        elif cron == "@weekly":
            cron = "0 0 * * 0"
        elif cron == "@daily" or cron == "@midnight":
            cron = "0 0 * * *"
        elif cron == "@hourly":
            cron = "0 * * * *"

        fields = cron.split()
        if len(fields) != 5:
            raise ValueError(
                f"Cron schedule should have 5 fields, not {len(fields)}: {raw!r}"
            )
        minute, hour, day_of_month, month, day_of_week = fields

        return cls(
            minute=minute,
            hour=hour,
            day_of_month=day_of_month,
            month=month,
            day_of_week=day_of_week,
            combine_days_with_or=True,
            raw=raw,
        )

    def next(self, now: datetime.datetime | None = None) -> datetime.datetime:
        """
        Find the next datetime that matches the schedule after the given datetime.
        """
        dt = now or timezone.localtime()  # Use the defined plain timezone by default

        # We only care about minutes, so immediately jump to the next minute
        dt += datetime.timedelta(minutes=1)
        dt = dt.replace(second=0, microsecond=0)

        def _go_to_next_day(v: datetime.datetime) -> datetime.datetime:
            v = v + datetime.timedelta(days=1)
            return v.replace(
                hour=self.hour.values[0],
                minute=self.minute.values[0],
            )

        # The longest gap between valid days is Feb 29, which can be 8 years
        # apart (2096 to 2104). A cron schedule with no match in that window
        # never matches (like Feb 31).
        max_future = dt + datetime.timedelta(days=8 * 366)

        # Only combine the two day fields with OR when both are restricted.
        # This doesn't depend on the candidate day, so decide it once up front.
        use_or_for_days = (
            self.combine_days_with_or
            and not self.day_of_month.is_wildcard
            and not self.day_of_week.is_wildcard
        )

        while True:
            # Cron numbers weekdays Sunday=0..Saturday=6; Python's weekday() is
            # Monday=0..Sunday=6, so shift it before comparing.
            cron_weekday = (dt.weekday() + 1) % 7
            day_of_month_matches = dt.day in self.day_of_month.values
            day_of_week_matches = cron_weekday in self.day_of_week.values

            if use_or_for_days:
                day_matches = day_of_month_matches or day_of_week_matches
            else:
                day_matches = day_of_month_matches and day_of_week_matches

            is_valid_day = dt.month in self.month.values and day_matches
            if is_valid_day:
                # We're on a valid day, now find the next valid hour and minute
                for hour in self.hour.values:
                    if hour < dt.hour:
                        continue
                    for minute in self.minute.values:
                        if hour == dt.hour and minute < dt.minute:
                            continue
                        candidate_datetime = dt.replace(hour=hour, minute=minute)
                        if candidate_datetime >= dt:
                            return candidate_datetime
                # If no valid time is found today, reset to the first valid minute and hour of the next day
                dt = _go_to_next_day(dt)
            else:
                # Increment the day until a valid month/day/weekday combination is found
                dt = _go_to_next_day(dt)

            if dt > max_future:
                raise ValueError("No valid schedule match found in the next 8 years")


@register_job
class ScheduledCommand(Job):
    """Run a shell command on a schedule."""

    def __init__(self, command: str) -> None:
        self.command = command

    def __repr__(self) -> str:
        return f"<ScheduledCommand: {self.command}>"

    def run(self) -> None:
        subprocess.run(self.command, shell=True, check=True)

    def default_concurrency_key(self) -> str:
        # The ScheduledCommand can be used for different commands,
        # so we need the concurrency_key to separate them for uniqueness
        return self.command


def load_schedule(
    schedules: list[tuple[str | Job, str | Schedule]],
) -> list[tuple[Job, Schedule]]:
    jobs_schedule: list[tuple[Job, Schedule]] = []

    for job, schedule in schedules:
        if isinstance(job, str):
            if job.startswith("cmd:"):
                job = ScheduledCommand(job[4:])
            else:
                job = jobs_registry.load_job(job, {"args": [], "kwargs": {}})

        if isinstance(schedule, str):
            schedule = Schedule.from_cron(schedule)

        jobs_schedule.append((job, schedule))

    return jobs_schedule
