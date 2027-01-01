"""Scheduled runs (spec §6): one cron job, read from settings."""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker
from tzlocal import get_localzone

from .runner import Runner, RunInProgress
from .settle import EVERY, Follower
from .state import TrackedTag, get_setting

log = logging.getLogger(__name__)
# It reports every job it starts, which is one every few seconds.
logging.getLogger("apscheduler.executors.default").setLevel(logging.WARNING)
JOB_ID = "scheduled-run"
DAYS = ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"]


def zone(name: str | None):
    """The schedule's timezone; None = the container's TZ."""
    if not name:
        return get_localzone()
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError) as e:
        raise ValueError(f"unknown timezone: {name}") from e


def _weekdays(field: str) -> str:
    """Cron numbers weekdays from Sunday=0 (7 also Sunday), APScheduler from
    Monday=0, so "1-5" passed through would run Tuesday-Saturday. Spell the
    days out by name instead."""
    if field == "*" or not any(c.isdigit() for c in field):
        return field
    names = [d[:3].lower() for d in DAYS]
    out: list[str] = []
    for part in field.split(","):
        span, _, step = part.partition("/")
        lo, dash, hi = span.partition("-")
        if span == "*":
            lo, hi = "0", "6"
        elif not dash:
            hi = "6" if step else lo
        if not (lo.isdigit() and hi.isdigit() and (step.isdigit() or not step)):
            raise ValueError(f"day-of-week {part!r} not understood")
        a, b, n = int(lo), int(hi), int(step or 1)
        if not (0 <= a <= b <= 7 and n >= 1):
            raise ValueError(f"day-of-week {part!r} out of range (0-7, Sunday is 0 or 7)")
        out += [names[d % 7] for d in range(a, b + 1, n)]
    return ",".join(dict.fromkeys(out))


def trigger(expr: str, tz=None) -> CronTrigger:
    """Parse a 5-field crontab; raises ValueError with a readable message."""
    f = expr.split()
    if len(f) != 5:
        raise ValueError("expected 5 fields: minute hour day-of-month month day-of-week")
    try:
        return CronTrigger.from_crontab(" ".join([*f[:4], _weekdays(f[4])]), timezone=tz or get_localzone())
    except ValueError as e:
        raise ValueError(f"invalid cron expression: {e}") from e


def next_times(expr: str, n: int = 3, tz=None) -> list[datetime]:
    t = trigger(expr, tz)
    out: list[datetime] = []
    prev = None
    now = datetime.now(t.timezone)
    for _ in range(n):
        nxt = t.get_next_fire_time(prev, now)
        if nxt is None:
            break
        out.append(nxt)
        prev = nxt
        now = nxt + timedelta(seconds=1)  # else the same time comes back
    return out


def describe(expr: str) -> str:
    """Plain language for the common shapes; anything else is 'Custom schedule'."""
    f = expr.split()
    if len(f) != 5:
        return "Invalid schedule"
    mi, hr, dom, mon, dow = f

    def at(h: str, m: str) -> str:
        h_i, m_i = int(h), int(m)
        suffix = "AM" if h_i < 12 else "PM"
        h12 = h_i % 12 or 12
        return f"{h12} {suffix}" if m_i == 0 else f"{h12}:{m_i:02d} {suffix}"

    if mi.isdigit() and hr.isdigit() and dom == "*" and mon == "*":
        when = at(hr, mi)
        if dow == "*":
            return f"Every day at {when}"
        if dow == "1-5":
            return f"Weekdays at {when}"
        if dow in ("0,6", "6,0"):
            return f"Weekends at {when}"
        if dow.isdigit() and int(dow) <= 7:
            return f"Every {DAYS[int(dow) % 7]} at {when}"
    if mi.isdigit() and hr.startswith("*/") and dom == mon == dow == "*":
        return f"Every {hr[2:]} hours, at minute {int(mi)}"
    if mi.isdigit() and hr == "*" and dom == mon == dow == "*":
        return f"Every hour, at minute {int(mi)}"
    if mi.startswith("*/") and hr == dom == mon == dow == "*":
        return f"Every {mi[2:]} minutes"
    return "Custom schedule"


class Scheduler:
    def __init__(self, runner: Runner, sessions: sessionmaker[Session], follower: Follower | None = None,
                 snapshot: Callable[[], object] | None = None):
        self.follower = follower
        self.snapshot = snapshot
        self.runner = runner
        self.sessions = sessions
        self.sched = BackgroundScheduler(timezone=get_localzone())

    def start(self) -> None:
        with self.sessions() as s:
            expr, tz = get_setting(s, "schedule_cron"), get_setting(s, "timezone")
        try:
            self.reschedule(expr, tz)
        except ValueError as e:
            log.error("schedule %r not usable, scheduled runs are off: %s", expr, e)
        if self.follower:
            self.sched.add_job(self.follower.fire, "interval", seconds=EVERY, id="follow-up", coalesce=True, max_instances=1)
        if self.snapshot:
            # Hourly, as it does nothing once the day has its snapshot: a box that is off at night gets one too.
            self.sched.add_job(self.snapshot, "interval", hours=1, id="snapshot", coalesce=True, max_instances=1,
                               next_run_time=datetime.now(UTC) + timedelta(minutes=1))
        self.sched.start()

    def reschedule(self, expr: str, tz: str | None = None) -> None:
        # coalesce + max_instances=1: a missed or slow run never stacks up.
        self.sched.add_job(self.fire, trigger(expr, zone(tz)), id=JOB_ID, replace_existing=True,
                           coalesce=True, max_instances=1, misfire_grace_time=3600)

    def scheduled_tag_ids(self) -> list[int]:
        with self.sessions() as s:
            return list(s.scalars(select(TrackedTag.id).where(
                TrackedTag.scheduled, TrackedTag.enabled, TrackedTag.status == "active")))

    def fire(self) -> int | None:
        # Only tags the user marked Nightly; with none, nothing runs on its own.
        ids = self.scheduled_tag_ids()
        if not ids:
            log.info("scheduled run skipped: no tags are set to run nightly")
            return None
        try:
            return self.runner.run_now(trigger="schedule", tag_ids=ids)
        except RunInProgress:
            log.info("scheduled run skipped: a run is already in progress")
            return None

    def next_run(self) -> datetime | None:
        if not self.scheduled_tag_ids():
            return None
        job = self.sched.get_job(JOB_ID)
        return getattr(job, "next_run_time", None) if job else None

    def shutdown(self) -> None:
        if self.sched.running:
            self.sched.shutdown(wait=False)
