"""Fitness logging app: the day's workout as the watch shows it; mark what changed and save once.
Single user, no login of its own: only expose it behind Cloudflare Access.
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
# The watch calendar: [{"date": "2027-01-04", "workout": "Squat" or null, "runs": ["3 mi easy"]}]. Read on every request.
SCHEDULE = Path(os.environ.get("FIT_SCHEDULE", "/data/schedule.json"))
# Run files written by the sync tools: <id>.json, <id>.notes.json, trends.json, trends.notes.json. Read only here.
RUNS = Path(os.environ.get("FIT_RUNS", "/data/runs"))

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
CREATE TABLE IF NOT EXISTS results(
  session_id INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
  exercise_id INTEGER NOT NULL REFERENCES exercises(id),
  status TEXT NOT NULL CHECK(status IN ('as_planned','changed','skipped')),
  plan_sets INTEGER, plan_reps INTEGER, plan_unit TEXT, plan_weight REAL, note TEXT,
  PRIMARY KEY(session_id, exercise_id));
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
    cols = {r[1] for r in con.execute("PRAGMA table_info(sessions)")}
    for col in ("client_id", "edited_at"):
        if col not in cols:
            con.execute(f"ALTER TABLE sessions ADD COLUMN {col} TEXT")
    con.execute("CREATE UNIQUE INDEX IF NOT EXISTS session_client ON sessions(client_id)")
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


def workout_json(c, w):
    ex = [dict(r) for r in c.execute("SELECT * FROM exercises WHERE workout_id=? ORDER BY pos", (w["id"],))]
    return {"id": w["id"], "name": w["name"], "exercises": ex}


def to_back(c, wid):
    c.execute("UPDATE workouts SET queue_pos=(SELECT MAX(queue_pos)+1 FROM workouts) WHERE id=?", (wid,))


def state(c):
    queue = [workout_json(c, w) for w in c.execute("SELECT * FROM workouts ORDER BY queue_pos")]
    recent = []
    for s in c.execute("""SELECT s.*, w.name FROM sessions s JOIN workouts w ON w.id=s.workout_id
                          WHERE status!='active' ORDER BY s.started_at DESC, s.id DESC LIMIT 10""").fetchall():
        d = dict(s)
        d["blocks"] = []
        for r in c.execute("""SELECT r.*, e.name FROM results r JOIN exercises e ON e.id=r.exercise_id
                              WHERE r.session_id=? ORDER BY e.pos""", (s["id"],)):
            b = dict(r)
            b["sets"] = [dict(x) for x in c.execute("SELECT reps, weight FROM sets WHERE session_id=? AND exercise_id=? ORDER BY set_no",
                                                    (s["id"], r["exercise_id"]))]
            d["blocks"].append(b)
        recent.append(d)
    return {"queue": queue, "recent": recent, "today": today(c, queue)}


def today(c, queue):
    date = datetime.now(TZ).date().isoformat()
    try:
        cal = json.loads(SCHEDULE.read_text())
    except (OSError, ValueError):
        return None  # no calendar: the app falls back to the queue
    day = next((d for d in cal if d.get("date") == date), {})
    w = next((w for w in queue if w["name"] == day.get("workout")), None)
    done = w and c.execute("SELECT status FROM sessions WHERE workout_id=? AND substr(started_at,1,10)=? ORDER BY id DESC",
                           (w["id"], date)).fetchone()
    return {"date": date, "workout_id": w and w["id"], "runs": day.get("runs", []), "logged": done and done[0]}


class WorkoutRef(BaseModel):
    workout_id: int


class SkipIn(BaseModel):
    workout_id: int
    note: str = Field(default="", max_length=1000)


class SetV(BaseModel):
    reps: int = Field(ge=0, le=999)
    weight: float | None = Field(default=None, ge=0, le=2000)


class BlockIn(BaseModel):
    exercise_id: int
    status: str = Field(pattern="^(as_planned|changed|skipped)$")
    sets: list[SetV] = Field(default=[], max_length=20)
    note: str = Field(default="", max_length=500)


class LogIn(BaseModel):
    client_id: str = Field(pattern="^[A-Za-z0-9-]{8,64}$")
    workout_id: int
    session_id: int | None = None  # set when editing a saved workout
    started_at: str | None = Field(default=None, max_length=40)
    blocks: list[BlockIn] = Field(max_length=30)
    feel: str | None = Field(default=None, pattern="^(easy|hard)$")
    back: str | None = Field(default=None, pattern="^(ok|worse)$")
    note: str = Field(default="", max_length=1000)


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


def read(p):
    try:
        return json.loads(p.read_text())
    except (OSError, ValueError):
        return None


@app.get("/api/runs")
def runs():
    t = read(RUNS / "trends.json") or {"runs": [], "weeks": []}
    out = []
    for r in reversed(t["runs"]):
        n = read(RUNS / f"{r['id']}.notes.json") or {}
        out.append(r | {"headline": n.get("headline")})
    return {"trends": t | {"runs": None}, "notes": read(RUNS / "trends.notes.json"), "runs": out}


@app.get("/api/runs/{rid}")
def run(rid: int):
    r = read(RUNS / f"{rid}.json")
    if not r:
        raise HTTPException(404, "No such run")
    t = read(RUNS / "trends.json") or {"runs": []}
    return {"run": r, "notes": read(RUNS / f"{rid}.notes.json"),
            "earlier": [x for x in t["runs"] if x["start"] < r["start"]][-5:]}


@app.post("/api/log")
def log(b: LogIn):
    """Save a whole workout. Safe to resend: the same client_id saves once."""
    with db() as c:
        if not b.session_id and c.execute("SELECT 1 FROM sessions WHERE client_id=?", (b.client_id,)).fetchone():
            return state(c)
        ex = {e["id"]: e for e in c.execute("SELECT * FROM exercises WHERE workout_id=?", (b.workout_id,))}
        if not ex:
            raise HTTPException(404, "No such workout")
        if any(x.exercise_id not in ex for x in b.blocks):
            raise HTTPException(400, "That exercise is not in this workout")
        try:
            started = datetime.fromisoformat(b.started_at).astimezone(TZ).isoformat(timespec="seconds") if b.started_at else now()
        except ValueError:
            raise HTTPException(400, "Bad start time")
        if b.session_id:
            s = c.execute("SELECT * FROM sessions WHERE id=? AND workout_id=? AND status='done'", (b.session_id, b.workout_id)).fetchone()
            if not s:
                raise HTTPException(404, "No such saved workout")
            sid = s["id"]
            c.execute("DELETE FROM sets WHERE session_id=?", (sid,))
            c.execute("DELETE FROM results WHERE session_id=?", (sid,))
            c.execute("UPDATE sessions SET feel=?, back=?, note=?, edited_at=? WHERE id=?",
                      (b.feel, b.back, b.note.strip() or None, now(), sid))
        else:
            sid = c.execute("""INSERT INTO sessions(workout_id,status,started_at,finished_at,feel,back,note,client_id)
                               VALUES(?,'done',?,?,?,?,?,?)""",
                            (b.workout_id, started, now(), b.feel, b.back, b.note.strip() or None, b.client_id)).lastrowid
            to_back(c, b.workout_id)
        given = {x.exercise_id: x for x in b.blocks}
        for eid, e in ex.items():
            x = given.get(eid) or BlockIn(exercise_id=eid, status="as_planned")
            plan = [(e["reps"], e["weight"])] * e["sets"]
            done = [(v.reps, v.weight) for v in x.sets]
            status = x.status
            if status == "changed" and not done:
                raise HTTPException(400, f"{e['name']}: enter what you did, or mark it skipped")
            if status == "changed" and done == plan:
                status = "as_planned"
            if status == "as_planned":
                done = plan
            if status == "skipped":
                done = []
            c.execute("""INSERT INTO results(session_id,exercise_id,status,plan_sets,plan_reps,plan_unit,plan_weight,note)
                         VALUES(?,?,?,?,?,?,?,?)""",
                      (sid, eid, status, e["sets"], e["reps"], e["unit"], e["weight"], x.note.strip() or None))
            for n, (reps, w) in enumerate(done, 1):
                c.execute("INSERT INTO sets VALUES(?,?,?,?,?,?,?,?)", (sid, eid, n, e["reps"], e["weight"], reps, w, now()))
        return state(c)


@app.post("/api/skip")
def skip(b: SkipIn):
    with db() as c:
        if not c.execute("SELECT 1 FROM workouts WHERE id=?", (b.workout_id,)).fetchone():
            raise HTTPException(404, "No such workout")
        c.execute("INSERT INTO sessions(workout_id,status,started_at,finished_at,note) VALUES(?,'skipped',?,?,?)",
                  (b.workout_id, now(), now(), b.note.strip() or None))
        to_back(c, b.workout_id)
        return state(c)


init()
