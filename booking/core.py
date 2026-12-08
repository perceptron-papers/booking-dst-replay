"""The booking core for booking-dst-replay.

Written fresh for this test. The subject is time, so the core has
exactly two jobs:

1. Turn a customer's local wall-clock time ("2026-11-01 01:30 in
   America/New_York") into one unambiguous instant, or refuse.
   The rules are stated here and in the README; there is no silent
   fallback:

   - A local time that does not exist (spring forward) is REJECTED
     with NonexistentLocalTime. It is never shifted forward or
     backward into a different time the customer did not ask for.
   - A local time that occurs twice (fall back) is REJECTED with
     AmbiguousLocalTime unless the caller names the occurrence
     ("first" or "second"). Both occurrences are bookable, as two
     distinct instants one hour apart.
   - Durations are elapsed minutes. A 120-minute booking that
     starts before the fall-back transition ends after it, and its
     end wall-clock reading is whatever the clock says then.

2. Write the booking with a single INSERT. There is deliberately
   no availability check anywhere in this file: no SELECT asks
   "is this slot free?" before the INSERT. Overlap prevention is
   the database's job, enforced by the bookings_no_overlap
   exclusion constraint in schema.sql. If the slot is taken, the
   INSERT itself fails and the core translates that one error
   into SlotTaken.

Every booking stores three things about its start: the resolved
instant (starts_at, a timestamptz), the wall time exactly as the
customer entered it (local_label), and which occurrence of that
wall time it is (fold, 0 or 1). Display never has to guess.

One concurrency cost, measured by the race test in this repo and
worth stating plainly: when several inserts hit the exclusion
constraint at the same moment, PostgreSQL sometimes resolves the
pile-up by deadlocking some of the attempts (SQLSTATE 40P01)
instead of returning a clean exclusion violation. The fix is the
standard one for 40P01: retry the identical write. A retry cannot
double-book, because the constraint still decides; it either
lands (the slot really was free) or comes back as the exclusion
violation it should have been the first time. Two details make
the retry actually work, both learned by running the race in
this repo until it failed: the backoff is full jitter (each
attempt waits a uniform random time inside a doubling window),
because a herd of deadlocked attempts following the same fixed
backoff ladder retries in lockstep and deadlocks again; and the
store's sessions set deadlock_timeout to 50 ms, because booking
writes are single short statements, so a one-second deadlock
detection wait (the server default) would dominate the cost of
every pile-up. Writes here retry a deadlock at most
MAX_WRITE_ATTEMPTS times, and the store counts how many retries
it used, so the cost is observable rather than hidden.
"""

from __future__ import annotations

import random
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import psycopg

MAX_WRITE_ATTEMPTS = 8


class BookingError(Exception):
    """Base class for every refusal this core makes on purpose."""


class NonexistentLocalTime(BookingError):
    """The wall time never happens in this zone (spring-forward gap)."""


class AmbiguousLocalTime(BookingError):
    """The wall time happens twice and no occurrence was named."""


class SlotTaken(BookingError):
    """The database rejected the write: the slot overlaps a
    confirmed booking for the same resource."""


class BookingNotFound(BookingError):
    """No confirmed booking with that id."""


def local_occurrences(zone_name: str, naive: datetime) -> list[datetime]:
    """Every distinct UTC instant a naive local time maps to in a
    zone, in chronological order: 0 for a spring-forward gap time,
    1 for an ordinary time, 2 for a fall-back repeated time.

    Uses the PEP 495 round-trip: attach the zone with each fold,
    convert to UTC and back, and keep the candidates whose wall
    clock still reads the requested time.
    """
    if naive.tzinfo is not None:
        raise ValueError("expected a naive local datetime")
    tz = ZoneInfo(zone_name)
    instants: list[datetime] = []
    for fold in (0, 1):
        candidate = naive.replace(tzinfo=tz, fold=fold)
        instant = candidate.astimezone(timezone.utc)
        round_tripped = instant.astimezone(tz).replace(tzinfo=None)
        if round_tripped == naive and instant not in instants:
            instants.append(instant)
    return instants


@dataclass(frozen=True)
class ResolvedTime:
    instant: datetime      # the one true instant, in UTC
    fold: int              # 0 = first/only occurrence, 1 = second
    utc_offset: timedelta  # the zone's offset at that instant


def resolve_local(zone_name: str, naive: datetime,
                  occurrence: str | None = None) -> ResolvedTime:
    """Resolve a local wall time to an instant, applying the rules
    in the module docstring. `occurrence` is "first" or "second"
    and is required exactly when the time is ambiguous."""
    instants = local_occurrences(zone_name, naive)
    tz = ZoneInfo(zone_name)
    if not instants:
        raise NonexistentLocalTime(
            f"{naive:%Y-%m-%d %H:%M} does not exist in {zone_name} "
            "(it falls in the spring-forward gap); rejected, not shifted")
    if len(instants) == 2:
        if occurrence is None:
            raise AmbiguousLocalTime(
                f"{naive:%Y-%m-%d %H:%M} occurs twice in {zone_name} "
                "(fall-back); name the occurrence: 'first' or 'second'")
        if occurrence not in ("first", "second"):
            raise ValueError("occurrence must be 'first' or 'second'")
        fold = 0 if occurrence == "first" else 1
        instant = instants[fold]
    else:
        fold = 0
        instant = instants[0]
    offset = instant.astimezone(tz).utcoffset()
    assert offset is not None
    return ResolvedTime(instant=instant, fold=fold, utc_offset=offset)


