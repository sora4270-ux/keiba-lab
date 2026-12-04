#!/usr/bin/env python3
"""KEIBA LAB NAR scheduled forecasts. Requires only Python standard library.
Uses NAR's public daily CSV download for *derived forecasts*, not raw-data mirroring.
Initial model is an explicitly untrained, shrinkage-based form heuristic.
"""
import csv
import copy
import datetime as dt
import io
import itertools
import unicodedata
import json
import math
import os
from pathlib import Path
import re
import sys
import tempfile
import time
from urllib.parse import urlencode
import urllib.request
import urllib.error
import zipfile
from zoneinfo import ZoneInfo
from odds_encoding import detect_odds_csv_encoding
from recent_form import LOOKBACK_DAYS, features_on, history_runs, horse_key, recent_adjustment, extended_features_on
from value_strategy_v5 import build_shadow_plan
from trio_strategy import (diversified_trifecta_tickets, combination_odds_indexes, ticket_ranking,
                           value_selection, calibration_for_podium, position_weights, trifecta_plan)

JST = ZoneInfo("Asia/Tokyo")
BASE_URL = "https://www.keiba.go.jp/KeibaWeb/DataDownload/RaceDataDownload?type=daily"
ODDS_URL = "https://www.keiba.go.jp/KeibaWeb/DataDownload/OddsDataDownload?type=daily"
MAX_ODDS_DOWNLOAD = 60 * 1024 * 1024
MAX_ODDS_FILE = 120 * 1024 * 1024
DATA_PATH = Path("data/auto/nar_predictions.json")
MAX_DOWNLOAD = 30 * 1024 * 1024
MAX_FILE = 20 * 1024 * 1024
TRACK_FIELDS = ("競馬場", "日付", "レース番号")
BET_TYPES = ("win", "quinella", "exacta", "trio", "trifecta")
FORECAST_LOCK_BEFORE_START = dt.timedelta(minutes=5)
MAX_FORECAST_ODDS_AGE = dt.timedelta(minutes=15)
# Publish provisional forecasts as soon as the official entries arrive.
# A later scheduled run seals the most recent pre-cutoff snapshot; if GitHub
# Actions is delayed, no data observed after T-5 is used to change its picks.


def as_int(value):
    try:
        return int(str(value).strip())
    except (ValueError, TypeError):
        return None


def stats(text):
    nums = re.findall(r"\d+", str(text or ""))
    if len(nums) < 4:
        return None
    wins, seconds, thirds, losses = (int(x) for x in nums[:4])
    total = sum((wins, seconds, thirds, losses))
    if total <= 0 or total > 10000:
        return None
    return wins, total


def shrink_rate(value, prior=0.1, strength=10):
    if value is None:
        return prior
    return (value[0] + prior * strength) / (value[1] + strength)


def parse_csv_bytes(data):
    text = None
    for encoding in ("utf-8-sig", "cp932", "utf-8"):
        try:
            text = data.decode(encoding)
            break
        except UnicodeError:
            continue
    if text is None:
        raise ValueError("CSVの文字コードを読み取れません")
    rows = list(csv.reader(io.StringIO(text)))
    if not rows:
        return []
    headers = [h.strip().replace("\ufeff", "") for h in rows[0]]
    if headers and ("競馬場" in headers[0] or "レース番号" in headers):
        data_rows = rows[1:]
    else:
        headers = []
        data_rows = rows
    return [(row, {key: row[i].strip() if i < len(row) else "" for i, key in enumerate(headers)})
            for row in data_rows if len(row) >= 6 and any(x.strip() for x in row)]


def cell(row, mapped, *aliases, idx=None):
    for alias in aliases:
        if alias in mapped:
            return mapped[alias]
    return row[idx].strip() if idx is not None and len(row) > idx else ""


def enrich_headerless_rows(rows, kind):
    """Map only documented columns in exact-width official NAR schemas."""
    schemas = {
        "horselist": (36, {
            0:"競馬場", 1:"競走年月日", 2:"レース番号", 3:"枠番", 5:"馬番",
            6:"馬名", 10:"生年月日", 16:"負担重量", 17:"騎手成績",
            22:"馬体重", 23:"馬体重増減", 24:"全成績",
            27:"当競馬場成績", 28:"うち当距離成績", 31:"着順", 32:"タイム",
        }),
        "racelist": (66, {
            0:"競馬場", 1:"競走年月日", 2:"レース番号", 3:"発走時刻",
            23:"距離", 24:"天候", 25:"馬場",
            **{50+i:f"コーナー名称{i+1}" for i in range(8)},
            **{58+i:f"コーナー通過順{i+1}" for i in range(8)},
        }),
    }
    if kind not in schemas:
        return rows
    width, columns = schemas[kind]
    return [(row, {name:row[i].strip() for i,name in columns.items()}
             if not mapped and len(row) == width else mapped)
            for row,mapped in rows]


def load_zip_tables(zip_data):
    if len(zip_data) > MAX_DOWNLOAD:
        raise ValueError("ダウンロードファイルの容量が上限を超えました")
    tables = {}
    with zipfile.ZipFile(io.BytesIO(zip_data)) as z:
        for member in z.infolist():
            name = member.filename.lower()
            if not name.endswith(".csv") or member.file_size > MAX_FILE:
                continue
            kind = next((x for x in ("racelist", "horselist", "payback") if x in name), None)
            if kind:
                tables[kind] = enrich_headerless_rows(parse_csv_bytes(z.read(member)), kind)
    if "racelist" not in tables or "horselist" not in tables:
        raise ValueError("公式ZIPにレース一覧・出馬表CSVがありません")
    return tables


def row_key(row, fields):
    raw, dic = row
    venue = cell(raw, dic, "競馬場", idx=0)
    date = re.sub("[^0-9]", "", cell(raw, dic, "競走年月日", "開催日", idx=1))
    race = as_int(cell(raw, dic, "レース番号", idx=2))
    if not venue or len(date) != 8 or not race or not 1 <= race <= 20:
        return None
    return venue, date, race


def parse_start(date, value):
    cleaned = re.sub(r"[^0-9]", "", str(value or ""))
    if len(cleaned) == 3:
        cleaned = "0" + cleaned
    if len(cleaned) != 4:
        return None
    try:
        return dt.datetime.strptime(date + cleaned, "%Y%m%d%H%M").replace(tzinfo=JST)
    except ValueError:
        return None


def parse_races(tables):
    race_info, horse_rows = {}, {}
    for item in tables["racelist"]:
        key = row_key(item, TRACK_FIELDS)
        if key is None:
            continue
        row, fields = item
        start = parse_start(key[1], cell(row, fields, "発走時刻", idx=3))
        if start is None:
            continue
        race_info[key] = {"start": start, "name": f"{key[0]} {key[2]}R",
                          "entry_context": {
                              "distance_m": as_int(cell(row, fields, "距離", idx=23)),
                              "weather": cell(row, fields, "天候", idx=24),
                              "track_condition": cell(row, fields, "馬場", "馬場状態", idx=25),
                          }}
    for item in tables["horselist"]:
        key = row_key(item, TRACK_FIELDS)
        if key is None:
            continue
        row, fields = item
        no = as_int(cell(row, fields, "馬番", idx=5))
        name = cell(row, fields, "馬名", idx=6)
        if not no or no < 1 or no > 30 or not name:
            continue
        # Critical: result columns are NEVER used to predict.
        frame_no = as_int(cell(row, fields, "枠番"))
        horse = {
            "no": no,
            "frame_no": frame_no if frame_no is not None and 1 <= frame_no <= 8 else None,
            "name": name[:60],
            "history_key": horse_key(fields),
            "overall": stats(cell(row, fields, "全成績", idx=24)),
            "venue": stats(cell(row, fields, "当競馬場成績", idx=27)),
            "distance": stats(cell(row, fields, "うち当距離成績", idx=28)),
            "jockey": stats(cell(row, fields, "騎手成績", idx=17)),
            "entry_weight_text": cell(row, fields, "負担重量", idx=16),
            # NAR official horselist schema: columns 23/24 (1-based).
            # Never guess positions in a named or unexpected-length schema.
            "body_weight_text": cell(row, fields, "馬体重", idx=22 if not fields and len(row) == 36 else None),
            "body_weight_change_text": cell(row, fields, "馬体重増減", "馬体重増減値", "増減", idx=23 if not fields and len(row) == 36 else None),
            "rank": as_int(cell(row, fields, "着順", idx=31))
        }
        horse_rows.setdefault(key, []).append(horse)
    out = []
    for key, meta in race_info.items():
        horses = horse_rows.get(key, [])
        nums = [h["no"] for h in horses]
        if len(horses) < 3 or len(nums) != len(set(nums)):
            continue
        out.append({
            "id": f"nar-{key[1]}-{key[0]}-{key[2]:02d}",
            "date": f"{key[1][:4]}-{key[1][4:6]}-{key[1][6:]}",
            "venue": key[0], "race_no": key[2], "name": meta["name"],
            "start": meta["start"], "horses": horses,
            "entry_context": meta["entry_context"]
        })
    return sorted(out, key=lambda r: (r["start"], r["venue"]))


def odds_market_index(zip_data, diagnostics=None):
    """Stream only official single-win odds from NAR's separate odds ZIP."""
    if len(zip_data) > MAX_ODDS_DOWNLOAD:
        raise ValueError("オッズZIPが大きすぎます")
    out = {}
    counts = {"files": 0, "rows": 0, "win_rows": 0, "valid_win_rows": 0}
    with zipfile.ZipFile(io.BytesIO(zip_data)) as z:
        members = [m for m in z.infolist()
                   if m.filename.lower().endswith("_odds.csv") and m.file_size <= MAX_ODDS_FILE]
        if not members:
            raise ValueError("公式オッズCSVがありません")
        counts["files"] = len(members)
        for member in members:
            with z.open(member) as handle:
                sample = handle.read(4096)
            encoding = detect_odds_csv_encoding(sample)
            with z.open(member) as handle:
                reader = csv.reader(io.TextIOWrapper(handle, encoding=encoding, errors="replace", newline=""))
                first = next(reader, None)
                if not first:
                    continue
                header = [unicodedata.normalize("NFKC", x.replace("\ufeff", "")).strip() for x in first]
                mapped = "競馬場" in header and "賭式" in header
                columns = {name: idx for idx, name in enumerate(header)} if mapped else {}
                def get(row, key, fallback):
                    pos = columns.get(key, fallback)
                    return row[pos].strip() if len(row) > pos else ""
                def consume(row):
                    counts["rows"] += 1
                    bet = re.sub(r"\s+", "", unicodedata.normalize("NFKC", get(row, "賭式", 3)))
                    if bet not in ("単勝", "単勝式"):
                        return
                    counts["win_rows"] += 1
                    venue = get(row, "競馬場", 0)
                    date = re.sub("[^0-9]", "", get(row, "競走年月日", 1))
                    race_no = as_int(get(row, "レース番号", 2))
                    horse_no = as_int(get(row, "番号1", 4))
                    popularity = as_int(get(row, "人気", 9))
                    try:
                        odds = float(get(row, "オッズ", 7))
                    except (TypeError, ValueError):
                        return
                    if not venue or len(date) != 8 or not race_no or not horse_no or not math.isfinite(odds) or odds < 1 or odds >= 10000:
                        return
                    counts["valid_win_rows"] += 1
                    market = {"no": horse_no, "odds": round(odds, 1)}
                    if popularity is not None and 1 <= popularity <= 50:
                        market["popularity"] = popularity
                    out.setdefault((venue, date, race_no), {})[horse_no] = market
                if not mapped:
                    consume(first)
                for row in reader:
                    consume(row)
    if diagnostics is not None:
        diagnostics.update(counts)
        diagnostics["race_dates"] = sorted({key[1] for key in out})
    return out



def normalized(values):
    total = sum(values)
    if not values or not math.isfinite(total) or total <= 0:
        return None
    return [v / total for v in values]


def form_probabilities(race):
    scores = [(.45 * shrink_rate(h["overall"])
               + .25 * shrink_rate(h["distance"])
               + .20 * shrink_rate(h["venue"])
               + .10 * shrink_rate(h["jockey"])) for h in race["horses"]]
    return normalized([math.exp(7 * (x - max(scores))) for x in scores])


def market_probabilities(horses, odds_by_no):
    """Only complete snapshots from the forecast run are usable."""
    if not isinstance(odds_by_no, dict):
        return None
    implied = []
    for h in horses:
        row = odds_by_no.get(h["no"])
        if not isinstance(row, dict):
            return None
        try:
            odds = float(row["odds"])
        except (KeyError, TypeError, ValueError):
            return None
        if not math.isfinite(odds) or not 1 <= odds < 10000:
            return None
        implied.append(1 / max(1.01, odds))
    return normalized(implied)


