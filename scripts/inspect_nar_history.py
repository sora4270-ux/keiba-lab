#!/usr/bin/env python3
"""Print non-sensitive NAR history diagnostics; never rewrite predictions."""
import json
import math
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
            cutoff_5m=0, cutoff_15m=0,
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
            if start - cutoff not in (dt.timedelta(minutes=5), dt.timedelta(minutes=15)) or not predicted == locked < cutoff:
                g["invalid_timestamps"] += 1
            else:
                g["valid_prelock"] += 1
                g["cutoff_5m" if start - cutoff == dt.timedelta(minutes=5) else "cutoff_15m"] += 1
                if cutoff - predicted > dt.timedelta(minutes=15):
                    g["early_snapshot"] += 1
        except (KeyError, ValueError, TypeError, OverflowError):
            g["invalid_timestamps"] += 1
        result = r.get("result")
        if isinstance(result, list) and len(result) == 3 and len(set(str(x) for x in result)) == 3:
            g["result_present"] += 1
            payouts = r.get("payouts")
            payouts = payouts if isinstance(payouts, dict) else {}
            alternatives = r.get("result_alternatives") or [result]
            ticket_payouts = r.get("payouts_by_ticket") or {}
            def positive(x):
                return isinstance(x, (int, float)) and not isinstance(x, bool) and x > 0
            def complete(bet, width, unordered=False):
                keys = {"-".join(map(str, sorted(o[:width]) if unordered else o[:width]))
                        for o in alternatives if isinstance(o, list) and len(o) == 3}
                if not keys:
                    return False
                amounts = ticket_payouts.get(bet, {})
                if bet in ticket_payouts:
                    return isinstance(amounts, dict) and all(positive(amounts.get(k)) for k in keys)
                return len(keys) == 1 and positive(payouts.get(bet))
            if not all(complete(*spec) for spec in (
                    ("win",1), ("quinella",2,True), ("exacta",2), ("trio",3,True), ("trifecta",3))):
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


def contextual_accuracy(data, field="contextual_form", version="contextual_form_v1"):
    """Compare the two frozen probability vectors on exactly the same races."""
    from collections import Counter
    counts = Counter(r.get("id") for r in data["races"] if isinstance(r, dict))
    groups = {}
    skipped = Counter()
    for r in data["races"]:
        try:
            if counts[r["id"]] != 1 or r.get("result_alternatives"):
                skipped["duplicate_or_dead_heat"] += 1
                continue
            s = r["feature_validation"][field]
            if s["version"] != version or s["status"] != "ready":
                skipped["not_ready"] += 1
                continue
            start, cutoff, predicted, locked, settled = [
                dt.datetime.fromisoformat(r[k]) for k in
                ("start_at", "cutoff_at", "predicted_at", "locked_at", "settled_at")]
            if not all(x.utcoffset() is not None for x in (start, cutoff, predicted, locked, settled)):
                raise ValueError("naive timestamp")
            if not (predicted <= locked < cutoff < start <= settled and
                    start - cutoff in (dt.timedelta(minutes=5), dt.timedelta(minutes=15))):
                raise ValueError("invalid chronology")
            rows = s["probabilities"]
            ids = [x["no"] for x in rows]
            result = r["result"]
            if len(result) != 3 or len(set(result)) != 3 or len(ids) < 3 or len(set(ids)) != len(ids):
                raise ValueError("invalid identities")
            if not set(result).issubset(ids) or set(ids) != {x["no"] for x in r["ranking"]}:
                skipped["unranked_result"] += 1
                continue
            values = {}
            for model in ("baseline", "candidate"):
                p = [float(x[model]) for x in rows]
                if not all(math.isfinite(v) and 0 <= v <= 1 for v in p) or abs(sum(p)-1) > 1e-6:
                    raise ValueError("invalid probabilities")
                top = ids[min(range(len(ids)), key=lambda i: (-p[i], ids[i]))]
                values[model] = (int(top == result[0]), int(top in result),
                                 -math.log(max(p[ids.index(result[0])], 1e-10)))
            for key in ("all", "venue:" + r["venue"], "market:" + ("present" if s["market_available"] else "missing")):
                g = groups.setdefault(key, {"races": 0, "baseline": [0, 0, 0.], "candidate": [0, 0, 0.]})
                g["races"] += 1
                for model, metrics in values.items():
                    g[model] = [a+b for a,b in zip(g[model], metrics)]
        except (KeyError, TypeError, ValueError, IndexError, AttributeError, OverflowError):
            skipped["missing_or_invalid"] += 1
    report = {}
    for key, g in groups.items():
        n = g["races"]
        report[key] = {"races": n}
        for model in ("baseline", "candidate"):
            win, top3, loss = g[model]
            report[key][model] = {"win_rate_pct": round(100*win/n, 2),
                                  "top3_rate_pct": round(100*top3/n, 2),
                                  "log_loss": round(loss/n, 6)}
    return {"groups": report, "skipped": dict(skipped),
            "note": "Prospective paired accuracy diagnostics only; timestamp checks are not independent authentication. No automatic promotion or ROI claim."}


