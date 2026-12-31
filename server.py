"""Fitness logging app. Single user, no login of its own: only expose it behind Cloudflare Access.
Data: one SQLite file (FIT_DB). Weights in lb. Holds no Garmin login; sync is a separate tool."""
import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field

DB = os.environ.get("FIT_DB", "/data/fitness.db")
TZ = ZoneInfo(os.environ.get("TZ", "America/Chicago"))
HERE = Path(__file__).parent
PLAN = Path(os.environ.get("FIT_PLAN", "/data/plan.json"))  # read once, when the database is empty

SCHEMA = """
CREATE TABLE IF NOT EXISTS workouts(
  id INTEGER PRIMARY KEY, name TEXT NOT NULL, queue_pos INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS exercises(
  id INTEGER PRIMARY KEY, workout_id INTEGER NOT NULL REFERENCES workouts(id), pos INTEGER NOT NULL,
  name TEXT NOT NULL, garmin_category TEXT, garmin_name TEXT,
  sets INTEGER NOT NULL, reps INTEGER NOT NULL, unit TEXT NOT NULL DEFAULT 'reps',
  rest INTEGER NOT NULL, weight REAL, is_main INTEGER NOT NULL DEFAULT 0, step REAL NOT NULL DEFAULT 0, note TEXT);
CREATE TABLE IF NOT EXISTS sessions(
  id INTEGER PRIMARY KEY, workout_id INTEGER NOT NULL REFERENCES workouts(id),
  status TEXT NOT NULL CHECK(status IN ('active','done','skipped')),
  started_at TEXT NOT NULL, finished_at TEXT, feel TEXT, back TEXT, note TEXT, garmin_activity_id INTEGER);
CREATE UNIQUE INDEX IF NOT EXISTS one_active ON sessions(status) WHERE status='active';
CREATE TABLE IF NOT EXISTS sets(
  session_id INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
  exercise_id INTEGER NOT NULL REFERENCES exercises(id), set_no INTEGER NOT NULL,
  target_reps INTEGER, target_weight REAL, reps INTEGER NOT NULL, weight REAL, logged_at TEXT NOT NULL,
  PRIMARY KEY(session_id, exercise_id, set_no));
CREATE TABLE IF NOT EXISTS weight_changes(
  id INTEGER PRIMARY KEY, at TEXT NOT NULL, session_id INTEGER, exercise_id INTEGER NOT NULL,
  old REAL, new REAL, reason TEXT NOT NULL);
"""

KEYS = ["name", "garmin_category", "garmin_name", "sets", "reps", "unit", "rest", "weight", "is_main", "step", "note"]


def now():
    return datetime.now(TZ).isoformat(timespec="seconds")


@contextmanager
def db():
    con = sqlite3.connect(DB, timeout=10, isolation_level=None)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys=ON")
    try:
        con.execute("BEGIN IMMEDIATE")
        yield con
        con.execute("COMMIT")
    except BaseException:
        if con.in_transaction:
            con.execute("ROLLBACK")
        raise
    finally:
        con.close()


def init():
    con = sqlite3.connect(DB)
    con.executescript(SCHEMA)
    con.close()
    with db() as c:
        if c.execute("SELECT 1 FROM workouts").fetchone():
            return
        plan = json.loads((PLAN if PLAN.exists() else HERE / "sample-plan.json").read_text())
        for pos, w in enumerate(plan, 1):
            wid = c.execute("INSERT INTO workouts(name,queue_pos) VALUES(?,?)", (w["name"], pos)).lastrowid
            for i, x in enumerate(w["exercises"], 1):
                c.execute(f"INSERT INTO exercises(workout_id,pos,{','.join(KEYS)}) VALUES({','.join('?' * (len(KEYS) + 2))})",
                          (wid, i, *(x[k] for k in KEYS)))


def round5(x):
    return 5 * round(x / 5)