def learn_parameters(records, now):
    """Train on strictly pre-lock, settled conventional-racing snapshots.

    Fit on the earlier 70%; accept a changed parameter only if it also
    reduces log loss on the untouched later 30%. Never use display odds.
    """
    history = []
    id_counts = {}
    for record in records:
        if isinstance(record, dict) and isinstance(record.get("id"), str):
            ident = record["id"]
            id_counts[ident] = id_counts.get(ident, 0) + 1
    for record in records:
        try:
            if (not isinstance(record, dict) or not record.get("id")
                    or id_counts.get(record["id"]) != 1 or record.get("status") == "draft"
                    or record.get("result_alternatives") or not record.get("venue")
                    or is_banei_venue(record["venue"])):
                continue
            settled = dt.datetime.fromisoformat(record["settled_at"])
            locked = dt.datetime.fromisoformat(record["locked_at"])
            predicted = dt.datetime.fromisoformat(record["predicted_at"])
            cutoff = dt.datetime.fromisoformat(record["cutoff_at"])
            start = dt.datetime.fromisoformat(record["start_at"])
            if not all(x.utcoffset() is not None for x in (settled, locked, predicted, cutoff, start)):
                continue
            if not (predicted <= locked < cutoff and start - cutoff in (dt.timedelta(minutes=15), FORECAST_LOCK_BEFORE_START)
                    and start <= settled < now):
                continue
            rows = record["ranking"]
            result = record["result"]
            ids = [r["no"] for r in rows]
            # Mixed win probabilities are not independent form inputs.
            values = [float(r["form_probability"]) for r in rows]
            if not (len(result) == 3 and len(set(result)) == 3 and set(result).issubset(ids)
                    and len(ids) >= 3 and len(set(ids)) == len(ids)
                    and all(math.isfinite(v) and v > 0 for v in values)):
                continue
            history.append((settled, record, ids, normalized(values), ids.index(result[0])))
        except (KeyError, TypeError, ValueError, IndexError, OverflowError, AttributeError):
            continue
    history.sort(key=lambda x: (x[0], x[1]["id"]))
    history = history[-400:]
    n = len(history)

    def validated_parameter(rows, candidates, baseline, loss, minimum, penalty=None):
        # A small or non-improving validation set leaves the baseline intact.
        if len(rows) < minimum:
            return baseline, None
        split = int(len(rows) * .7)
        train, holdout = rows[:split], rows[split:]
        regularize = penalty or (lambda v: .006 * (v-baseline)**2)
        candidate = min(candidates, key=lambda v: loss(train, v) + regularize(v))
        old_loss, new_loss = loss(holdout, baseline), loss(holdout, candidate)
        accepted = candidate != baseline and new_loss < old_loss - .005
        return (candidate if accepted else baseline), {
            "training_races": len(train), "validation_races": len(holdout),
            "baseline_log_loss": round(old_loss, 6),
            "candidate_log_loss": round(new_loss, 6),
            "candidate": candidate, "accepted": accepted}

    def form_loss(rows, a):
        return sum(-math.log(max(normalized([p ** a for p in probs])[pos], 1e-10))
                   for _, _, _, probs, pos in rows) / len(rows)

    alpha, form_validation = validated_parameter(
        history, [.5, .75, 1., 1.25, 1.5, 2.], 1., form_loss, 100)
    prelock = []
    for _, record, ids, form, winner_pos in history:
        snap = record.get("market_at_lock")
        if not isinstance(snap, dict):
            continue
        try:
            observed = dt.datetime.fromisoformat(snap["updated_at"])
            locked = dt.datetime.fromisoformat(record["locked_at"])
            deadline = dt.datetime.fromisoformat(record["cutoff_at"])
            if not observed <= locked < deadline or locked - observed > MAX_FORECAST_ODDS_AGE:
                continue
            odds = {h["no"]: h for h in snap["horses"]}
            if len(odds) != len(snap["horses"]):
                continue
            market = market_probabilities([{"no": no} for no in ids], odds)
            if market:
                prelock.append((form, market, winner_pos))
        except (KeyError, TypeError, ValueError, IndexError, OverflowError):
            continue

    def market_loss(rows, params):
        a, w = params
        total = 0.
        for form, market, i in rows:
            p = normalized([v ** a for v in form])
            total -= math.log(max((1-w)*p[i] + w*market[i], 1e-10))
        return total / len(rows)

    # Fit the market-specific form temperature and weight jointly on the
    # earlier subset. Do not reuse the form-only holdout choice here.
    market_params, market_validation = validated_parameter(
        prelock, list(itertools.product([.5, .75, 1., 1.25, 1.5, 2.],
                                       [.5, .6, .7, .8, .9, 1.])),
        (1., .8), market_loss, 100,
        penalty=lambda v: .006*(v[0]-1.)**2 + .01*(v[1]-.8)**2)
    market_alpha, weight = market_params
    if market_validation:
        market_validation["candidate"] = list(market_validation["candidate"])
    podium = calibration_for_podium([r for _, r, _, _, _ in history], now, market_alpha)
    return {"form_alpha": alpha, "market_form_alpha": market_alpha,
            "market_weight": weight, **podium,
            "form_training_races": n, "market_training_races": len(prelock),
            "calibration_policy": "conventional_temporal_holdout_v1",
            "form_validation": form_validation, "market_validation": market_validation}


def parse_entry_weight(raw, banei=False):
    """Return (kg, reason); never impute or infer weight from another field."""
    if raw is None or not str(raw).strip():
        return None, "source_blank"
    text = unicodedata.normalize("NFKC", str(raw)).strip()
    if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", text):
        return None, "invalid_format"
    try:
        value = float(text)
    except (ValueError, OverflowError):
        return None, "invalid_format"
    lo, hi = (300, 1200) if banei else (35, 80)
    if not math.isfinite(value) or not lo <= value <= hi:
        return None, "outside_screening_range"
    return value, "valid"


def parse_body_weight(raw, change=None):
    """Parse named entry fields only; do not infer body mass from carried weight."""
    text = unicodedata.normalize("NFKC", str(raw or "")).strip().replace("−", "-")
    match = re.fullmatch(r"(\d{3,4})(?:\s*\(([+-]?\d{1,3})\))?", text)
    if not match or not 250 <= int(match[1]) <= 1400:
        return None, None
    separate = unicodedata.normalize("NFKC", str(change if change is not None else "")).strip().replace("−", "-")
    if separate and not re.fullmatch(r"[+-]?\d{1,3}", separate):
        return int(match[1]), None
    inline = int(match[2]) if match[2] is not None else None
    delta = int(separate) if separate else inline
    if (separate and inline is not None and delta != inline) or (delta is not None and abs(delta) > 100):
        delta = None
    return int(match[1]), delta


def prelock_context(race, predicted_at):
    """Capture only observed entry metadata; do not consume results or alter scores."""
    observed = race.get("entry_observed_at")
    start = race.get("start")
    if not isinstance(observed, dt.datetime) or not isinstance(start, dt.datetime):
        return None
    if any(x.tzinfo is None for x in (observed, start, predicted_at)):
        return None
    if not observed <= predicted_at < start - FORECAST_LOCK_BEFORE_START:
        return None
    if observed.astimezone(JST).date().isoformat() != race.get("date"):
        return None
    if any(h.get("rank") for h in race["horses"]):
        return None
    entry = race.get("entry_context") or {}
    banei = is_banei_venue(race.get("venue", ""))
    condition = str(entry.get("track_condition") or "").strip()
    if banei:
        try:
            moisture = float(condition.rstrip("%"))
            moisture = moisture if math.isfinite(moisture) and 0 <= moisture <= 100 else None
        except (ValueError, TypeError):
            moisture = None
        condition = None
    else:
        moisture = None
        condition = condition if condition in ("良","稍重","重","不良") else None
    distance = entry.get("distance_m")
    distance = distance if type(distance) is int and 100 <= distance <= 5000 else None
    weather = str(entry.get("weather") or "").strip()
    weather = weather if weather in ("晴","曇","雨","小雨","雪","小雪","霧") else None
    rows = []
    weight_quality = {k: 0 for k in ("valid", "source_blank", "invalid_format", "outside_screening_range")}
    for h in race["horses"]:
        value, reason = parse_entry_weight(h.get("entry_weight_text"), banei)
        weight_quality[reason] += 1
        body, delta = parse_body_weight(h.get("body_weight_text"), h.get("body_weight_change_text"))
        rows.append({"no":h["no"],"weight_kg":value,"body_weight_kg":body,
                     "body_weight_change_kg":delta})
    return {"version":"entry_context_v1","source":"NAR daily entry CSV",
            "observed_at":observed.isoformat(timespec="seconds"),
            "discipline":"banei" if banei else "flat",
            "distance_m":distance,"weather":weather,"track_condition":condition,
            "banei_moisture_percent":moisture,
            "weight_kind":"loading" if banei else "carried","horses":rows,
            "weight_quality":weight_quality,
            "role":"diagnostic_only_not_used_in_ranking"}


def observed_feature_shadow(race):
    """Pre-race, leakage-safe feature baseline. Never modifies production ranking."""
    rows = []
    features = race.get("recent_features", [])
    for i, horse in enumerate(race["horses"]):
        recent = features[i] if i < len(features) else None
        factors = {}
        if recent and len(recent) >= 2 and recent[1] > 0:
            factors["recent_time_corner"] = round(float(recent[0]), 5)
        for source, label in (("distance", "distance"), ("venue", "venue"),
                              ("jockey", "jockey"), ("overall", "overall")):
            stat = horse.get(source)
            if stat and len(stat) == 2 and stat[1] > 0:
                factors[label] = round((stat[0] + 1) / (stat[1] + 10), 5)
        # An equal-weight, missing-aware diagnostic, not a calibrated probability.
        score = round(sum(factors.values()) / len(factors), 5) if factors else None
        rows.append({"no": horse["no"], "score": score, "factors": factors,
                     "coverage": len(factors)})
    ranked = sorted((r for r in rows if r["score"] is not None),
                    key=lambda r: (-r["score"], r["no"]))
    coverage = {key: sum(key in row["factors"] for row in rows) for key in ("recent_time_corner", "distance", "venue", "jockey", "overall")}
    coverage.update({key: sum(h.get(key) is not None for h in race["horses"]) for key in ("running_style", "track_condition", "carried_weight")})
    return {"version": "observed_features_v1", "coverage_counts": coverage, "horse_count": len(rows), "ranking": rows,
            "top_no": ranked[0]["no"] if len(ranked) >= 3 else None,
            "missing": ["running_style", "track_condition", "carried_weight"],
            "note": "近走時計差・4角位置、距離・競馬場・騎手・全成績を利用。脚質・馬場・斤量は未取得のため評価対象外。学習済み確率ではない。"}

def contextual_form_shadow(race, baseline, market_p, config):
    """Prospective accuracy experiment; no tickets or production picks change."""
    horses = race["horses"]
    if is_banei_venue(race["venue"]):
        return {"version": "contextual_form_v1", "status": "excluded_banei"}
    if len(horses) < 3:
        return {"version": "contextual_form_v1", "status": "insufficient_field"}
    recent = race.get("recent_features") or []
    covered = 0
    ratings = []
    for i, horse in enumerate(horses):
        # Sparse course/distance records shrink toward the horse's own
        # overall rate rather than an unrelated fixed population mean.
        overall = shrink_rate(horse.get("overall"))
        def local_rate(key):
            return shrink_rate(horse.get(key), prior=overall, strength=12)
        rating = (.40 * overall + .25 * local_rate("distance")
                  + .25 * local_rate("venue") + .10 * shrink_rate(horse.get("jockey")))
        feature = recent[i] if i < len(recent) else None
        # Recent margin/corner score is centered; sparse runs have less effect.
        adjustment = 0.
        if (feature and len(feature) >= 2 and math.isfinite(feature[0])
                and 0 <= feature[0] <= 1 and 1 <= feature[1] <= 3):
            adjustment = .8 * (feature[0] - .5) * feature[1] / 3.
            covered += 1
        ratings.append(7 * rating + adjustment)
    if covered * 2 < len(horses):
        return {"version": "contextual_form_v1", "status": "insufficient_recent",
                "covered": covered, "horse_count": len(horses)}
    form = normalized([math.exp(v - max(ratings)) for v in ratings])
    alpha = config.get("market_form_alpha", config["form_alpha"]) if market_p else config["form_alpha"]
    form = normalized([v ** alpha for v in form])
    weight = config["market_weight"] if market_p else 0.
    candidate = [(1-weight)*p + weight*market_p[i] if market_p else p
                 for i, p in enumerate(form)]
    return {"version": "contextual_form_v1", "status": "ready",
            "covered": covered, "horse_count": len(horses),
            "market_available": bool(market_p),
            "probabilities": [{"no": h["no"], "baseline": round(baseline[i], 10),
                               "candidate": round(candidate[i], 10)}
                              for i, h in enumerate(horses)]}


