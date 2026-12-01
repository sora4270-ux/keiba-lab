#!/usr/bin/env python3
"""Read-only temporal tests for individual frozen NAR context features."""
import datetime as dt
import math
from collections import Counter

FEATURES = {
    "carried_weight_delta": "weight_delta_kg",
    "body_weight_change": "body_weight_change_kg",
    "historical_early_position": "early_position_mean",
}
GRID = (-.75, -.5, -.25, 0., .25, .5, .75)
MIN_RACES = 100
MIN_DAYS = 5


def transform(row, feature):
    value = row.get(FEATURES[feature])
    if type(value) not in (int, float) or not math.isfinite(value):
        return None
    if feature == "carried_weight_delta":
        return max(-2., min(2., value/3))
    if feature == "body_weight_change":
        mass = row.get("body_weight_kg")
        if type(mass) not in (int, float) or not math.isfinite(mass) or not 250 <= mass <= 1400:
            return None
        return max(-2., min(2., value/mass*25))
    return value-.5 if 0 <= value <= 1 else None


def adjusted(base, factors, coefficient):
    logits = [math.log(max(p, 1e-12)) + coefficient*x for p,x in zip(base, factors)]
    weights = [math.exp(v-max(logits)) for v in logits]
    total = sum(weights)
    return [v/total for v in weights]


def evaluate(rows, coefficient):
    loss = 0.
    wins = 0
    podium = 0
    for _, ids, base, factors, result in rows:
        p = adjusted(base, factors, coefficient)
        top = ids[min(range(len(ids)), key=lambda i: (-p[i],ids[i]))]
        loss -= math.log(max(p[ids.index(result[0])], 1e-12))
        wins += top == result[0]
        podium += top in result
    n = len(rows)
    return {"races": n, "log_loss": loss/n if n else None,
            "win_rate": wins/n if n else None, "top3_rate": podium/n if n else None}


def report(data):
    records = data.get("races", [])
    counts = Counter(r.get("id") for r in records if isinstance(r, dict))
    cohorts = {feature: [] for feature in FEATURES}
    excluded = Counter()
    for r in records:
        try:
            if counts[r["id"]] != 1 or r.get("status") == "draft" or r.get("result_alternatives"):
                continue
            s = r["feature_validation"]["extended_context"]
            if s["version"] != "flat_five_run_v1" or s["status"] != "ready":
                continue
            start, cutoff, lock, prediction, settlement = [dt.datetime.fromisoformat(r[k]) for k in
                ("start_at","cutoff_at","locked_at","predicted_at","settled_at")]
            if any(v.utcoffset() is None for v in (start, cutoff, lock, prediction, settlement)):
                continue
            if not (prediction <= lock < cutoff < start <= settlement and
                    start-cutoff in (dt.timedelta(minutes=5), dt.timedelta(minutes=15))):
                continue
            day = start.astimezone(dt.timezone(dt.timedelta(hours=9))).date().isoformat()
            if day != r["date"]:
                continue
            rows = s["probabilities"]
            ids = [v["no"] for v in rows]
            base = [float(v["candidate"]) for v in rows]
            details = {v["no"]:v for v in s["horses"]}
            result = r["result"]
            if (len(ids)<3 or len(ids)!=len(set(ids)) or len(details)!=len(s["horses"])
                or set(details)!=set(ids) or set(ids)!={v["no"] for v in r["ranking"]}
                or len(result)!=3 or len(set(result))!=3 or not set(result).issubset(ids)
                or not all(math.isfinite(p) and p>0 for p in base) or abs(sum(base)-1)>1e-6):
                continue
            for feature in FEATURES:
                factors = [transform(details[i], feature) for i in ids]
                if any(v is None for v in factors):
                    excluded[feature] += 1
                else:
                    cohorts[feature].append((day, ids, base, factors, result))
        except (KeyError, TypeError, ValueError, IndexError, AttributeError, OverflowError):
            continue
    output = {}
    for feature, rows in cohorts.items():
        days = sorted({v[0] for v in rows})
        item = {"complete_races":len(rows), "days":len(days),
                "incomplete_feature_races":excluded[feature], "status":"insufficient_data"}
        output[feature] = item
        if len(rows)<MIN_RACES or len(days)<MIN_DAYS:
            continue
        split = days[max(1,int(len(days)*.7))]
        train = [v for v in rows if v[0]<split]
        test = [v for v in rows if v[0]>=split]
        if len(train)<60 or len(test)<30:
            continue
        candidate = min(GRID, key=lambda c: evaluate(train,c)["log_loss"]+.02*c*c)
        baseline = evaluate(test,0.)
        comparison = evaluate(test,candidate)
        item.update(status="evaluated_not_promoted", training_races=len(train),
                    validation_start=split, coefficient=candidate, baseline=baseline,
                    candidate=comparison, validation_improved=(
                        comparison["log_loss"] < baseline["log_loss"]-.005))
    return {"features":output, "note":"Date-held-out association tests only; not causal, no production changes, no independent timestamp authentication."}


