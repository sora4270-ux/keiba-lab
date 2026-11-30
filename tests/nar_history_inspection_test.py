import json
import sys
import tempfile
import unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from inspect_nar_history import inspect, daily_audit, contextual_accuracy


class HistoryInspectionTests(unittest.TestCase):
    def test_missing(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(inspect(Path(d) / "none.json")["status"], "missing")

    def test_empty(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "history.json"
            path.write_text("")
            self.assertEqual(inspect(path)["status"], "empty")

    def test_valid_counts_without_mutation(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "history.json"
            value = {"races": [{"id": "one"}], "drafts": [{}, {}]}
            path.write_text(json.dumps(value))
            before = path.read_bytes()
            self.assertEqual(inspect(path)["frozen_count"], 1)
            self.assertEqual(inspect(path)["draft_count"], 2)
            self.assertEqual(path.read_bytes(), before)

    def test_invalid_json(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "history.json"
            path.write_text("{")
            self.assertEqual(inspect(path)["status"], "invalid_json")

    def test_invalid_schema(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "history.json"
            path.write_text('{"races":{}}')
            self.assertEqual(inspect(path)["status"], "invalid_schema")


    def test_daily_audit_distinguishes_timing_and_missing_results(self):
        good = dict(id="nar-a", date="2026-11-30", venue="大井",
                    start_at="2026-11-30T16:00:00+09:00",
                    cutoff_at="2026-11-30T15:45:00+09:00",
                    predicted_at="2026-11-30T15:40:00+09:00",
                    locked_at="2026-11-30T15:40:00+09:00",
                    result=[1, 2, 3], payouts={"win": 200},
                    market_at_lock={"horses": [{"no": 1}]})
        late = dict(good, id="nar-b", predicted_at="2026-11-30T16:01:00+09:00",
                    locked_at="2026-11-30T16:01:00+09:00", result=None,
                    market_at_lock=None)
        early = dict(good, id="nar-c", predicted_at="2026-11-30T15:10:00+09:00",
                     locked_at="2026-11-30T15:10:00+09:00",
                     result_alternatives=[[1, 3, 2]])
        missing = dict(good, id="nar-d")
        data = {"races": [good, late, early, good], "schedule": [good, late, early, missing, missing]}
        before = json.dumps(data)
        audit = daily_audit(data)
        g = audit["by_date_venue"][0]
        self.assertEqual(audit["duplicate_frozen_ids"], 1)
        self.assertEqual(g["scheduled"], 4)
        self.assertEqual(g["frozen"], 3)
        self.assertEqual(g["missing_forecast"], 1)
        self.assertEqual(g["valid_prelock"], 2)
        self.assertEqual(g["early_snapshot"], 1)
        self.assertEqual(g["invalid_timestamps"], 1)
        self.assertEqual(g["after_start_snapshot"], 1)
        self.assertEqual(g["result_present"], 2)
        self.assertEqual(g["result_missing"], 1)
        self.assertEqual(g["payout_missing"], 2)
        self.assertEqual(g["dead_heat"], 1)
        self.assertEqual(g["market_missing"], 1)
        self.assertEqual(json.dumps(data), before)

    def test_daily_audit_handles_missing_timestamps(self):
        result = daily_audit({"races": [{"id": "nar-a", "date": "2026-11-30", "venue": "帯広"}]})
        self.assertEqual(result["by_date_venue"][0]["invalid_timestamps"], 1)
        self.assertEqual(result["by_date_venue"][0]["result_missing"], 1)
        self.assertEqual(result["schedule_count"], 0)


    def test_contextual_accuracy_paired_and_no_postlock(self):
        good = dict(id="nar-test", venue="大井",
                    start_at="2026-11-30T16:00:00+09:00",
                    cutoff_at="2026-11-30T15:45:00+09:00",
                    predicted_at="2026-11-30T15:40:00+09:00",
                    locked_at="2026-11-30T15:40:00+09:00",
                    settled_at="2026-11-30T16:10:00+09:00",
                    result=[2, 1, 3], ranking=[{"no": i} for i in (1, 2, 3)],
                    feature_validation={"contextual_form": {
                        "version": "contextual_form_v1", "status": "ready",
                        "market_available": True, "probabilities": [
                            {"no": 1, "baseline": .5, "candidate": .3},
                            {"no": 2, "baseline": .3, "candidate": .5},
                            {"no": 3, "baseline": .2, "candidate": .2}]}})
        late = dict(good, id="nar-late", locked_at=good["cutoff_at"])
        report = contextual_accuracy({"races": [good, late]})
        paired = report["groups"]["all"]
        self.assertEqual(paired["races"], 1)
        self.assertEqual(paired["baseline"]["win_rate_pct"], 0)
        self.assertEqual(paired["candidate"]["win_rate_pct"], 100)
        self.assertLess(paired["candidate"]["log_loss"], paired["baseline"]["log_loss"])
        self.assertEqual(report["skipped"]["missing_or_invalid"], 1)
        self.assertEqual(contextual_accuracy({"races": [good, good]})["groups"], {})


if __name__ == "__main__":
    unittest.main()