def extended_context_shadow(race, baseline, market_p, config, context):
    """Freeze a separate prospective model and missing-aware feature diagnostics."""
    banei = is_banei_venue(race["venue"])
    version = "banei_prior_finish_v1" if banei else "flat_five_run_v1"
    result = {"version": version, "status": "insufficient_history",
              "market_available": bool(market_p), "horses": []}
    extended = race.get("extended_recent") or []
    condition = (context or {}).get("track_condition")
    distance = (context or {}).get("distance_m")
    weights = {h["no"]: h["weight_kg"] for h in (context or {}).get("horses", [])}
    bodies = {h["no"]: h for h in (context or {}).get("horses", [])}
    scores = []
    covered = 0
    early_positions = []
    def weighted(values):
        return (.5 + sum(w*v for w,v in values))/(1+sum(w for w,_ in values)) if values else None
    for i, h in enumerate(race["horses"]):
        runs = extended[i] if i < len(extended) and extended[i] else []
        field = "finish_percentile" if banei else "score"
        observed = [(5-j, r[field]) for j,r in enumerate(runs[:5]) if r.get(field) is not None]
        recent = weighted(observed)
        matching = [(5-j, r["score"]) for j,r in enumerate(runs[:5])
                    if condition and r.get("condition") == condition and r.get("score") is not None]
        nearby = [(5-j, r["score"]) for j,r in enumerate(runs[:5])
                  if distance and r.get("distance") and abs(r["distance"]-distance) <= 200
                  and r.get("score") is not None]
        surface = weighted(matching)
        distance_rating = weighted(nearby)
        early = [(5-j,r["early_position"]) for j,r in enumerate(runs[:5])
                 if r.get("early_position") is not None]
        early_mean = sum(w*v for w,v in early)/sum(w for w,_ in early) if early else None
        old_weights = [r["weight_kg"] for r in runs[:5] if r.get("weight_kg") is not None]
        current_weight = weights.get(h["no"])
        delta = current_weight - sum(old_weights)/len(old_weights) if current_weight is not None and old_weights and not banei else None
        row = {"no": h["no"], "runs": len(runs), "usable": len(observed),
               "recent_rating": recent, "same_condition_runs": len(matching),
               "same_condition_rating": surface, "near_distance_runs": len(nearby),
               "near_distance_rating": distance_rating,
               "early_position_mean": early_mean if not banei else None,
               "weight_delta_kg": round(delta,2) if delta is not None else None,
               "body_weight_kg": bodies.get(h["no"], {}).get("body_weight_kg"),
               "body_weight_change_kg": bodies.get(h["no"], {}).get("body_weight_change_kg")}
        result["horses"].append(row)
        if early_mean is not None and not banei:
            early_positions.append(early_mean)
        if recent is not None:
            covered += 1
        # Explicitly provisional: weight and pace are diagnostics, not assumed
        # causal advantages. Missing features contribute no adjustment.
        if banei:
            scores.append(recent if recent is not None else .5)
        else:
            score = math.log(max(baseline[i], 1e-12))
            score += .7*(recent-.5)*len(observed)/5 if recent is not None else 0.
            score += .35*(surface-.5)*len(matching)/5 if surface is not None else 0.
            score += .35*(distance_rating-.5)*len(nearby)/5 if distance_rating is not None else 0.
            scores.append(score)
    result["covered"] = covered
    result["pace_proxy"] = {"early_position_covered": len(early_positions),
                            "historically_forward_count": sum(x >= .75 for x in early_positions)}
    if not banei and len(early_positions)*2 >= len(race["horses"]):
        result["pace_proxy"]["status"] = "historical_position_only"
    else:
        result["pace_proxy"]["status"] = "not_available"
    if covered*2 < len(race["horses"]) or not market_p:
        return result
    if banei:
        form = normalized([math.exp(3*(s-max(scores))) for s in scores])
        candidate = [.85*m+.15*f for m,f in zip(market_p,form)]
    else:
        candidate = normalized([math.exp(s-max(scores)) for s in scores])
    result["status"] = "ready"
    result["probabilities"] = [{"no":h["no"], "baseline":round(baseline[i],10),
                                 "candidate":round(candidate[i],10)}
                                for i,h in enumerate(race["horses"])]
    return result


def trifecta_value_shadow(ordered, trifecta_market, timestamp, market_observed_at=None):
    """Conservative diagnostic only: never rewrite immutable production tickets."""
    result = {"policy": "prelock_trifecta_value_shadow_v1", "status": "skip",
              "tickets": [], "stake_yen": 0, "expected_return_ratio": None}
    if not isinstance(trifecta_market, dict) or not trifecta_market:
        result["reason"] = "official_trifecta_odds_missing"
        return result
    try:
        observed = dt.datetime.fromisoformat(market_observed_at) if market_observed_at else None
        if observed is None or observed.tzinfo is None or timestamp - observed > MAX_FORECAST_ODDS_AGE or observed > timestamp:
            result["reason"] = "official_trifecta_odds_stale"
            return result
    except (TypeError, ValueError):
        result["reason"] = "official_trifecta_odds_time_invalid"
        return result
    candidates = []
    for probability, ticket in ordered:
        try:
            quote = float(trifecta_market[tuple(ticket)])
            p = float(probability)
        except (KeyError, ValueError, TypeError, OverflowError):
            continue
        if not (math.isfinite(quote) and 1 < quote < 1000000 and math.isfinite(p) and 0 < p < 1):
            continue
        # Require a 25% modeled margin to allow for probability estimation error.
        ev = p * quote
        if ev >= 1.25:
            candidates.append((ev, tuple(ticket)))
    candidates.sort(key=lambda x: (-x[0], x[1]))
    # Limit downside exposure: no more than 6 distinct 100-yen combinations.
    selected = candidates[:6]
    if not selected:
        result["reason"] = "no_positive_margin_tickets"
        return result
    result.update(status="candidate", tickets=[list(t) for _, t in selected],
                  stake_yen=100*len(selected),
                  expected_return_ratio=round(sum(ev for ev, _ in selected)/len(selected), 4),
                  reason="model_estimate_not_guaranteed")
    return result


def longshot_value_shadow(ranked, quotes, min_odds, threshold=1.25, limit=3):
    """Pre-lock, research-only high-odds cohort; no production ticket changes."""
    if not isinstance(quotes, dict) or not quotes:
        return {"status": "missing_quotes", "tickets": [], "min_odds": min_odds}
    candidates = []
    for ticket, probability in ranked:
        quote = quotes.get(tuple(ticket))
        if not isinstance(quote, (int, float)) or not math.isfinite(quote) or not min_odds <= quote < 1000000:
            continue
        if not isinstance(probability, (int, float)) or not math.isfinite(probability) or not 0 < probability <= 1:
            continue
        expected = probability * quote
        if expected >= threshold:
            candidates.append({"ticket": list(ticket), "official_odds": round(quote, 1),
                               "model_probability": round(probability, 8),
                               "model_return_multiple": round(expected, 3)})
    candidates.sort(key=lambda row: (-row["model_return_multiple"], -row["model_probability"], row["ticket"]))
    selected = candidates[:limit]
    return {"status": "experimental_candidate" if selected else "below_threshold",
            "min_odds": min_odds, "threshold": threshold, "tickets": [row["ticket"] for row in selected],
            "evaluated": selected}


def is_banei_venue(venue):
    return "帯広" in str(venue) or "ばんえい" in str(venue)


def forecast(race, timestamp, market=None, calibration=None, trio_market=None, market_observed_at=None, trifecta_market=None, trifecta_observed_at=None):
    deadline = race["start"] - FORECAST_LOCK_BEFORE_START
    if timestamp >= deadline:
        raise ValueError("発走5分前以降のレースの予想は新規作成しません")
    horses = race["horses"]
    cfg = calibration or {"form_alpha": 1., "market_weight": .8,
                          "form_training_races": 0, "market_training_races": 0}
    original_form = form_probabilities(race)
    market_p = market_probabilities(horses, market)
    form_alpha = cfg.get("market_form_alpha", cfg["form_alpha"]) if market_p else cfg["form_alpha"]
    form = normalized([p ** form_alpha for p in original_form])
    w = cfg["market_weight"] if market_p else 0.
    # Banei uses a different racing mechanism; use a separate, market-only
    # provisional baseline when complete pre-race quotes exist. Never treat
    # conventional distance/jockey form calibration as Banei-trained.
    banei = is_banei_venue(race["venue"])
    probs = list(market_p) if banei and market_p else (
        [(1-w)*p + w*market_p[i] if market_p else p for i, p in enumerate(form)])
    ranked = sorted(range(len(horses)), key=lambda i: (-probs[i], horses[i]["no"]))
    order_config = {**cfg, "trio_market_calibration": None}
    ordered, podium_trios = ticket_ranking(horses, probs, market_p if banei and market_p else form, market_p, order_config)
    place, show = position_weights(market_p if banei and market_p else form, market_p, cfg)
    podium = {horse["no"]: 0. for horse in horses}
    for probability, ticket in ordered:
        for no in ticket:
            podium[no] += probability
    # Anchor the ranking on the most likely winner. Rank the other
    # contenders by their chance of making the podium.
    ranked[1:] = sorted(ranked[1:], key=lambda i: (-podium[horses[i]["no"]], -probs[i], horses[i]["no"]))
    ranking = [{"no": horses[i]["no"], "name": horses[i]["name"],
                **({"frame_no": horses[i]["frame_no"]} if horses[i].get("frame_no") is not None else {}),
                "win_probability": round(probs[i], 6),
                "place_weight": round(place[i], 10), "show_weight": round(show[i], 10),
                "podium_probability": round(podium[horses[i]["no"]], 6),
                "form_probability": round(original_form[i], 6)} for i in ranked]
    five = sorted(row["no"] for row in ranking[:5])
    trio_box = [list(combo) for combo in itertools.combinations(five, 3)]
    # The verified win market is needed to rank combinations outside the top five.
    field_trios = []
    previous_trios = []
    if market_p and len(podium_trios) > len(trio_box):
        field_trios = [list(ticket) for ticket, _ in podium_trios[:len(trio_box)]]
        if cfg.get("trio_market_calibration"):
            _, adjusted_trios = ticket_ranking(horses, probs, form, market_p, cfg)
            previous_trios = field_trios
            field_trios = [list(ticket) for ticket, _ in adjusted_trios[:len(trio_box)]]
    plan = trifecta_plan(five, ordered)
    tickets = plan.pop("tickets")
    if market_p:
        # Preserve the adaptive budget. Rank exact orders across the field.
        chosen = ordered[:len(tickets)]
        tickets = [ticket for _, ticket in chosen]
        plan = {
            "policy": "adaptive_full_field_v1",
            "count": len(tickets), "stake_yen": len(tickets) * 100,
            "candidate_mass": plan["candidate_mass"],
            "covered_mass": round(sum(probability for probability, _ in chosen), 6),
        }
    # Independent observation time: fresh trifecta CSV quotes must not inherit a missing win-market timestamp.
    trifecta_shadow = trifecta_value_shadow(ordered, trifecta_market, timestamp, trifecta_observed_at or market_observed_at)
    if banei and not market_p:
        trifecta_shadow = {"policy": "prelock_trifecta_value_shadow_v1", "status": "skip",
                           "tickets": [], "stake_yen": 0, "reason": "banei_market_missing"}
    value = value_selection(podium_trios, trio_market, timestamp.isoformat(timespec="seconds"))
    shadow = build_shadow_plan(
        ranking, ordered, podium_trios, trio_market,
        timestamp.isoformat(timespec="seconds"), market_p is not None,
        market_observed_at or timestamp.isoformat(timespec="seconds")
    )
    output = {
        "id": race["id"], "date": race["date"], "venue": race["venue"],
        "race_no": race["race_no"], "name": race["name"],
        "start_at": race["start"].isoformat(timespec="minutes"),
        "predicted_at": timestamp.isoformat(timespec="seconds"),
        "locked_at": timestamp.isoformat(timespec="seconds"),
        "cutoff_at": deadline.isoformat(timespec="minutes"),
        "model": ("banei_market_only_provisional_v1" if market_p else "banei_unvalidated_form_fallback_v1") if banei else ("form_market_v5_adaptive" if market_p else "form_v5_adaptive_no_odds"),
        "calibration": {k: (form_alpha if k == "form_alpha" else cfg.get(k)) for k in ("form_alpha", "market_form_alpha", "market_weight",
                  "form_training_races", "market_training_races", "calibration_policy",
                  "form_validation", "market_validation", "place_market_weight",
                  "show_market_weight", "podium_training_races", "trio_market_calibration")},
        "simulation_model": "stage_weights_v1",
        "feature_validation": observed_feature_shadow(race),
        "top3": ranking[:3], "top5": ranking[:5], "ranking": ranking,
        "tickets": tickets, "trio_tickets": field_trios or trio_box,
        "trifecta_diversified_tickets": diversified_trifecta_tickets(ordered, len(tickets)) if market_p else [],
        "trio_value": value,
        "strategy_v5": shadow,
        "trifecta_plan": plan,
        "trifecta_value_shadow": trifecta_shadow,
        "longshot_value_shadow": {
            "policy": "high_odds_research_v1",
            "trio": longshot_value_shadow(podium_trios, trio_market if market_p and not banei else None, 50),
            "trifecta": longshot_value_shadow(
                [(ticket, p) for p, ticket in ordered],
                trifecta_market if market_p and not banei and trifecta_shadow.get("reason") not in
                ("official_trifecta_odds_missing", "official_trifecta_odds_stale", "official_trifecta_odds_time_invalid") else None,
                100),
            "observed_at": timestamp.isoformat(timespec="seconds"),
        },
        "trifecta_purchase_decision": {"action": "skip", "reason": "shadow_not_validated",
                                        "production_tickets_unchanged": True},
        "banei_validation": {"is_banei": banei, "dedicated_model_validated": False,
                             "market_only_baseline": bool(banei and market_p)},
        "result": None, "settled_at": None, "hits": None
    }
    output["feature_validation"]["contextual_form"] = contextual_form_shadow(race, probs, market_p, cfg)
    context = prelock_context(race, timestamp)
    output["feature_validation"]["extended_context"] = extended_context_shadow(race, probs, market_p, cfg, context)
    if context is not None:
        output["entry_context_at_lock"] = context
    if field_trios:
        output["trio_box_tickets"] = trio_box
    if previous_trios:
        output["trio_uncalibrated_tickets"] = previous_trios
    if "recent_features" in race:
        features = race["recent_features"]
        coverage = sum(feature is not None for feature in features)
        trial = {"horses": len(horses), "covered": coverage,
                 "with_three": sum(bool(feature and feature[1] == 3) for feature in features)}
        if len(horses) <= 5:
            trial["status"] = "small_field"
        elif coverage < 3 or coverage * 2 < len(horses):
            trial["status"] = "insufficient_form"
        elif not market_p:
            trial["status"] = "waiting_odds"
        else:
            _, recent = ticket_ranking(horses, probs, form, market_p, stages=(
                recent_adjustment(place, features), recent_adjustment(show, features)))
            _, market_only = ticket_ranking(horses, market_p, market_p, None)
            trial.update(status="ready", tickets=[list(combo) for combo, _ in recent[:10]],
                         market_tickets=[list(combo) for combo, _ in market_only[:10]])
        output["recent_trio"] = trial
    if trifecta_market:
        quotes = {"-".join(map(str, ticket)): trifecta_market[tuple(ticket)]
                  for ticket in (tickets + trifecta_shadow.get("tickets", [])) if tuple(ticket) in trifecta_market}
        if quotes:
            output["trifecta_market_at_lock"] = {
                "odds": quotes, "updated_at": trifecta_observed_at or timestamp.isoformat(timespec="seconds")}
    # Display verified official quotes even in preliminary forecasts. These
    # are observations, not model guesses, and can be incomplete.
    if isinstance(market, dict) and market:
        eligible = {h["no"] for h in horses}
        visible = [dict(market[no]) for no in sorted(market) if no in eligible]
        if visible:
            output["market"] = {
                "horses": visible, "updated_at": market_observed_at or timestamp.isoformat(timespec="seconds")}
    if market_p:
        # Immutable pre-lock input; the display-only 'market' can change later.
        output["market_at_lock"] = {
            "horses": [dict(market[h["no"]]) for h in horses],
            "updated_at": market_observed_at or timestamp.isoformat(timespec="seconds")}
    return output


