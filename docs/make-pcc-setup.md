# 政府採購網改由 Make 代抓：完整設定

## 為什麼要這樣做

- 2026-11-19 起，政府採購網的防火牆封鎖 GitHub Actions 的雲端 IP，回傳「Web Page Blocked!」（HTTP 500）。所以爬蟲在 GitHub 上一直抓到 0 筆。
- 2026-12-16 測試：Make（us2）可以正常打開財物出租查詢，查到 55 筆。
- 做法：每天由 Make 先抓政府採購網的查詢結果，存成 repo 裡的檔案，再觸發 `daily.yml`。爬蟲讀這些檔案，照原本的方式解析、篩選、推播。

## 整體流程

```
Make 情境（每天 09:15 台灣時間）
 ├─ 1. HTTP GET   政府採購網「出租」查詢結果
 ├─ 2. Create JSON  把結果包成 GitHub 要的格式（base64）
 ├─ 3. HTTP PUT   存成 pcc_cache/YYYY-MM-DD_HHmm_rent.html
 ├─ 4. HTTP GET   政府採購網「標租」查詢結果
 ├─ 5. Create JSON
 ├─ 6. HTTP PUT   存成 pcc_cache/YYYY-MM-DD_HHmm_lease.html
 └─ 7. HTTP POST  觸發 daily.yml（workflow_dispatch）
        ↓
GitHub Actions：scraper.py
 └─ 讀 pcc_cache/ 今天（或前後一天）最新的 _rent / _lease 檔
    → 解析 → 篩選 → 去重 → 推 LINE、存 ERP
    （沒有檔案時改為直連政府採購網；在 Actions 上會被擋，摘要會顯示「被 PCC 防火牆擋下」）
```

## 事前準備

### A. GitHub token（Fine-grained）
1. GitHub 頭像 → Settings → Developer settings → Personal access tokens → Fine-grained tokens → Generate new token
2. Repository access：Only select repositories → `twlo79/tender-scraper`
3. Repository permissions：
   - **Contents：Read and write**（第 3、6 步寫檔用）
   - **Actions：Read and write**（第 7 步觸發 workflow 用）
4. 產生後複製 `github_pat_...`。只貼在 Make 裡，不要貼到對話或截圖裡。

### B. Make 時區
Make 右上角頭像 → Profile → Time zone 設為 **Asia/Taipei**，這樣 `now` 和檔名日期都是台灣時間。

## Make 情境：逐個模組設定

下面的模組編號依加入順序。Make 自動給的編號可能不同，函式要用面板點選對應模組，不要手打 `1.data`。

### 模組 1：HTTP › Make a request（GET 出租）
| 欄位 | 值 |
|---|---|
| URL | `https://web.pcc.gov.tw/opas/arpam/public/readArpam?searchAssetsName=出租&searchBeginNoticeDate={{formatDate(addDays(now; -10); "YYYY/MM/DD")}}&searchEndNoticeDate={{formatDate(now; "YYYY/MM/DD")}}&pageModel.rowsPerPage=500` |
| Method | GET |
| Headers / Query parameters / Body | 都不填 |
| Parse response | 開 |
| Timeout | 40 |
| 每頁筆數 | 網址用 `rowsPerPage=500`（2026-12-16 實測網站接受；100 會截斷 30 天補抓的結果） |
| Return error if HTTP request fails | **關**（查詢失敗也繼續往下，爬蟲會自己判斷並回報） |

### 模組 2：JSON › Create JSON
- Data structure：Add → 名稱 `github` → Generate → sample data：
  ```
  {"message":"x","branch":"main","content":"x"}
  ```
- message：`chore: pcc cache`
- branch：`main`
- content：`base64(` 模組 1 的 **Data** `)`（函式在文字分類）

### 模組 3：HTTP › Make a request（PUT 存檔）
| 欄位 | 值 |
|---|---|
| URL | `https://api.github.com/repos/twlo79/tender-scraper/contents/pcc_cache/` + `formatDate(now; YYYY-MM-DD_HHmm)` + `_rent.html` |
| Method | PUT |
| Header 1 | `Authorization` = `Bearer github_pat_...` |
| Header 2 | `Accept` = `application/vnd.github+json` |
| Header 3 | `User-Agent` = `make-pcc` |
| Body content type | application/json |
| Body content | **只放**模組 2 輸出的 **JSON string**（不要手打 JSON，Make 會報 Unterminated string） |
| Return error if HTTP request fails | 關 |

Header 的 Name 請用鍵盤輸入。從對話複製貼上可能帶到看不見的字元，會出現「Value doesn't match the pattern」。

### 模組 4、5、6：標租
跟模組 1～3 一樣，只改：
- 模組 4 URL：`searchAssetsName=出租` 改成 `searchAssetsName=標租`
- 模組 5 content：`base64(` 模組 4 的 **Data** `)`
- 模組 6 URL 結尾：`_rent.html` 改成 `_lease.html`；Body 放模組 5 的 JSON string

做法：模組 1～3 都通過測試後，分別在模組上按右鍵 → Clone，再改上面這幾個地方。

### 模組 4b、5b、6b：停車場招標公告（委託經營案）
停車場「委託經營」走一般招標公告，財物出租查詢查不到，所以多抓一頁。放在模組 6 之後、模組 7（觸發爬蟲）**之前**。
在模組 4、5、6 上按右鍵 → Clone，只改：
- 模組 4b URL（待實測確認）：
  ```
  https://web.pcc.gov.tw/prkms/tender/common/basic/readTenderBasic?pageSize=100&firstSearch=true&searchType=basic&isBinding=N&isLogIn=N&orgName=&orgId=&tenderName=停車&tenderId=&tenderType=TENDER_DECLARATION&tenderWay=TENDER_WAY_ALL_DECLARATION&dateType=isDate&tenderStartDate={{formatDate(addDays(now; -10); "YYYY/MM/DD")}}&tenderEndDate={{formatDate(now; "YYYY/MM/DD")}}
  ```
