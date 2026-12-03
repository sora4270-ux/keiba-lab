"""Record every completed refresh independently of forecast content changes."""
import datetime as dt
import json
from pathlib import Path
from inspect_nar_history import inspect
import subprocess
import sys

DATA = Path('data/auto/nar_predictions.json')
HEALTH = Path('data/auto/nar_health.json')


def timestamp():
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds')


def observed_gap(previous, completed, success):
    """Track completed-success gaps during the JST 06:00–23:00 window.

    Counts observed gaps, not scheduled events or proven downtime. Do not
    double-count failures or include overnight scheduled downtime.
    """
    try:
        now = dt.datetime.fromisoformat(completed)
        if now.utcoffset() is None:
            raise ValueError("naive completion")
        now = now.astimezone(dt.timezone(dt.timedelta(hours=9)))
    except (TypeError, ValueError):
        return None
    day = now.date().isoformat()
    old = previous.get("success_gap")
    old = old if isinstance(old, dict) and old.get("date_jst") == day else {}
    report = {"date_jst": day, "observed_intervals": old.get("observed_intervals", 0),
              "gaps_over_15m": old.get("gaps_over_15m", 0),
              "max_gap_seconds": old.get("max_gap_seconds"), "last_gap_seconds": old.get("last_gap_seconds")}
    if not success:
        return report
    try:
        last = dt.datetime.fromisoformat(previous.get("last_success_at"))
        if last.utcoffset() is None:
            raise ValueError("naive previous success")
        last = last.astimezone(now.tzinfo)
        opening = now.replace(hour=6, minute=0, second=0, microsecond=0)
        closing = opening.replace(hour=23)
        if last >= now or now <= opening or last >= closing:
            return report
        seconds = int((min(now, closing) - max(last, opening)).total_seconds())
        if seconds <= 0:
            return report
    except (TypeError, ValueError):
        return report
    report["observed_intervals"] += 1
    report["last_gap_seconds"] = seconds
    report["max_gap_seconds"] = max(report["max_gap_seconds"] or 0, seconds)
    report["gaps_over_15m"] += int(seconds > 900)
    return report


def run_refresh(data=DATA, health=HEALTH, run=subprocess.run, clock=timestamp):
    try:
        previous = json.loads(health.read_text(encoding='utf-8'))
        if not isinstance(previous, dict):
            previous = {}
    except (OSError, ValueError):
        previous = {}
    before = data.read_bytes() if data.exists() else None
    history_problem = None
    if before is not None:
        if not before.strip():
            history_problem = 'empty_forecast_history'
        else:
            try:
                existing = json.loads(before)
                if not isinstance(existing, dict) or not isinstance(existing.get('races'), list):
                    history_problem = 'invalid_forecast_history'
            except (UnicodeDecodeError, ValueError):
                history_problem = 'invalid_forecast_history'
    attempt = clock()
    code, error = 1, None
    try:
        if history_problem:
            error = history_problem
        else:
            result = run([sys.executable, 'scripts/update_nar.py'], check=False, timeout=900)
            code = result.returncode
            if code not in (0, 2):
                error = 'refresh_failed'
            else:
                payload = json.loads(data.read_text(encoding='utf-8'))
                if payload.get('schema_version') != 1 or not isinstance(payload.get('races'), list):
                    raise ValueError('Invalid forecast output')
                if code == 2:
                    if (payload.get('refresh_diagnostics') or {}).get('entry_source') != 'monthly_results_only':
                        raise ValueError('Unverified partial refresh')
                    error = 'daily_unavailable_monthly_reconciled'
    except subprocess.TimeoutExpired:
        error = 'timeout'
    except (OSError, ValueError):
        error = 'invalid_output_or_execution'
    success = code == 0 and error is None
    partial = code == 2 and error == 'daily_unavailable_monthly_reconciled'
    completed = clock()
    history_meta = inspect(data)
    record = {
        'schema_version': 1,
        'last_attempt_at': attempt,
        'completed_at': completed,
        'last_success_at': completed if success else previous.get('last_success_at'),
        'last_failure_at': previous.get('last_failure_at') if success else completed,
        'consecutive_failures': 0 if success else int(previous.get('consecutive_failures', 0)) + 1,
        'status': 'success' if success else 'failed',
        'content_changed': data.read_bytes() != before if success or partial else None,
        'odds_status': payload.get('odds_feed', {}).get('status', 'unknown') if success or partial else 'unknown',
        'settlement_recovery': partial,
        # Never publish exception strings, request URLs, or credentials.
        'error_code': error,
        'history_status': history_meta['status'],
        'frozen_forecast_count': history_meta['frozen_count'],
        'success_gap': observed_gap(previous, completed, success),
    }
    health.parent.mkdir(parents=True, exist_ok=True)
    temp = health.with_suffix('.tmp')
    temp.write_text(json.dumps(record, ensure_ascii=False, separators=(',', ':')) + '\n', encoding='utf-8')
    temp.replace(health)
    print('NAR refresh:', record['status'], 'consecutive failures:', record['consecutive_failures'])
    return 0 if success else 1


if __name__ == '__main__':
    sys.exit(run_refresh())
