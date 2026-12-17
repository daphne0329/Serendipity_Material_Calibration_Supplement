"""Material calibration service. Never accept or use participants' rating values."""

import csv
import hmac
import io
import os
import re
import uuid
from datetime import datetime
from functools import wraps

import psycopg
from flask import Flask, Response, abort, jsonify, render_template, request
from werkzeug.exceptions import HTTPException

from materials import ARTICLE_FIELDS, TOPICS, Catalog
from store import Store

IDS = ("PROLIFIC_PID", "STUDY_ID", "SESSION_ID", "ResponseID")
SECRETS = ("API_KEY", "CONFIRM_KEY", "ADMIN_KEY", "IDENTITY_KEY")
ID_PATTERN = r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}"
ACTIONS = {
    "release": {"RETURNED", "WITHDRAWN", "INCOMPLETE", "TECHNICAL"},
    "invalidate": {"DUPLICATE", "INCOMPLETE", "WITHDRAWN", "TECHNICAL", "PROTOCOL_EXCLUSION"},
    "confirm": {"VERIFIED_SUBMISSION"},
    "restore": {"VERIFIED_SUBMISSION"},
    "dismiss": {"REVIEWED_LATE"},
}


def settings(env, digest):
    # Ignore all inherited variables from other calibration deployments.
    env = {k.removeprefix("SUPP_"): v for k,v in env.items() if k.startswith("SUPP_")}
    cfg = {k: env.get(k, "") for k in (*SECRETS, "DATABASE_URL", "RUN_ID", "MODE", "HOLD_MINUTES")}
    cfg["MODE"] = cfg["MODE"] or "test"
    cfg["RUN_ID"] = cfg["RUN_ID"] or "mc_supp_v1"
    if not cfg["DATABASE_URL"].startswith(("postgresql://", "postgres://")):
        raise RuntimeError("Set SUPP_DATABASE_URL to a PostgreSQL connection string.")
    if cfg["MODE"] not in ("live", "test") or not re.fullmatch(
        r"mc_supp_v1(?:_[a-zA-Z0-9_-]{1,36})?", cfg["RUN_ID"]
    ):
        raise RuntimeError("Invalid SUPP_MODE or SUPP_RUN_ID")
    if len({cfg[k] for k in SECRETS}) != 4 or any(
        not re.fullmatch(r"[A-Za-z0-9_-]{32,160}", cfg[k]) for k in SECRETS
    ):
        raise RuntimeError("Set four distinct random secrets of at least 32 URL-safe characters.")
    cfg["studies"] = {v.strip() for v in env.get("PROLIFIC_STUDY_IDS", "").split(",") if v.strip()}
    if cfg["MODE"] == "live":
        if env.get("LIVE_SHA256") != digest:
            raise RuntimeError("A live run requires the approved SUPP_LIVE_SHA256.")
        if not cfg["studies"] or not all(re.fullmatch(r"[a-fA-F0-9]{24}", v) for v in cfg["studies"]):
            raise RuntimeError("Set SUPP_PROLIFIC_STUDY_IDS before enabling live assignments.")
        if not cfg["HOLD_MINUTES"]:
            raise RuntimeError("Set SUPP_HOLD_MINUTES to cover the study limit plus callback allowance.")
    cfg["HOLD_MINUTES"] = int(cfg["HOLD_MINUTES"] or 45)
    if not 1 <= cfg["HOLD_MINUTES"] <= 10080:
        raise RuntimeError("SUPP_HOLD_MINUTES is outside the supported range.")
    return cfg


def topic(value):
    if isinstance(value, bool):
        abort(400)
    if type(value) in (float, int) and value in range(1, 6):
        return int(value)
    if isinstance(value, str) and re.fullmatch(r"[1-5](?:\.0+)?", value.strip()):
        return int(float(value))
    abort(400)


def body(keys):
    if not request.is_json:
        abort(415)
    d = request.get_json()
    if not isinstance(d, dict) or set(d) != set(keys):
        abort(400)
    for k in set(keys) & set(IDS):
        if not isinstance(d[k], str) or not re.fullmatch(ID_PATTERN, d[k]):
            abort(400)
    return d


def assignment_id(value):
    if not isinstance(value, str):
        abort(400)
    try:
        return uuid.UUID(value)
    except ValueError:
        abort(400)


