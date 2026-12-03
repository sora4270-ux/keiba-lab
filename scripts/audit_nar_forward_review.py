#!/usr/bin/env python3
"""Fixed prospective paper-only audit. No changes to production forecasts."""
import collections
import datetime as dt
import hashlib
import itertools
import json
import math
from pathlib import Path
from urllib.parse import urlencode
from audit_nar_release import metrics
from backtest_nar_stake_allocation import official_market_index, official_settlement, valid_ticket
from update_nar import BASE_URL, JST, fetch_daily_zip, load_zip_tables, row_key, cell, as_int

ROOT = Path("data/auto")
START, END = "2026-12-04", "2027-01-03"  # end exclusive; frozen before start
POLICY = "venue_forward_v1"
CANDIDATES = (
    ("oi_win", "大井", "win", "top1"),
    ("kasamatsu_win", "笠松", "win", "top1"),
    ("nagoya_wide", "名古屋", "wide", "top3_large"),
    ("mizusawa_wide", "水沢", "wide", "top2"),
    ("kawasaki_trifecta", "川崎", "trifecta", "first"),
    ("kanazawa_value", "金沢", "trio", "saved_value"),
)
EVIDENCE = ROOT / "nar_forward_observations.json"
REPORT = ROOT / "nar_forward_review.json"

def write(path, data):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False)+"\n", encoding="utf-8")
    tmp.replace(path)

def aware(s):
    t = dt.datetime.fromisoformat(s)
    if t.utcoffset() is None:
        raise ValueError("naive time")
    return t

def within(row):
    return START <= row.get("date", "") < END

def fingerprint(r):
    fields = ("id","date","venue","race_no","start_at","cutoff_at","predicted_at","ranking","trio_tickets","tickets","trio_value")
    return hashlib.sha256(json.dumps({k:r.get(k) for k in fields},sort_keys=True,ensure_ascii=False,separators=(",",":"),allow_nan=False).encode()).hexdigest()

def observe(drafts, previous, now):
    saved = dict(previous)
    for r in drafts:
        if not within(r) or r.get("status") != "draft":
            continue
        try:
            predicted, cutoff, start = map(aware,(r["predicted_at"],r["cutoff_at"],r["start_at"]))
            if not (predicted <= now < cutoff < start and start-cutoff == dt.timedelta(minutes=5)):
                continue
            h = fingerprint(r)
            ident = r["id"]
            old = saved.get(ident)
            if old and (old["sha256"] == h or aware(old["observed_at"]) >= now):
                continue
            saved[ident] = {"sha256":h,"observed_at":now.isoformat(),"date":r["date"]}
        except (KeyError,TypeError,ValueError):
            continue
    return saved

def selection(r, kind, mode):
    ranked = [h["no"] for h in r["ranking"]]
    if len(ranked) < 3 or any(type(n) is not int or not 1<=n<=30 for n in ranked) or len(set(ranked)) != len(ranked):
        return None
    if mode == "top1":
        raw = [[ranked[0]]]
    elif mode == "top2":
        raw = [ranked[:2]]
    elif mode == "top3_large":
        raw = list(map(list,itertools.combinations(ranked[:3],2))) if len(ranked)>=10 else []
    elif mode == "first":
        raw = r.get("tickets",[])[:1]
    elif mode == "saved_value":
        value = r.get("trio_value") or {}
        if value.get("status") != "candidate":
            return []
        try:
            quote, lock = aware(value["observed_at"]), aware(r["locked_at"])
            if not dt.timedelta(0) <= lock-quote <= dt.timedelta(minutes=15):
                return None
        except (KeyError,ValueError,TypeError):
            return None
        raw = value.get("tickets",[])
    else:
        return None
    size={"win":1,"wide":2,"trio":3,"trifecta":3}[kind]
    keys=[valid_ticket(t,size,kind=="trifecta") for t in raw]
    if any(t is None or not set(t).issubset(ranked) for t in keys) or len(set(keys))!=len(keys):
        return None
    return keys