def calibration_holdout(rows):
    """Train only on earlier settled races; evaluate untouched later dates.

    Shadow audit only: never changes archived or live forecasts.
    Rows: (start, settled, venue, ids, model probabilities, market probabilities, actual).
    """
    jst = dt.timezone(dt.timedelta(hours=9))
    days = sorted({row[0].astimezone(jst).date() for row in rows})
    report = {"status": "insufficient_data", "eligible_races": len(rows),
              "days": len(days), "production_changed": False}
    if len(days) < 10 or len(rows) < 250:
        return report
    boundary = dt.datetime.combine(days[int(len(days)*.7)], dt.time.min, tzinfo=jst)
    train = [r for r in rows if r[0] < boundary and r[1] < boundary]
    test = [r for r in rows if r[0] >= boundary]
    if len(train) < 150 or len(test) < 100:
        return report

    def vector(row, weight, power):
        model, market = row[4:6]
        raw = [((1-weight)*p + weight*q)**power for p,q in zip(model, market)]
        total = sum(raw)
        return [v/total for v in raw]

    def metrics(cohort, weight, power):
        loss = brier = 0.
        wins = podium = 0
        for row in cohort:
            ids, actual = row[3], row[6]
            probs = vector(row, weight, power)
            target = ids.index(actual[0])
            loss -= math.log(max(probs[target], 1e-12))
            brier += sum((p - (i == target))**2 for i,p in enumerate(probs))
            top = ids[min(range(len(ids)), key=lambda i: (-probs[i], ids[i]))]
            wins += top == actual[0]
            podium += top in actual
        n = len(cohort)
        return {"races": n, "log_loss": round(loss/n, 8),
                "brier": round(brier/n, 8), "win_rate_pct": round(100*wins/n, 2),
                "top3_rate_pct": round(100*podium/n, 2)}

    grid = [(w,p) for w in (0., .25, .5, .75, 1.) for p in (.8, 1., 1.2)]
    # Tie-break toward the unchanged model. No validation metrics enter selection.
    weight,power = min(grid, key=lambda pair: (
        metrics(train,*pair)["log_loss"], abs(pair[1]-1), pair[0]))
    def compare(cohort):
        return {"model": metrics(cohort,0.,1.), "market": metrics(cohort,1.,1.),
                "candidate": metrics(cohort,weight,power)}
    comparison = compare(test)
    candidate = comparison["candidate"]
    base = comparison["model"]
    market = comparison["market"]
    report.update(status="evaluated_not_promoted", validation_start=boundary.date().isoformat(),
                  training_races=len(train), validation_races=len(test),
                  market_weight=weight, probability_power=power, validation=comparison,
                  validation_by_venue={venue: compare(cohort)
                      for venue in sorted({r[2] for r in test})
                      if len(cohort := [r for r in test if r[2] == venue]) >= 20},
                  improved_both_baselines=(candidate["log_loss"] < min(base["log_loss"],market["log_loss"])
                      and candidate["brier"] < min(base["brier"],market["brier"])),
                  note="Fixed grid; date holdout; no live promotion, ROI claim or independent timestamp proof.")
    return report


