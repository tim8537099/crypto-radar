# 開始使用 crypto-radar

整個系統跑在雲端：
- **GitHub Actions** 負責定時監控與推播（免費，你的電腦不用開著）
- **Claude 雲端排程任務** 負責每天的跟進分析（用你的 Claude 訂閱額度）
- **Claude Code** 負責開發（在電腦上，或網頁版 claude.ai/code 都可以）

---

## 準備工作（約 15 分鐘，只需做一次）

### 1. 建立 GitHub repo
- 到 github.com 建立新 repo，名稱 `crypto-radar`
- **建議選 Private**（私人）。免費帳號的私人 repo 每月有一定的 Actions 免費額度，所以掃描頻率設每 30 分鐘，用量才會在額度內
- 如果想每 5～15 分鐘掃一次，就要選 Public：公開 repo 的 Actions 不收費，但程式碼和事件紀錄別人看得到（不含 webhook，webhook 放在 Secrets 裡）
- 到 GitHub 的 Settings → Billing 確認 Actions 的花費上限是 $0，就不會產生意外費用

### 2. 建立 Discord webhook
- 在你的 Discord 伺服器開一個頻道，例如 `#crypto-radar`
- 頻道設定 → 整合 → Webhook → 新增 Webhook → 複製 Webhook 網址
- **這個網址等同密碼，不要貼給任何 AI，也不要貼進對話**

### 3. 把 webhook 存進 GitHub Secrets
- repo 的 Settings → Secrets and variables → Actions → New repository secret
- Name：`DISCORD_WEBHOOK_URL`，Value：貼上 webhook 網址

### 4. 放入這個起手包
把 `CLAUDE.md`、`START.md`、`CLEANUP.md` 和 `.claude/` 資料夾放進 repo 根目錄，然後 commit。
`.claude` 是隱藏資料夾，複製時記得把它一起帶上。

---

## 第 1 階段：做出最小可用版

在 repo 資料夾開啟 Claude Code（或在 claude.ai/code 選這個 repo），先按 `Shift+Tab` 切到 Plan mode，貼上：

```
請先讀 CLAUDE.md。我們要做第 1 階段：最小可用版。
1. 用 mexc-data agent 串接 MEXC 公開行情，並建立 GitHub Actions workflow（先只開 workflow_dispatch 手動觸發，cron 先註解掉）
2. 用 detector agent 實作 R1 爆量、R2 急漲跌、冷卻機制與 Discord 推播，附單元測試
3. 掃描頻率預計每 30 分鐘一次，請讓規則涵蓋「上次掃描到這次」整段期間內的每個 15 分鐘區間，不要漏看
4. 完成後用 skeptic agent 審查一次
先給我計畫，我同意後再動手。
```

看過計畫沒問題，切回一般模式讓它做。完成並推上 GitHub 後：
- 到 repo 的 Actions 分頁 → 選 workflow → **Run workflow** 手動跑一次
- **最重要的檢查：GitHub 的伺服器連不連得到 MEXC。** 有些交易所會擋特定地區的連線。跑失敗的話，把錯誤訊息貼給 Claude Code 討論替代方案
- 測試推播：請 Claude Code 暫時把門檻調很低，確認 Discord 收得到訊息，再改回原值

## 第 2 階段：開始自動跑

```
第 1 階段測試成功。請開啟 cron（每 30 分鐘，分鐘數避開整點，例如 7,37），
並讓每次掃描回填舊事件的 1h/4h/24h 後續價格。完成後用 skeptic 審查。
```

先讓它跑一週，累積事件資料。

## 第 3 階段：每日跟進（Claude 雲端排程任務）

1. 先請 Claude Code 加一個 workflow：`reports/` 有新檔案推上 main 時，把報告摘要推播到 Discord
2. 到 claude.ai/code/routines（或在 Claude Code 輸入 `/schedule`）建立排程任務：
   - Repository：`crypto-radar`
   - 時間：每天早上 8:13（台北時間）
   - Cloud environment 的網路設定加入允許網域：`api.mexc.com`
   - Connectors：全部移除（這個任務用不到）
   - Prompt：
   ```
   讀 CLAUDE.md，以 analyst agent 的方式工作：
   整理 data/events/ 過去 24 小時的事件，寫出 reports/今天日期.md，
   直接 commit 並 push 到 main 分支。不要修改 reports/ 和 research/ 以外的檔案。
   ```
3. 在任務頁按 **Run now** 試跑一次

## 第 4 階段：研究循環（Agent team）

累積兩三週的事件後，在 Claude Code 的設定開啟 agent teams（`settings.json` 加上 `"env": {"CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS": "1"}`），然後：

```
開一個 agent team 研究現有規則的效果：
- backtester 用 data/events 統計每條規則事件後 1h/4h/24h 的表現
- analyst 找出表現最好和最差的事件有什麼共同特徵
- skeptic 挑戰前兩位的結論
最後彙整成 research/LEARNINGS.md，並提出 config.yaml 的調整建議，先給我看，不要直接改。
```

---

小提醒：
- 推播太吵就調高門檻，太安靜就調低。所有門檻都在 `config.yaml`，請 detector 改就好
- 異常不代表機會，前幾週把它當成觀察工具就好
