# 台股前 100 檔熱門 ETF 自動更新網站 (tw-etf-auto-hub)

零伺服器費用、全自動每日盤後更新的台股 ETF 監控平台，整合：
- 熱門前 100 檔 ETF 市價、淨值、折溢價警戒
- 成分股換股異動追蹤與審核日行事曆
- 換股邏輯並排比較與策略期望值計算機

## 3 步驟免費部署（GitHub Pages + GitHub Actions）

1. **建立 GitHub Repository**
   - 在 GitHub 建立一個新的公開（Public）儲存庫（例如 `tw-etf-hub`），將本壓縮包內所有檔案上傳至根目錄。
2. **開啟 GitHub Pages**
   - 前往儲存庫的 **Settings → Pages**，將 Source 設為 `Deploy from a branch`，Branch 選 `main`、`/(root)` 並按下 Save。
3. **開啟自動更新排程**
   - 前往 **Actions** 頁籤啟用 Workflow。系統將於每週一至週五台灣時間 **16:30** 與 **20:30** 自動執行 `scripts/fetch_tw_etf.py`，抓取證交所最新前 100 檔熱門 ETF 資料寫入 `data/etfs.json`，網頁開啟即自動載入最新數據；你也可以隨時在 Actions 頁面點 **Run workflow** 手動立即更新。
