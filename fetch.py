#!/usr/bin/env python3
"""RJTT (羽田) 風向き監視 — データ取得・判定スクリプト

GitHub Actions から定期実行し、以下を data/ に保存する。
  - METAR                  : aviationweather.gov Data API
      取得は直近24時間分（実行の遅延・欠落があってもログを後から補完するため）。
      latest.json の metar_recent には、最新観測から3時間分だけを載せる。
  - TAF（最新）            : aviationweather.gov Data API
  - 数値予報の毎時の風     : Open-Meteo（気象庁 MSM/GSM）
  - 北風運用/南風運用の推定と、今後の反転予想

標準ライブラリのみ使用。内容に変化がなければファイルを書き換えない
（＝コミットが発生しない）。
"""
from __future__ import annotations

import csv
import datetime as dt
import json
import math
import os
import re
import sys
import urllib.request

# ---------------------------------------------------------------- 設定
STATION = "RJTT"
LAT, LON = 35.553, 139.781          # 羽田空港 ARP 付近

# A/C 滑走路（16/34）の軸の真方位。METAR の風向は真方位。
# 磁方位 337° 前後・偏差 約7°W から概算した値（要検証。数度の誤差は
# 成分計算に対してほぼ無視できる: cos7° = 0.993）
RWY_AXIS_TRUE = 330.0

# 北向き成分（34 方向への向かい風成分, kt）の判定閾値。
#   +THRESH 以上 → 北風運用寄り / -THRESH 以下 → 南風運用寄り / その間 → 弱風（どちらもあり得る）
# 実運用（FR24 の実績）と照合して調整する前提の暫定値。
THRESH_KT = 3.0

METAR_FETCH_H = 24                   # METAR 取得窓（ログ補完用）
METAR_RECENT_H = 3                   # latest.json に載せる METAR の範囲（最新観測から）
HORIZON_H = 10                      # 数値予報で反転を探す先読み時間
DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
UA = "rjtt-wind-monitor/1.0 (personal, non-commercial; GitHub Actions)"
JST = dt.timezone(dt.timedelta(hours=9))
UTC = dt.timezone.utc

URL_METAR = f"https://aviationweather.gov/api/data/metar?ids={STATION}&format=json&hours={METAR_FETCH_H}"
URL_TAF = f"https://aviationweather.gov/api/data/taf?ids={STATION}&format=raw"
URL_MODEL = (
    "https://api.open-meteo.com/v1/jma"
    f"?latitude={LAT}&longitude={LON}"
    "&hourly=wind_direction_10m,wind_speed_10m"
    "&wind_speed_unit=kn&timezone=UTC&forecast_days=2"
)


# ---------------------------------------------------------------- 共通
def http_get(url: str, timeout: int = 30) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8")


def north_component(wdir, wspd) -> float | None:
    """34 方向への向かい風成分（kt）。正＝北風運用向き、負＝南風運用向き。"""
    if wspd is None:
        return None
    if wdir in (None, "VRB"):
        return 0.0
    return round(float(wspd) * math.cos(math.radians(float(wdir) - RWY_AXIS_TRUE)), 1)


def classify(nc: float | None) -> str | None:
    if nc is None:
        return None
    if nc >= THRESH_KT:
        return "北風"
    if nc <= -THRESH_KT:
        return "南風"
    return "弱風"


def iso(t: dt.datetime) -> str:
    return t.astimezone(UTC).strftime("%Y-%m-%dT%H:%MZ")


def jst(t: dt.datetime) -> str:
    return t.astimezone(JST).strftime("%m/%d %H:%M")


# ---------------------------------------------------------------- METAR
def parse_metar_json(text: str) -> list[dict]:
    rows = []
    for m in json.loads(text):
        t = dt.datetime.fromtimestamp(int(m["obsTime"]), UTC)
        wdir = m.get("wdir")
        wspd = m.get("wspd")
        nc = north_component(wdir, wspd)
        rows.append({
            "obs_utc": iso(t),
            "obs_jst": jst(t),
            "raw": m.get("rawOb"),
            "wdir": wdir,
            "wspd": wspd,
            "wgst": m.get("wgst"),
            "north_comp": nc,
            "cls": classify(nc),
        })
    rows.sort(key=lambda r: r["obs_utc"], reverse=True)
    return rows


# ---------------------------------------------------------------- TAF
WIND_RE = re.compile(r"^(\d{3}|VRB)(\d{2,3})(?:G(\d{2,3}))?KT$")
PERIOD_RE = re.compile(r"^(\d{2})(\d{2})/(\d{2})(\d{2})$")
FM_RE = re.compile(r"^FM(\d{2})(\d{2})(\d{2})$")
CHANGE_TOKENS = ("BECMG", "TEMPO", "FM")