def payback_index(tables):
    """Official NAR payback.csv rows keyed by race; missing files stay unknown."""
    found = {}
    for item in tables.get("payback", []):
        key = row_key(item, TRACK_FIELDS)
        if key is not None:
            found.setdefault(key, []).append(item)
    return found


def official_payouts(paybacks, race, result):
    """Read confirmed winning numbers and amounts (JPY per 100 yen).
    Index positions follow NAR's May 2026 official CSV specification.
    Never estimate a payout from win odds.
    """
    key = (race["venue"], race["date"].replace("-", ""), race["race_no"])
    rows = paybacks.get(key, [])
    specs = {
        "win": ((4,), 5, False),
        "quinella": ((24, 25), 26, True),
        "exacta": ((28, 29), 30, False),
        "trio": ((44, 45, 46), 47, True),
        "trifecta": ((49, 50, 51), 52, False),
    }
    amounts = {}
    for raw, fields in rows:
        for bet, (number_columns, money_column, unordered) in specs.items():
            numbers = [as_int(raw[i]) if i < len(raw) else None for i in number_columns]
            expected = result[:len(numbers)]
            if any(n is None for n in numbers):
                continue
            if (sorted(numbers) if unordered else numbers) != (sorted(expected) if unordered else expected):
                continue
            amount = as_int(raw[money_column]) if money_column < len(raw) else None
            if amount is not None and 0 < amount <= 100000000:
                amounts[bet] = amount
    return amounts



def official_wide_payouts(paybacks, race, orders):
    """Verified 100-yen wide dividends per winning unordered pair.

    NAR payback.csv positions are zero-based. Each official row can hold
    three wide combinations; dead heats may create multiple rows.
    Incomplete or conflicting data are unknown, never a zero-yen return.
    """
    key = (race["venue"], race["date"].replace("-", ""), race["race_no"])
    rows = paybacks.get(key, [])
    expected = {
        tuple(sorted(pair))
        for order in orders if isinstance(order, list) and len(order) == 3
        for pair in itertools.combinations(order, 2)
    }
    if not rows or len(expected) < 3:
        return None
    found = {}
    for raw, _ in rows:
        for a_pos, b_pos, pay_pos in ((32, 33, 34), (36, 37, 38), (40, 41, 42)):
            if len(raw) <= pay_pos:
                continue
            a, b, pay = as_int(raw[a_pos]), as_int(raw[b_pos]), as_int(raw[pay_pos])
            if a is None or b is None or a == b or pay is None or not 0 < pay <= 100000000:
                continue
            pair = tuple(sorted((a, b)))
            if pair not in expected:
                continue
            if pair in found and found[pair] != pay:
                return None
            found[pair] = pay
    if not expected.issubset(found):
        return None
    return {"-".join(map(str, pair)): found[pair] for pair in sorted(expected)}


def settled_orders(horses):
    ranked = {i: [] for i in (1, 2, 3)}
    for horse in horses:
        if horse["rank"] in ranked:
            ranked[horse["rank"]].append(horse["no"])
    # Competition ranking: 1,1,3 or 1,2,2. Preserve every possible order.
    # Require the expected skipped rank; never invent a missing finisher.
    first, second, third = (sorted(ranked[i]) for i in (1, 2, 3))
    if len(first) == 2 and not second and len(third) == 1:
        return [list(pair) + third for pair in itertools.permutations(first)]
    if len(first) == 1 and len(second) == 2 and not third:
        return [first + list(pair) for pair in itertools.permutations(second)]
    if len(first) != 1 or len(second) != 1:
        return []
    return [first + second + [no] for no in third]


def frozen_trio_tickets(pred):
    """Never synthesize new picks using results. Older records derive unordered
    combos only from the originally saved, pre-race trifecta tickets.
    """
    stored = pred.get("trio_tickets")
    if isinstance(stored, list):
        return [sorted(x) for x in stored if isinstance(x, list) and len(x) == 3]
    existing = pred.get("tickets") or []
    seen = set()
    output = []
    for ticket in existing:
        if not isinstance(ticket, list) or len(ticket) != 3:
            continue
        key = tuple(sorted(ticket))
        if len(set(key)) != 3 or key in seen:
            continue
        seen.add(key)
        output.append(list(key))
    return output


def trio_multi_hit(pred, result):
    if not isinstance(result, list) or len(result) != 3:
        return False
    return sorted(result) in frozen_trio_tickets(pred)


def settle(pred, result, now, alternatives=()):
    if pred.get("result") is not None:
        return False
    start = dt.datetime.fromisoformat(pred["start_at"])
    if now < start + dt.timedelta(minutes=3):
        return False
    a, b, _ = result
    orders = alternatives or [result]
    if alternatives:
        pred["result_alternatives"] = alternatives
    guessed = [x["no"] for x in pred["top3"]]
    same_pair = lambda q, w: sorted(q) == sorted(w)
    pred["result"] = result
    pred["settled_at"] = now.isoformat(timespec="seconds")
    value_tickets = [sorted(t) for t in (pred.get("trio_value") or {}).get("tickets", [])]
    pred["hits"] = {
        "win": any(guessed[0] == order[0] for order in orders),
        "quinella": any(same_pair(guessed[:2], order[:2]) for order in orders),
        "exacta": any(guessed[:2] == order[:2] for order in orders),
        "trio": any(same_pair(guessed, order) for order in orders),
        "trio_multi": any(trio_multi_hit(pred, order) for order in orders),
        "trio_value": any(sorted(order) in value_tickets for order in orders),
        "trifecta": any(order in pred["tickets"] for order in orders)
    }
    return True


def summary(predictions):
    valid = [x for x in predictions if isinstance(x.get("hits"), dict)]
    rate = lambda key: round(sum(x["hits"].get(key) is True for x in valid) / len(valid) * 100, 1) if valid else None
    # Include older sealed forecasts only by interpreting their pre-race trifecta
    # shortlist as unordered picks. No horse or probability is added after off.
    multi_eligible = [x for x in valid if frozen_trio_tickets(x)]
    trio_multi_rate = round(
        100 * sum(any(trio_multi_hit(x, order) for order in (x.get("result_alternatives") or [x["result"]]))
                  for x in multi_eligible) / len(multi_eligible), 1
    ) if multi_eligible else None
    return {
        "predicted": len(predictions), "settled": len(valid),
        "pending": len(predictions) - len(valid),
        "win": rate("win"), "quinella": rate("quinella"),
        "exacta": rate("exacta"), "trio": rate("trio"),
        "trio_multi": trio_multi_rate, "trio_multi_settled": len(multi_eligible),
        "trifecta": rate("trifecta"),
        "note": "発走前に予想した確定レースのみ。三連複本線1点と三連複候補は別集計。各レースの保存済み買い目を使用し、点数は予想方式により異なります。"
    }


def display_market(race, quotes, previous, now):
    """Keep the last official quote per horse without redating missing rows."""
    previous = previous or {}
    saved = previous.get("market") or previous.get("market_at_lock") or {}
    eligible = {h["no"] for h in race["horses"]}
    latest = {no: quote for no, quote in quotes.items() if no in eligible}
    saved_rows = {h["no"]: h for h in saved.get("horses", []) if h["no"] in eligible}
    if not latest:
        return {**saved, "horses": list(saved_rows.values())} if saved_rows else None
    rows = [latest[no] if no in latest else
            {**saved_rows[no], "observed_at": saved_rows[no].get("observed_at", saved.get("updated_at"))}
            for no in sorted(latest.keys() | saved_rows.keys())]
    if rows == saved.get("horses"):
        return saved
    return {"horses": rows, "updated_at": now.isoformat(timespec="seconds")}


def retrospective_missing(race, now, features):
    """Separate post-cutoff reconstruction, never a frozen/live prediction.
    Only prior-day feature scores are eligible; no current odds, current
    cumulative statistics or target-race results enter the ranking.
    """
    if now < race["start"]:
        return None
    horses = race["horses"]
    known = [(h, features.get(h.get("history_key"))) for h in horses]
    valid = [(h, x) for h, x in known if isinstance(x, (list, tuple)) and len(x) >= 2
             and type(x[0]) in (int, float) and math.isfinite(x[0]) and 0 <= x[0] <= 1]
    orders = settled_orders(horses)
    out = {"id": race["id"], "date": race["date"], "venue": race["venue"],
           "race_no": race["race_no"], "start_at": race["start"].isoformat(timespec="minutes"),
           "reconstructed_at": now.isoformat(timespec="seconds"),
           "policy": "prior_day_form_reconstruction_v1", "official_result": orders[0] if orders else None,
           "covered": len(valid), "field_size": len(horses), "ranking": [],
           "status": "insufficient_prior_form"}
    if len(valid) >= 3 and len(valid) * 2 >= len(horses):
        scores = {h["no"]: x[0] for h, x in valid}
        ordered = sorted(valid, key=lambda item: (-scores[item[0]["no"]], item[0]["no"]))
        out["ranking"] = [{"no": h["no"], "name": h["name"], "prior_form_score": round(x[0], 5)}
                          for h, x in ordered[:5]]
        out["status"] = "retrospective"
    return out


