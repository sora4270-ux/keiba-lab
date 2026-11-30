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
