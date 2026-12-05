#!/usr/bin/env python3
"""RJTT (羽田) 実際の滑走路運用の記録 — 国交省「羽田空港飛行コース」から取得

https://www.ntrack.mlit.go.jp/NtrackTop/show の「運用状況履歴」表（72時間分、
原則30分ごと＋変化時の臨時行）を読み、月別 CSV に重複を除いて追記する。
METAR から推定した北風/南風（fetch.py）を、実際の運用と照合して較正するための正解データ。

- 表は72時間分あるため、取得は1時間に1回で十分。fetch.yml から15分ごとに呼ばれるが、
  UTC の分が 25 未満の回（＝毎時最初の回）だけ取得する。NTRACK_FORCE=1 で強制取得。
- 失敗しても終了コードは 0（METAR 側の処理を止めない）。エラーは runway_latest.json に残す。
- 標準ライブラリのみ。内容に変化がなければファイルを書き換えない。

状況コード（表の非表示列）の読み方 — 公式の一覧は未確認。表示と照合した解釈:
  dn* = 日中・北風運用、ds* = 日中・南風運用
  *fi* = 好天時、*fo* = 好天時以外
  末尾 1 = 従来経路、2 = 新経路
  non / nb = 深夜・早朝（23〜6時）
北風/南風の判定はコードではなく着陸滑走路の文字列で行う（深夜帯にも使えるため）。
"""
from __future__ import annotations

import csv
import datetime as dt
import html
import json
import os
import re
import sys
import urllib.request
from html.parser import HTMLParser

URL = "https://www.ntrack.mlit.go.jp/NtrackTop/show"
DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
UA = "rjtt-wind-monitor/1.0 (personal, non-commercial; GitHub Actions; hourly)"
JST = dt.timezone(dt.timedelta(hours=9))
UTC = dt.timezone.utc
RECENT_H = 6  # runway_latest.json に載せる履歴の範囲

LOG_FIELDS = ["obs_utc", "obs_jst", "ops", "period", "route", "weather", "ldg", "dep", "code", "raw"]


# ---------------------------------------------------------------- 取得・解析
def http_get(url: str, timeout: int = 60) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", errors="replace")


class _AtisTable(HTMLParser):
    """<table id='atistable'> の <tbody> 内の各行のセル文字列を集める。"""

    def __init__(self):
        super().__init__()
        self.in_table = self.in_tbody = self.in_td = False
        self.rows: list[list[str]] = []
        self._row: list[str] | None = None
        self._buf: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag == "table" and dict(attrs).get("id") == "atistable":
            self.in_table = True
        elif self.in_table and tag == "tbody":
            self.in_tbody = True
        elif self.in_tbody and tag == "tr":
            self._row = []
        elif self._row is not None and tag == "td":
            self.in_td, self._buf = True, []

    def handle_endtag(self, tag):
        if tag == "td" and self.in_td:
            self.in_td = False
            self._row.append(re.sub(r"\s+", " ", html.unescape("".join(self._buf))).strip())
        elif tag == "tr" and self._row is not None:
            if self._row:
                self.rows.append(self._row)
            self._row = None
        elif tag == "tbody":
            self.in_tbody = False
        elif tag == "table" and self.in_table:
            self.in_table = False

    def handle_data(self, data):
        if self.in_td:
            self._buf.append(data)


def _runway_dir(rwy: str) -> str:
    """'34L/34R' → 北風、'22/23'・'16L' → 南風。それ以外は空。"""
    nums = {int(x) for x in re.findall(r"\d{2}", rwy)}
    if nums and nums <= {34}:
        return "北風"
    if nums and nums <= {16, 22, 23}:
        return "南風"
    return ""


def classify_row(t_jst: dt.datetime, raw: str, code: str) -> dict:
    m_ldg = re.search(r"(?:LDG|USING) RWY ([0-9LRC/ ]+?)(?= DEP|$)", raw)
    m_dep = re.search(r"DEP RWY ([0-9LRC/ ]+)$", raw)
    ldg = m_ldg.group(1).replace(" ", "") if m_ldg else ""
    dep = m_dep.group(1).replace(" ", "") if m_dep else ""
    c = code.lower()
    daytime = c.startswith(("dn", "ds"))
    return {
        "obs_utc": t_jst.astimezone(UTC).strftime("%Y-%m-%dT%H:%MZ"),
        "obs_jst": t_jst.strftime("%m/%d %H:%M"),
        "ops": _runway_dir(ldg),
        "period": "日中" if daytime else ("深夜早朝" if c in ("non", "nb") else ""),
        "route": ("新経路" if c.endswith("2") else "従来") if daytime else "",
        "weather": ("好天" if "fi" in c else "好天以外" if "fo" in c else "") if daytime else "",
        "ldg": ldg,
        "dep": dep,
        "code": code,
        "raw": raw,
    }