def update_data(races, now, previous, paybacks=None, odds_index=None, trio_index=None, trifecta_index=None):
    old = previous.get("races", [])
    if not isinstance(old, list):
        raise ValueError("保存された予想履歴の形式が不正です")
    entries = {p["id"]: copy.deepcopy(p) for p in old if isinstance(p, dict) and p.get("id")}
    old_drafts = previous.get("drafts", [])
    if not isinstance(old_drafts, list):
        raise ValueError("事前予想の保存形式が不正です")
    drafts = {
        p["id"]: copy.deepcopy(p) for p in old_drafts
        if isinstance(p, dict) and isinstance(p.get("id"), str)
        and p["id"] not in entries
    }
    calibration = learn_parameters(old, now)
    past_schedule = previous.get("schedule", [])
    if not isinstance(past_schedule, list):
        past_schedule = []
    schedule_by_id = {
        x["id"]: x for x in past_schedule
        if isinstance(x, dict) and isinstance(x.get("id"), str)
        and isinstance(x.get("date"), str)
    }
    for race in races:
        # Official outcomes are independent of whether a pre-cutoff prediction exists.
        # Preserve confirmed results when a later source snapshot omits ranks.
        item = {**schedule_by_id.get(race["id"], {}),
            "id": race["id"], "date": race["date"], "venue": race["venue"],
            "race_no": race["race_no"], "name": race["name"],
            "start_at": race["start"].isoformat(timespec="minutes")
        }
        orders = settled_orders(race["horses"]) if now >= race["start"] else []
        if orders and len({tuple(x[:2]) for x in orders}) > 1:
            if not all("trifecta" in official_payouts(paybacks or {}, race, x) for x in orders):
                orders = []
        if orders:
            item["official_result"] = orders[0]
            item["official_result_alternatives"] = orders if len(orders) > 1 else []
            item["official_finish_order"] = sorted(
                ({"no": h["no"], "name": h["name"], "rank": h["rank"]}
                 for h in race["horses"] if h["rank"] and h["rank"] > 0),
                key=lambda h: (h["rank"], h["no"]))
            if len(orders) == 1:
                item["official_payouts"] = {**item.get("official_payouts", {}),
                    **official_payouts(paybacks or {}, race, orders[0])}
            else:
                item.pop("official_payouts", None)
        schedule_by_id[race["id"]] = item
    oldest_date = (now.date() - dt.timedelta(days=35)).isoformat()
    calendar = sorted(
        (x for x in schedule_by_id.values() if x["date"] >= oldest_date),
        key=lambda x: (x["date"], x["venue"], x["race_no"])
    )[-1200:]
    schedule_changed = calendar != previous.get("schedule", [])
    added = 0
    settled = 0
    payout_updated = 0
    odds_updated = 0
    paybacks = paybacks or {}
    odds_index = odds_index or {}
    trio_index = trio_index or {}
    trifecta_index = trifecta_index or {}

    # Seal a snapshot that was computed before T-5, even if this scheduled
    # workflow was delayed or today's official CSV no longer lists that race.
    # Never recompute a snapshot after the deadline or use race results in it.
    for ident, draft in list(drafts.items()):
        try:
            cutoff = dt.datetime.fromisoformat(draft["cutoff_at"])
            predicted = dt.datetime.fromisoformat(draft["predicted_at"])
            start_at = dt.datetime.fromisoformat(draft["start_at"])
            valid = (predicted < cutoff and start_at - cutoff in (dt.timedelta(minutes=15), FORECAST_LOCK_BEFORE_START)
                     and predicted < now and len(draft.get("top3", [])) == 3)
        except (KeyError, TypeError, ValueError):
            valid = False
        if not valid or ident in entries:
            del drafts[ident]
            continue
        if now >= cutoff:
            sealed = dict(draft)
            sealed.pop("status", None)
            # locked_at is the source snapshot timestamp, not an invented
            # action execution time; finalized_at records actual commit work.
            sealed["locked_at"] = sealed["predicted_at"]
            sealed["finalized_at"] = now.isoformat(timespec="seconds")
            entries[ident] = sealed
            del drafts[ident]
            added += 1

    result_details_updated = 0
    for race in races:
        ident = race["id"]
        market_key = (race["venue"], race["date"].replace("-", ""), race["race_no"])
        market = odds_index.get(market_key, {})
        deadline = race["start"] - FORECAST_LOCK_BEFORE_START
        if ident not in entries:
            if now < deadline and not any(h["rank"] in (1, 2, 3) for h in race["horses"]):
                # Publish a preliminary prediction early, keep updating it
                # with only data available strictly before the T-5 cutoff.
                prior = drafts.get(ident)
                official_trios = trio_index.get(market_key, {})
                prior_market = (prior or {}).get("market_at_lock") or {}
                prior_quotes = {row["no"]: row for row in prior_market.get("horses", [])}
                observed = prior_market.get("updated_at")
                use_prior = (observed and not market_probabilities(race["horses"], market)
                             and dt.timedelta(0) <= now - dt.datetime.fromisoformat(observed) <= MAX_FORECAST_ODDS_AGE
                             and market_probabilities(race["horses"], prior_quotes))
                proposal = forecast(race, now, prior_quotes if use_prior else market, calibration,
                                    official_trios, observed if use_prior else None, trifecta_index.get(market_key),
                                    now.isoformat(timespec="seconds") if trifecta_index.get(market_key) else None)
                visible = display_market(race, market, prior, now)
                if visible:
                    proposal["market"] = visible
                else:
                    proposal.pop("market", None)
                proposal.pop("locked_at", None)
                proposal["status"] = "draft"
                proposal["created_at"] = prior.get("created_at", prior["predicted_at"]) if prior else proposal["predicted_at"]
                drafts[ident] = proposal
            continue

        # Frozen picks never change. Display-only market data and verified
        # results may still be added after the race without touching the picks.
        record = entries[ident]
        visible = display_market(race, market, record, now)
        if visible and visible != record.get("market"):
            record["market"] = visible
            odds_updated += 1
        orders = settled_orders(race["horses"])
        order = orders[0] if orders else None
        alternatives = orders if len(orders) > 1 else []
        # For first/second-place dead heats require official ordered payout evidence
        # for every alternative before publishing a settled result.
        if alternatives and len({tuple(x[:2]) for x in alternatives}) > 1:
            if not all("trifecta" in official_payouts(paybacks, race, x) for x in alternatives):
                order = None
        if order and settle(record, order, now, alternatives):
            settled += 1
        record = entries[ident]
        if isinstance(record.get("result"), list):
            if order == record["result"]:
                finish_order = sorted(
                    ({"no": h["no"], "name": h["name"], "rank": h["rank"]}
                     for h in race["horses"] if h["rank"] and h["rank"] > 0),
                    key=lambda h: (h["rank"], h["no"]))
                if len(finish_order) > len(record.get("finish_order", [])):
                    record["finish_order"] = finish_order
                    result_details_updated += 1
            verified = official_payouts(paybacks, race, record["result"])
            wide = official_wide_payouts(
                paybacks, race, record.get("result_alternatives") or [record["result"]])
            wide_changed = wide is not None and wide != record.get("wide_payouts")
            if wide_changed:
                record["wide_payouts"] = wide
            if record.get("result_alternatives"):
                by_ticket = {}
                early_tie = len({tuple(x[:2]) for x in record["result_alternatives"]}) > 1
                for actual in record["result_alternatives"]:
                    amounts = official_payouts(paybacks, race, actual)
                    specs = [("trio", sorted(actual)), ("trifecta", actual)]
                    if early_tie:
                        specs += [("win", actual[:1]), ("quinella", sorted(actual[:2])), ("exacta", actual[:2])]
                    for bet, ticket in specs:
                        if bet in amounts:
                            by_ticket.setdefault(bet, {})["-".join(map(str, ticket))] = amounts[bet]
                old_by_ticket = record.get("payouts_by_ticket") or {}
                combined = {**old_by_ticket, **{
                    bet: {**old_by_ticket.get(bet, {}), **values} for bet, values in by_ticket.items()
                }}
                if combined != old_by_ticket:
                    record["payouts_by_ticket"] = combined
                    payout_updated += 1
                verified = {} if early_tie else {bet: amount for bet, amount in verified.items() if bet not in ("trio", "trifecta")}
            if verified:
                old_amounts = record.get("payouts") or {}
                if any(old_amounts.get(k) != v for k, v in verified.items()):
                    record["payouts"] = {**old_amounts, **verified}
                    payout_updated += 1
                    wide_changed = False
            if wide_changed:
                payout_updated += 1

    # Frozen forecasts are an audit ledger. Truncating to 5000 would silently
    # erase older records and conflict with verify_history_preserved().
    # Retain all records; migrate to an archive before imposing a storage cap.
    predictions = sorted(entries.values(), key=lambda x: (x["date"], x["start_at"]), reverse=True)
    # Keep reconstructed records isolated from forecasts, training and ROI.
    retrospective = {x["id"]: x for x in previous.get("retrospective_missing", [])
                     if isinstance(x, dict) and x.get("id") not in entries and x.get("id") not in drafts}
    for race in races:
        ident = race["id"]
        if ident in entries or ident in drafts or now < race["start"]:
            continue
        features = race.get("reconstruction_features")
        if not isinstance(features, dict):
            continue
        rec = retrospective_missing(race, now, features)
        if rec is not None:
            existing = retrospective.get(ident)
            # Keep the first reconstructed ranking; only improve missing
            # coverage and attach actual outcomes later, in this separate ledger.
            if existing and existing.get("status") == "retrospective":
                if rec["official_result"] and not existing.get("official_result"):
                    retrospective[ident] = {**existing, "official_result": rec["official_result"]}
            elif not existing or rec["covered"] > existing.get("covered", 0) or rec["official_result"] != existing.get("official_result"):
                retrospective[ident] = rec
    reconstructed = sorted(retrospective.values(), key=lambda x: (x["date"], x["start_at"]), reverse=True)
    # Keep draft storage bounded, but not at the expense of upcoming races.
    previews = sorted(drafts.values(), key=lambda x: (x["date"], x["start_at"]), reverse=True)[:500]
    method = "本命は勝率、相手は3着内確率で選び、三連複は上位5頭BOX。三連単は従来の可変点数で、全頭の単勝オッズがある場合は全出走馬から着順の推定確率順に選びます。v5検証用に5〜7頭と公式3連複オッズを比較し見送りを含む別枠の参考買い目を保存。発走5分前まで更新、既存の予想・買い目を変更しません。"
    model_changed = previous.get("method") != method or previous.get("learning") != calibration
    drafts_changed = previews != previous.get("drafts", [])
    return {
        "schema_version": 1, "scope": "NAR地方競馬のみ（中央JRAは対象外）",
        "source": "NAR公式CSVデータ（分析結果のみ表示）",
        "method": method,
        "learning": calibration,
        "updated_at": now.isoformat(timespec="seconds") if (added or settled or payout_updated or odds_updated
                         or result_details_updated or schedule_changed or drafts_changed or model_changed
                         or reconstructed != previous.get("retrospective_missing", []) or not previous)
                      else previous.get("updated_at"),
        "schedule_updated_at": now.isoformat(timespec="seconds") if schedule_changed or not previous else previous.get("schedule_updated_at"),
        "schedule": calendar,
        "drafts": previews,
        "retrospective_missing": reconstructed,
        "races": predictions, "summary": summary(predictions)
    }, added, settled, payout_updated + odds_updated + result_details_updated


def fetch_daily_zip(url=BASE_URL, max_download=MAX_DOWNLOAD):
    request = urllib.request.Request(
        url,
        headers={"User-Agent": "KEIBA-LAB/3.3 (personal race form analysis)", "Accept": "application/zip",
                 **({"Cache-Control": "no-cache", "Pragma": "no-cache"} if url in (BASE_URL, ODDS_URL) else {})}
    )
    with urllib.request.urlopen(request, timeout=25) as response:
        data = response.read(max_download + 1)
    if len(data) > max_download:
        raise ValueError("公式ZIPが容量上限を超えています")
    return data


def monthly_features(target, vintage):
    cache_dir = Path(os.environ.get("RUNNER_TEMP") or tempfile.gettempdir()) / "keiba-form-v2"
    cache = cache_dir / f"schema3-{target}-{vintage}.json"
    try:
        return json.loads(cache.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    day = dt.date.fromisoformat(target)
    first = (day - dt.timedelta(days=LOOKBACK_DAYS)).replace(day=1)
    month = day.replace(day=1)
    history = {}
    details = {}
    complete = True
    while month >= first:
        url = BASE_URL.split("?", 1)[0] + "?" + urlencode(
            {"type": "monthly", "k_year": month.year, "k_month": f"{month.month:02d}"})
        try:
            history_runs(load_zip_tables(fetch_daily_zip(url)), history, details)
        except (OSError, ValueError, zipfile.BadZipFile) as exc:
            complete = False
            print(f"NAR近走データ {month:%Y-%m} を取得できません: {exc}", file=sys.stderr)
        month = (month - dt.timedelta(days=1)).replace(day=1)
    features = {"base": features_on(history, target),
                "flat": extended_features_on(details, target),
                "banei": extended_features_on(details, target, banei=True)}
    if complete and features["base"]:
        try:
            cache_dir.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=cache_dir, mode="w", encoding="utf-8", delete=False) as tmp:
                json.dump(features, tmp, ensure_ascii=False, separators=(",", ":"))
            Path(tmp.name).replace(cache)
        except OSError as exc:
            print(f"NAR近走データのキャッシュを保存できません: {exc}", file=sys.stderr)
    return features


