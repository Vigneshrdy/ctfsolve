"""Run metadata and the benchmark cleanup classifier. Temp dirs only; the real data/bench is never touched."""

import contextlib
import io
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ctfsolve import runmeta


def _ago(days: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")


class RunMetaTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "bench"
        self.root.mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    def mkrun(self, name: str, status: str | None, finished_days_ago: int | None = None,
            started_days_ago: int = 0) -> Path:
        d = self.root / name
        d.mkdir()
        (d / "trials.jsonl").write_text('{"status": "solved"}\n')
        if status is not None:
            rec = {"schema": 1, "name": name, "status": status, "started_at": _ago(started_days_ago + 1),
                   "finished_at": None if finished_days_ago is None else _ago(finished_days_ago),
                   "planned_trials": 1, "recorded_trials": 1, "config": name}
            (d / "run.json").write_text(json.dumps(rec))
        return d

    def decisions(self, days: int = 30) -> dict:
        return {r["name"]: r["decision"] for r in runmeta.classify(self.root, days)}

    def test_no_run_json_is_unknown(self):
        self.mkrun("old", None)
        rec = runmeta.read(self.root / "old")
        self.assertEqual(rec["status"], "unknown")
        self.assertEqual(rec["reason"], "no run metadata (pre-metadata run)")
        self.assertEqual(self.decisions(), {"old": "keep-unknown"})

    def test_unreadable_run_json_is_unknown(self):
        d = self.mkrun("broken", None)
        (d / "run.json").write_text("{not json")
        rec = runmeta.read(d)
        self.assertEqual(rec["status"], "unknown")
        self.assertIn("unreadable run metadata", rec["reason"])
        self.assertEqual(self.decisions(), {"broken": "keep-unknown"})

    def test_active_is_never_deleted_even_if_old(self):
        self.mkrun("live", "active", started_days_ago=400)
        self.assertEqual(self.decisions(), {"live": "keep-active"})

    def test_interrupted_is_never_deleted_even_if_old(self):
        self.mkrun("cut", "interrupted", finished_days_ago=400)
        self.assertEqual(self.decisions(), {"cut": "keep-incomplete"})

    def test_newest_completed_is_kept_even_when_old(self):
        self.mkrun("only", "completed", finished_days_ago=400)
        self.assertEqual(self.decisions(), {"only": "keep-newest-completed"})

    def test_older_completed_beyond_days_is_delete_candidate(self):
        self.mkrun("new", "completed", finished_days_ago=1)
        self.mkrun("stale", "completed", finished_days_ago=90)
        self.assertEqual(self.decisions(), {"new": "keep-newest-completed", "stale": "delete-candidate"})

    def test_recent_completed_is_kept(self):
        self.mkrun("new", "completed", finished_days_ago=1)
        self.mkrun("recent", "completed", finished_days_ago=5)
        self.assertEqual(self.decisions(), {"new": "keep-newest-completed", "recent": "keep-recent"})

    def test_newest_is_chosen_by_finished_at_not_directory_name(self):
        self.mkrun("zzz-old", "completed", finished_days_ago=50)
        self.mkrun("aaa-new", "completed", finished_days_ago=2)
        self.assertEqual(runmeta.newest_completed(sorted(self.root.iterdir())), self.root / "aaa-new")

    def test_classify_is_read_only(self):
        self.mkrun("stale", "completed", finished_days_ago=90)
        self.mkrun("new", "completed", finished_days_ago=1)
        before = sorted(p.name for p in self.root.iterdir())
        runmeta.classify(self.root, 30)
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), before)
        self.assertTrue((self.root / "stale" / "trials.jsonl").exists())

    def test_apply_removes_only_delete_candidates(self):
        self.mkrun("new", "completed", finished_days_ago=1)
        self.mkrun("stale", "completed", finished_days_ago=90)
        self.mkrun("live", "active", started_days_ago=400)
        self.mkrun("cut", "interrupted", finished_days_ago=400)
        self.mkrun("legacy", None)
        removed = runmeta.apply_deletions(runmeta.classify(self.root, 30))
        self.assertEqual(removed, [str(self.root / "stale")])
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), ["cut", "legacy", "live", "new"])

    def test_cli_dry_run_does_not_delete(self):
        self.mkrun("stale", "completed", finished_days_ago=90)
        self.mkrun("new", "completed", finished_days_ago=1)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(runmeta.main(["classify", "--root", str(self.root), "--older-than-days", "30"]), 0)
        printed = json.loads(out.getvalue())
        self.assertEqual(printed["removed"], [])
        self.assertTrue((self.root / "stale").is_dir())

    def test_write_start_then_finish_records_completion(self):
        d = self.root / "fresh"
        d.mkdir()
        (d / "trials.jsonl").write_text('{"a": 1}\n{"a": 2}\n')
        runmeta.write_start(d, "fresh", 2)
        self.assertEqual(runmeta.read(d)["status"], "active")
        runmeta.finish(d, True)
        rec = runmeta.read(d)
        self.assertEqual((rec["status"], rec["planned_trials"], rec["recorded_trials"]), ("completed", 2, 2))
        self.assertIsNotNone(rec["finished_at"])

    def test_finish_without_complete_marks_interrupted(self):
        d = self.root / "partial"
        d.mkdir()
        runmeta.write_start(d, "partial", 3)
        runmeta.finish(d, False)
        self.assertEqual(runmeta.read(d)["status"], "interrupted")


if __name__ == "__main__":
    unittest.main()
