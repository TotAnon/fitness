import os, tempfile, unittest
from pathlib import Path
os.environ["FIT_DB"] = os.path.join(tempfile.mkdtemp(), "t.db")
os.environ["FIT_PLAN"] = str(Path(__file__).parent / "sample-plan.json")
import server as s
from fastapi import HTTPException


class T(unittest.TestCase):
    def test_rule(self):
        ok = [(4, 225, 4)] * 4
        nw = lambda sets, feel="easy", back="ok": s.next_weight(225, 10, 4, sets, feel, back)[0]
        self.assertEqual(nw(ok), 235)
        self.assertEqual(nw(ok, "hard"), 225)
        self.assertEqual(nw(ok, back="worse"), 225)
        self.assertEqual(nw(ok[:3] + [(3, 225, 4)]), 225)
        self.assertEqual(nw(ok[:3]), 225)
        self.assertEqual(nw([(4, 185, 4)] * 4), 210)
        self.assertEqual(nw([]), 225)

    def test_flow(self):
        st = s.get_state()
        first, second = st["queue"][:2]
        # Swapping keeps the original lift next in line.
        a = s.start(s.WorkoutRef(workout_id=second["id"]))["active"]
        with self.assertRaises(HTTPException):
            s.start(s.WorkoutRef(workout_id=first["id"]))
        with self.assertRaises(HTTPException):
            s.finish(s.FinishIn(session_id=a["id"], feel="easy", back="ok"))
        main, acc = second["exercises"][:2]
        for n in range(1, main["sets"] + 1):
            for _ in range(2):  # resending must not duplicate
                s.log_set(s.SetIn(session_id=a["id"], exercise_id=main["id"], set_no=n, reps=main["reps"], weight=main["weight"]))
        s.log_set(s.SetIn(session_id=a["id"], exercise_id=acc["id"], set_no=1, reps=8, weight=50))
        self.assertEqual(len(s.get_state()["active"]["sets"]), main["sets"] + 1)
        st = s.finish(s.FinishIn(session_id=a["id"], feel="easy", back="ok"))
        self.assertIsNone(st["active"])
        self.assertEqual(st["queue"][0]["id"], first["id"])
        ex = st["queue"][-1]["exercises"]
        self.assertEqual((ex[0]["weight"], ex[1]["weight"]), (main["weight"] + main["step"], 50))
        with self.assertRaises(HTTPException):
            s.log_set(s.SetIn(session_id=a["id"], exercise_id=acc["id"], set_no=2, reps=8, weight=50))
        self.assertEqual(s.skip(s.WorkoutRef(workout_id=first["id"]))["queue"][-1]["id"], first["id"])


if __name__ == "__main__":
    unittest.main()
