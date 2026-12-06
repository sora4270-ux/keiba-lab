import json
from pathlib import Path
from collections import defaultdict
import hashlib
import math

root = Path("data/auto")
source = root / "nar_predictions.json"
data = json.loads(source.read_text(encoding="utf-8"))
out = root / "nar_shards"
registry_path = root / "nar_official_cancellations.json"
registry = json.loads(registry_path.read_text(encoding="utf-8")) if registry_path.exists() else {"schema_version":1,"cancellations":[]}
assert registry["schema_version"] == 1
cancelled = {(x["date"], x["venue"], int(n)) for x in registry["cancellations"] for n in x["race_numbers"]}
def is_cancelled(row):
    return (row.get("date"), row.get("venue"), int(row.get("race_no") or 0)) in cancelled

groups = defaultdict(list)
for row in data["races"]:
    date = row["date"]
    groups[date].append(row)
manifest = {}
for date, rows in sorted(groups.items()):
    folder = out / date
    folder.mkdir(parents=True, exist_ok=True)
    entries = []
    for i, row in enumerate(rows):
        name = f"{i+1:03d}.json"
        payload = json.dumps(row, ensure_ascii=False, separators=(",", ":"))
        (folder / name).write_text(payload, encoding="utf-8")
        assert json.loads(payload) == row
        entries.append({"file": name, "id": row.get("id"), "venue": row.get("venue"), "sha256": hashlib.sha256(payload.encode()).hexdigest()})
    (folder / "index.json").write_text(json.dumps(entries, ensure_ascii=False), encoding="utf-8")
    manifest[date] = len(entries)
assert sum(manifest.values()) == len(data["races"])
(out / "index.json").write_text(json.dumps(manifest), encoding="utf-8")
print("Exported", sum(manifest.values()), "races")

for date, rows in sorted(groups.items()):
    stats = {}
    value_coverage = {}
    def note_value(row, reason):
        for scope in ("all", row.get("venue", "unknown")):
            counts = value_coverage.setdefault(scope, {"saved_races": 0, "settled_with_tickets": 0,
                "no_saved_tickets": 0, "unsettled_or_invalid_payout": 0, "official_cancelled": 0})
            counts["saved_races"] += 1
            counts[reason] += 1
    def add(mode, tickets, row):
        result = row.get("result")
        if not isinstance(result, list) or len(result) != 3 or len(set(result)) != 3:
            return
        alternatives = row.get("result_alternatives") or [result]
        winning = {tuple(sorted(t)) for t in alternatives
                   if isinstance(t,list) and len(t)==3 and len(set(t))==3}
        if not winning or any(not isinstance(t,list) or len(t)!=3 or len(set(t))!=3 for t in alternatives):
            return
        if row.get("result_alternatives"):
            amounts = (row.get("payouts_by_ticket") or {}).get("trio") or {}
            payouts = {t: amounts.get("-".join(map(str,t))) for t in winning}
        else:
            payouts = {tuple(sorted(result)): (row.get("payouts") or {}).get("trio")}
        if any(type(p) not in (int,float) or not math.isfinite(p) or p<=0 for p in payouts.values()):
            return
        keys = {tuple(sorted(t)) for t in (tickets or []) if isinstance(t,list) and len(t)==3 and len(set(t))==3}
        if not keys:
            return
        hit = bool(winning & keys)
        returned = sum(payouts[t] for t in winning & keys)
        for scope in ("all", row.get("venue","unknown")):
            s = stats.setdefault(scope, {}).setdefault(mode, dict(races=0,hits=0,stake=0,returns=0))
            s["races"] += 1
            s["hits"] += int(hit)
            s["stake"] += 100*len(keys)
            s["returns"] += returned
        return True
    for row in rows:
        if is_cancelled(row):
            assert not row.get("result"), "Official cancellation conflicts with archived result: " + row["id"]
            note_value(row, "official_cancelled")
            continue
        add("baseline",row.get("trio_tickets"),row)
        add("box",row.get("trio_box_tickets"),row)
        value_tickets = (row.get("trio_value") or {}).get("tickets")
        valid_value_tickets = [t for t in (value_tickets or [])
                               if isinstance(t,list) and len(t)==3 and len(set(t))==3]
        if not valid_value_tickets:
            note_value(row, "no_saved_tickets")
        elif add("saved_value", valid_value_tickets, row):
            note_value(row, "settled_with_tickets")
        else:
            note_value(row, "unsettled_or_invalid_payout")
        candidates = (row.get("trio_value") or {}).get("evaluated", [])
        add("longshot_replay",[x["ticket"] for x in candidates if (x.get("official_trio_odds") or 0)>=50 and (x.get("model_return_multiple") or 0)>=1.25][:3],row)
        market = {h["no"]:h.get("popularity") for h in (row.get("market_at_lock") or {}).get("horses",[]) if isinstance(h.get("popularity"),int)}
        rank = [h["no"] for h in row.get("ranking",[])]
        axes = [n for n in rank if market.get(n,999)<=5]
        if axes:
            a=axes[0]
            b=[n for n in rank if n!=a and market.get(n,999)<=10][:2]
            c=[n for n in rank if n!=a and market.get(n,999)<=15][:7]
            if len(b)==2 and len(c)>=5:
                add("balance_replay",[[a,x,y] for x in b for y in c if x!=y],row)
    for scope in stats.values():
        for s in scope.values():
            s["hit_rate"]=round(100*s["hits"]/s["races"],2)
            s["roi"]=round(100*s["returns"]/s["stake"],2)
            s["net"]=s["returns"]-s["stake"]
    for scope, counts in value_coverage.items():
        assert counts["saved_races"] == sum(counts[k] for k in (
            "settled_with_tickets", "no_saved_tickets", "unsettled_or_invalid_payout", "official_cancelled"))
        assert counts["settled_with_tickets"] == stats.get(scope, {}).get("saved_value", {}).get("races", 0)
    (out/date/"report.json").write_text(json.dumps({"date":date,"saved_races":len(rows),"hypothetical":True,
        "balance_is_retrospective":True,"longshot_is_retrospective":True,
        "refunds_not_independently_verified":True,
        "saved_value_is_experimental":True,
        "saved_value_coverage":value_coverage,
        "official_cancelled_count":sum(is_cancelled(row) for row in rows),
        "official_cancellation_evidence":[x for x in registry["cancellations"] if x["date"]==date],
        "stats":stats},ensure_ascii=False),encoding="utf-8")