def selftest():
    assert transform({"weight_delta_kg":0}, "carried_weight_delta") == 0
    assert transform({"body_weight_change_kg":5}, "body_weight_change") is None
    assert transform({"body_weight_kg":500,"body_weight_change_kg":10}, "body_weight_change")==.5
    assert transform({"early_position_mean":.9}, "historical_early_position")==.4
    assert abs(sum(adjusted([.6,.3,.1],[0.,1.,-1.],.5))-1)<1e-12
    assert all(v["status"]=="insufficient_data" for v in report({"races":[]})["features"].values())
    fixture = []
    for day in range(1, 11):
        date = f"2026-11-{day:02d}"
        for n in range(12):
            fixture.append({
                "id": f"test-{day}-{n}", "date": date, "venue": "大井",
                "start_at":date+"T16:00:00+09:00", "cutoff_at":date+"T15:45:00+09:00",
                "locked_at":date+"T15:40:00+09:00", "predicted_at":date+"T15:40:00+09:00",
                "settled_at":date+"T16:10:00+09:00", "result":[2,1,3],
                "ranking":[{"no":i} for i in (1,2,3)],
                "feature_validation":{"extended_context":{
                    "version":"flat_five_run_v1","status":"ready",
                    "probabilities":[{"no":i,"candidate":1/3} for i in (1,2,3)],
                    "horses":[{"no":1,"weight_delta_kg":3}, {"no":2,"weight_delta_kg":-3},
                              {"no":3,"weight_delta_kg":0}]}}})
    item = report({"races":fixture})["features"]["carried_weight_delta"]
    assert item["training_races"] == 84 and item["baseline"]["races"] == 36
    assert item["validation_start"] == "2026-11-08"
    assert item["coefficient"] < 0 and item["validation_improved"]
    assert report({"races":fixture})["features"]["body_weight_change"]["complete_races"] == 0
    late = dict(fixture[0], id="late", locked_at=fixture[0]["cutoff_at"])
    assert report({"races":fixture+[late]})["features"]["carried_weight_delta"]["complete_races"] == 120
    current = dict(fixture[0], id="current", cutoff_at="2026-11-01T15:55:00+09:00",
                   locked_at="2026-11-01T15:53:00+09:00",
                   predicted_at="2026-11-01T15:53:00+09:00")
    invalid = dict(current, id="invalid", cutoff_at="2026-11-01T15:56:00+09:00")
    assert report({"races":fixture+[current,invalid]})["features"]["carried_weight_delta"]["complete_races"] == 121
    print("PASS: frozen context transforms, date holdout, missing-data and late-lock gates")


if __name__ == "__main__":
    import sys
    import json
    from pathlib import Path
    if "--selftest" in sys.argv:
        selftest()
    else:
        print(json.dumps(report(json.loads(Path("data/auto/nar_predictions.json").read_text(encoding="utf-8"))),ensure_ascii=False))