def next_weight(target, step, planned_sets, sets, feel, back):
    """The agreed rule. sets = [(reps, weight, target_reps)] logged for a main lift."""
    if not sets:
        return target, "nothing logged, keep the weight"
    hit = len(sets) >= planned_sets and all(r >= tr and (w or 0) >= target for r, w, tr in sets)
    if hit:
        if back == "worse":
            return target, "all sets done, but back felt worse: hold"
        if feel == "easy":
            return target + step, f"all sets done with reps left: +{step:g}"
        return target, "all sets done but hard: repeat"
    done = sum(r for r, w, _ in sets if (w or 0) >= target)
    asked = planned_sets * sets[0][2]
    if done < 0.75 * asked:
        return round5(target * 0.925), "missed a lot at this weight: drop about 7.5%"
    return target, "missed a few reps: repeat"


def workout_json(c, w):
    ex = [dict(r) for r in c.execute("SELECT * FROM exercises WHERE workout_id=? ORDER BY pos", (w["id"],))]
    return {"id": w["id"], "name": w["name"], "exercises": ex}


def to_back(c, wid):
    c.execute("UPDATE workouts SET queue_pos=(SELECT MAX(queue_pos)+1 FROM workouts) WHERE id=?", (wid,))


def state(c):
    queue = [workout_json(c, w) for w in c.execute("SELECT * FROM workouts ORDER BY queue_pos")]
    a = c.execute("SELECT * FROM sessions WHERE status='active'").fetchone()
    active = None
    if a:
        active = dict(a)
        active["workout"] = next(w for w in queue if w["id"] == a["workout_id"])
        active["sets"] = [dict(r) for r in c.execute("SELECT * FROM sets WHERE session_id=?", (a["id"],))]
    recent = []
    for s in c.execute("""SELECT s.*, w.name FROM sessions s JOIN workouts w ON w.id=s.workout_id
                          WHERE status!='active' ORDER BY s.id DESC LIMIT 8""").fetchall():
        d = dict(s)
        d["main"] = [dict(r) for r in c.execute("""SELECT e.name, t.reps, t.weight FROM sets t JOIN exercises e
            ON e.id=t.exercise_id WHERE t.session_id=? AND e.is_main=1 ORDER BY t.set_no""", (s["id"],))]
        d["changes"] = [dict(r) for r in c.execute("""SELECT e.name, w.old, w.new, w.reason FROM weight_changes w
            JOIN exercises e ON e.id=w.exercise_id WHERE w.session_id=? AND e.is_main=1""", (s["id"],))]
        recent.append(d)
    return {"active": active, "queue": queue, "recent": recent}


class WorkoutRef(BaseModel):
    workout_id: int


class SetIn(BaseModel):
    session_id: int
    exercise_id: int
    set_no: int = Field(ge=1, le=20)
    reps: int = Field(ge=0, le=999)
    weight: float | None = Field(default=None, ge=0, le=2000)
    done: bool = True


class FinishIn(BaseModel):
    session_id: int
    feel: str = Field(pattern="^(easy|hard)$")
    back: str = Field(pattern="^(ok|worse)$")
    note: str = Field(default="", max_length=1000)


class SessionRef(BaseModel):
    session_id: int


app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)


@app.middleware("http")
async def guard(req: Request, call_next):
    # A custom header can't be sent cross-site without a CORS preflight, so other pages can't post here.
    if req.method != "GET" and req.headers.get("x-fit") != "1":
        return JSONResponse({"detail": "missing header"}, 403)
    res = await call_next(req)
    res.headers["Cache-Control"] = "no-store"
    res.headers["X-Frame-Options"] = "DENY"
    res.headers["X-Content-Type-Options"] = "nosniff"
    return res


@app.get("/")
def index():
    return FileResponse(HERE / "index.html", media_type="text/html")


@app.get("/icon.svg")
def icon():
    return FileResponse(HERE / "icon.svg", media_type="image/svg+xml")


@app.get("/touch.png")
def touch_icon():
    return FileResponse(HERE / "touch.png", media_type="image/png")


@app.get("/health")
def health():
    with db() as c:
        c.execute("SELECT 1 FROM workouts").fetchone()
    return {"ok": True}


@app.get("/api/state")
def get_state():
    with db() as c:
        return state(c)


