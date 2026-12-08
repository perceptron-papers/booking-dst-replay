# booking-dst-replay: run record

The four evidence classes are kept separate throughout:
**local fixture** (what ran in this repo), **hosted observed**
(what a hosted provider did when the same scenario ran against
it), **operator reported** (what a human operator reported from
outside this test), and **rate-card model** (costs computed from
listed prices rather than measured). A class with no evidence
says so.

## Local fixture

### Run local-2026-12-07-01 (recorded run)

- Date: 2026-12-07.
- Command: `make verify` in the project directory.
- Versions: Python 3.12.3; PostgreSQL 16.2 (bundled by
  pgserver 0.1.4); psycopg 3.2.3; system tz database 2026e
  (via `zoneinfo`, `/usr/share/zoneinfo`).
- Settings: zone America/New_York; resources 1 and 2 (one row
  per bookable unit); race = 20 trials x 8 concurrent attempts,
  threads released by a barrier, one connection per attempt;
  booking sessions run with `deadlock_timeout = '50ms'`; write
  retries: at most 8 attempts, full-jitter backoff.
- Correctness denominator: 7 criteria. Result: **7/7**.

Per-criterion results, as printed by the recorded run:

- **T. PASS.** 2026 transition days derived from the tz
  database: spring = 2026-03-08, fall = 2026-11-01.
- **A. PASS.** 02:30 on Mar 8 rejected with
  `NonexistentLocalTime`; rows landed in the gap window: 0.
  03:30 booked at 07:30Z, matching the expected instant.
- **B. PASS.** Unnamed 01:30 on Nov 1 refused with
  `AmbiguousLocalTime`. First occurrence 05:30Z (fold 0),
  second 06:30Z (fold 1), delta exactly 3,600 s, both
  confirmed under the same label. A 120-minute booking from
  00:30 ended at 06:30Z, read by the clock as the second 01:30.
- **C. PASS.** Overlap refused while the first booking stood;
  after cancellation the same slot rebooked; final state
  confirmed = 1, cancelled = 1.
- **D. PASS.** Booking at Mar 7, 10:00 EST (15:00Z) rescheduled
  to Mar 9, 10:00 local stored as 14:00Z (EDT): 47 elapsed
  hours, not the naive 48.
- **E. PASS.** 20 trials x 8 concurrent attempts: 20 winners,
  exactly 1 per trial in 20/20 trials; 140 attempts refused by
  the constraint; 0 other errors. 113 attempts were deadlocked
  by PostgreSQL (40P01) at least once and retried identically
  before the constraint refused them; retries absorbed by the
  core are counted by the store, and the count is reported,
  not hidden. (Deadlock counts vary sharply by run; see
  stability below.)
- **F. PASS.** A raw INSERT on a bare connection, bypassing
  the booking core, overlapping a confirmed booking, was
  rejected by constraint `bookings_no_overlap`.

Phase timings for the recorded run (seconds; the fixture is
small, and these measure the procedure on this machine, not a
production booking service):

| Phase | Seconds |
| --- | --- |
| PostgreSQL start (pgserver) | 0.801 |
| Schema | 0.010 |
| A. spring-forward gap | 0.021 |
| B. fall-back repeated hour | 0.052 |
| C. cancellation | 0.038 |
| D. reschedule across spring forward | 0.022 |
| E. race (20 trials x 8 attempts) | 7.718 |
| F. raw-SQL bypass attempt | 0.004 |

### Stability across runs

The final design was run repeatedly before this record was
written:

- Full `make verify`: 7/7 on four consecutive runs in the
  project directory, and 7/7 from a fresh copy of the project
  in a clean directory (no virtualenv carried over). Race-phase
  times across those runs: 0.6 s to 7.7 s; deadlock retries
  absorbed per run: 0, 0, 41, and 113 in the recorded run.
- A separate race stress harness (same core, schema reset per
  round) ran 6 rounds of the full 20-trial race: 960 attempts,
  exactly 20 winners in every round, 0 attempts exhausted
  their retries; deadlock retries per round: 0, 0, 0, 37, 79,
  36.

### Failures during development (kept in the record)

The race criterion failed three times on the way to the final
design. The failures are part of the result; the fix in each
case was in the client write path, never in the constraint,
and in no run, failing or passing, did any trial produce two
winners or leave two confirmed bookings on a slot.

1. **No retry (first version).** 7 of 160 race attempts ended
   in `DeadlockDetected` (40P01) instead of the exclusion
   violation. PostgreSQL resolves some exclusion-constraint
   pile-ups by deadlocking participants; an unretried client
   sees a deadlock where it expected a refusal.
2. **Fixed-ladder retry.** Retrying with the same exponential
   ladder for every attempt made things worse in a specific
   way: deadlocked herds retried in lockstep and deadlocked
   again. Recorded runs show 7 and 21 attempts exhausting 5
   retries, with race phases of 39 s and 114 s (the default
   1 s `deadlock_timeout` dominates each cycle).
3. **Final design.** Full-jitter backoff (uniform random wait
   inside a doubling window), 8 attempts, and
   `deadlock_timeout = '50ms'` on booking sessions. After this
   change the exhaustion count went to zero in every run
   above, and worst observed race phase was 7.7 s.

One more environment fact, recorded because it shaped the
schema: the pgserver-bundled PostgreSQL ships no `btree_gist`
extension, so the exclusion constraint is spelled with two
core GiST range columns (resource span and time span) instead
of `resource_id WITH =`. Same guarantee; criterion F verifies
it against a write path that bypasses the application.

## Hosted observed

Not observed. No hosted run of this scenario has been made:
no provider account was used, no booking service was deployed,
and no claim in the local section above is a hosted result.
Running the same assertions against a hosted booking stack,
or against this core on a hosted PostgreSQL, is the open next
step and would be recorded here with its own run id.

## Operator reported

None. No operator reports were used.

## Rate-card model

Not modeled. No prices were computed and no cost claim is
made. The fixture runs entirely on local, already-installed
software.