def _day_to_dt(ref: dt.datetime, day: int, hour: int, minute: int = 0) -> dt.datetime:
    """TAF の日・時（UTC）を ref に近い実日時に変換（月またぎ対応）。"""
    base = ref.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    cands = []
    for mshift in (-1, 0, 1):
        y, mo = base.year, base.month + mshift
        if mo == 0:
            y, mo = y - 1, 12
        elif mo == 13:
            y, mo = y + 1, 1
        try:
            d = dt.datetime(y, mo, day, tzinfo=UTC) + dt.timedelta(hours=hour, minutes=minute)
        except ValueError:
            continue
        cands.append(d)
    return min(cands, key=lambda d: abs((d - ref).total_seconds()))


def parse_taf(raw: str, ref: dt.datetime) -> list[dict]:
    """TAF から風の群を抜き出す（基本群＋BECMG/TEMPO/FM/PROB）。"""
    toks = raw.replace("=", " ").split()
    segs: list[list[str]] = [[]]
    for tk in toks:
        if tk in ("BECMG", "TEMPO") or tk.startswith("PROB") or FM_RE.match(tk):
            # PROB30 TEMPO は1つの群として扱う
            if segs[-1] and segs[-1][-1].startswith("PROB") and tk == "TEMPO":
                segs[-1].append(tk)
                continue
            segs.append([tk])
        else:
            segs[-1].append(tk)

    out = []
    for i, seg in enumerate(segs):
        if i == 0:
            change = "基本"
        elif seg[0].startswith("PROB") and len(seg) > 1 and seg[1] == "TEMPO":
            change = f"{seg[0]} TEMPO"
        elif FM_RE.match(seg[0]):
            change = "FM"
        else:
            change = seg[0]
        frm = to = None
        wind = None
        for tk in seg:
            fm = FM_RE.match(tk)
            if fm:
                frm = _day_to_dt(ref, int(fm.group(1)), int(fm.group(2)), int(fm.group(3)))
            pm = PERIOD_RE.match(tk)
            if pm and frm is None:
                frm = _day_to_dt(ref, int(pm.group(1)), int(pm.group(2)) % 24 if int(pm.group(2)) != 24 else 0)
                if int(pm.group(2)) == 24:
                    frm += dt.timedelta(days=1)
                eh = int(pm.group(4))
                to = _day_to_dt(ref, int(pm.group(3)), eh % 24)
                if eh == 24:
                    to += dt.timedelta(days=1)
            wm = WIND_RE.match(tk)
            if wm and wind is None:
                wind = wm
        if wind is None:
            continue
        wdir = "VRB" if wind.group(1) == "VRB" else int(wind.group(1))
        wspd = int(wind.group(2))
        nc = north_component(wdir, wspd)
        out.append({
            "change": change,
            "from_jst": jst(frm) if frm else None,
            "to_jst": jst(to) if to else None,
            "from_utc": iso(frm) if frm else None,
            "wdir": wdir,
            "wspd": wspd,
            "wgst": int(wind.group(3)) if wind.group(3) else None,
            "north_comp": nc,
            "cls": classify(nc),
        })
    return out


# ---------------------------------------------------------------- 数値予報
def parse_model(text: str, now: dt.datetime) -> list[dict]:
    j = json.loads(text)
    h = j["hourly"]
    rows = []
    for t, d, s in zip(h["time"], h["wind_direction_10m"], h["wind_speed_10m"]):
        tt = dt.datetime.fromisoformat(t).replace(tzinfo=UTC)
        if tt < now - dt.timedelta(hours=1) or tt > now + dt.timedelta(hours=HORIZON_H):
            continue
        nc = north_component(d, s)
        rows.append({"t_utc": iso(tt), "t_jst": jst(tt), "wdir": d, "wspd": s,
                     "north_comp": nc, "cls": classify(nc)})
    return rows


# ---------------------------------------------------------------- 判定
def first_flip(current: str | None, seq: list[dict], tkey: str) -> dict | None:
    """current（北風/南風）と逆の分類が最初に現れる時刻。弱風は通過扱い。"""
    if current not in ("北風", "南風"):
        # 現在が弱風なら、最初に明確な分類が出る時刻を返す
        for r in seq:
            if r["cls"] in ("北風", "南風"):
                return {"time_jst": r[tkey], "to": r["cls"]}
        return None
    opposite = "南風" if current == "北風" else "北風"
    for r in seq:
        if r["cls"] == opposite:
            return {"time_jst": r[tkey], "to": opposite}
    return None