# Diagnostic calibration only; never alter archived forecasts or purchase decisions.
import math
import datetime as dt

def diagnostic_prelock_valid(row, value):
    """Reject missing/naive times and quotes outside the recorded pre-lock window."""
    try:
        observed = dt.datetime.fromisoformat(value["observed_at"])
        locked = dt.datetime.fromisoformat(row["locked_at"])
        cutoff = dt.datetime.fromisoformat(row["cutoff_at"])
        start = dt.datetime.fromisoformat(row["start_at"])
        if any(t.utcoffset() is None for t in (observed, locked, cutoff, start)):
            return False
        return (observed <= locked < cutoff < start
                and start - cutoff in (dt.timedelta(minutes=5), dt.timedelta(minutes=15))
                and locked - observed <= dt.timedelta(minutes=15))
    except (KeyError, TypeError, ValueError):
        return False

def diagnostic_winning_trios(row):
    result = row.get("result")
    alternatives = row.get("result_alternatives") or [result]
    if not isinstance(alternatives, list) or not alternatives:
        return set()
    if any(not isinstance(t, list) or len(t) != 3
           or any(type(n) is not int or n <= 0 for n in t)
           or len(set(t)) != 3 for t in alternatives):
        return set()
    return {tuple(sorted(t)) for t in alternatives}

for date, rows in sorted(groups.items()):
    audit = {}
    for row in rows:
        winning = diagnostic_winning_trios(row)
        if not winning:
            continue
        value = row.get("trio_value") or {}
        chosen = {tuple(sorted(t)) for t in value.get("tickets", [])}
        for x in value.get("evaluated", []):
            p = x.get("model_probability")
            odds = x.get("official_trio_odds")
            if not isinstance(p,(int,float)) or not math.isfinite(p) or not 0<=p<=1 or not isinstance(odds,(int,float)) or not math.isfinite(odds) or odds<1:
                continue
            t = tuple(sorted(x["ticket"]))
            y = int(t in winning)
            band = "under_20" if odds<20 else "20_to_50" if odds<50 else "50_plus"
            valid = diagnostic_prelock_valid(row, value)
            venue=row.get("venue","unknown")
            discipline="ばんえい" if venue in ("帯広ば","帯広") else "平地" if venue!="unknown" else "不明"
            quality="timestamp_valid" if valid else "timestamp_invalid"
            for scope in ("all", venue, "discipline:"+discipline):
                for label in ("all_candidates", "selected" if t in chosen else "not_selected", quality, quality+("_selected" if t in chosen else "_not_selected")):
                    a = audit.setdefault(scope,{}).setdefault(label,{}).setdefault(band,dict(n=0,expected_hits=0.,actual_hits=0,brier_sum=0.,ratio_error_max=0.,timestamp_invalid=0))
                    a["n"]+=1
                    a["expected_hits"]+=p
                    a["actual_hits"]+=y
                    a["brier_sum"]+=(p-y)**2
                    ratio=x.get("model_return_multiple")
                    if isinstance(ratio,(int,float)):
                        a["ratio_error_max"]=max(a["ratio_error_max"],abs(p*odds-ratio))
                    a["timestamp_invalid"]+=int(not valid)
    for scope in audit.values():
        for label in scope.values():
            for a in label.values():
                a["mean_probability"]=a["expected_hits"]/a["n"]
                a["observed_frequency"]=a["actual_hits"]/a["n"]
                a["brier"]=a["brier_sum"]/a["n"]
    (out/date/"calibration_audit.json").write_text(json.dumps({"date":date,"diagnostic_only":True,"candidate_subset_only":True,"groups":audit},ensure_ascii=False),encoding="utf-8")

