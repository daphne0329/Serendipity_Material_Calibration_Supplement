-- Idempotent installation. All names are scoped to this calibration.
CREATE TABLE IF NOT EXISTS mcs1_runs (
    run_key text PRIMARY KEY,
    material_sha text NOT NULL,
    identity_check text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE TABLE IF NOT EXISTS mcs1_slots (
    run_key text NOT NULL REFERENCES mcs1_runs(run_key),
    profile text NOT NULL,
    slot smallint NOT NULL CHECK (slot BETWEEN 1 AND 99),
    articles text[] NOT NULL CHECK (cardinality(articles)=6),
    PRIMARY KEY (run_key,profile,slot)
);
CREATE TABLE IF NOT EXISTS mcs1_visits (
    run_key text NOT NULL REFERENCES mcs1_runs(run_key),
    assignment uuid NOT NULL UNIQUE,
    pid text NOT NULL,
    study text NOT NULL,
    session_key text NOT NULL,
    response_key text NOT NULL,
    profile text,
    slot smallint,
    state text NOT NULL CHECK (state IN
        ('RESERVED','PENDING','COMPLETED','EXPIRED','RELEASED','INVALIDATED','QUOTA_FULL','NO_RARE')),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    expires_at timestamptz,
    finished_at timestamptz,
    reviewed_at timestamptz,
    late_at timestamptz,
    change_reason text,
    PRIMARY KEY (run_key,pid),
    UNIQUE (run_key,session_key),
    UNIQUE (run_key,response_key),
    FOREIGN KEY (run_key,profile,slot) REFERENCES mcs1_slots(run_key,profile,slot),
    CHECK ((slot IS NULL) = (state IN ('QUOTA_FULL','NO_RARE'))),
    CHECK ((profile IS NULL) = (state='NO_RARE')),
    CHECK (state<>'RESERVED' OR expires_at IS NOT NULL)
);
CREATE UNIQUE INDEX IF NOT EXISTS mcs1_active_slot
    ON mcs1_visits(run_key,profile,slot)
    WHERE state IN ('RESERVED','PENDING','COMPLETED');
CREATE TABLE IF NOT EXISTS mcs1_history (
    event_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    run_key text NOT NULL REFERENCES mcs1_runs(run_key),
    assignment uuid NOT NULL REFERENCES mcs1_visits(assignment),
    event_name text NOT NULL,
    event_time timestamptz NOT NULL DEFAULT clock_timestamp(),
    reason text
);
CREATE INDEX IF NOT EXISTS mcs1_run_events ON mcs1_history(run_key,event_id);
