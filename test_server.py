import os, tempfile, unittest
from pathlib import Path
os.environ["FIT_DB"] = os.path.join(tempfile.mkdtemp(), "t.db")
os.environ["FIT_PLAN"] = str(Path(__file__).parent / "sample-plan.json")
import json
from datetime import datetime
from zoneinfo import ZoneInfo
CAL = os.path.join(os.path.dirname(os.environ["FIT_DB"]), "schedule.json")
os.environ["FIT_SCHEDULE"] = CAL
RUNDIR = Path(os.path.dirname(os.environ["FIT_DB"])) / "runs"
os.environ["FIT_RUNS"] = str(RUNDIR)
import server as s
from fastapi import HTTPException


def rows(sid):
    with s.db() as c:
        res = {r["exercise_id"]: r["status"] for r in c.execute("SELECT * FROM results WHERE session_id=?", (sid,))}
        sets = [tuple(r) for r in c.execute("SELECT exercise_id, reps, weight FROM sets WHERE session_id=? ORDER BY exercise_id, set_no", (sid,))]
    return res, sets


class T(unittest.TestCase):
    def test_flow(self):
        st = s.get_state()
        first, second = st["queue"][:2]
        main, acc = second["exercises"][:2]
        other = second["exercises"][2:]
        heavy = [s.SetV(reps=main["reps"], weight=main["weight"] + 10)] * (main["sets"] - 1) + [s.SetV(reps=2, weight=main["weight"] + 10)]
        body = s.LogIn(client_id="abcdefgh-1", workout_id=second["id"], started_at="2026-12-01T06:00:00-06:00", note="felt good", blocks=[
            s.BlockIn(exercise_id=main["id"], status="changed", sets=heavy),
            s.BlockIn(exercise_id=acc["id"], status="skipped", note="wife called"),
        ])
        st = s.log(body)
        st = s.log(body)  # resending saves once
        self.assertEqual(len(st["recent"]), 1)
        self.assertEqual(st["queue"][0]["id"], first["id"])
        self.assertEqual(st["queue"][-1]["id"], second["id"])
        sid = st["recent"][0]["id"]
        self.assertEqual(st["recent"][0]["started_at"], "2026-12-01T06:00:00-06:00")
        res, sets = rows(sid)
        self.assertEqual(res[main["id"]], "changed")
        self.assertEqual(res[acc["id"]], "skipped")
        for e in other:  # blocks left out count as done as planned
            self.assertEqual(res[e["id"]], "as_planned")
            self.assertEqual(len([x for x in sets if x[0] == e["id"]]), e["sets"])
        self.assertEqual([x for x in sets if x[0] == main["id"]][-1], (main["id"], 2, main["weight"] + 10))
        self.assertFalse([x for x in sets if x[0] == acc["id"]])
        # Plan weights never change on their own.
        self.assertEqual(st["queue"][-1]["exercises"][0]["weight"], main["weight"])
        # Edit: "changed" to exactly the plan is stored as planned; queue does not move again.
        same = [s.SetV(reps=main["reps"], weight=main["weight"])] * main["sets"]
        st = s.log(s.LogIn(client_id="abcdefgh-2", workout_id=second["id"], session_id=sid,
                           blocks=[s.BlockIn(exercise_id=main["id"], status="changed", sets=same)]))
        self.assertEqual(len(st["recent"]), 1)
        self.assertEqual(st["queue"][-1]["id"], second["id"])
        res, _ = rows(sid)
        self.assertEqual(set(res.values()), {"as_planned"})
        with self.assertRaises(HTTPException):  # changed needs sets
            s.log(s.LogIn(client_id="abcdefgh-3", workout_id=first["id"], blocks=[s.BlockIn(exercise_id=first["exercises"][0]["id"], status="changed")]))
        with self.assertRaises(HTTPException):  # exercise from another workout
            s.log(s.LogIn(client_id="abcdefgh-4", workout_id=first["id"], blocks=[s.BlockIn(exercise_id=main["id"], status="skipped")]))
        st = s.skip(s.SkipIn(workout_id=first["id"], note="sick"))
        self.assertEqual(st["queue"][-1]["id"], first["id"])
        self.assertEqual(st["recent"][0]["note"], "sick")


    def test_today(self):
        q = s.get_state()["queue"]
        date = datetime.now(ZoneInfo("America/Chicago")).date().isoformat()
        Path(CAL).write_text(json.dumps([{"date": date, "workout": q[1]["name"], "runs": ["2 mi easy"]}]))
        t = s.get_state()["today"]
        self.assertEqual((t["workout_id"], t["runs"]), (q[1]["id"], ["2 mi easy"]))
        self.assertNotEqual(t["logged"], "done")
        s.log(s.LogIn(client_id="today-0001", workout_id=q[1]["id"], blocks=[]))
        self.assertEqual(s.get_state()["today"]["logged"], "done")
        Path(CAL).write_text("[]")
        self.assertIsNone(s.get_state()["today"]["workout_id"])
        os.remove(CAL)
        self.assertIsNone(s.get_state()["today"])


    def test_runs(self):
        self.assertEqual(s.runs()["runs"], [])
        RUNDIR.mkdir(exist_ok=True)
        a = {"id": 1, "start": "2026-12-30 08:00:00", "pace_s": 600}
        b = {"id": 2, "start": "2026-12-31 08:00:00", "pace_s": 540}
        (RUNDIR / "trends.json").write_text(json.dumps({"runs": [a, b], "weeks": []}))
        for r in (a, b):
            (RUNDIR / f"{r['id']}.json").write_text(json.dumps(r))
        (RUNDIR / "2.notes.json").write_text(json.dumps({"headline": "Hard, not easy", "stats": []}))
        out = s.runs()
        self.assertEqual([r["id"] for r in out["runs"]], [2, 1])
        self.assertEqual(out["runs"][0]["headline"], "Hard, not easy")
        one = s.run(2)
        self.assertEqual(one["earlier"], [a])
        self.assertEqual(one["notes"]["headline"], "Hard, not easy")
        with self.assertRaises(HTTPException):
            s.run(3)


if __name__ == "__main__":
    unittest.main()