def market_benchmark(data):
    """Compare archived pre-lock model probabilities with the same market."""
    from collections import Counter
    ids_seen = Counter(r.get("id") for r in data["races"] if isinstance(r, dict))
    groups = {}
    excluded = Counter()
    calibration_rows = []
    for r in data["races"]:
        try:
            if ids_seen[r["id"]] != 1 or r.get("result_alternatives") or r.get("status") == "draft":
                excluded["duplicate_dead_heat_or_draft"] += 1
                continue
            start, cutoff, predicted, locked, settled = [dt.datetime.fromisoformat(r[k]) for k in
                ("start_at", "cutoff_at", "predicted_at", "locked_at", "settled_at")]
            if any(t.utcoffset() is None for t in (start, cutoff, predicted, locked, settled)) or not (
                    predicted <= locked < cutoff < start <= settled and
                    start-cutoff in (dt.timedelta(minutes=5), dt.timedelta(minutes=15))):
                excluded["invalid_timing"] += 1
                continue
            snap = r.get("market_at_lock") or {}
            observed = dt.datetime.fromisoformat(snap["updated_at"]) if snap.get("updated_at") else None
            if observed is None or observed.utcoffset() is None or not dt.timedelta(0) <= locked-observed <= dt.timedelta(minutes=15):
                excluded["missing_or_stale_market"] += 1
                continue
            ids = [h["no"] for h in r["ranking"]]
            actual = r["result"]
            market = {h["no"]: float(h["odds"]) for h in snap["horses"]}
            p = [float(h["win_probability"]) for h in r["ranking"]]
            if (len(ids)<3 or len(set(ids))!=len(ids) or len(snap["horses"])!=len(market)
                    or len(actual)!=3 or len(set(actual))!=3 or not set(actual).issubset(ids)
                    or not all(math.isfinite(x) and x>0 for x in p)
                    or not all(math.isfinite(market[i]) and 1<=market[i]<10000 for i in ids)):
                excluded["invalid_inputs"] += 1
                continue
            # Full matching fields are required for the shadow calibration cohort.
            if set(market) == set(ids):
                m = [1/market[i] for i in ids]
                calibration_rows.append((start, settled, r["venue"], ids,
                                         [x/sum(p) for x in p], [x/sum(m) for x in m], actual))
            values = {}
            for label, raw in (("model", p), ("market", [1/market[i] for i in ids])):
                total = sum(raw)
                probs = [v/total for v in raw]
                top = ids[min(range(len(ids)), key=lambda i: (-probs[i], ids[i]))]
                values[label] = (int(top==actual[0]), int(top in actual),
                                 -math.log(max(probs[ids.index(actual[0])],1e-12)))
            for key in ("all", "venue:"+r["venue"]):
                g = groups.setdefault(key, {"races":0, "model":[0,0,0.], "market":[0,0,0.]})
                g["races"] += 1
                for label, v in values.items():
                    g[label] = [a+b for a,b in zip(g[label],v)]
        except (KeyError, ValueError, TypeError, IndexError, AttributeError, OverflowError):
            excluded["missing_or_invalid"] += 1
    result = {}
    for key,g in groups.items():
        n = g["races"]
        result[key] = {"races":n}
        for label in ("model","market"):
            win, top3, loss = g[label]
            result[key][label] = {"wins":win,"top3":top3,"win_rate_pct":round(100*win/n,2),
                                  "top3_rate_pct":round(100*top3/n,2),"log_loss":round(loss/n,6)}
    return {"groups":result,"excluded":dict(excluded),
            "calibration_holdout": calibration_holdout(calibration_rows),
            "note":"Historical paired accuracy only; no ROI or independent proof of pre-lock capture."}


def feature_coverage(data):
    counts = {"frozen":0,"context_present":0,"body_weight_any":0,"body_weight_all":0,
              "body_change_any":0,"contextual_ready":0,"five_run_ready":0,"banei_ready":0}
    for r in data["races"]:
        if not isinstance(r, dict):
            continue
        counts["frozen"] += 1
        c = r.get("entry_context_at_lock") or {}
        horses = c.get("horses") or []
        counts["context_present"] += bool(c)
        counts["body_weight_any"] += any(h.get("body_weight_kg") is not None for h in horses)
        counts["body_weight_all"] += bool(horses) and all(h.get("body_weight_kg") is not None for h in horses)
        counts["body_change_any"] += any(h.get("body_weight_change_kg") is not None for h in horses)
        f = r.get("feature_validation") or {}
        counts["contextual_ready"] += (f.get("contextual_form") or {}).get("status") == "ready"
        ext = f.get("extended_context") or {}
        if ext.get("status") == "ready":
            if ext.get("version") == "flat_five_run_v1":
                counts["five_run_ready"] += 1
            elif ext.get("version") == "banei_prior_finish_v1":
                counts["banei_ready"] += 1
    return counts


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
        data = json.loads(PATH.read_text(encoding="utf-8"))
        meta["daily_audit"] = daily_audit(data)
        meta["contextual_accuracy"] = contextual_accuracy(data)
        meta["five_run_accuracy"] = contextual_accuracy(data, "extended_context", "flat_five_run_v1")
        meta["banei_accuracy"] = contextual_accuracy(data, "extended_context", "banei_prior_finish_v1")
        from nar_context_validation import report as context_report
        meta["context_feature_validation"] = context_report(data)
        meta["source_updated_at"] = data.get("updated_at")
        meta["refresh_diagnostics"] = data.get("refresh_diagnostics")
        meta["odds_feed"] = data.get("odds_feed")
        meta["feature_coverage"] = feature_coverage(data)
        meta["market_benchmark"] = market_benchmark(data)
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    payload = json.dumps(meta, ensure_ascii=False) + "\n"
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        tmp = args.output.with_suffix(".tmp")
        tmp.write_text(payload, encoding="utf-8")
        tmp.replace(args.output)
    print(payload, end="")
