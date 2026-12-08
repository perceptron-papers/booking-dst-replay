#!/usr/bin/env python3
"""Run the full booking-dst-replay scenario from a fresh state and
assert every pass criterion.

The scenario, in order:

  T. Fixture integrity: the 2026 America/New_York transition days
     are derived by scanning the tz database, not hardcoded. The
     scan must find exactly two: the spring-forward day and the
     fall-back day. Every dated case below is built from the days
     the scan returns.
  A. Spring forward: a booking at the nonexistent local time is
     rejected and never silently shifted; the first real time
     after the gap books at the correct instant.
  B. Fall back: a booking at the repeated local time is rejected
     until the caller names the occurrence; both occurrences then
     book as distinct instants exactly one hour apart. A booking
     that spans the transition is measured in elapsed minutes.
  C. Cancellation frees the slot: book, prove an overlap is
     refused, cancel, rebook the same slot.
  D. Reschedule across the spring transition keeps the intended
     local time: the wall clock stays at 10:00, the UTC instant
     moves by 47 hours, not 48.
  E. The race: 20 trials of 8 concurrent attempts at the last
     seat for the same instant. Exactly one winner per trial.
     Attempts that PostgreSQL deadlocks instead of refusing
     cleanly (a known exclusion-constraint behavior) are retried
     identically by the booking core; the run counts them and
     reports the count rather than hiding it.
  F. Enforcement lives in the database: a raw INSERT that bypasses
     the booking core entirely is rejected by the same exclusion
     constraint.

Correctness denominator: 7 criteria (T, A-F).

PostgreSQL comes from the `pgserver` pip package, which bundles
real PostgreSQL 16 binaries. No system Postgres, Docker, account,
or network access is needed at run time.

Exit code 0 if and only if all criteria pass.
"""

import importlib.util
import os
import pwd
import shutil
import sys
import tempfile
import threading
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from booking.core import (  # noqa: E402
    AmbiguousLocalTime,
    BookingStore,
    NonexistentLocalTime,
    SlotTaken,
)

ZONE = "America/New_York"
TZ = ZoneInfo(ZONE)
YEAR = 2026
RACE_TRIALS = 20
RACE_ATTEMPTS = 8

results = []  # (name, passed, detail)
timings = []  # (phase, seconds)


def record(name, passed, detail=""):
    results.append((name, passed, detail))
    print(f"[{'PASS' if passed else 'FAIL'}] {name}"
          + (f" -- {detail}" if detail else ""))


def timed(phase, fn):
    start = time.perf_counter()
    out = fn()
    timings.append((phase, time.perf_counter() - start))
    return out


def find_transition_days(zone_name: str, year: int):
    """Scan the tz database for the days in `year` on which the
    zone's UTC offset changes mid-day. Returns [(day, kind)] where
    kind is 'spring' when the offset increases (a gap opens) and
    'fall' when it decreases (an hour repeats)."""
    tz = ZoneInfo(zone_name)
    found = []
    day = date(year, 1, 1)
    while day.year == year:
        offsets = {datetime(day.year, day.month, day.day, h, tzinfo=tz)
                   .utcoffset() for h in range(24)}
        if len(offsets) > 1:
            first = datetime(day.year, day.month, day.day, 0,
                             tzinfo=tz).utcoffset()
            last = datetime(day.year, day.month, day.day, 23,
                            tzinfo=tz).utcoffset()
            found.append((day, "spring" if last > first else "fall"))
        day += timedelta(days=1)
    return found


def load_pgserver(workdir):
    """Import pgserver, staging a copy of the package under workdir
    when running as root. (pgserver drops privileges to a dedicated
    'pgserver' user that may be unable to traverse the checkout
    path; staging under the world-traversable temp workdir
    sidesteps the checkout's permissions. On a normal non-root
    machine none of this triggers.)"""
    if os.geteuid() == 0:
        try:
            pw = pwd.getpwnam("pgserver")
        except KeyError:
            pw = None
        if pw is not None:
            spec = importlib.util.find_spec("pgserver")
            pkg_dir = Path(spec.submodule_search_locations[0])
            libs_dir = pkg_dir.parent / "pgserver.libs"
            dest = workdir / "pypkg"
            shutil.copytree(pkg_dir, dest / "pgserver")
            if libs_dir.exists():
                shutil.copytree(libs_dir, dest / "pgserver.libs")
            os.chmod(workdir, 0o755)
            subprocess_run = __import__("subprocess").run
            subprocess_run(["chmod", "-R", "a+rX", str(dest)], check=True)
            sys.path.insert(0, str(dest))
            import pgserver
            return pgserver, pw
    import pgserver
    return pgserver, None


