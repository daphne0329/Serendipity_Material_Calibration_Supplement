"""PostgreSQL is the only allocation authority. No process-local reservation state."""

import hashlib
import hmac
import uuid
from collections import Counter
from contextlib import contextmanager
from pathlib import Path

import psycopg
from psycopg.rows import dict_row

from materials import PROFILES

SCHEMA = Path(__file__).with_name("schema.sql")
ACTIVE = ("RESERVED", "PENDING", "COMPLETED")


class Store:
    def __init__(self, cfg, pool):
        self.db = cfg["DATABASE_URL"]
        self.run = "mcs1:" + cfg["MODE"] + ":" + cfg["RUN_ID"]
        self.key = cfg["IDENTITY_KEY"].encode()
        self.hold_minutes = cfg["HOLD_MINUTES"]
        self.pool = pool
        self.signature = self.digest("key-check", "1")
        self.install()

    def digest(self, field, value):
        raw = f"{self.run}|{field}|{value}".encode()
        return hmac.new(self.key, raw, hashlib.sha256).hexdigest()

    def connect(self):
        return psycopg.connect(
            self.db,
            connect_timeout=4,
            row_factory=dict_row,
            options="-c statement_timeout=6000 -c lock_timeout=4000 -c timezone=UTC",
        )

    def verify(self, c, lock=False):
        sql = "SELECT material_sha,identity_check FROM mcs1_runs WHERE run_key=%s"
        row = c.execute(sql + (" FOR UPDATE" if lock else ""), (self.run,)).fetchone()
        if (
            not row
            or row["material_sha"] != self.pool.sha
            or row["identity_check"] != self.signature
        ):
            raise RuntimeError("Run conflicts with frozen catalog or identity key")

    def install(self):
        with self.connect() as c:
            c.execute("SELECT pg_advisory_xact_lock(30942284587)")
            if c.execute("SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_class WHERE relname IN "
                         "('mc_runs','mc_visits','mc_slots','mc_history')) AS legacy").fetchone()["legacy"]:
                raise RuntimeError("Use a dedicated database without prior calibration tables.")
            c.execute(SCHEMA.read_text("utf8"))
            new = c.execute(
                """INSERT INTO mcs1_runs (run_key,material_sha,identity_check)
                VALUES (%s,%s,%s) ON CONFLICT DO NOTHING RETURNING run_key""",
                (self.run, self.pool.sha, self.signature),
            ).fetchone()
            self.verify(c, True)
            if new:
                with c.cursor() as cur:
                    cur.executemany(
                        "INSERT INTO mcs1_slots VALUES (%s,%s,%s,%s)",
                        [(self.run, p, i, list(ids)) for (p, i), ids in self.pool.lists.items()],
                    )
            self.check_slots(c)

    def check_slots(self, c):
        rows = c.execute("SELECT profile,slot,articles FROM mcs1_slots WHERE run_key=%s", (self.run,))
        if {(r["profile"], r["slot"]): tuple(r["articles"]) for r in rows} != self.pool.lists:
            raise RuntimeError("Stored allocation grid mismatch")

    def ready(self):
        with self.connect() as c:
            self.verify(c)
            self.check_slots(c)

    @contextmanager
    def transaction(self):
        # Serialize just the short database operation, across all processes and replicas.
        # One run-wide lock also prevents one PID racing across two different profiles.
        with self.connect() as c:
            self.verify(c, True)
            c.execute(
                """WITH expired AS (
                UPDATE mcs1_visits SET state='EXPIRED',change_reason='TIMEOUT'
                WHERE run_key=%s AND state='RESERVED' AND expires_at<=clock_timestamp()
                RETURNING run_key,assignment)
                INSERT INTO mcs1_history(run_key,assignment,event_name,reason)
                SELECT run_key,assignment,'EXPIRED','TIMEOUT' FROM expired""",
                (self.run,),
            )
            yield c

    def event(self, c, aid, name, reason=None):
        c.execute(
            """INSERT INTO mcs1_history(run_key,assignment,event_name,reason)
            VALUES (%s,%s,%s,%s)""",
            (self.run, aid, name, reason),
        )

    def allocate(self, data, profile):
        pid, study, session, rid = [
            self.digest(k, data[k])
            for k in ("PROLIFIC_PID", "STUDY_ID", "SESSION_ID", "ResponseID")
        ]
        with self.transaction() as c:
            previous = c.execute(
                """SELECT * FROM mcs1_visits WHERE run_key=%s
                AND (pid=%s OR session_key=%s OR response_key=%s)""",
                (self.run, pid, session, rid),
            ).fetchall()
            if previous:
                row = previous[0]
                same = len(previous) == 1 and (
                    row["pid"],
                    row["study"],
                    row["session_key"],
                    row["response_key"],
                    row["profile"],
                ) == (pid, study, session, rid, profile)
                if same and row["state"] in ("RESERVED", "QUOTA_FULL", "NO_RARE"):
                    return row
                return dict(state="DUPLICATE")
            slot = None
            state = "NO_RARE"
            if profile:
                free = c.execute(
                    """SELECT s.slot FROM mcs1_slots s
                    WHERE s.run_key=%s AND s.profile=%s AND NOT EXISTS
                       (SELECT 1 FROM mcs1_visits v WHERE v.run_key=s.run_key
                        AND v.profile=s.profile AND v.slot=s.slot
                        AND v.state IN ('RESERVED','PENDING','COMPLETED'))
                    ORDER BY s.slot LIMIT 1 FOR UPDATE""",
                    (self.run, profile),
                ).fetchone()
                slot = free["slot"] if free else None
                state = "RESERVED" if slot else "QUOTA_FULL"
            row = c.execute(
                """INSERT INTO mcs1_visits
                (run_key,assignment,pid,study,session_key,response_key,profile,slot,state,expires_at)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,
                  CASE WHEN %s THEN clock_timestamp()+make_interval(mins=>%s) END) RETURNING *""",
                (
                    self.run,
                    uuid.uuid4(),
                    pid,
                    study,
                    session,
                    rid,
                    profile,
                    slot,
                    state,
                    bool(slot),
                    self.hold_minutes,
                ),
            ).fetchone()
            self.event(c, row["assignment"], state)
            return row

    def update(self, aid, action, response=None, reason=None):
        with self.transaction() as c:
            row = c.execute(
                "SELECT * FROM mcs1_visits WHERE run_key=%s AND assignment=%s FOR UPDATE",
                (self.run, aid),
            ).fetchone()
            if (
                not row
                or not row["slot"]
                or (
                    response is not None
                    and row["response_key"] != self.digest("ResponseID", response)
                )
            ):
                return "NOT_FOUND"
            old = row["state"]
            target = {
                "finish": "PENDING",
                "complete": "COMPLETED",
                "release": "RELEASED",
                "invalidate": "INVALIDATED",
                "confirm": "COMPLETED",
                "restore": "COMPLETED",
                "dismiss": "REVIEWED",
            }[action]
            if target == old or (action == "finish" and old == "COMPLETED"):
                return old
            if old in ("EXPIRED", "RELEASED") and action in ("complete", "finish"):
                if not row["late_at"]:
                    c.execute(
                        "UPDATE mcs1_visits SET late_at=clock_timestamp() WHERE assignment=%s", (aid,)
                    )
                    self.event(c, aid, "LATE_" + action.upper())
                return "REVIEW_REQUIRED"
            allowed = {
                "finish": ("RESERVED",),
                "complete": ("RESERVED", "PENDING"),
                "confirm": ("RESERVED", "PENDING"),
                "release": ("RESERVED", "PENDING"),
                "invalidate": ("COMPLETED",),
                "restore": ("EXPIRED", "RELEASED"),
                "dismiss": ("EXPIRED", "RELEASED"),
            }
            if old not in allowed[action]:
                return "CONFLICT"
            if action == "dismiss":
                if not row["late_at"]:
                    return "CONFLICT"
                if not row["reviewed_at"] or row["reviewed_at"] < row["late_at"]:
                    c.execute(
                        "UPDATE mcs1_visits SET reviewed_at=clock_timestamp() WHERE assignment=%s",
                        (aid,),
                    )
                    self.event(c, aid, target, reason)
                return target
            if action == "restore":
                taken = c.execute(
                    """SELECT 1 FROM mcs1_visits WHERE run_key=%s AND profile=%s AND slot=%s
                    AND state IN ('RESERVED','PENDING','COMPLETED')""",
                    (self.run, row["profile"], row["slot"]),
                ).fetchone()
                if taken:
                    return "SLOT_OCCUPIED"
            c.execute(
                """UPDATE mcs1_visits SET state=%s,
                     finished_at=CASE WHEN %s THEN clock_timestamp() ELSE finished_at END,
                     reviewed_at=CASE WHEN %s THEN clock_timestamp() ELSE reviewed_at END,
                     change_reason=%s WHERE assignment=%s""",
                (target, target == "COMPLETED", reason is not None, reason, aid),
            )
            self.event(c, aid, target, reason)
            return target

    def report(self):
        with self.transaction() as c:
            visits = c.execute(
                """SELECT assignment,profile,slot,state,created_at,expires_at,finished_at,
                     late_at,reviewed_at,change_reason FROM mcs1_visits WHERE run_key=%s
                     ORDER BY created_at DESC""",
                (self.run,),
            ).fetchall()
        counts = Counter(r["state"] for r in visits)
        active = {(r["profile"], r["slot"]): r["state"] for r in visits if r["state"] in ACTIVE}
        profiles = []
        articles = []
        filled = Counter()
        for p, size in self.pool.capacities.items():
            a,b = PROFILES[p]
            status = [active.get((p, i), "AVAILABLE") for i in range(1, size + 1)]
            n = Counter(status)
            for i, s in enumerate(status, 1):
                if s == "COMPLETED":
                    filled.update(self.pool.lists[p, i])
            profiles.append(
                dict(
                    profile=p,
                    preferred=a,
                    rarely_read=b,
                    completed=n["COMPLETED"],
                    reserved=n["RESERVED"],
                    pending=n["PENDING"],
                    free=n["AVAILABLE"],
                    slots=status,
                )
            )
        for aid, r in self.pool.items.items():
            articles.append(
                dict(
                    article_id=aid,
                    profile=r["profile"],
                    code=r["code"],
                    target=r["target"],
                    completed=filled[aid],
                    remaining=r["target"] - filled[aid],
                )
            )
        late = sum(
            1
            for r in visits
            if r["state"] in ("EXPIRED", "RELEASED")
            and r["late_at"]
            and (not r["reviewed_at"] or r["reviewed_at"] < r["late_at"])
        )
        return dict(
            run=self.run,
            version=self.pool.version,
            profiles=profiles,
            articles=articles,
            placed=sum(filled.values()),
            counts=dict(counts),
            late=late,
            visits=visits,
            capacity=len(self.pool.lists),
            placements=6 * len(self.pool.lists),
            available=len(self.pool.lists) - sum(counts[k] for k in ACTIVE),
        )
