# crypto-radar：MEXC 虛擬貨幣異常監控（實驗專案）

## 這個專案是什麼
練習用 multi-agent 的實驗專案：監控 MEXC 現貨與 USDT 永續合約各幣種的異常交易，推播到 Discord，
並累積「異常發生後的實際走勢」，讓研究 agent 找出哪些異常值得跟進。
使用者不寫程式（vibe coding），請用白話中文說明你做了什麼、為什麼。

## 安全規則（任何 agent 都必須遵守）
- 只使用 MEXC **公開行情 API**（不需登入的 Market 端點）。不得新增任何交易 API key、不得撰寫下單、撤單、提幣相關程式碼。
- Discord webhook 網址只能放在 GitHub Secrets（`DISCORD_WEBHOOK_URL`），不得寫進程式碼、設定檔或 commit。
- 不得 commit 任何金鑰、token、密碼。
- 這是研究工具，不是投資建議；推播訊息結尾不要寫「建議買進」這類字眼。

## 架構（三層）
1. **監控層（GitHub Actions，程式跑，不用 AI）**
   - `.github/workflows/scan.yml`：cron 定時執行 `python -m radar.scan`，另提供 `workflow_dispatch` 可手動執行。
   - 每次執行：抓行情 → 套用異常規則 → 有異常就推播 Discord → 事件寫入 `data/events/YYYY-MM.jsonl` → commit 回 repo。
2. **跟進層（Claude 雲端排程任務，每天一次）**：讀 `data/events/`，挑值得注意的事件寫分析，存成 `reports/YYYY-MM-DD.md`。
3. **研究層（定期，用 agent team）**：比對事件與後續走勢，調整 `config.yaml` 的規則參數，結論記錄在 `research/LEARNINGS.md`。

## 技術選擇
- Python 3.12，套件盡量少（`requests`、`pyyaml`）。不要用 ccxt 之類的大型套件，除非有充分理由。
- 所有可調參數放 `config.yaml`，程式不得寫死門檻。
- 呼叫 MEXC 前先查官方文件確認端點與權重限制（現貨 https://www.mexc.com/api-docs/spot-v3/market-data-endpoints 、合約 https://www.mexc.com/api-docs/futures/market-endpoints ），每次執行的總權重要遠低於上限，並加上重試與逾時。
- 時間一律存 UTC，推播顯示台北時間（UTC+8）。

## 異常規則 v1（參數都放 config.yaml，以下為起始值）
- 範圍：現貨與合約分開掃描（`config.yaml` 的 `markets`），規則相同、事件與狀態分開存（現貨 `data/events/`、`data/state.json`；合約 `data/events_futures/`、`data/state_futures.json`）。只看 USDT 交易對；24 小時成交額低於 100,000 USDT 的幣不看（太冷門，雜訊多）。
- R1 爆量：最近 15 分鐘成交額 ≥ 過去 24 小時「平均每 15 分鐘成交額」的 5 倍，且 ≥ 20,000 USDT。
- R2 急漲跌：最近 15 分鐘漲跌幅 ≥ ±8%。
- 冷卻：同一個幣同一條規則觸發後 2 小時內不重複推播。
- 建議流程：先用一次全市場 24hr ticker 篩出候選，再只對候選幣抓 K 線細算，以節省請求。

## 事件紀錄格式（`data/events/YYYY-MM.jsonl`，一行一筆）
`id, ts_utc, symbol, rule, price, change_15m_pct, quote_vol_15m, vol_ratio, quote_vol_24h`
之後的執行要回填 `price_1h, price_4h, price_24h` 與對應報酬率，這是研究層的原料，務必保留。

## Discord 推播格式
一則訊息列出本次所有異常（最多 10 筆，超過就附註「另有 N 筆」）：
幣種、觸發規則、現價、15 分鐘漲跌、量能倍數、MEXC 交易頁連結。沒有異常就不推播。

## 資料夾與負責 agent（每個 agent 只改自己的範圍，避免互相覆蓋）
| 路徑 | 負責 agent |
|---|---|
| `radar/mexc.py`、`radar/mexc_futures.py`、`radar/storage.py`、`.github/workflows/` | mexc-data |
| `radar/rules.py`、`radar/notify.py`、`config.yaml` | detector |
| `backtest/` | backtester |
| （唯讀，只回報問題） | skeptic |
| `reports/`、`research/` | analyst |
| `data/` | 只有 GitHub Actions workflow（scan.yml）可以寫入 |

- **`data/` 只能由 workflow 寫入**：任何 agent、任何 PR 都不得修改 `data/` 底下的檔案（事件檔、`state.json`）。
  workflow 每次執行都會改寫事件檔與狀態檔；分支或 PR 帶著舊版 `data/` 合併，可能蓋掉已回填的資料或讓狀態倒退，造成漏看或重複推播。
  研究、回測只能讀取 `data/`；需要修資料時，先跟使用者確認，再由主 agent 在 main 上單獨處理。

## 開發階段
- 第 1 階段：單一 session 做出最小可用版（R1 + R2 + Discord），先手動觸發測試，確認 GitHub Actions 連得到 MEXC。
- 第 2 階段：開啟 cron，跑一週累積事件；加上回填後續價格。
- 第 3 階段：建立每日跟進的雲端排程任務。
- 第 4 階段：用 agent team 做研究，調整規則。

## 收尾
整個專案只存在於：這個 GitHub repo、一個 Claude 雲端排程任務、一個 Discord webhook、使用者電腦上的資料夾。
不得在這些範圍以外建立任何雲端資源或帳號。刪除步驟見 `CLEANUP.md`。
