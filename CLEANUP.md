# 結束專案：完整刪除步驟

整個專案只存在四個地方，照順序刪除就乾淨了：

1. **Claude 雲端排程任務**
   claude.ai/code/routines → 點進這個任務 → 名稱旁的選單 → **Delete**
   （也可以在 Claude Code 輸入 `/schedule list` 查看是否還有剩下的任務）

2. **Discord webhook**
   頻道設定 → 整合 → Webhook → 選這個 webhook → 刪除
   （刪掉之後，就算網址外流也沒辦法再用）

3. **GitHub repo**
   repo 的 Settings → 拉到最下面 Danger Zone → **Delete this repository**
   程式碼、事件資料、Actions 排程、Secrets 會一起刪除

4. **你電腦上的資料夾**
   直接刪除 `crypto-radar` 資料夾

（選做）如果第 4 階段開過 agent teams，把 `settings.json` 裡的
`CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS` 刪掉或改成 `"0"`。

只想暫停、不想刪除的話：
- GitHub：Actions 分頁 → 選 workflow → 右上角選單 → **Disable workflow**
- Claude 排程任務：任務頁上方的開關切到關閉