@app.post("/api/start")
def start(b: WorkoutRef):
    with db() as c:
        if c.execute("SELECT 1 FROM sessions WHERE status='active'").fetchone():
            raise HTTPException(409, "A workout is already open")
        if not c.execute("SELECT 1 FROM workouts WHERE id=?", (b.workout_id,)).fetchone():
            raise HTTPException(404, "No such workout")
        c.execute("INSERT INTO sessions(workout_id,status,started_at) VALUES(?,'active',?)", (b.workout_id, now()))
        return state(c)


@app.post("/api/set")
def log_set(b: SetIn):
    """Safe to resend: the same set overwrites itself."""
    with db() as c:
        e = c.execute("""SELECT e.*, s.status FROM sessions s JOIN exercises e ON e.workout_id=s.workout_id
                         WHERE s.id=? AND e.id=?""", (b.session_id, b.exercise_id)).fetchone()
        if not e:
            raise HTTPException(404, "No such set")
        if e["status"] != "active":
            raise HTTPException(409, "That workout is already closed")
        key = (b.session_id, b.exercise_id, b.set_no)
        if b.done:
            c.execute("""INSERT INTO sets VALUES(?,?,?,?,?,?,?,?) ON CONFLICT DO UPDATE SET
                reps=excluded.reps, weight=excluded.weight, logged_at=excluded.logged_at""",
                      (*key, e["reps"], e["weight"], b.reps, b.weight, now()))
        else:
            c.execute("DELETE FROM sets WHERE session_id=? AND exercise_id=? AND set_no=?", key)
    return {"ok": True}


@app.post("/api/finish")
def finish(b: FinishIn):
    with db() as c:
        s = c.execute("SELECT * FROM sessions WHERE id=? AND status='active'", (b.session_id,)).fetchone()
        if not s:
            raise HTTPException(409, "That workout is already closed")
        if not c.execute("SELECT 1 FROM sets WHERE session_id=?", (s["id"],)).fetchone():
            raise HTTPException(400, "Log at least one set, or cancel instead")
        for e in c.execute("SELECT * FROM exercises WHERE workout_id=?", (s["workout_id"],)).fetchall():
            rows = c.execute("SELECT reps,weight,target_reps FROM sets WHERE session_id=? AND exercise_id=? ORDER BY set_no",
                             (s["id"], e["id"])).fetchall()
            if e["is_main"]:
                new, why = next_weight(e["weight"], e["step"], e["sets"], [tuple(r) for r in rows], b.feel, b.back)
            else:
                used = [r["weight"] for r in rows if r["weight"]]
                if not used:
                    continue
                new, why = used[-1], "last weight used"
            if e["is_main"] or new != e["weight"]:
                c.execute("INSERT INTO weight_changes(at,session_id,exercise_id,old,new,reason) VALUES(?,?,?,?,?,?)",
                          (now(), s["id"], e["id"], e["weight"], new, why))
                c.execute("UPDATE exercises SET weight=? WHERE id=?", (new, e["id"]))
        c.execute("UPDATE sessions SET status='done',finished_at=?,feel=?,back=?,note=? WHERE id=?",
                  (now(), b.feel, b.back, b.note.strip() or None, s["id"]))
        to_back(c, s["workout_id"])
        return state(c)


@app.post("/api/skip")
def skip(b: WorkoutRef):
    with db() as c:
        if c.execute("SELECT 1 FROM sessions WHERE status='active'").fetchone():
            raise HTTPException(409, "Finish or cancel the open workout first")
        if not c.execute("SELECT 1 FROM workouts WHERE id=?", (b.workout_id,)).fetchone():
            raise HTTPException(404, "No such workout")
        c.execute("INSERT INTO sessions(workout_id,status,started_at,finished_at) VALUES(?,'skipped',?,?)",
                  (b.workout_id, now(), now()))
        to_back(c, b.workout_id)
        return state(c)


@app.post("/api/cancel")
def cancel(b: SessionRef):
    with db() as c:
        c.execute("DELETE FROM sessions WHERE id=? AND status='active'", (b.session_id,))
        return state(c)


init()