- 模組 5b content：`base64(` 模組 4b 的 **Data** `)`
- 模組 6b URL 結尾：`_lease.html` 改成 `_parking.html`；Body 放模組 5b 的 JSON string

檢查：模組 4b 的 Data 要有 `id="tpam"`；模組 6b 回 201。爬蟲 log 會出現 `[政府採購網/招標/停車] …_parking.html：N 筆`。
沒有這個檔案時爬蟲直接略過，不影響出租／標租。

### 另一個情境：住都中心網頁（國家住都、臺北市住都）
GitHub 連這兩個網站會逾時，改由 Make 代抓。**獨立成一個情境**，失敗時不影響政府採購網。
- 複製（Clone）政府採購網的情境，只留兩組「GET → Create JSON → PUT」，刪掉其他模組（含觸發 daily.yml 的）
- 第 1 組：GET `https://www.hurc.org.tw/hurc/procurement`，存成 `_hurc.html`
- 第 2 組：GET `https://thurc.org.taipei/ThurcTaipei/Portal/Procurement?kind=1`，存成 `_thurc.html`
- 兩個 GET 都加 Resume 錯誤處理，Data 填 `error`，一個逾時不影響另一個
- 排程每天 08:45（台灣時間），早於 09:30 的爬蟲

檔案不存在或內容不對時，爬蟲會照舊直連。

### 模組 7：HTTP › Make a request（觸發爬蟲）
| 欄位 | 值 |
|---|---|
| URL | `https://api.github.com/repos/twlo79/tender-scraper/actions/workflows/daily.yml/dispatches` |
| Method | POST |
| Headers | 同模組 3 的三個 |
| Body content type | application/json |
| Body content | `{"ref":"main","inputs":{"dry_run":"false"}}`（純文字，不含函式，可以直接打） |

成功時回 **204**（沒有內容）。

**注意：** 如果另外已經有一個情境每天在呼叫 daily.yml，加上模組 7 之後要把舊的停用，否則一天會跑兩次、推兩次。也可以不加模組 7，改把模組 1～6 搬進舊情境、放在呼叫 daily.yml 的模組之前。重點是**先存檔、再觸發**。

### 排程
- 情境左下角時鐘 → **Every day**，時間 **09:15**（台灣時間）
- 不要用「Every 15 minutes」，不然每天會寫進 96 組檔案、觸發 96 次爬蟲
- 全部測試通過後才打開右上角的 **ON**（Active）

## 測試順序

1. 模組 1 單獨 Run once：Data 要有 `displayTagTableId` 和「共有 N 筆資料」，不能是 `Web Page Blocked!`
2. 加上模組 2、3 再 Run once：模組 3 Status code **201**，GitHub repo 會出現 `pcc_cache/…_rent.html`
3. 加上模組 4～6，Run once：兩個 PUT 都是 201
4. 爬蟲端驗證（合併進 main 之後）：GitHub Actions 手動跑「每日標案爬蟲」，勾 **dry_run**（不推 LINE、不寫 state/sent_log），log 要出現：
   ```
   [政府採購網/財物出租/出租] 使用 Make 代抓的 2026-12-17_0915_rent.html
   [政府採購網/財物出租/出租] N 筆
   ```
5. 加上模組 7，Run once：回 204，Actions 出現一次新的執行
6. 打開排程

## 補抓 11/19 之後漏掉的案子（只做一次）

1. 模組 1、4 的 `addDays(now; -10)` 暫時改成 `-30`，Run once（模組 7 先不要跑，或先移除）
2. GitHub Actions 手動跑「每日標案爬蟲」：
   - 先勾 dry_run，`政府採購網補抓天數` 填 `30`，看 log 會推哪些
   - 確認沒問題後，不勾 dry_run 再跑一次，真的推出去
3. 把 `-30` 改回 `-10`

已知副作用：之前已經從台鐵、教育部來源推過的案子，第一次補抓會再推一次（跨來源去重還沒做）。

## 爬蟲端（已完成，在分支 `claude/modest-volta-prh18g`，要合併進 main 才會生效）

- `pcc_cache/` 讀檔：取今天或前後一天、檔名開頭是日期的最新 `_rent.html` / `_lease.html`
- 檔案內容是封鎖頁時，摘要顯示「Make 抓回來的也是 PCC 防火牆（WAF）封鎖頁」
- 直連被擋時，摘要顯示「⚠️ 被 PCC 防火牆（WAF）擋下」，不再顯示「共 0 筆 ✅」
- `daily.yml` 新增輸入 `pcc_backfill_days`（補抓天數，日期窗會一起放寬）
- `daily.yml` 改為 checkout 觸發的 ref（Make 用 main，行為不變；手動觸發分支時可以直接測該分支）
- 其他備用做法：`PCC_PROXY` secret（只有政府採購網走 proxy），或 repo variable `RUNNER=self-hosted`（改在自架 runner 上執行）

## 之後要處理

- `pcc_cache/` 每天會多 2 個檔案（每個幾十到一百多 KB），要加自動清除舊檔
- 篩選雜訊：台鐵「臺北營業分處」的外縣市案、太陽光電、焚紙爐等，見 QA 報告
- Make 失敗通知：在 Make 情境設定打開「失敗時寄 email」（Scenario settings → Notifications）