def selftest():
    # Reconstruction uses only prior-day form; outcome changes cannot alter ranking.
    instant = dt.datetime(2026, 12, 3, 18, tzinfo=JST)
    sample = {"id": "reconstruction-test", "date": "2026-12-03", "venue": "大井",
              "race_no": 1, "start": instant - dt.timedelta(hours=1), "horses":
              [{"no": n, "name": str(n), "history_key": str(n), "rank": n} for n in range(1, 5)]}
    prior = {"1": [0.4, 2], "2": [0.8, 2], "3": [0.6, 2]}
    a = retrospective_missing(sample, instant, prior)
    assert a["status"] == "retrospective" and [r["no"] for r in a["ranking"]] == [2, 3, 1]
    for h in sample["horses"]:
        h["rank"] = 5 - h["rank"]
    b = retrospective_missing(sample, instant, prior)
    assert a["ranking"] == b["ranking"] and a["official_result"] != b["official_result"]
    assert "locked_at" not in a and "tickets" not in a
    assert retrospective_missing(sample, sample["start"] - dt.timedelta(minutes=1), prior) is None
    assert retrospective_missing(sample, instant, {})["status"] == "insufficient_prior_form"
    trial = longshot_value_shadow([((1, 2, 3), .03), ((2, 3, 4), .001), ((3, 4, 5), .2)],
                                  {(1, 2, 3): 60., (2, 3, 4): 100., (3, 4, 5): 10.}, 50)
    assert trial["tickets"] == [[1, 2, 3]] and trial["evaluated"][0]["model_return_multiple"] == 1.8
    assert longshot_value_shadow([], None, 50)["status"] == "missing_quotes"
    # Verify exact-width headerless files and history identity/date handling.
    from recent_form import extended_features_on
    horse = [""] * 36
    horse[0], horse[1], horse[2], horse[5], horse[6], horse[10] = "大井", "20261101", "1", "1", "TEST", "20200301"
    horse[3], horse[16], horse[31], horse[32] = "3", "56", "1", "1010"
    race_row = [""] * 66
    race_row[0], race_row[1], race_row[2], race_row[23], race_row[25] = "大井", "20261101", "1", "1200", "良"
    race_row[50], race_row[53], race_row[58], race_row[61] = "1角", "4角", "1,2,3", "1,2,3"
    tables = {"horselist": enrich_headerless_rows([(horse,{})], "horselist"),
              "racelist": enrich_headerless_rows([(race_row,{})], "racelist")}
    assert tables["horselist"][0][1]["枠番"] == "3"
    ident = horse_key(tables["horselist"][0][1])
    assert ident == "TEST\t20200301"
    history, details = {}, {}
    history_runs(tables, history, details)
    run = extended_features_on(details, "2026-11-02")[ident][0]
    assert run["score"] == 1 and run["early_position"] == 1 and run["distance"] == 1200
    assert run["condition"] == "良" and run["weight_kg"] == 56
    assert ident not in extended_features_on(details, "2026-11-01")
    assert enrich_headerless_rows([(horse[:-1], {})], "horselist")[0][1] == {}
    assert enrich_headerless_rows([(horse, {"馬名":"NAMED"})], "horselist")[0][1] == {"馬名":"NAMED"}
    assert parse_body_weight("４８０（＋６）") == (480, 6)
    assert parse_body_weight("480", "-4") == (480, -4)
    assert parse_body_weight("480", "0") == (480, 0)
    assert parse_body_weight("480", "計不") == (480, None)
    assert parse_body_weight("480(+6)", "-4") == (480, None)
    assert parse_body_weight("56") == (None, None)
    assert parse_body_weight("") == (None, None)
    assert parse_entry_weight("５６．５") == (56.5, "valid")
    assert parse_entry_weight("") == (None, "source_blank")
    assert parse_entry_weight("57kg") == (None, "invalid_format")
    assert parse_entry_weight("650") == (None, "outside_screening_range")
    assert parse_entry_weight("650", True) == (650.0, "valid")
    assert parse_entry_weight("NaN") == (None, "invalid_format")
    assert parse_entry_weight("0") == (None, "outside_screening_range")
    assert parse_entry_weight(None) == (None, "source_blank")
    now = dt.datetime(2026, 11, 2, 15, 22, tzinfo=JST)
    horse_template = []
    for no in range(1, 9):
        row = [""] * 36
        row[0], row[1], row[2], row[5], row[6] = "門別", "20261102", "1", str(no), f"TEST{no}"
        row[17], row[24], row[27], row[28] = "1-1-0-6", f"{no}-1-2-12", "2-0-1-9", "1-0-1-9"
        horse_template.append((row, {}))
    row = [""] * 30
    row[0], row[1], row[2], row[3] = "門別", "20261102", "1", "1540"
    races = parse_races({"racelist": [(row, {})], "horselist": horse_template})
    assert len(races) == 1
    quote_key = ("門別", "20261102", 1)
    full = {h["no"]: {"odds": 2.0} for h in races[0]["horses"]}
    for quotes, bucket in ((full, "complete"), ({1: full[1]}, "partial"), ({}, "none")):
        coverage = upcoming_quote_coverage(races, {quote_key: quotes}, now)
        assert coverage["upcoming"] == 1 and coverage[bucket] == 1
    assert upcoming_quote_coverage(races, {quote_key: full}, races[0]["start"])["upcoming"] == 0
    # Official 36-column headerless CSV: zero change is a real value.
    mass_row = list(horse_template[0][0])
    mass_row[22], mass_row[23] = "480", "0"
    for sample, expected in (
        ((mass_row, {}), (480, 0)),
        ((mass_row, {"馬体重": "490", "馬体重増減": "-4"}), (490, -4)),
        ((mass_row, {"馬体重": "", "馬体重増減": ""}), (None, None)),
        ((mass_row + [""], {}), (None, None)),
        ((mass_row, {"馬名": mass_row[6]}), (None, None)),
    ):
        checked = parse_races({"racelist": [(row, {})],
                               "horselist": [sample] + horse_template[1:]})[0]["horses"][0]
        assert parse_body_weight(checked["body_weight_text"],
                                 checked["body_weight_change_text"]) == expected
    early, early_added, _, _ = update_data(races, now - dt.timedelta(minutes=15), {})
    assert early_added == 0 and early["races"] == [] and len(early["drafts"]) == 1
    assert len(early["schedule"]) == 1 and early["schedule"][0]["date"] == "2026-11-02"
    assert early["schedule"][0]["start_at"] == "2026-11-02T15:40+09:00"
    # A missed prediction must never hide an official result or enter ROI.
    result_only = copy.deepcopy(races[0])
    for horse in result_only["horses"]:
        horse["rank"] = horse["no"]
    late = result_only["start"] + dt.timedelta(minutes=10)
    official, _, _, _ = update_data([result_only], late, {})
    assert not official["races"] and not official["drafts"]
    assert official["schedule"][0]["official_result"] == [1, 2, 3]
    for horse in result_only["horses"]:
        horse["rank"] = None
    retained, _, _, _ = update_data([result_only], late, official)
    assert retained["schedule"][0]["official_result"] == [1, 2, 3]
    preview = early["drafts"][0]
    assert preview["status"] == "draft" and "locked_at" not in preview
    assert preview["predicted_at"] == "2026-11-02T15:07:00+09:00"
    assert preview["created_at"] == preview["predicted_at"]
    draft_updated, n, _, _ = update_data(races, now, early)
    assert n == 0 and len(draft_updated["drafts"]) == 1
    latest = draft_updated["drafts"][0]
    assert latest["predicted_at"] == now.isoformat(timespec="seconds")
    assert latest["created_at"] == preview["created_at"]
    assert "locked_at" not in latest
    assert forecast(races[0], races[0]["start"] - dt.timedelta(minutes=6))["top3"]
    for delta in (dt.timedelta(minutes=5), dt.timedelta(minutes=4)):
        try:
            forecast(races[0], races[0]["start"] - delta)
        except ValueError:
            pass
        else:
            raise AssertionError("5分前以降の予想作成が許可されました")
    cutoff = races[0]["start"] - FORECAST_LOCK_BEFORE_START
    # If the scheduled action runs after T-5, it must ONLY seal the
    # pre-existing early snapshot; no new or result-derived picks.
    locked, added, settled_count, payout_count = update_data(
        races, cutoff + dt.timedelta(minutes=2), draft_updated)
    assert added == 1 and settled_count == 0 and payout_count == 0
    assert len(locked["drafts"]) == 0 and len(locked["races"]) == 1
    pre = locked["races"][0]
    assert pre["predicted_at"] == latest["predicted_at"]
    assert pre["locked_at"] == latest["predicted_at"]
    assert pre["top3"] == latest["top3"] and pre["tickets"] == latest["tickets"]
    assert pre["trio_tickets"] == latest["trio_tickets"]
    assert dt.datetime.fromisoformat(pre["finalized_at"]) > dt.datetime.fromisoformat(pre["cutoff_at"])
    assert 6 <= len(pre["tickets"]) <= 36 and abs(sum(x["win_probability"] for x in pre["top3"])) < 1.001
    assert len(pre["trio_tickets"]) == 10
    selected = {row["no"] for row in pre["top5"]}
    assert len(selected) == 5 and all(set(t) <= selected for t in pre["tickets"])
    assert len({tuple(t) for t in pre["tickets"]}) == len(pre["tickets"])
    assert all(ticket == sorted(ticket) and len(ticket) == len(set(ticket)) == 3 for ticket in pre["trio_tickets"])
    assert len({tuple(ticket) for ticket in pre["trio_tickets"]}) == 10
    assert pre["strategy_v5"]["policy"] == "value_coverage_shadow_v1"
    assert pre["strategy_v5"]["tickets"] == []  # no invented official trio odds
    # Never backfill if an entire prediction was missed before the cutoff.
    missed, missed_added, _, _ = update_data(races, cutoff + dt.timedelta(minutes=1), {})
    assert missed_added == 0 and missed["races"] == [] and missed["drafts"] == []
    # A late workflow can still seal a verified previously saved preview.
    delayed, count, _, _ = update_data([], races[0]["start"] + dt.timedelta(minutes=12), early)
    assert count == 1 and delayed["races"][0]["top3"] == preview["top3"]
    for i, (_, _) in enumerate(horse_template):
        horse_template[i][0][31] = str(i+1) if i < 3 else ""
    races = parse_races({"racelist": [(row, {})], "horselist": horse_template})
    late = dt.datetime(2026, 11, 2, 16, 0, tzinfo=JST)
    out2, a, s, p = update_data(races, late, locked)
    assert a == 0 and s == 1 and out2["summary"]["settled"] == 1
    assert out2["summary"]["trio_multi_settled"] == 1
    assert [(h["rank"], h["no"]) for h in out2["races"][0]["finish_order"]] == [(1, 1), (2, 2), (3, 3)]
    assert out2["races"][0]["hits"]["trio_multi"] == trio_multi_hit(out2["races"][0], [1, 2, 3])
    out3, a, s, p = update_data(races, late, out2)
    assert a == 0 and s == 0 and out3["races"][0]["predicted_at"] == pre["predicted_at"]
    assert update_data(races, late, {})[1] == 0
    assert len(update_data(races, late, {})[0]["schedule"]) == 1
    assert update_data(races, late, {})[0]["races"] == []
    # A verified payback can be added in a subsequent refresh.
    payrow = [""] * 54
    payrow[0], payrow[1], payrow[2] = "門別", "20261102", "1"
    for pos, value in {4:1, 5:430, 24:1, 25:2, 26:810, 28:1, 29:2, 30:1420,
                       32:1, 33:2, 34:360, 36:1, 37:3, 38:540, 40:2, 41:3, 42:680,
                       44:1, 45:2, 46:3, 47:2750, 49:1, 50:2, 51:3, 52:14820}.items():
        payrow[pos] = str(value)
    paybacks = payback_index({"payback": [(payrow, {})]})
    enriched, a, s, p = update_data(races, late, out3, paybacks)
    assert (a, s, p) == (0, 0, 1)
    assert enriched["races"][0]["payouts"] == {
        "win": 430, "quinella": 810, "exacta": 1420, "trio": 2750, "trifecta": 14820}
    assert enriched["races"][0]["wide_payouts"] == {
        "1-2": 360, "1-3": 540, "2-3": 680}
    incomplete = payrow.copy()
    incomplete[42] = ""
    assert official_wide_payouts(
        payback_index({"payback": [(incomplete, {})]}), races[0], [[1, 2, 3]]) is None
    assert update_data(races, late, enriched, paybacks)[3] == 0
    tied_race = {**races[0], "horses": [
        {**h, "rank": 3 if h["no"] == 4 else h["rank"]} for h in races[0]["horses"]
    ]}
    second_payrow = payrow.copy()
    for pos, value in {36:1, 37:4, 38:590, 40:2, 41:4, 42:740,
                       46:4, 47:3100, 51:4, 52:16300}.items():
        second_payrow[pos] = str(value)
    tie_paybacks = payback_index({"payback": [(payrow, {}), (second_payrow, {})]})
    frozen = {**pre, "result": None, "payouts": {}, "tickets": [[1, 2, 4]], "trio_tickets": [[1, 2, 4]]}
    tied, _, settled, _ = update_data([tied_race], late, {"races": [frozen]}, tie_paybacks)
    assert settled == 1
    tied_record = tied["races"][0]
    assert tied_record["result_alternatives"] == [[1, 2, 3], [1, 2, 4]]
    assert tied_record["hits"]["trifecta"] and tied_record["hits"]["trio_multi"]
    assert tied_record["payouts_by_ticket"] == {
        "trio": {"1-2-3": 2750, "1-2-4": 3100},
        "trifecta": {"1-2-3": 14820, "1-2-4": 16300},
    }
    assert tied_record["wide_payouts"] == {
        "1-2": 360, "1-3": 540, "1-4": 590, "2-3": 680, "2-4": 740}
    assert tied["summary"]["trio_multi"] == 100
    assert update_data([tied_race], late, tied, tie_paybacks)[2:] == (0, 0)
    # Regression: first-place dead heat (1,1,3) and second-place (1,2,2).
    first_tie = {**races[0], "horses": [
        {**h, "rank": {1:1, 2:1, 3:3}.get(h["no"], 4)} for h in races[0]["horses"]]}
    assert settled_orders(first_tie["horses"]) == [[1,2,3],[2,1,3]]
    assert settled_orders([{"no":1,"rank":1},{"no":2,"rank":2},{"no":3,"rank":2}]) == [[1,2,3],[1,3,2]]
    assert settled_orders([{"no":1,"rank":1},{"no":2,"rank":1},{"no":3,"rank":2}]) == []
    reversed_payrow = payrow.copy()
    for pos, value in {4:2, 5:650, 28:2, 29:1, 30:2100,
                       49:2, 50:1, 51:3, 52:17000}.items():
        reversed_payrow[pos] = str(value)
    both = payback_index({"payback":[(payrow,{}),(reversed_payrow,{})]})
    pending = {**pre, "result":None, "payouts":{}, "tickets":[[2,1,3]],
               "trio_tickets":[[1,2,3]]}
    assert update_data([first_tie], late, {"races":[pending]}, paybacks)[2] == 0
    resolved, _, resolved_count, _ = update_data([first_tie], late, {"races":[pending]}, both)
    assert resolved_count == 1
    rr = resolved["races"][0]
    assert rr["result_alternatives"] == [[1,2,3],[2,1,3]]
    assert rr["hits"]["trifecta"] and rr["hits"]["trio_multi"]
    assert rr["payouts_by_ticket"]["win"] == {"1":430,"2":650}
    assert rr["payouts_by_ticket"]["exacta"] == {"1-2":1420,"2-1":2100}
    assert rr["payouts_by_ticket"]["trifecta"] == {"1-2-3":14820,"2-1-3":17000}
    assert not rr.get("payouts")
    old = dict(pre)
    old.pop("trio_tickets")
    assert len(frozen_trio_tickets(old)) >= 1
    assert {tuple(t) for t in frozen_trio_tickets(old)} == {tuple(sorted(t)) for t in old["tickets"]}
    # Official ten-column NAR odds format: include only single-win odds.
    mem = io.BytesIO()
    with zipfile.ZipFile(mem, mode="w", compression=zipfile.ZIP_DEFLATED) as z:
        rows = [
            ["競馬場", "競走年月日", "レース番号", "賭式", "番号１",
             "番号２", "番号３", "オッズ", "オッズ（最大）", "人気"],
            ["門別", "20261102", "1", "単　勝", "2", "", "", "3.4", "", "1"],
            ["門別", "20261102", "1", "単勝", "1", "", "", "10.8", "", "4"],
            ["門別", "20261102", "1", "３連単", "1", "2", "3", "88.5", "", "3"],
        ]
        stream = io.StringIO()
        writer = csv.writer(stream)
        writer.writerows(rows)
        z.writestr("20261102_odds.csv", stream.getvalue().encode("utf-8-sig"))
    odds_diagnostics = {}
    market = odds_market_index(mem.getvalue(), odds_diagnostics)
    assert odds_diagnostics == {"files": 1, "rows": 3, "win_rows": 2, "valid_win_rows": 2, "race_dates": ["20261102"]}
    assert market[("門別", "20261102", 1)] == {
        2: {"no": 2, "odds": 3.4, "popularity": 1},
        1: {"no": 1, "odds": 10.8, "popularity": 4},
    }
    # Regression: 2nd/3rd-place score is normalized and the value picks must
    # never be synthesized from a single-win market quote.
    assert len(forecast(races[0], now)["trio_tickets"]) == 10
    assert forecast(races[0], now)["trio_value"]["status"] == "no_official_trio_odds"
    assert len(forecast(races[0], now)["trio_value"]["tickets"]) == 0
    # Regression: a live draft must expose official popularity/odds before T-5.
    # Sealing the draft must retain the same quote and original predictions.
    upcoming = {**races[0],
                "horses": [{**h, "rank": None} for h in races[0]["horses"]]}
    draft_odds, _, _, _ = update_data([upcoming], now, {}, odds_index=market)
    displayed = draft_odds["drafts"][0]
    assert displayed["market"]["horses"] == [
        {"no": 1, "odds": 10.8, "popularity": 4},
        {"no": 2, "odds": 3.4, "popularity": 1}]
    assert displayed["market"]["updated_at"] == displayed["predicted_at"]
    # A temporarily missing ZIP should not erase the last observed numbers.
    kept_odds, _, _, _ = update_data(
        [upcoming], now + dt.timedelta(minutes=1), draft_odds)
    assert kept_odds["drafts"][0]["market"] == displayed["market"]
    lock_odds, count_odds, _, _ = update_data(
        [upcoming], cutoff + dt.timedelta(seconds=30), kept_odds)
    assert count_odds == 1
    assert lock_odds["races"][0]["market"] == displayed["market"]
    assert lock_odds["races"][0]["top3"] == kept_odds["drafts"][0]["top3"]
    again, a, settled_again, changed = update_data(
        races, late, enriched, paybacks, market)
    assert (a, settled_again, changed) == (0, 0, 1)
    assert again["races"][0]["market"]["horses"] == [
        {"no": 1, "odds": 10.8, "popularity": 4},
        {"no": 2, "odds": 3.4, "popularity": 1},
    ]
    assert again["races"][0]["top3"] == pre["top3"]
    assert again["races"][0]["tickets"] == pre["tickets"]
    assert update_data(races, late, again, paybacks, market)[3] == 0
    assert "ranking" in pre and len(pre["ranking"]) == len(races[0]["horses"])
    # Regression: the odds leader must influence the NEW forecast at T-17.
    big_fav = {i: {"no": i, "odds": 1.1 if i == 1 else 100.0}
               for i in range(1, 9)}
    quoted, _, _, _ = update_data([upcoming], now, {}, odds_index={("門別", "20261102", 1): big_fav})
    fallback, _, _, _ = update_data([upcoming], now + dt.timedelta(minutes=1), quoted, odds_index=market)
    assert fallback["drafts"][0]["market_at_lock"] == quoted["drafts"][0]["market_at_lock"]
    assert fallback["drafts"][0]["market"]["updated_at"] == fallback["drafts"][0]["predicted_at"]
    assert fallback["drafts"][0]["top3"][0]["no"] == 1
    # An expired forecast quote stays visible but no longer drives ranking.
    older_run = now - MAX_FORECAST_ODDS_AGE - dt.timedelta(seconds=1)
    older, _, _, _ = update_data(
        [upcoming], older_run, {}, odds_index={("門別", "20261102", 1): big_fav})
    expired, _, _, _ = update_data([upcoming], now, older, odds_index=market)
    expired_draft = expired["drafts"][0]
    assert expired_draft["model"] == "form_v5_adaptive_no_odds"
    assert "market_at_lock" not in expired_draft
    assert len(expired_draft["market"]["horses"]) == 8
    mixed = fallback["drafts"][0]["market"]
    assert len(mixed["horses"]) == 8
    assert mixed["horses"][0] == market[("門別", "20261102", 1)][1]
    assert mixed["horses"][2]["observed_at"] == quoted["drafts"][0]["market"]["updated_at"]
    sealed, _, _, _ = update_data([upcoming], cutoff, fallback)
    partial = {("門別", "20261102", 1): {1: {"no": 1, "odds": 2.3, "popularity": 1}}}
    refreshed, _, _, _ = update_data([upcoming], cutoff + dt.timedelta(minutes=1), sealed, odds_index=partial)
    before, after = sealed["races"][0], refreshed["races"][0]
    assert len(after["market"]["horses"]) == 8 and after["market"]["horses"][0]["odds"] == 2.3
    assert after["market"]["horses"][1]["observed_at"] == mixed["updated_at"]
    assert after["market_at_lock"] == before["market_at_lock"]
    assert after["tickets"] == before["tickets"]
    assert after["trio_tickets"] == before["trio_tickets"]
    assert after["trifecta_diversified_tickets"] == before["trifecta_diversified_tickets"]
    assert after["strategy_v5"] == before["strategy_v5"]  # settled results never change pre-race shadow
    trained = forecast(races[0], dt.datetime(2026, 11, 2, 15, 23, tzinfo=JST),
                       big_fav, {"form_alpha": 1., "market_weight": .8,
                                 "form_training_races": 33, "market_training_races": 0})
    with_recent = {**races[0], "recent_features": [(.8, 3)] * 8}
    trial = forecast(with_recent, now, big_fav)
    prior_run = {"score": .8, "distance": 1400, "condition": "良",
                 "early_position": .9, "weight_kg": 55., "finish_percentile": .8}
    extended_race = dict(with_recent, extended_recent=[[prior_run]*5 for _ in range(8)])
    diagnostic_context = {"track_condition": "良", "distance_m": 1400,
                          "horses": [{"no": 1, "weight_kg": 56.}]}
    vector = [1/8]*8
    ext = extended_context_shadow(extended_race, vector, vector, {}, diagnostic_context)
    assert ext["status"] == "ready" and ext["version"] == "flat_five_run_v1"
    assert ext["horses"][0]["same_condition_runs"] == 5
    assert ext["horses"][0]["weight_delta_kg"] == 1.
    assert ext["horses"][1]["weight_delta_kg"] is None
    assert ext["pace_proxy"]["historically_forward_count"] == 8
    assert abs(sum(r["candidate"] for r in ext["probabilities"]) - 1) < 1e-8
    assert extended_context_shadow(extended_race, vector, None, {}, None)["status"] != "ready"
    banei_ext = extended_context_shadow(dict(extended_race, venue="帯広"), vector, vector, {}, None)
    assert banei_ext["version"] == "banei_prior_finish_v1"
    assert banei_ext["status"] == "ready" and banei_ext["horses"][0]["weight_delta_kg"] is None
    history_fixture = {"horse": {
        ("大井", "20261101", "1"): prior_run,
        ("帯広", "20261101", "2"): prior_run,
        ("大井", "20261102", "1"): prior_run}}
    assert len(extended_features_on(history_fixture, "2026-11-02")["horse"]) == 1
    assert extended_features_on(history_fixture, "2026-11-02", banei=True)["horse"][0]["venue"] == "帯広"
    comparison = trial["feature_validation"]["contextual_form"]
    assert comparison["status"] == "ready"
    assert abs(sum(r["candidate"] for r in comparison["probabilities"]) - 1) < 1e-8
    assert abs(sum(r["baseline"] for r in comparison["probabilities"]) - 1) < 1e-8
    assert forecast(races[0], now, big_fav)["feature_validation"]["contextual_form"]["status"] == "insufficient_recent"
    assert forecast(dict(with_recent, venue="帯広"), now, big_fav)["feature_validation"]["contextual_form"]["status"] == "excluded_banei"
    assert trial["recent_trio"]["status"] == "ready"
    assert len(trial["recent_trio"]["tickets"]) == len(trial["recent_trio"]["market_tickets"]) == 10
    assert trial["trio_tickets"] == forecast(races[0], now, big_fav)["trio_tickets"]
    assert forecast(with_recent, now)["recent_trio"]["status"] == "waiting_odds"
    assert trained["top3"][0]["no"] == 1
    assert trained["trifecta_plan"]["policy"] == "adaptive_full_field_v1"
    field_trios = trained["trio_tickets"]
    assert len(field_trios) == len(trained["trio_box_tickets"]) == 10
    assert len({tuple(ticket) for ticket in field_trios}) == 10
    assert all(len(set(ticket)) == 3 and ticket == sorted(ticket) for ticket in field_trios)
    assert "trio_box_tickets" not in pre
    assert len(trained["tickets"]) == trained["trifecta_plan"]["count"]
    alternatives = trained["trifecta_diversified_tickets"]
    assert len(alternatives) == len(trained["tickets"])
    assert len({tuple(ticket) for ticket in alternatives}) == len(alternatives)
    ordered_fixture = [(0.20, [1, 2, 3]), (0.19, [1, 3, 2]), (0.18, [1, 2, 4])]
    assert diversified_trifecta_tickets(ordered_fixture, 2) == [[1, 2, 3], [1, 2, 4]]
    assert not pre["trifecta_diversified_tickets"]
    assert trained["top3"][0]["no"] != forecast(races[0], now)["top3"][0]["no"]
    assert trained["market_at_lock"]["updated_at"] == trained["locked_at"]
    assert trained["cutoff_at"] == "2026-11-02T15:35+09:00"  # 15:40 start minus the current 5-minute cutoff
    assert forecast(races[0], now)["model"] == "form_v5_adaptive_no_odds"
    past = [dict(pre, id=f"synthetic-{i}", result=[1, 2, 3], settled_at="2026-11-02T16:01:00+09:00",
                 market={"horses": list(big_fav.values()),
                         "updated_at": "2026-11-02T16:10:00+09:00"})
            for i in range(30)]
    assert learn_parameters(past, dt.datetime(2026, 11, 2, 17, tzinfo=JST))["form_training_races"] == 30
    assert learn_parameters(past, dt.datetime(2026, 11, 2, 17, tzinfo=JST))["market_training_races"] == 0
    assert learn_parameters(past, dt.datetime(2026, 11, 2, 15, tzinfo=JST))["form_training_races"] == 0
    audit_now = dt.datetime(2026, 11, 2, 17, tzinfo=JST)
    bad = [dict(past[0], id="bad-banei", venue="帯広"),
           dict(past[0], id="bad-late", locked_at=past[0]["cutoff_at"]),
           dict(past[0], id="bad-deadheat", result_alternatives=[[1, 3, 2]]),
           dict(past[0], id="bad-form", ranking=[
               {k: v for k, v in row.items() if k != "form_probability"}
               for row in past[0]["ranking"]])]
    assert learn_parameters(past + bad, audit_now)["form_training_races"] == 30
    assert learn_parameters(past + [past[0]], audit_now)["form_training_races"] == 29
    assert learn_parameters(past, audit_now)["form_validation"] is None
    sample = [dict(past[0], id=f"validation-{i}") for i in range(100)]
    validation = learn_parameters(sample, audit_now)["form_validation"]
    assert validation["training_races"] == 70 and validation["validation_races"] == 30
    assert validation["accepted"] == (validation["candidate"] != 1. and
        validation["candidate_log_loss"] < validation["baseline_log_loss"] - .005)
    print("PASS: pre-lock odds, history-only calibration and immutable predictions")
    print("PASS: official NAR single-win odds, popularity and frozen ranking")
    print("PASS: early provisional forecasts, T-5 cutoff, late safe finalization, frozen picks and results")