class BookingStore:
    """Bookings against one PostgreSQL database. Each operation is
    a single statement on its own connection; the exclusion
    constraint in the schema is the only overlap enforcement."""

    def __init__(self, conninfo: str):
        self.conninfo = conninfo
        # Observable deadlock cost: how many writes had to be
        # retried after a 40P01. Guarded for concurrent callers.
        self.deadlock_retries = 0
        self._deadlock_lock = threading.Lock()

    def _connect(self) -> psycopg.Connection:
        conn = psycopg.connect(self.conninfo, autocommit=True)
        # Booking writes are single short statements. Detecting a
        # deadlock in 50 ms instead of the default 1 s keeps the
        # retry loop in _write cheap when a race pile-up happens.
        conn.execute("SET deadlock_timeout = '50ms'")
        return conn

    def _write(self, fn):
        """Run one write statement, retrying the identical write
        after a deadlock (40P01) up to MAX_WRITE_ATTEMPTS times,
        with full-jitter backoff between attempts (a uniform
        random wait inside a doubling window) so simultaneous
        losers decorrelate instead of retrying in lockstep and
        deadlocking again. Only deadlocks are retried; an
        exclusion violation means the constraint has decided,
        and it propagates at once."""
        for attempt in range(MAX_WRITE_ATTEMPTS):
            try:
                return fn()
            except psycopg.errors.DeadlockDetected:
                if attempt == MAX_WRITE_ATTEMPTS - 1:
                    raise
                with self._deadlock_lock:
                    self.deadlock_retries += 1
                time.sleep(random.uniform(0, 0.05 * (2 ** attempt)))

    def book(self, resource_id: int, customer: str, zone: str,
             naive_local: datetime, duration_min: int,
             occurrence: str | None = None) -> int:
        """Book `duration_min` elapsed minutes starting at a local
        wall time. Returns the booking id. Raises
        NonexistentLocalTime, AmbiguousLocalTime, or SlotTaken."""
        resolved = resolve_local(zone, naive_local, occurrence)
        label = f"{naive_local:%Y-%m-%d %H:%M}"

        def insert():
            with self._connect() as conn:
                return conn.execute(
                    "INSERT INTO bookings "
                    "(resource_id, customer, starts_at, duration_min, "
                    " local_label, fold) "
                    "VALUES (%s, %s, %s, %s, %s, %s) RETURNING id",
                    (resource_id, customer, resolved.instant,
                     duration_min, label, resolved.fold),
                ).fetchone()

        try:
            row = self._write(insert)
        except psycopg.errors.ExclusionViolation as exc:
            raise SlotTaken(
                f"resource {resource_id} is already booked over "
                f"{label} in {zone} (constraint "
                f"{exc.diag.constraint_name})") from exc
        assert row is not None
        return int(row[0])

    def cancel(self, booking_id: int) -> None:
        """Cancel a confirmed booking. The exclusion constraint
        covers confirmed rows only, so cancelling frees the slot
        for a new booking at the same instant."""
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE bookings SET status = 'cancelled' "
                "WHERE id = %s AND status = 'confirmed'",
                (booking_id,))
        if cur.rowcount != 1:
            raise BookingNotFound(
                f"no confirmed booking with id {booking_id}")

    def reschedule(self, booking_id: int, zone: str,
                   naive_local: datetime,
                   occurrence: str | None = None) -> None:
        """Move a booking to a new local wall time. The booking
        keeps its identity and duration; the stored instant is
        re-resolved from the new wall time in the resource's zone,
        so the customer's intended local time is what survives a
        transition, not the old UTC offset. One UPDATE: if the new
        slot is taken, the statement fails and the original booking
        is untouched."""
        resolved = resolve_local(zone, naive_local, occurrence)
        label = f"{naive_local:%Y-%m-%d %H:%M}"

        def update():
            with self._connect() as conn:
                return conn.execute(
                    "UPDATE bookings SET starts_at = %s, "
                    "local_label = %s, fold = %s "
                    "WHERE id = %s AND status = 'confirmed'",
                    (resolved.instant, label, resolved.fold,
                     booking_id)).rowcount

        try:
            rowcount = self._write(update)
        except psycopg.errors.ExclusionViolation as exc:
            raise SlotTaken(
                f"cannot reschedule booking {booking_id} to "
                f"{label} in {zone}: slot taken (constraint "
                f"{exc.diag.constraint_name})") from exc
        if rowcount != 1:
            raise BookingNotFound(
                f"no confirmed booking with id {booking_id}")

    def get(self, booking_id: int) -> dict:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT id, resource_id, customer, starts_at, "
                "duration_min, local_label, fold, status "
                "FROM bookings WHERE id = %s",
                (booking_id,)).fetchone()
        if row is None:
            raise BookingNotFound(f"no booking with id {booking_id}")
        keys = ("id", "resource_id", "customer", "starts_at",
                "duration_min", "local_label", "fold", "status")
        return dict(zip(keys, row))