def parse_page(text: str) -> list[dict]:
    p = _AtisTable()
    p.feed(text)
    out = []
    for cells in p.rows:
        if len(cells) < 3:
            continue
        try:
            t = dt.datetime.strptime(cells[0], "%Y/%m/%d %H:%M").replace(tzinfo=JST)
        except ValueError:
            continue
        out.append(classify_row(t, cells[1], cells[2]))
    out.sort(key=lambda r: r["obs_utc"])
    return out


# ---------------------------------------------------------------- 保存
def append_log(rows: list[dict]) -> int:
    """月別（UTC）CSV に追記。同時刻の行は新しい内容で置き換える。戻り値: 追加・更新した行数。"""
    os.makedirs(os.path.join(DATA_DIR, "log"), exist_ok=True)
    by_month: dict[str, list[dict]] = {}
    for r in rows:
        by_month.setdefault(r["obs_utc"][:7], []).append(r)
    n = 0
    for month, rs in by_month.items():
        path = os.path.join(DATA_DIR, "log", f"runway-{month}.csv")
        existing: dict[str, dict] = {}
        if os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                existing = {row["obs_utc"]: row for row in csv.DictReader(f)}
        changed = 0
        for r in rs:
            if existing.get(r["obs_utc"]) != r:
                existing[r["obs_utc"]] = r
                changed += 1
        if changed:
            with open(path, "w", encoding="utf-8", newline="") as f:
                w = csv.DictWriter(f, fieldnames=LOG_FIELDS)
                w.writeheader()
                for k in sorted(existing):
                    w.writerow(existing[k])
            n += changed
    return n


def write_latest(rows: list[dict], errors: list[str], now: dt.datetime) -> bool:
    path = os.path.join(DATA_DIR, "runway_latest.json")
    prev = {}
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as f:
                prev = json.load(f)
        except (OSError, ValueError):
            prev = {}
    if rows:
        cutoff = (now - dt.timedelta(hours=RECENT_H)).strftime("%Y-%m-%dT%H:%MZ")
        recent = [r for r in rows if r["obs_utc"] >= cutoff]
        # 直近の北⇔南の切り替わり（72時間の表の範囲内）
        flips, last = [], None
        for r in rows:
            if r["ops"] and last and r["ops"] != last["ops"]:
                # prev_jst: 切り替わる直前の記録の時刻。表は欠落することがあり、
                # 間が30分より大きく空いていれば、実際の切り替えはその間のどこか
                flips.append({"obs_utc": r["obs_utc"], "obs_jst": r["obs_jst"],
                              "prev_jst": last["obs_jst"], "from": last["ops"], "to": r["ops"]})
            if r["ops"]:
                last = r
        body = {"source": URL, "current": rows[-1], "recent": recent, "flips_72h": flips[-10:]}
    else:
        body = {k: prev.get(k) for k in ("source", "current", "recent", "flips_72h")}
    body["errors"] = errors
    if all(prev.get(k) == body[k] for k in body):
        return False
    body["fetched_at_utc"] = now.strftime("%Y-%m-%dT%H:%MZ")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(body, f, ensure_ascii=False, indent=1)
    return True


def main() -> int:
    now = dt.datetime.now(UTC)
    if os.environ.get("NTRACK_FORCE") != "1" and now.minute >= 25:
        print("ntrack: skip (hourly; first run of the hour only)")
        return 0
    errors: list[str] = []
    rows: list[dict] = []
    try:
        rows = parse_page(http_get(URL))
        if not rows:
            errors.append("NTRACK: 運用状況履歴の表を読めなかった（ページ構成の変更の可能性）")
    except Exception as e:  # noqa: BLE001
        errors.append(f"NTRACK: {e}")
    n = append_log(rows) if rows else 0
    w = write_latest(rows, errors, now)
    print(f"ntrack: rows={len(rows)} log_updated={n} latest_written={w} errors={errors}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