def verify_history_preserved(previous, updated):
    """Do not persist a refresh that drops or duplicates frozen race IDs."""
    before = previous.get("races", [])
    after = updated.get("races", [])
    if not isinstance(before, list) or not isinstance(after, list):
        raise RuntimeError("NAR frozen forecast history has invalid races schema")
    def ids(rows):
        values = [row.get("id") if isinstance(row, dict) else None for row in rows]
        if any(not isinstance(value, str) or not value for value in values):
            raise RuntimeError("NAR frozen forecast history contains invalid race IDs")
        if len(values) != len(set(values)):
            raise RuntimeError("NAR frozen forecast history contains duplicate race IDs")
        return set(values)
    missing = ids(before) - ids(after)
    if missing:
        raise RuntimeError(
            f"NAR refresh would drop {len(missing)} frozen race records; refusing to overwrite")
    updated_by_id = {row["id"]: row for row in after}
    # Result, settlement and verified payouts may arrive later, but the
    # originally frozen forecast and ticket selections must never change.
    frozen_fields = (
        "id", "date", "venue", "race_no", "name", "start_at",
        "predicted_at", "locked_at", "cutoff_at", "model", "calibration",
        "simulation_model", "feature_validation", "top3", "top5", "ranking",
        "tickets", "trio_tickets", "trio_box_tickets",
        "trio_uncalibrated_tickets", "trifecta_diversified_tickets",
        "trifecta_plan", "trio_value", "strategy_v5", "recent_trio", "longshot_value_shadow",
        "market_at_lock", "entry_context_at_lock",
    )
    for row in before:
        current = updated_by_id[row["id"]]
        for field in frozen_fields:
            if field in row and current.get(field) != row[field]:
                raise RuntimeError(
                    f"NAR refresh would change frozen {field} for {row['id']}; refusing to overwrite")


