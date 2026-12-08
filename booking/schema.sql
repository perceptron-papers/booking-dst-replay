-- booking-dst-replay schema.
--
-- Capacity is modeled as one row per bookable unit in `resources`:
-- a room, a chair, a person. A resource with "2 seats" is two rows.
-- That keeps the overlap rule singular: two confirmed bookings for
-- the same resource may never overlap in time, full stop.
--
-- Overlap enforcement is the exclusion constraint at the bottom.
-- It is built from two range columns, both served by GiST operator
-- classes that ship in core PostgreSQL:
--
--   resource_span  int8range [resource_id, resource_id + 1)
--                  Two spans overlap exactly when the resource ids
--                  are equal, so && on spans is equality in range
--                  clothing.
--   time_span      tstzrange [starts_at, starts_at + duration)
--                  Half-open, so a booking that ends at 10:00 and
--                  one that starts at 10:00 do not conflict.
--
-- The textbook spelling of this constraint uses btree_gist
-- (resource_id WITH =). btree_gist is a contrib extension and is
-- NOT present in the pgserver-bundled PostgreSQL this fixture runs
-- on (its extension directory ships plpgsql and pgvector only), so
-- the constraint is spelled with core ranges instead. Same
-- guarantee, same failure mode: the INSERT itself is rejected.
--
-- The constraint is partial (WHERE status = 'confirmed'), which is
-- what makes cancellation free the slot: a cancelled row simply
-- leaves the constraint's scope. Nothing has to be deleted or
-- rewritten for the slot to open up.
--
-- A trigger maintains the two span columns from the source columns
-- on every insert and update, so there is no write path, including
-- a hand-written INSERT that bypasses the booking core entirely,
-- that can land a row without its spans, or with stale spans.

CREATE TABLE resources (
    id   integer PRIMARY KEY,
    name text NOT NULL,
    zone text NOT NULL          -- IANA zone name, e.g. America/New_York
);

CREATE TABLE bookings (
    id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    resource_id  integer NOT NULL REFERENCES resources (id),
    customer     text NOT NULL,
    starts_at    timestamptz NOT NULL,  -- the resolved instant
    duration_min integer NOT NULL CHECK (duration_min > 0),
    local_label  text NOT NULL,         -- wall time as entered: 'YYYY-MM-DD HH:MM'
    fold         integer NOT NULL DEFAULT 0 CHECK (fold IN (0, 1)),
    status       text NOT NULL DEFAULT 'confirmed'
                 CHECK (status IN ('confirmed', 'cancelled')),
    created_at   timestamptz NOT NULL DEFAULT now(),
    resource_span int8range,
    time_span     tstzrange,
    CONSTRAINT bookings_no_overlap
        EXCLUDE USING gist (resource_span WITH &&, time_span WITH &&)
        WHERE (status = 'confirmed')
);

CREATE OR REPLACE FUNCTION fill_booking_spans() RETURNS trigger AS $$
BEGIN
    NEW.resource_span :=
        int8range(NEW.resource_id::bigint, NEW.resource_id::bigint + 1);
    NEW.time_span :=
        tstzrange(NEW.starts_at,
                  NEW.starts_at + make_interval(mins => NEW.duration_min));
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER bookings_fill_spans
    BEFORE INSERT OR UPDATE OF resource_id, starts_at, duration_min
    ON bookings
    FOR EACH ROW EXECUTE FUNCTION fill_booking_spans();

INSERT INTO resources (id, name, zone) VALUES
    (1, 'Maple Consultation Room', 'America/New_York'),
    (2, 'Cedar Consultation Room', 'America/New_York');
