# rjtt-wind-monitor

羽田空港（RJTT）の風を15分ごとに取得し、北風運用／南風運用の推定と反転予想を `data/latest.json` に保存する。
解釈と通知は Claude の毎時の定期タスクが担当する。

## データ源
- METAR / TAF: aviationweather.gov Data API（NOAA、キー不要）
- 数値予報の毎時の風: Open-Meteo（気象庁 MSM/GSM）

## 判定
- 16/34 滑走路軸（真方位 330°）方向の向かい風成分 `north_comp`（kt）を計算
- `+3kt 以上 = 北風`、`-3kt 以下 = 南風`、その間 = `弱風`
- 閾値は暫定値。`data/log/metar-YYYY-MM.csv` と FR24 の実運用を照合して `fetch.py` の `THRESH_KT` を調整する

## 出力
- `data/latest.json` … 最新の METAR（直近3時間）、TAF の風の群、数値予報（先10時間）、判定 `assessment`
- `data/log/metar-YYYY-MM.csv` … METAR の風の履歴（較正用）

内容が変わったときだけコミットされる。