# Fixed temporal split: descriptive calibration diagnostic, not a betting model.
periods={"training":{}, "retrospective":{}}
for date in sorted(groups):
    period="training" if "2026-11-02"<=date<="2026-11-21" else "retrospective" if "2026-11-22"<=date<="2026-11-30" else None
    if period is None:
        continue
    report=json.loads((out/date/"calibration_audit.json").read_text(encoding="utf-8"))
    for scope, labels in report["groups"].items():
        if scope!="all" and not scope.startswith("discipline:"):
            continue
        for band, a in labels.get("timestamp_valid",{}).items():
            z=periods[period].setdefault(scope,{}).setdefault(band,{"n":0,"expected_hits":0.,"actual_hits":0,"brier_sum":0.})
            for k in z:
                z[k]+=a[k]
for scopes in periods.values():
    for bands in scopes.values():
        for a in bands.values():
            a["mean_probability"]=a["expected_hits"]/a["n"]
            a["observed_frequency"]=a["actual_hits"]/a["n"]
            a["brier"]=a["brier_sum"]/a["n"]
(out/"temporal_calibration_audit.json").write_text(json.dumps({"diagnostic_only":True,"training_dates":["2026-11-02","2026-11-21"],"retrospective_dates":["2026-11-22","2026-11-30"],"retrospective_previously_inspected":True,"periods":periods},ensure_ascii=False),encoding="utf-8")

# Compare the existing candidate forecasts with a fixed historical frequency baseline.
comparison={}
for scope,bands in periods["retrospective"].items():
    for band,a in bands.items():
        t=periods["training"].get(scope,{}).get(band)
        if not t or not t["n"]:
            continue
        q=t["observed_frequency"]
        y=a["observed_frequency"]
        baseline=y*(1-q)**2+(1-y)*q**2
        comparison.setdefault(scope,{})[band]={
            "n":a["n"],"historical_frequency":q,"observed_frequency":y,
            "model_brier":a["brier"],"frequency_baseline_brier":baseline,
            "baseline_minus_model":baseline-a["brier"]}
(out/"frequency_baseline_audit.json").write_text(json.dumps({
    "diagnostic_only":True,"candidate_subset_only":True,
    "retrospective_previously_inspected":True,"comparison":comparison
},ensure_ascii=False),encoding="utf-8")

# Market inverse-odds benchmark: diagnostic only, not normalized probabilities.
market_audit={}
for date, rows in sorted(groups.items()):
    for row in rows:
        winning = diagnostic_winning_trios(row)
        if not winning:
            continue
        value=row.get("trio_value") or {}
        if not diagnostic_prelock_valid(row, value):
            continue
        venue=row.get("venue","unknown")
        for x in value.get("evaluated",[]):
            p=x.get("model_probability")
            o=x.get("official_trio_odds")
            t=x.get("ticket")
            if not isinstance(p,(int,float)) or not math.isfinite(p) or not 0<=p<=1 or not isinstance(o,(int,float)) or not math.isfinite(o) or o<1 or not isinstance(t,list) or len(t)!=3:
                continue
            y=int(tuple(sorted(t)) in winning)
            band="under_20" if o<20 else "20_to_50" if o<50 else "50_plus"
            for scope in ("all","date:"+date,"venue:"+venue):
                for label in ("all_bands",band):
                    a=market_audit.setdefault(scope,{}).setdefault(label,dict(n=0,ai_error=0.,market_error=0.))
                    a["n"]+=1
                    a["ai_error"]+=(p-y)**2
                    a["market_error"]+=(1/o-y)**2
for bands in market_audit.values():
    for a in bands.values():
        a["ai_brier"]=a["ai_error"]/a["n"]
        a["market_inverse_odds_brier"]=a["market_error"]/a["n"]
(out/"market_benchmark_audit.json").write_text(json.dumps({"diagnostic_only":True,"candidate_subset_only":True,"market_not_normalized":True,"groups":market_audit},ensure_ascii=False),encoding="utf-8")


