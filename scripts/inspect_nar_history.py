#!/usr/bin/env python3
"""Print non-sensitive NAR history diagnostics; never rewrite predictions."""
import json
import datetime as dt
from pathlib import Path

PATH = Path("data/auto/nar_predictions.json")


def daily_audit(data):
    """Read-only quality diagnostics, not a betting or ROI report."""
    groups = {}
    seen = set()
    duplicates = 0
    invalid_rows = 0
    def group(record):
        day, venue = record.get("date"), record.get("venue")
        if not isinstance(day, str) or not isinstance(venue, str):
            return None
        return groups.setdefault((day, venue), dict(
            scheduled=0, frozen=0, missing_forecast=0, valid_prelock=0,
            early_snapshot=0, invalid_timestamps=0, after_start_snapshot=0,
            result_present=0, result_missing=0, payout_missing=0,
            dead_heat=0, market_missing=0))
    def timestamp(value):
        parsed = dt.datetime.fromisoformat(value)
        if parsed.utcoffset() is None:
            raise ValueError("naive timestamp")
        return parsed
    for r in data["races"]:
        if not isinstance(r, dict) or not isinstance(r.get("id"), str):
            invalid_rows += 1
            continue
        if r["id"] in seen:
            duplicates += 1
            continue
        seen.add(r["id"])
        g = group(r)
        if g is None:
            invalid_rows += 1
            continue
        g["frozen"] += 1
        try:
            start = timestamp(r["start_at"])
            cutoff = timestamp(r["cutoff_at"])
            predicted = timestamp(r["predicted_at"])
            locked = timestamp(r["locked_at"])
            if predicted >= start or locked >= start:
                g["after_start_snapshot"] += 1
            if cutoff != start - dt.timedelta(minutes=15) or not predicted == locked < cutoff:
                g["invalid_timestamps"] += 1
            else:
                g["valid_prelock"] += 1
                if cutoff - predicted > dt.timedelta(minutes=15):
                    g["early_snapshot"] += 1
        except (KeyError, ValueError, TypeError, OverflowError):
            g["invalid_timestamps"] += 1
        result = r.get("result")
        if isinstance(result, list) and len(result) == 3 and len(set(str(x) for x in result)) == 3:
            g["result_present"] += 1
            payouts = r.get("payouts")
            if not isinstance(payouts, dict) or not all(
                isinstance(payouts.get(k), (int, float)) and not isinstance(payouts.get(k), bool)
                and payouts[k] > 0 for k in ("win", "quinella", "exacta", "trio", "trifecta")
            ):
                g["payout_missing"] += 1
        else:
            g["result_missing"] += 1
        if r.get("result_alternatives"):
            g["dead_heat"] += 1
        market = r.get("market_at_lock")
        if not isinstance(market, dict) or not market.get("horses"):
            g["market_missing"] += 1
    scheduled = set()
    schedule = data.get("schedule", [])
    if isinstance(schedule, list):
        for r in schedule:
            if not isinstance(r, dict) or not isinstance(r.get("id"), str) or r["id"] in scheduled:
                continue
            scheduled.add(r["id"])
            g = group(r)
            if g is not None:
                g["scheduled"] += 1
                if r["id"] not in seen:
                    g["missing_forecast"] += 1
    return {
        "duplicate_frozen_ids": duplicates, "invalid_rows": invalid_rows,
        "schedule_count": len(scheduled),
        "by_date_venue": [{"date": day, "venue": venue, **g}
                          for (day, venue), g in sorted(groups.items(), reverse=True)[:30]],
        "note": "Latest 30 date/venue groups; schedule is retained subset, missing forecasts may be future races; timestamp checks are not independent proof; payout presence is not verified settlement."
    }


def inspect(path=PATH):
    if not path.exists():
        return {"status": "missing", "bytes": 0, "frozen_count": None}
    size = path.stat().st_size
    if size == 0:
        return {"status": "empty", "bytes": size, "frozen_count": None}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (UnicodeError, ValueError):
        return {"status": "invalid_json", "bytes": size, "frozen_count": None}
    if not isinstance(data, dict) or not isinstance(data.get("races"), list):
        return {"status": "invalid_schema", "bytes": size, "frozen_count": None}
    return {"status": "valid", "bytes": size, "frozen_count": len(data["races"]),
            "draft_count": len(data.get("drafts", [])) if isinstance(data.get("drafts", []), list) else None}


if __name__ == "__main__":
    meta = inspect()
    if meta["status"] == "valid":
        meta["daily_audit"] = daily_audit(json.loads(PATH.read_text(encoding="utf-8")))
    print(json.dumps(meta, ensure_ascii=False))