def audit(records, evidence, tables, now):
    markets=official_market_index(tables)
    runners=collections.defaultdict(lambda:collections.defaultdict(list))
    for item in tables.get("horselist",[]):
        key=row_key(item,())
        if key:
            raw, fields=item
            runners[key][as_int(cell(raw,fields,"馬番",idx=5))].append(as_int(cell(raw,fields,"着順",idx=31)))
    ids=collections.Counter(r.get("id") for r in records)
    out={}
    for key,venue,kind,mode in CANDIDATES:
        exclusions=collections.Counter()
        rows=[]
        cohort=sorted((r for r in records if within(r) and r.get("venue")==venue),key=lambda r:(r.get("start_at",""),r.get("id","")))
        for r in cohort:
            try:
                if ids[r["id"]]!=1:
                    exclusions["duplicate"]+=1;continue
                obs=evidence.get(r["id"],{})
                pred,lock,cutoff,start=map(aware,(r["predicted_at"],r["locked_at"],r["cutoff_at"],r["start_at"]))
                seen=aware(obs["observed_at"])
                if not (pred==lock<=seen<cutoff<start and start-cutoff==dt.timedelta(minutes=5) and obs["sha256"]==fingerprint(r)):
                    raise ValueError("mismatch")
            except (KeyError,TypeError,ValueError):
                exclusions["no_matching_pre_cutoff_observation"]+=1;continue
            try:
                chosen=selection(r,kind,mode)
            except (KeyError,TypeError,ValueError):
                chosen=None
            if chosen is None:
                exclusions["invalid_inputs"]+=1;continue
            if not chosen:
                exclusions["condition_not_met"]+=1;continue
            if r.get("result_alternatives") or not r.get("result"):
                exclusions["unsettled_or_dead_heat"]+=1;continue
            payout,why=official_settlement(r,markets)
            if why:
                exclusions[why]+=1;continue
            status=runners.get((venue,r["date"].replace("-",""),r["race_no"]),{})
            if any(len(status.get(h["no"],[]))!=1 or not status[h["no"]][0] or status[h["no"]][0]<1 for h in r["ranking"]):
                exclusions["runner_status_or_refund_review"]+=1;continue
            result=r["result"]
            winning={"win":(result[0],),"trio":tuple(sorted(result)),"trifecta":tuple(result)}
            paid=sum(payout["wide_payouts"].get("-".join(map(str,t)),0) if kind=="wide" else payout["payouts"][kind] if t==winning[kind] else 0 for t in chosen)
            rows.append({"date":r["date"],"stake_yen":100*len(chosen),"return_yen":paid})
        m=metrics(rows)
        days=len({r["date"] for r in rows})
        # Descriptive only, no automatic approval. Six tests are exploratory,
        # the daily bootstrap interval is not multiplicity adjusted.
        m.update(days=days,cohort=len(cohort),excluded=dict(exclusions),
                 sample_status="insufficient" if m["races"]<100 or days<10 else "review_required")
        out[key]={"venue":venue,"kind":kind,"mode":mode,"metrics":m}
    return {"schema_version":1,"policy":POLICY,"start":START,"end_exclusive":END,
            "generated_at":now.isoformat(),"real_money_allowed":False,
            "observation_count":len(evidence),"candidates":out,
            "notes":["Fixed six historical hypotheses; no automatic adoption or live betting advice.",
                     "Only matching pre-cutoff draft observations, stored separately. Git evidence is not independent authentication.",
                     "Official monthly payouts re-fetched; uncertain runner status, dead heats and refunds excluded.",
                     "No results outside the fixed date window. Minimum 100 settled races and 10 days per condition; intervals descriptive, not adjusted for multiple tests."]}

def main():
    import argparse
    p=argparse.ArgumentParser()
    p.add_argument("mode",choices=["observe","report","selftest"])
    a=p.parse_args()
    if a.mode=="selftest":
        now=dt.datetime(2026,12,4,12,tzinfo=JST)
        r={"id":"test","date":START,"venue":"大井","race_no":1,"status":"draft",
           "predicted_at":now.isoformat(),"cutoff_at":(now+dt.timedelta(minutes=5)).isoformat(),
           "start_at":(now+dt.timedelta(minutes=10)).isoformat(),"ranking":[{"no":n} for n in range(1,5)]}
        e=observe([r],{},now)
        assert e["test"]["sha256"]==fingerprint(r)
        assert not observe([r],{},now+dt.timedelta(minutes=5))
        assert not observe([{**r,"date":"2026-12-03"}],{},now)
        assert fingerprint(r)!=fingerprint({**r,"ranking":list(reversed(r["ranking"]))})
        assert selection(r,"wide","top2")==[(1,2)]
        assert audit([],{}, {},now)["candidates"]["oi_win"]["metrics"]["roi_percent"] is None
        print("PASS forward review guard tests")
        return
    data=json.loads((ROOT/"nar_predictions.json").read_text(encoding="utf-8"))
    evidence=json.loads(EVIDENCE.read_text(encoding="utf-8")) if EVIDENCE.exists() else {}
    now=dt.datetime.now(JST)
    if a.mode=="observe":
        write(EVIDENCE,observe(data.get("drafts",[]),evidence,now))
    else:
        tables=collections.defaultdict(list)
        months=sorted({r["date"][:7] for r in data["races"] if within(r) and r["id"] in evidence})
        for month in months:
            year,mon=month.split("-")
            url=BASE_URL.split("?",1)[0]+"?"+urlencode({"type":"monthly","k_year":year,"k_month":mon})
            for k,v in load_zip_tables(fetch_daily_zip(url)).items():
                tables[k].extend(v)
        write(REPORT,audit(data["races"],evidence,tables,now))
if __name__=="__main__":
    main()