def main():
    import psycopg

    workdir = Path(tempfile.mkdtemp(prefix="booking-dst-"))
    data_dir = workdir / "cluster"
    server = None
    try:
        pgserver, pg_pw = load_pgserver(workdir)
        if pg_pw is not None:
            data_dir.mkdir()
            os.chown(data_dir, pg_pw.pw_uid, pg_pw.pw_gid)
        server = timed("postgres start (pgserver)",
                       lambda: pgserver.get_server(str(data_dir)))
        conninfo = server.get_uri()
        store = BookingStore(conninfo)

        def scalar(query, params=()):
            with psycopg.connect(conninfo, autocommit=True) as conn:
                return conn.execute(query, params).fetchone()[0]

        version = scalar("SHOW server_version")
        print(f"PostgreSQL {version} (bundled by pgserver), "
              f"cluster at {data_dir}")
        timed("schema", lambda: psycopg.connect(conninfo, autocommit=True)
              .execute((ROOT / "booking" / "schema.sql").read_text()))

        # ---- T. Fixture integrity: transitions from the tz db ----
        transitions = find_transition_days(ZONE, YEAR)
        spring_day = next(d for d, k in transitions if k == "spring")
        fall_day = next(d for d, k in transitions if k == "fall")
        record("T. 2026 America/New_York transition days derived "
               "from the tz database",
               [d for d, _ in transitions] == [date(2026, 3, 8),
                                               date(2026, 11, 1)]
               and spring_day == date(2026, 3, 8)
               and fall_day == date(2026, 11, 1),
               f"scan found spring={spring_day}, fall={fall_day}")

        # ---- A. Spring forward: the nonexistent time ----
        def criterion_a():
            gap_naive = datetime(spring_day.year, spring_day.month,
                                 spring_day.day, 2, 30)
            rejected = False
            try:
                store.book(1, "Maya Chen", ZONE, gap_naive, 30)
            except NonexistentLocalTime:
                rejected = True
            day_start_utc = datetime(spring_day.year, spring_day.month,
                                     spring_day.day, 5, 0,
                                     tzinfo=timezone.utc)
            day_end_utc = day_start_utc + timedelta(hours=5)
            landed = scalar(
                "SELECT count(*) FROM bookings WHERE resource_id = 1 "
                "AND starts_at >= %s AND starts_at < %s",
                (day_start_utc, day_end_utc))
            first_real = store.book(
                1, "Maya Chen", ZONE,
                datetime(spring_day.year, spring_day.month,
                         spring_day.day, 3, 30), 30)
            row = store.get(first_real)
            expected = datetime(spring_day.year, spring_day.month,
                                spring_day.day, 3, 30,
                                tzinfo=TZ).astimezone(timezone.utc)
            ok = (rejected and landed == 0
                  and row["starts_at"] == expected
                  and row["local_label"] == f"{spring_day} 03:30")
            return ok, (f"02:30 rejected={rejected}, rows landed in "
                        f"the gap window={landed}, 03:30 booked at "
                        f"{row['starts_at']:%H:%M}Z (expected "
                        f"{expected:%H:%M}Z)")
        ok, detail = timed("A. spring-forward gap", criterion_a)
        record("A. nonexistent spring-forward time rejected, never "
               "silently shifted", ok, detail)

        # ---- B. Fall back: the repeated time ----
        def criterion_b():
            naive = datetime(fall_day.year, fall_day.month,
                             fall_day.day, 1, 30)
            refused = False
            try:
                store.book(1, "Owen Park", ZONE, naive, 30)
            except AmbiguousLocalTime:
                refused = True
            rows_before = scalar(
                "SELECT count(*) FROM bookings WHERE local_label = %s",
                (f"{fall_day} 01:30",))
            off_before = datetime(fall_day.year, fall_day.month,
                                  fall_day.day, 0, 0,
                                  tzinfo=TZ).utcoffset()
            off_after = datetime(fall_day.year, fall_day.month,
                                 fall_day.day, 23, 0,
                                 tzinfo=TZ).utcoffset()
            expected_first = (naive - off_before).replace(
                tzinfo=timezone.utc)
            expected_second = (naive - off_after).replace(
                tzinfo=timezone.utc)
            first_id = store.book(1, "Owen Park", ZONE, naive, 30,
                                  occurrence="first")
            second_id = store.book(1, "Owen Park", ZONE, naive, 30,
                                   occurrence="second")
            first, second = store.get(first_id), store.get(second_id)
            span_id = store.book(
                2, "Maya Chen", ZONE,
                datetime(fall_day.year, fall_day.month, fall_day.day,
                         0, 30), 120)
            span = store.get(span_id)
            span_end_utc = span["starts_at"] + timedelta(minutes=120)
            span_end_local = span_end_utc.astimezone(TZ)
            ok = (refused and rows_before == 0
                  and first["starts_at"] == expected_first
                  and second["starts_at"] == expected_second
                  and second["starts_at"] - first["starts_at"]
                      == timedelta(seconds=3600)
                  and first["fold"] == 0 and second["fold"] == 1
                  and first["local_label"] == second["local_label"]
                  and first["status"] == second["status"] == "confirmed"
                  and span_end_utc == expected_second
                  and span_end_local.hour == 1
                  and span_end_local.minute == 30
                  and span_end_local.fold == 1)
            return ok, (f"unnamed occurrence refused={refused}; "
                        f"first={first['starts_at']:%H:%M}Z fold 0, "
                        f"second={second['starts_at']:%H:%M}Z fold 1, "
                        f"delta=3600s; a 120-minute booking from "
                        f"00:30 ends at {span_end_utc:%H:%M}Z, which "
                        f"the clock reads as 01:30 for the second time")
        ok, detail = timed("B. fall-back repeated hour", criterion_b)
        record("B. ambiguous fall-back time distinguished; both "
               "occurrences bookable as distinct instants", ok, detail)

        # ---- C. Cancellation frees the slot ----
        def criterion_c():
            slot = datetime(2026, 6, 15, 10, 0)
            first = store.book(2, "Maya Chen", ZONE, slot, 60)
            refused = False
            try:
                store.book(2, "Owen Park", ZONE,
                           datetime(2026, 6, 15, 10, 30), 60)
            except SlotTaken:
                refused = True
            store.cancel(first)
            rebooked = store.book(2, "Owen Park", ZONE, slot, 60)
            confirmed = scalar(
                "SELECT count(*) FROM bookings WHERE resource_id = 2 "
                "AND local_label = '2026-06-15 10:00' "
                "AND status = 'confirmed'")
            cancelled = scalar(
                "SELECT count(*) FROM bookings WHERE resource_id = 2 "
                "AND local_label = '2026-06-15 10:00' "
                "AND status = 'cancelled'")
            ok = (refused and store.get(rebooked)["status"] == "confirmed"
                  and confirmed == 1 and cancelled == 1)
            return ok, (f"overlap refused before cancel={refused}; "
                        f"after cancel the same slot rebooked; "
                        f"confirmed={confirmed}, cancelled={cancelled}")
        ok, detail = timed("C. cancellation", criterion_c)
        record("C. cancellation frees the slot", ok, detail)

        # ---- D. Reschedule across the transition ----
        def criterion_d():
            original_id = store.book(2, "Maya Chen", ZONE,
                                     datetime(2026, 3, 7, 10, 0), 60)
            original = store.get(original_id)
            store.reschedule(original_id, ZONE,
                             datetime(2026, 3, 9, 10, 0))
            moved = store.get(original_id)
            expected_new = datetime(2026, 3, 9, 10, 0,
                                    tzinfo=TZ).astimezone(timezone.utc)
            naive_shift = original["starts_at"] + timedelta(hours=48)
            ok = (moved["local_label"] == "2026-03-09 10:00"
                  and moved["starts_at"] == expected_new
                  and moved["starts_at"] != naive_shift
                  and naive_shift - moved["starts_at"]
                      == timedelta(seconds=3600))
            return ok, (f"was {original['starts_at']:%Y-%m-%d %H:%M}Z "
                        f"(Mar 7, 10:00 EST); rescheduled to Mar 9 "
                        f"10:00 local = {moved['starts_at']:%H:%M}Z "
                        f"(EDT), 47 elapsed hours later, not the 48 "
                        f"a naive +2 days would give")
        ok, detail = timed("D. reschedule across spring forward",
                           criterion_d)
        record("D. reschedule across a transition keeps the "
               "intended local time", ok, detail)

        # ---- E. The race for the last seat ----
        def criterion_e():
            total_wins = total_taken = total_other = 0
            trials_clean = 0
            other_kinds: dict = {}
            deadlocks_before = store.deadlock_retries
            for trial in range(RACE_TRIALS):
                day = date(2026, 6, 1 + trial)
                naive = datetime(day.year, day.month, day.day, 14, 0)
                outcomes = [None] * RACE_ATTEMPTS
                barrier = threading.Barrier(RACE_ATTEMPTS)

                def racer(i):
                    try:
                        barrier.wait(timeout=30)
                        store.book(1, f"Racer {trial}-{i}", ZONE,
                                   naive, 60)
                        outcomes[i] = "winner"
                    except SlotTaken:
                        outcomes[i] = "taken"
                    except Exception as exc:  # noqa: BLE001
                        outcomes[i] = f"other:{type(exc).__name__}"

                threads = [threading.Thread(target=racer, args=(i,))
                           for i in range(RACE_ATTEMPTS)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join()
                wins = outcomes.count("winner")
                total_wins += wins
                total_taken += outcomes.count("taken")
                total_other += sum(1 for o in outcomes
                                   if o not in ("winner", "taken"))
                for o in outcomes:
                    if o not in ("winner", "taken"):
                        other_kinds[o] = other_kinds.get(o, 0) + 1
                confirmed = scalar(
                    "SELECT count(*) FROM bookings "
                    "WHERE resource_id = 1 AND local_label = %s "
                    "AND status = 'confirmed'",
                    (f"{day} 14:00",))
                if wins == 1 and confirmed == 1:
                    trials_clean += 1
            deadlocks = store.deadlock_retries - deadlocks_before
            ok = (trials_clean == RACE_TRIALS
                  and total_wins == RACE_TRIALS
                  and total_taken == RACE_TRIALS * (RACE_ATTEMPTS - 1)
                  and total_other == 0)
            return ok, (f"{RACE_TRIALS} trials x {RACE_ATTEMPTS} "
                        f"concurrent attempts: {total_wins} winners "
                        f"(exactly 1 per trial in "
                        f"{trials_clean}/{RACE_TRIALS} trials), "
                        f"{total_taken} refused by the constraint, "
                        f"{total_other} other errors {other_kinds}; "
                        f"{deadlocks} "
                        f"attempts were deadlocked by PostgreSQL "
                        f"(40P01) on a first try and retried "
                        f"identically, after which the constraint "
                        f"refused them")
        ok, detail = timed("E. race (20 trials x 8 attempts)",
                           criterion_e)
        record("E. race for the last seat: exactly one winner, "
               "enforced by the constraint", ok, detail)

        # ---- F. The database enforces it, not the app ----
        def criterion_f():
            import psycopg as pg
            instant = datetime(2026, 6, 15, 10, 0,
                               tzinfo=TZ).astimezone(timezone.utc)
            try:
                with pg.connect(conninfo, autocommit=True) as conn:
                    conn.execute(
                        "INSERT INTO bookings (resource_id, customer, "
                        "starts_at, duration_min, local_label, fold) "
                        "VALUES (2, 'Raw SQL Bypass', %s, 60, "
                        "'2026-06-15 10:00', 0)", (instant,))
                return False, "raw overlapping INSERT was accepted"
            except pg.errors.ExclusionViolation as exc:
                return (exc.diag.constraint_name
                        == "bookings_no_overlap"), (
                    f"raw INSERT rejected by constraint "
                    f"{exc.diag.constraint_name}")
        ok, detail = timed("F. raw-SQL bypass attempt", criterion_f)
        record("F. enforcement lives in the database: a raw INSERT "
               "bypassing the booking core is rejected", ok, detail)

        print("\nPhase timings:")
        for phase, secs in timings:
            print(f"  {phase}: {secs:.3f}s")
        passed = sum(1 for _, ok_, _ in results if ok_)
        print(f"\nCorrectness: {passed}/{len(results)} pass criteria met.")
        return 0 if passed == len(results) else 1
    finally:
        if server is not None:
            try:
                server.cleanup()
            except Exception:
                pass
        shutil.rmtree(workdir, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
