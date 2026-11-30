import json
from pathlib import Path
from collections import defaultdict
import hashlib

root = Path("data/auto")
source = root / "nar_predictions.json"
data = json.loads(source.read_text(encoding="utf-8"))
out = root / "nar_shards"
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
    def add(mode, tickets, row):
        result = row.get("result")
        payout = (row.get("payouts") or {}).get("trio")
        if not isinstance(result, list) or len(result) != 3 or not isinstance(payout, (int,float)) or payout <= 0:
            return
        keys = {tuple(sorted(t)) for t in (tickets or []) if isinstance(t,list) and len(t)==3 and len(set(t))==3}
        if not keys:
            return
        hit = tuple(sorted(result)) in keys
        for scope in ("all", row.get("venue","unknown")):
            s = stats.setdefault(scope, {}).setdefault(mode, dict(races=0,hits=0,stake=0,returns=0))
            s["races"] += 1
            s["hits"] += int(hit)
            s["stake"] += 100*len(keys)
            s["returns"] += payout if hit else 0
    for row in rows:
        add("baseline",row.get("trio_tickets"),row)
        add("box",row.get("trio_box_tickets"),row)
        add("saved_value",(row.get("trio_value") or {}).get("tickets"),row)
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
    (out/date/"report.json").write_text(json.dumps({"date":date,"saved_races":len(rows),"hypothetical":True,"balance_is_retrospective":True,"refunds_not_independently_verified":True,"stats":stats},ensure_ascii=False),encoding="utf-8")
