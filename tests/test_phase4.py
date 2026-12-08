"""Phase 4 regression tests: platform-id runtime map, and harness fixes (added below as each lands)."""

import json
import tempfile
import unittest
from pathlib import Path

from ctfsolve.meta import ChallengeMeta
from ctfsolve.platform_ids import read_map, write_map

ROOT = Path(__file__).resolve().parent.parent
LAB = ROOT / "lab"


class PlatformIdTest(unittest.TestCase):
    def test_definitions_carry_no_platform_id(self):
        # challenge definitions must stay deterministic: no platform-assigned ids committed
        for p in sorted(LAB.glob("lab-*/challenge.json")):
            self.assertNotIn("platform_id", json.loads(p.read_text()), p)

    def test_load_rejects_platform_id_inside_definition(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "challenge.json"
            p.write_text(json.dumps({"id": "x-1", "name": "X", "category": "misc",
                                     "description": "d", "platform_id": "7"}))
            with self.assertRaises(ValueError):
                ChallengeMeta.load(p)

    def test_load_takes_platform_id_from_runtime_map(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "challenge.json"
            p.write_text(json.dumps({"id": "x-1", "name": "X", "category": "misc", "description": "d"}))
            self.assertIsNone(ChallengeMeta.load(p).platform_id)
            self.assertEqual(ChallengeMeta.load(p, platform_ids={"x-1": "42"}).platform_id, "42")

    def test_map_round_trip_and_missing_file(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "runtime" / "platform_ids.json"
            self.assertEqual(read_map(path), {})
            write_map(path, {"lab-02": "2", "lab-01": "1"})
            self.assertEqual(read_map(path), {"lab-01": "1", "lab-02": "2"})
            self.assertEqual(list(json.loads(path.read_text())), ["lab-01", "lab-02"])  # sorted, stable


if __name__ == "__main__":
    unittest.main()