def assess(metars, taf_groups, model, now) -> dict:
    cur = metars[0] if metars else None
    cur_cls = cur["cls"] if cur else None
    # 直近3時間の METAR で分類が変わったか（＝切り替え進行中の可能性）
    seen = [m["cls"] for m in reversed(metars) if m["cls"] in ("北風", "南風")]
    metar_shift = None
    for a, b in zip(seen, seen[1:]):
        if a != b:
            metar_shift = f"{a}→{b}"
    future_taf = [g for g in taf_groups if g["change"] != "基本" and g["from_utc"] and g["from_utc"] >= iso(now - dt.timedelta(hours=1))]
    return {
        "current_cls": cur_cls,
        "current_north_comp": cur["north_comp"] if cur else None,
        "metar_shift_last3h": metar_shift,
        "model_flip": first_flip(cur_cls, model, "t_jst"),
        "taf_flip": first_flip(cur_cls, future_taf, "from_jst"),
        "metar_age_min": round((now - dt.datetime.strptime(cur["obs_utc"], "%Y-%m-%dT%H:%MZ").replace(tzinfo=UTC)).total_seconds() / 60) if cur else None,
    }


# ---------------------------------------------------------------- 保存
def load_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return None


LOG_FIELDS = ["obs_utc", "obs_jst", "wdir", "wspd", "wgst", "north_comp", "cls", "raw"]


def recent_metars(metars: list[dict]) -> list[dict]:
    """最新観測から METAR_RECENT_H 時間以内の METAR（新しい順）。

    基準を現在時刻ではなく最新観測にするのは、取得が遅れても
    metar_recent が空にならないようにするため（鮮度は obs_utc で判断できる）。
    """
    if not metars:
        return []
    newest = dt.datetime.strptime(metars[0]["obs_utc"], "%Y-%m-%dT%H:%MZ")
    cutoff = iso((newest - dt.timedelta(hours=METAR_RECENT_H)).replace(tzinfo=UTC))
    return [m for m in metars if m["obs_utc"] >= cutoff]


def append_log(metars: list[dict]) -> bool:
    """METAR を月別 CSV に追記する。欠測の補完に備え、追加があれば時刻順に並べ直す。

    戻り値: いずれかの CSV に行を追加したら True。
    """
    if not metars:
        return False
    os.makedirs(os.path.join(DATA_DIR, "log"), exist_ok=True)
    by_month: dict[str, list[dict]] = {}
    for m in metars:  # 24時間窓は月をまたぎ得るので月ごとに振り分ける
        by_month.setdefault(m["obs_utc"][:7], []).append(m)
    changed = False
    for month, rows in by_month.items():
        path = os.path.join(DATA_DIR, "log", f"metar-{month}.csv")
        existing: dict[str, dict] = {}
        if os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                existing = {row["obs_utc"]: row for row in csv.DictReader(f)}
        new = [m for m in rows if m["obs_utc"] not in existing]
        if not new:
            continue
        for m in new:
            existing[m["obs_utc"]] = {k: m[k] for k in LOG_FIELDS}
        with open(path, "w", encoding="utf-8", newline="") as f:
            w = csv.DictWriter(f, fieldnames=LOG_FIELDS)
            w.writeheader()
            for key in sorted(existing):
                w.writerow(existing[key])
        changed = True
    return changed


def main() -> int:
    now = dt.datetime.now(UTC)
    os.makedirs(DATA_DIR, exist_ok=True)
    latest_path = os.path.join(DATA_DIR, "latest.json")
    prev = load_json(latest_path) or {}
    errors = []

    try:
        metars_all = parse_metar_json(http_get(URL_METAR))
        metars = recent_metars(metars_all)
    except Exception as e:  # noqa: BLE001
        errors.append(f"METAR: {e}")
        metars_all = []
        metars = prev.get("metar_recent", [])
    # ログは latest.json の変化と無関係に補完する（遅れて届いた観測も拾う）
    log_changed = append_log(metars_all)
    try:
        taf_raw = http_get(URL_TAF).strip()
        taf_groups = parse_taf(taf_raw, now)
    except Exception as e:  # noqa: BLE001
        errors.append(f"TAF: {e}")
        taf_raw, taf_groups = prev.get("taf_raw"), prev.get("taf_groups", [])
    try:
        model = parse_model(http_get(URL_MODEL), now)
    except Exception as e:  # noqa: BLE001
        errors.append(f"MODEL: {e}")
        model = prev.get("model_hourly", [])

    body = {
        "station": STATION,
        "config": {"rwy_axis_true": RWY_AXIS_TRUE, "thresh_kt": THRESH_KT, "horizon_h": HORIZON_H},
        "metar_recent": metars,
        "taf_raw": taf_raw,
        "taf_groups": taf_groups,
        "model_source": "Open-Meteo JMA (MSM/GSM)",
        "model_hourly": model,
        "errors": errors,
    }
    # 変化判定は観測・予報の中身だけで行う（取得時刻や経過分では判定しない）
    if all(prev.get(k) == body[k] for k in body):
        print("no change" + (" (log backfilled)" if log_changed else ""))
        return 0

    body["assessment"] = assess(metars, taf_groups, model, now)
    body["generated_at_utc"] = iso(now)
    body["generated_at_jst"] = jst(now)
    with open(latest_path, "w", encoding="utf-8") as f:
        json.dump(body, f, ensure_ascii=False, indent=1)
    print(json.dumps(body["assessment"], ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
