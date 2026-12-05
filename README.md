# rjtt-wind-monitor

羽田空港（RJTT）の風を15分ごとに取得し、北風運用／南風運用の推定と反転予想を `data/latest.json` に保存する。
解釈と通知は Claude の毎時の定期タスクが担当する。

## データ源
- METAR / TAF: aviationweather.gov Data API（NOAA、キー不要）
- 数値予報の毎時の風: Open-Meteo（気象庁 MSM/GSM）
- 実際の滑走路運用: 国土交通省「羽田空港飛行コース」の運用状況履歴（`ntrack.py`、毎時1回。表は72時間分あるので取りこぼしは後から埋まる）

## 判定
- 16/34 滑走路軸（真方位 330°）方向の向かい風成分 `north_comp`（kt）を計算
- `+3kt 以上 = 北風`、`-3kt 以下 = 南風`、その間 = `弱風`
- 閾値は暫定値。`data/log/metar-YYYY-MM.csv` と FR24 の実運用を照合して `fetch.py` の `THRESH_KT` を調整する

## 出力
- `data/latest.json` … 最新の METAR（直近3時間）、TAF の風の群、数値予報（先10時間）、判定 `assessment`
- `data/log/metar-YYYY-MM.csv` … METAR の風の履歴（較正用）
- `data/log/runway-YYYY-MM.csv` … 実際の滑走路運用の履歴（月は UTC。`ops`＝北風/南風（着陸滑走路から判定）、`period`＝日中/深夜早朝、`route`＝従来/新経路、`weather`＝好天/好天以外、`code`＝ntrack の状況コード）
- `data/runway_latest.json` … 現在の運用、直近6時間の記録、72時間内の北⇔南の切り替わり（`prev_jst` は直前の記録の時刻。表が欠落していると間が空く）
- `ntrack-manual.yml` … 運用記録を即時取得する手動用ワークフロー

内容が変わったときだけコミットされる。
