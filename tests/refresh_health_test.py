import datetime as dt
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from refresh_nar import run_refresh, observed_gap


class RefreshHealthTest(unittest.TestCase):
    def test_gap_tracking_counts_only_observed_success_intervals(self):
        first = {"last_success_at": "2026-12-01T09:12:00+09:00"}
        gap = observed_gap(first, "2026-12-01T12:02:00+09:00", True)
        self.assertEqual(gap["max_gap_seconds"], 10200)
        self.assertEqual(gap["gaps_over_15m"], 1)
        previous = {"last_success_at": "2026-12-01T12:02:00+09:00",
                    "success_gap": gap}
        self.assertEqual(observed_gap(previous, "2026-12-01T12:10:00+09:00", False), gap)
        next_gap = observed_gap(previous, "2026-12-01T12:07:00+09:00", True)
        self.assertEqual(next_gap["last_gap_seconds"], 300)
        self.assertEqual(next_gap["max_gap_seconds"], 10200)
        self.assertEqual(next_gap["gaps_over_15m"], 1)

    def test_gap_tracking_clips_off_hours_and_resets_day(self):
        prev = {"last_success_at": "2026-12-01T22:55:00+09:00"}
        gap = observed_gap(prev, "2026-12-01T23:04:00+09:00", True)
        self.assertEqual(gap["last_gap_seconds"], 300)
        gap = observed_gap({"last_success_at": "2026-12-01T23:04:00+09:00",
                            "success_gap": gap}, "2026-12-02T06:08:00+09:00", True)
        self.assertEqual(gap["date_jst"], "2026-12-02")
        self.assertEqual(gap["last_gap_seconds"], 480)
        self.assertEqual(gap["observed_intervals"], 1)
        self.assertEqual(gap["gaps_over_15m"], 0)
        self.assertIsNone(observed_gap({}, "2026-12-02T06:08:00+09:00", True)["max_gap_seconds"])

    def test_failure_recovery_unchanged_and_odds_partial(self):
        with tempfile.TemporaryDirectory() as folder:
            data, health = Path(folder) / 'predictions.json', Path(folder) / 'health.json'
            payload = {'schema_version': 1, 'races': [{'tickets': [[1, 2, 3]]}],
                       'odds_feed': {'status': 'unavailable'}}
            data.write_text(json.dumps(payload))
            frozen = data.read_bytes()
            moment = dt.datetime(2026, 11, 18, tzinfo=dt.timezone.utc)
            def clock():
                nonlocal moment
                moment += dt.timedelta(minutes=1)
                return moment.isoformat()
            def refresh(runner):
                code = run_refresh(data, health, runner, clock)
                return code, json.loads(health.read_text())
            code, first = refresh(Mock(return_value=subprocess.CompletedProcess([], 0)))
            self.assertEqual(code, 0)
            self.assertFalse(first['content_changed'])
            self.assertEqual(first['frozen_forecast_count'], 1)
            self.assertEqual(first['history_status'], 'valid')
            self.assertEqual(first['odds_status'], 'unavailable')
            for count in (1, 2):
                code, failed = refresh(Mock(return_value=subprocess.CompletedProcess([], 1)))
                self.assertEqual(code, 1)
                self.assertEqual(failed['consecutive_failures'], count)
                self.assertEqual(failed['last_success_at'], first['last_success_at'])
                self.assertIsNone(failed['content_changed'])
            code, recovered = refresh(Mock(return_value=subprocess.CompletedProcess([], 0)))
            self.assertEqual(code, 0)
            self.assertEqual(recovered['consecutive_failures'], 0)
            self.assertGreater(recovered['last_success_at'], first['last_success_at'])
            self.assertEqual(recovered['last_failure_at'], failed['last_failure_at'])
            self.assertEqual(data.read_bytes(), frozen)
            def changed(*args, **kwargs):
                data.write_text(json.dumps({**payload, 'odds_feed': {'status': 'available'}}))
                return subprocess.CompletedProcess([], 0)
            _, updated = refresh(changed)
            self.assertTrue(updated['content_changed'])
            self.assertEqual(updated['odds_status'], 'available')

    def test_monthly_settlement_recovery_never_marks_live_feed_healthy(self):
        with tempfile.TemporaryDirectory() as folder:
            data, health = Path(folder) / 'predictions.json', Path(folder) / 'health.json'
            original = {'schema_version': 1, 'races': []}
            data.write_text(json.dumps(original))
            health.write_text(json.dumps({'last_success_at': '2026-12-03T09:34:28+00:00'}))
            def partial(*args, **kwargs):
                data.write_text(json.dumps({**original,
                    'refresh_diagnostics': {'entry_source': 'monthly_results_only'},
                    'odds_feed': {'status': 'unavailable'}}))
                return subprocess.CompletedProcess([], 2)
            self.assertEqual(run_refresh(data, health, partial), 1)
            record = json.loads(health.read_text())
            self.assertTrue(record['settlement_recovery'])
            self.assertTrue(record['content_changed'])
            self.assertEqual(record['status'], 'failed')
            self.assertEqual(record['odds_status'], 'unavailable')
            self.assertEqual(record['error_code'], 'daily_unavailable_monthly_reconciled')
            self.assertEqual(record['last_success_at'], '2026-12-03T09:34:28+00:00')

    def test_empty_history_is_reported_without_running_update(self):
        with tempfile.TemporaryDirectory() as folder:
            data, health = Path(folder) / 'predictions.json', Path(folder) / 'health.json'
            data.write_text('', encoding='utf-8')
            runner = Mock()
            self.assertEqual(run_refresh(data, health, runner), 1)
            runner.assert_not_called()
            self.assertEqual(json.loads(health.read_text())['error_code'],
                             'empty_forecast_history')
            self.assertEqual(json.loads(health.read_text())['history_status'], 'empty')
            self.assertIsNone(json.loads(health.read_text())['frozen_forecast_count'])
            self.assertEqual(data.read_text(), '')

    def test_corrupt_history_is_reported_without_running_update(self):
        with tempfile.TemporaryDirectory() as folder:
            data, health = Path(folder) / 'predictions.json', Path(folder) / 'health.json'
            data.write_text('{broken', encoding='utf-8')
            runner = Mock()
            self.assertEqual(run_refresh(data, health, runner), 1)
            runner.assert_not_called()
            self.assertEqual(json.loads(health.read_text())['error_code'],
                             'invalid_forecast_history')

    def test_timeout_and_invalid_output(self):
        with tempfile.TemporaryDirectory() as folder:
            data, health = Path(folder) / 'predictions.json', Path(folder) / 'health.json'
            for runner in (Mock(side_effect=subprocess.TimeoutExpired('private-url', 900)),
                           Mock(return_value=subprocess.CompletedProcess([], 0))):
                self.assertEqual(run_refresh(data, health, runner), 1)
                record = json.loads(health.read_text())
                self.assertEqual(record['status'], 'failed')
                self.assertIsNone(record['last_success_at'])
                self.assertNotIn('private-url', health.read_text())


if __name__ == '__main__':
    unittest.main()
