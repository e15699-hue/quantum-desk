# Quantum Desk 布林反轉延續訊號站

日線策略：刺穿布林軌收回＝反轉確認，只做與 EMA200 大趨勢同向的一邊，
MACD 柱轉向確認，RSI 過濾。停損 1.6×ATR、止盈 2R、移動停損、20 日時間停損。

## 自動更新
GitHub Actions 每 15 分鐘執行 `update_data.py`，抓 `symbols.json` 標的
最新日線（加密貨幣 Coinbase、股票/期貨 Yahoo），計算訊號與機率，
更新 `data.json`，GitHub Pages 自動發布。

## 自選標的
編輯 `symbols.json` 增減標的即可：
- 加密貨幣：`BTC-USD`、`ETH-USD`、`SOL-USD`（Coinbase）
- 台股：`0050.TW`、`2330.TW`
- 美股：`AAPL`、`NVDA`
- 期貨：`GC=F`（黃金）、`CL=F`（原油）

網站上也能直接加入加密貨幣標的（瀏覽器即時計算）。

## 誠實限制
回測 2023-08～2026-12：BTC 11 筆勝率 63.6%、期望 +0.25R；
0050 7 筆勝率 57.1%。樣本小、頻率低，不保證未來獲利，非投資建議。
