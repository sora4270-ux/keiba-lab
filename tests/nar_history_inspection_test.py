import json
import sys
import tempfile
import unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from inspect_nar_history import inspect, daily_audit, contextual_accuracy, market_benchmark, feature_coverage, calibration_holdout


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

    def test_five_and_fifteen_minute_cutoffs(self):
        base = dict(id="legacy", date="2026-11-30", venue="大井",
                    start_at="2026-11-30T16:00:00+09:00",
                    cutoff_at="2026-11-30T15:45:00+09:00",
                    predicted_at="2026-11-30T15:40:00+09:00",
                    locked_at="2026-11-30T15:40:00+09:00")
        current = dict(base, id="current", cutoff_at="2026-11-30T15:55:00+09:00",
                       predicted_at="2026-11-30T15:53:00+09:00",
                       locked_at="2026-11-30T15:53:00+09:00")
        wrong = dict(current, id="wrong", cutoff_at="2026-11-30T15:56:00+09:00")
        late = dict(current, id="late", locked_at=current["cutoff_at"],
                    predicted_at=current["cutoff_at"])
        g = daily_audit({"races":[base,current,wrong,late]})["by_date_venue"][0]
        self.assertEqual(g["valid_prelock"], 2)
        self.assertEqual(g["cutoff_5m"], 1)
        self.assertEqual(g["cutoff_15m"], 1)
        self.assertEqual(g["invalid_timestamps"], 2)

    def test_dead_heat_payout_map_coverage(self):
        r = {"id":"tie", "date":"2026-12-01", "venue":"金沢",
             "result":[5,10,2], "result_alternatives":[[5,10,2],[10,5,2]],
             "payouts_by_ticket":{"win":{"5":100,"10":120},
                  "quinella":{"5-10":290},"exacta":{"5-10":290,"10-5":330},
                  "trio":{"2-5-10":370},"trifecta":{"5-10-2":670,"10-5-2":860}}}
        g = daily_audit({"races":[r]})["by_date_venue"][0]
        self.assertEqual(g["dead_heat"], 1)
        self.assertEqual(g["result_present"], 1)
        self.assertEqual(g["payout_missing"], 0)
        incomplete = dict(r, payouts_by_ticket={**r["payouts_by_ticket"], "win":{"5":100}})
        self.assertEqual(daily_audit({"races":[incomplete]})["by_date_venue"][0]["payout_missing"], 1)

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


    def test_calibration_holdout_has_strict_date_boundary(self):
        import datetime as dt
        tz = dt.timezone(dt.timedelta(hours=9))
        rows = []
        for day in range(1, 21):
            start = dt.datetime(2026, 11, day, 16, tzinfo=tz)
            for _ in range(20):
                rows.append((start, start+dt.timedelta(minutes=10), "大井",
                             [1,2,3], [.6,.3,.1], [.2,.7,.1], [2,1,3]))
        before = repr(rows)
        result = calibration_holdout(rows)
        self.assertEqual(result["validation_start"], "2026-11-15")
        self.assertEqual(result["training_races"], 280)
        self.assertEqual(result["validation_races"], 120)
        self.assertEqual(result["market_weight"], 1.)
        self.assertLess(result["validation"]["candidate"]["log_loss"],
                        result["validation"]["model"]["log_loss"])
        self.assertFalse(result["production_changed"])
        self.assertEqual(repr(rows), before)
        # Changing only validation labels cannot change the chosen parameters.
        changed = [r[:-1]+([1,2,3],) if r[0].day >= 15 else r for r in rows]
        second = calibration_holdout(changed)
        self.assertEqual((second["market_weight"], second["probability_power"]),
                         (result["market_weight"], result["probability_power"]))
        self.assertEqual(calibration_holdout(rows[:20])["status"], "insufficient_data")

    def test_market_benchmark_and_feature_coverage(self):
        r = {"id":"audit-test","venue":"大井","start_at":"2026-11-30T16:00:00+09:00",
             "cutoff_at":"2026-11-30T15:45:00+09:00","predicted_at":"2026-11-30T15:40:00+09:00",
             "locked_at":"2026-11-30T15:40:00+09:00","settled_at":"2026-11-30T16:10:00+09:00",
             "result":[2,1,3],"ranking":[{"no":1,"win_probability":.5},
                  {"no":2,"win_probability":.3},{"no":3,"win_probability":.2}],
             "market_at_lock":{"updated_at":"2026-11-30T15:39:00+09:00",
                 "horses":[{"no":1,"odds":4},{"no":2,"odds":2},{"no":3,"odds":5}]},
             "entry_context_at_lock":{"horses":[{"no":1,"body_weight_kg":480,"body_weight_change_kg":0},
                                                 {"no":2,"body_weight_kg":None}]}}
        late = dict(r,id="late",locked_at=r["cutoff_at"])
        data = {"races":[r,late]}
        result = market_benchmark(data)
        self.assertEqual(result["groups"]["all"]["races"],1)
        self.assertEqual(result["groups"]["all"]["model"]["wins"],0)
        self.assertEqual(result["groups"]["all"]["market"]["wins"],1)
        self.assertEqual(result["excluded"]["invalid_timing"],1)
        coverage = feature_coverage(data)
        self.assertEqual(coverage["body_weight_any"],2)
        self.assertEqual(coverage["body_weight_all"],0)
        self.assertEqual(coverage["body_change_any"],2)
        self.assertEqual(coverage["five_run_ready"],0)

if __name__ == "__main__":
    unittest.main()