def load_persisted_history(path):
    """Refuse to overwrite a blank or malformed frozen-prediction ledger."""
    if not path.exists():
        return {}
    raw = path.read_text(encoding="utf-8")
    if not raw.strip():
        raise RuntimeError(f"NAR forecast history is empty: {path}; refusing to overwrite.")
    try:
        previous = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"NAR forecast history is invalid JSON: {path}; refusing to overwrite.") from exc
    if not isinstance(previous, dict) or not isinstance(previous.get("races"), list):
        raise RuntimeError(f"NAR forecast history has invalid schema: {path}; refusing to overwrite.")
    return previous


def upcoming_quote_coverage(races, odds_index, now):
    """Count coverage only; never infer missing quotes or change picks."""
    coverage = {"upcoming": 0, "complete": 0, "partial": 0, "none": 0}
    for race in races:
        if race["date"] != now.date().isoformat() or now >= race["start"] - FORECAST_LOCK_BEFORE_START:
            continue
        eligible = {h["no"] for h in race["horses"]}
        key = (race["venue"], race["date"].replace("-", ""), race["race_no"])
        present = eligible.intersection(odds_index.get(key, {}))
        coverage["upcoming"] += 1
        coverage["complete" if present == eligible else "partial" if present else "none"] += 1
    return coverage


def main():
    if "--selftest" in sys.argv:
        selftest()
        return
    started = time.monotonic()
    phases = {}
    phase_start = started
    # Capture the clock AFTER network fetches, so a slow ZIP download cannot
    # produce forecasts timestamped before the T-5 cutoff retroactively.
    entry_source = "daily"
    try:
        source_bytes = fetch_daily_zip()
    except urllib.error.HTTPError as exc:
        if exc.code not in (404, 410, 500, 502, 503, 504):
            raise
        # Official monthly archive is a results-only recovery path. Never
        # use it for live forecasts or present it as a fresh daily feed.
        day = dt.datetime.now(JST).date()
        monthly_url = BASE_URL.split("?", 1)[0] + "?" + urlencode(
            {"type": "monthly", "k_year": day.year, "k_month": f"{day.month:02d}"})
        print(f"NAR daily HTTP {exc.code}; attempting official monthly settlement only", file=sys.stderr)
        source_bytes = fetch_daily_zip(monthly_url)
        entry_source = "monthly_results_only"
    entry_observed_at = dt.datetime.now(JST)
    tables = load_zip_tables(source_bytes)
    races = parse_races(tables)
    if entry_source == "monthly_results_only":
        earliest = (entry_observed_at.date() - dt.timedelta(days=2)).isoformat()
        races = [race for race in races
                 if earliest <= race["date"] <= entry_observed_at.date().isoformat()
                 and race["start"] <= entry_observed_at
                 and settled_orders(race["horses"])]
    if not races:
        raise RuntimeError("有効なレースがありません。CSV形式か配信状況を確認してください")
    for race in races:
        race["entry_observed_at"] = entry_observed_at
    phases["entry_download_parse_seconds"] = round(time.monotonic() - phase_start, 3)
    phase_start = time.monotonic()
    observed = dt.datetime.now(JST)
    today = observed.date().isoformat()
    vintage = (observed - dt.timedelta(hours=3)).date().isoformat()
    upcoming = [race for race in races if race["date"] == today and observed < race["start"] - FORECAST_LOCK_BEFORE_START]
    if upcoming:
        features = monthly_features(today, vintage)
        for race in upcoming:
            race["recent_features"] = [features["base"].get(h["history_key"]) for h in race["horses"]]
            discipline = "banei" if is_banei_venue(race["venue"]) else "flat"
            race["extended_recent"] = [features[discipline].get(h["history_key"]) for h in race["horses"]]
    phases["recent_form_seconds"] = round(time.monotonic() - phase_start, 3)
    phase_start = time.monotonic()
    previous = load_persisted_history(DATA_PATH)
    # Daily source can contain more than one race date. Reconstruct missing
    # past races only where the source still supplies the field. Reuse today's
    # prior-day cache and avoid repeatedly downloading older monthly files.
    saved_ids = {row["id"] for row in previous.get("races", []) + previous.get("drafts", [])
                 if isinstance(row, dict) and "id" in row}
    missing = [race for race in races if race["id"] not in saved_ids and race["start"] <= observed]
    for target in sorted({race["date"] for race in missing}, reverse=True)[:2]:
        try:
            base = monthly_features(target, vintage)["base"]
        except Exception as exc:
            # Historical feature recovery is optional; do not block official results.
            print(f"NAR retrospective features unavailable: {type(exc).__name__}", file=sys.stderr)
            base = {}
        for race in missing:
            if race["date"] == target:
                race["reconstruction_features"] = {h["history_key"]: base[h["history_key"]]
                    for h in race["horses"] if h.get("history_key") in base}
    phases["history_read_seconds"] = round(time.monotonic() - phase_start, 3)
    phase_start = time.monotonic()
    odds_index, trio_index, trifecta_index = {}, {}, {}
    odds_status = "unavailable"
    odds_diagnostics = {}
    try:
        if entry_source != "daily":
            raise ValueError("monthly settlement only; live quotes not refreshed")
        odds_archive = fetch_daily_zip(ODDS_URL, MAX_ODDS_DOWNLOAD)
        phases["odds_download_seconds"] = round(time.monotonic() - phase_start, 3)
        phase_start = time.monotonic()
        odds_index = odds_market_index(odds_archive, odds_diagnostics)
        # A previous-day archive must not make today look available.
        today_key = dt.datetime.now(JST).strftime("%Y%m%d")
        odds_status = "available" if any(key[1] == today_key for key in odds_index) else "empty"
        trio_index, trifecta_index = combination_odds_indexes(odds_archive)
    except Exception as exc:
        odds_diagnostics["error_type"] = type(exc).__name__
        print(f"NAR公式オッズ未取得（予想・結果は続行）: {exc}", file=sys.stderr)
    phases["odds_parse_or_failed_attempt_seconds"] = round(time.monotonic() - phase_start, 3)
    phase_start = time.monotonic()
    now = dt.datetime.now(JST)
    out, added, settled_count, payout_count = update_data(races, now, previous, payback_index(tables), odds_index, trio_index, trifecta_index)
    verify_history_preserved(previous, out)
    phases["forecast_update_validate_seconds"] = round(time.monotonic() - phase_start, 3)
    out["odds_feed"] = {"date": now.date().isoformat(), "status": odds_status,
                        "checked_at": now.isoformat(timespec="seconds"), "diagnostics": odds_diagnostics}
    out["refresh_diagnostics"] = {
        "observed_at": now.isoformat(timespec="seconds"),
        "entry_source": entry_source,
        "phase_seconds": phases,
        "elapsed_before_write_seconds": round(time.monotonic() - started, 3),
        "quote_coverage": upcoming_quote_coverage(races, odds_index, now),
        "note": "Download/processing wall time and current feed coverage only; not proof of upstream quote time or historical missing causes."
    }
    print(f"NAR single-win feed: {odds_status}; {len(odds_index)} races with quotes; "
          f"diagnostics={json.dumps(odds_diagnostics, ensure_ascii=False)}")
    serialized = json.dumps(out, ensure_ascii=False, separators=(",", ":")) + "\n"
    if not DATA_PATH.exists() or DATA_PATH.read_text(encoding="utf-8") != serialized:
        DATA_PATH.parent.mkdir(parents=True, exist_ok=True)
        # Never truncate the live forecast ledger before the replacement is
        # complete. Use a temp file in the same directory for atomic rename.
        temp_name = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=DATA_PATH.parent,
                prefix=".nar_predictions-", suffix=".tmp", delete=False
            ) as handle:
                temp_name = handle.name
                handle.write(serialized)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_name, DATA_PATH)
        finally:
            if temp_name is not None and os.path.exists(temp_name):
                os.unlink(temp_name)
    print(f"NAR calendar entries: {len(out['schedule'])}; NAR races: {len(races)}, preliminary: {len(out['drafts'])}, newly frozen: {added}, newly settled: {settled_count}, market/payout updates: {payout_count}; total frozen: {out['summary']['predicted']}, settled: {out['summary']['settled']}")

    if entry_source != "daily":
        # Persist verified settlements, but do not mark the live feed healthy.
        sys.exit(2)


if __name__ == "__main__":
    main()