# Retrospective paired allocation diagnostics only; never generate live stakes.
# Keep the archived ticket set and total hypothetical units identical.
def allocation_ticket(t):
    if not isinstance(t, list) or len(t) != 3 or any(type(n) is not int or n <= 0 for n in t) or len(set(t)) != 3:
        return None
    return tuple(sorted(t))

def allocation_pair(row):
    value = row.get("trio_value") or {}
    raw = value.get("tickets") or []
    if not raw:
        return None, "no_saved_tickets"
    if not diagnostic_prelock_valid(row, value):
        return None, "invalid_prelock"
    keys = [allocation_ticket(t) for t in raw]
    if None in keys or len(set(keys)) != len(keys):
        return None, "invalid_or_duplicate_tickets"
    # Conservative exclusion: refunds and dead heats require separate reconciliation.
    winning = diagnostic_winning_trios(row)
    payout = (row.get("payouts") or {}).get("trio")
    if row.get("result_alternatives") or len(winning) != 1 or type(payout) is not int or payout < 100:
        return None, "settlement_missing_or_dead_heat"
    observed = {}
    for x in value.get("evaluated") or []:
        if not isinstance(x, dict):
            continue
        t = allocation_ticket(x.get("ticket"))
        if t not in keys:
            continue
        p, o = x.get("model_probability"), x.get("official_trio_odds")
        if t in observed or type(p) not in (int,float) or not math.isfinite(p) or not 0 < p <= 1 or type(o) not in (int,float) or not math.isfinite(o) or o < 1:
            return None, "invalid_or_duplicate_quote"
        observed[t] = (p,o)
    if set(observed) != set(keys):
        return None, "quote_missing"
    n = len(keys)
    ranked = sorted(keys, key=lambda t: (-observed[t][0], t))
    # 2 units per ticket in the baseline; symmetric 3/1 weighting for the
    # probability-ranked halves, 2 units for an odd middle ticket.
    weights = {t: 3 if i < n//2 else 1 if i >= (n+1)//2 else 2
               for i,t in enumerate(ranked)}
    assert sum(weights.values()) == 2*n
    actual = next(iter(winning))
    return {"uniform": (200*n, 2*payout if actual in weights else 0),
            "probability_weighted": (200*n, weights.get(actual,0)*payout)}, None

def allocation_summary(rows):
    result = {}
    for mode in ("uniform", "probability_weighted"):
        stake = returned = hits = equity = peak = drawdown = streak = max_streak = 0
        for pair in rows:
            s,r = pair[mode]
            stake += s
            returned += r
            hits += int(r > 0)
            equity += r-s
            peak = max(peak,equity)
            drawdown = max(drawdown,peak-equity)
            streak = streak+1 if r < s else 0
            max_streak = max(streak,max_streak)
        result[mode] = dict(races=len(rows),hits=hits,stake=stake,returns=returned,net=returned-stake,
                            roi=round(100*returned/stake,2) if stake else None,
                            max_drawdown=drawdown,max_net_loss_streak=max_streak)
    assert result["uniform"]["stake"] == result["probability_weighted"]["stake"]
    assert result["uniform"]["hits"] == result["probability_weighted"]["hits"]
    return result

allocation_groups = {}
allocation_excluded = defaultdict(int)
allocation_all = []
for date, rows in sorted(groups.items()):
    accepted = []
    excluded = defaultdict(int)
    for row in sorted(rows,key=lambda x:(x.get("start_at") or "",x.get("id") or "")):
        pair, reason = allocation_pair(row)
        if pair is None:
            excluded[reason] += 1
            allocation_excluded[reason] += 1
        else:
            accepted.append(pair)
            allocation_all.append(pair)
    allocation_groups[date] = {"saved_races":len(rows),"excluded":dict(excluded),
                               "comparison":allocation_summary(accepted)}
(out/"paired_allocation_audit.json").write_text(json.dumps({
    "diagnostic_only":True,"retrospective":True,"real_money_allowed":False,
    "probabilities_uncalibrated":True,"refunds_not_independently_verified":True,
    "same_ticket_set_and_budget":True,"saved_races":sum(len(x) for x in groups.values()),
    "excluded":dict(allocation_excluded),"comparison":allocation_summary(allocation_all),
    "by_date":allocation_groups,
    "notes":["Fixed illustrative weighting, not a selected winning policy or wager recommendation.",
             "No new ticket suggestions, no individual stake recommendations, no change to archived forecasts.",
             "Drawdown assumes recorded start-time ordering; results and refunds not independently authenticated."]
},ensure_ascii=False),encoding="utf-8")