def create_app(environ=None):
    catalog = Catalog()
    cfg = settings(os.environ if environ is None else environ, catalog.sha)
    store = Store(cfg, catalog)
    app = Flask(__name__, static_folder=None)
    app.config["MAX_CONTENT_LENGTH"] = 8192
    app.extensions["calibration"] = store

    def protected(key, basic=False):
        def wrap(fn):
            @wraps(fn)
            def inner(*args, **kwargs):
                given = request.headers.get("X-API-Key", "")
                if basic and not given:
                    auth = request.authorization
                    if auth and auth.type == "basic" and auth.username == "admin":
                        given = auth.password or ""
                if not hmac.compare_digest(given.encode(), cfg[key].encode()):
                    if basic:
                        return Response(
                            "Authentication required",
                            401,
                            {"WWW-Authenticate": 'Basic realm="Calibration", charset="UTF-8"'},
                        )
                    abort(401)
                return fn(*args, **kwargs)

            return inner

        return wrap

    @app.before_request
    def layout():
        if request.path in ("/sample", "/assign") and request.args.get(
            "layout", "standard"
        ) not in ("qualtrics", "standard"):
            abort(400)

    @app.after_request
    def headers(resp):
        resp.headers.update(
            {
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'",
                "Referrer-Policy": "no-referrer",
            }
        )
        return resp

    @app.errorhandler(Exception)
    def errors(err):
        if isinstance(err, HTTPException):
            code = err.code
        elif isinstance(err, psycopg.Error):
            code = 503
        else:
            code = 500
        name = {
            400: "INVALID_INPUT",
            401: "UNAUTHORIZED",
            403: "STUDY_NOT_ALLOWED",
            404: "NOT_FOUND",
            405: "METHOD_NOT_ALLOWED",
            413: "TOO_LARGE",
            415: "JSON_REQUIRED",
            503: "DATABASE_UNAVAILABLE",
        }.get(code, "INTERNAL")
        if code >= 500:
            app.logger.error("Calibration failure %s (%s)", name, type(err).__name__)
        return jsonify(Allocation_Status="ERROR", Error_Code=name, Returned_Count=0), code

    @app.get("/health")
    def health():
        store.ready()
        return jsonify(
            status="ready",
            mode=cfg["MODE"],
            release=catalog.version,
            sha256=catalog.sha,
            **catalog.counts,
        )

    def packet(state, profile="", slot=None, aid="", expiry=None):
        out = dict(
            Allocation_Status=state,
            Profile_ID=profile or "",
            Slot_ID=f"{slot:02}" if slot else "",
            Assignment_ID=str(aid),
            Material_Version=catalog.version,
            Returned_Count=6 if slot else 0,
            Expires_UTC=expiry.isoformat() if expiry else "",
            Error_Code="",
        )
        display = catalog.fields(profile, slot) if slot else dict.fromkeys(ARTICLE_FIELDS, "")
        if request.args.get("layout") == "qualtrics":
            # Preserve the ID variables for export and the existing display placeholders in the draft.
            display = {
                name if name.endswith("_ID") else "__js_" + name: v for name, v in display.items()
            }
        out.update(display)
        return jsonify(out)

    @app.post("/sample")
    @protected("API_KEY")
    def sample():
        # A non-allocating mapping fixture. Never use as an eligibility decision.
        d = body(("preferred", "rarely_read"))
        a, b = topic(d["preferred"]), topic(d["rarely_read"])
        if a == b or max(a, b) > 4:
            abort(400)
        p = TOPICS[a][0] + TOPICS[b][0]
        if p not in catalog.capacities:
            return packet("QUOTA_FULL", p)
        return packet("SAMPLE", p, 1, "SAMPLE")

    @app.post("/assign")
    @protected("API_KEY")
    def assign():
        d = body((*IDS, "preferred", "rarely_read"))
        a, b = topic(d["preferred"]), topic(d["rarely_read"])
        if a == 5 or a == b:
            abort(400)
        if cfg["MODE"] == "live":
            if d["STUDY_ID"] not in cfg["studies"]:
                abort(403)
            if any(d[k].lower().startswith(("test", "preview", "sample")) for k in IDS):
                abort(403)
            if not d["ResponseID"].startswith("R_"):
                abort(400)
        p = TOPICS[a][0] + TOPICS[b][0] if b != 5 else None
        row = store.allocate(d, p)
        if row["state"] == "RESERVED":
            return packet("ASSIGNED", p, row["slot"], row["assignment"], row["expires_at"])
        return packet(row["state"], p)

    def advance(action):
        d = body(("Assignment_ID", "ResponseID", "Main_Done"))
        if str(d["Main_Done"]) != "1":
            abort(400)
        result = store.update(assignment_id(d["Assignment_ID"]), action, d["ResponseID"])
        if result == "NOT_FOUND":
            abort(404)
        return jsonify(Completion_Status=result), 409 if result == "CONFLICT" else 200

    @app.post("/finish")
    @protected("API_KEY")
    def finish():
        return advance("finish")

    @app.post("/complete")
    @protected("CONFIRM_KEY")
    def complete():
        return advance("complete")

    @app.post("/admin/action")
    @protected("ADMIN_KEY")
    def action():
        d = body(("Assignment_ID", "action", "reason"))
        if (
            not isinstance(d["action"], str)
            or not isinstance(d["reason"], str)
            or (d["reason"] not in ACTIONS.get(d["action"], set()))
        ):
            abort(400)
        result = store.update(assignment_id(d["Assignment_ID"]), d["action"], reason=d["reason"])
        if result == "NOT_FOUND":
            abort(404)
        return jsonify(Review_Status=result), 409 if result in (
            "CONFLICT",
            "SLOT_OCCUPIED",
        ) else 200

    @app.get("/admin")
    @protected("ADMIN_KEY", basic=True)
    def dashboard():
        return render_template("admin.html", **store.report())

    @app.get("/admin/status")
    @protected("ADMIN_KEY", basic=True)
    def status():
        return jsonify(store.report())

    @app.get("/admin/<table>.csv")
    @protected("ADMIN_KEY", basic=True)
    def export(table):
        if table not in ("visits", "articles", "profiles", "history"):
            abort(404)
        if table == "history":
            with store.transaction() as c:
                rows = list(
                    c.execute(
                        """SELECT event_id,assignment,event_name,event_time,reason
                   FROM mcs1_history WHERE run_key=%s ORDER BY event_id""",
                        (store.run,),
                    )
                )
        else:
            rows = store.report()[table]
        f = io.StringIO()
        if rows:
            writer = csv.DictWriter(f, fieldnames=rows[0].keys())
            writer.writeheader()
            for row in rows:
                writer.writerow(
                    {
                        k: (
                            v.isoformat()
                            if isinstance(v, datetime)
                            else " ".join(v)
                            if isinstance(v, list)
                            else v
                        )
                        for k, v in row.items()
                    }
                )
        return Response(
            f.getvalue(),
            mimetype="text/csv",
            headers={"Content-Disposition": f'attachment; filename="mc_supp_{table}.csv"'},
        )

    return app
