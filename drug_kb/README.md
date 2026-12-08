# 用藥知識庫（drug_kb）

食藥署官方資料做成的知識庫，給「醫院藥局用藥說明」情境使用。所有檔案都可以追溯到官方來源；原始檔的網址、下載時間、SHA-256 與授權，都記在 `source/MANIFEST.tsv`。

## 內容

| 路徑 | 是什麼 | 怎麼產生 |
|---|---|---|
| `source/otc_standard/` | 「115年6月2日版 指示藥品審查基準」PDF（198 頁、18 類），以及公告本文、修正對照表 | 從食藥署公告頁下載（衛授食字第1151403126號） |
| `source/tfda_9122/36_csv.zip` | 全部藥品許可證資料集（data.gov.tw 9122） | data.fda.gov.tw 開放資料 |
| `source/tfda_9117/39_csv.zip` | 藥品仿單或外盒資料集（data.gov.tw 9117）：每張許可證的仿單連結 | data.fda.gov.tw 開放資料 |
| `source/inserts_raw/` | 11,177 張有效許可證的「電子結構化仿單」原始頁面（HTML，gzip 壓縮），以及逐檔的下載紀錄 `fetch_log.tsv` | `python scripts/fetch_drug_inserts.py` |
| `inserts/` | 分節的仿單文字，一張許可證一個檔（11,176 份）；檔頭記出處，內文未改寫 | `python scripts/build_drug_inserts.py` |
| `licences_active.jsonl` | 22,537 張有效許可證的藥名查詢表 | `python scripts/build_drug_licences.py`；查詢：`--query 普拿疼` |
| `docs_generated/` | 審查基準自動轉檔的初稿 | `python scripts/build_drug_docs.py` |
| `docs/` | 定稿：逐頁對照 PDF 校對後的 18 個檔案，是向量索引的輸入 | 以初稿為底逐頁校對；用 `python scripts/check_drug_docs.py` 核對數字 |
| `index/` | 審查基準的向量索引 | `KB_DIR=drug_kb python scripts/build_m3_index.py`（備援索引：`build_index.py`） |

## 從 GitHub 取得時：仿單要自己重建

`inserts/`（1.1 萬個檔，文字約 216 MB）和 `source/inserts_raw/` 裡的原始頁面（`*.html.gz`）太大，沒有放進 repo（見 `.gitignore`）。`source/inserts_raw/fetch_log.tsv` 有放，裡面記著每個檔的網址、下載時間與 SHA-256。用藥助理和 `benchmark/drug_*.py` 都要讀 `inserts/`，所以第一次使用前先跑：

```
python scripts/fetch_drug_inserts.py    # 下載 1.1 萬頁，每頁間隔 1 秒，要幾個小時；中斷後重跑會接著抓
python scripts/build_drug_inserts.py    # 轉成 inserts/
```

食藥署每週更新資料，所以重新下載得到的是當時的版本，不一定和開發時測試用的版本（2026-12-01、12-02）相同。`fetch_log.tsv` 的 SHA-256 可以用來比對哪些頁面變了；頁面不同時，`benchmark/drug_hard.py` 與 `drug_smoke.py` 的預期答案也可能要跟著改。

## 怎麼用

- **用藥助理（`drug_agent.py`）** 用的是 `licences_active.jsonl` 和 `inserts/`：先用藥名查到許可證，再讀那一張許可證的仿單。這條路不經過向量索引，原因寫在 `drug_tools.py` 開頭。
- **審查基準的向量檢索**：設定環境變數 `KB_DIR=drug_kb`，`tools.py` 就會改讀 `drug_kb/docs/` 與 `drug_kb/index/`。不設定時，仍是原本的校務知識庫。用藥助理第一版還沒有接這一塊。

## 注意

- **仿單只收得到一半。** 22,537 張有效許可證裡，有「電子結構化仿單」（網頁上是分節文字）的是 11,177 張，已全部下載。其餘許可證的仿單是藥廠上傳的掃描 PDF，中文抽不出文字，要做文字辨識才能用，目前沒有收。查到這種藥時，用藥助理會照實說「說明書目前讀不到」。
- **有 1 張許可證的頁面沒有仿單內容**（衛署藥輸字第024443號），所以 `inserts/` 是 11,176 份。
- **仿單裡的圖片沒有轉成文字。** 少數表格和結構式是圖片；有圖片的檔案，檔頭會寫「原仿單內含圖片 N 張」，圖片原本的位置留有一行記號「[此處原仿單是圖片,這份文字檔沒有圖片裡的內容]」。有 7 份仿單的「用法用量」整節只有一張圖，用藥助理遇到時要照實說讀不到。
- **`inserts/` 的文字只取、不改寫，但有四處和網頁原始碼不同：** 表格展開成一列一行（`| 4-6歲 | 一次1/2錠 | 一日3次 |`，跨列的格子每一列都填、空格子寫「—」）；上標改寫（10 的 9 次方寫成 `10^9`、註腳寫成 `12[註1]`、度數寫成 `25°C`）；編號清單補上編號；圖片留記號。理由與受影響的份數寫在 `scripts/build_drug_inserts.py` 開頭。
- **檢查：** `python benchmark/drug_offline.py`（不需要模型，幾秒鐘；改了 `drug_tools.py`、`drug_agent.py` 或重建 `inserts/` 之後都要跑）；`python benchmark/drug_smoke.py`（接上真模型）。
- **授權與標示：** 許可證資料集（9122）與仿單資料集（9117）都是政府資料開放授權條款第 1 版，使用時須標示出處：衛生福利部食品藥物管理署。`inserts/` 每個檔的檔頭、用藥助理每個回答的出處，都帶有品名與許可證字號。
- **資料會過期。** 許可證與仿單是 2026-12-01、12-02 下載的版本，食藥署每週更新。重新下載前先把 `inserts_raw/` 裡要更新的檔案移開，`fetch_drug_inserts.py` 只會抓還沒有的檔。
- **重跑 `build_drug_docs.py` 只會覆蓋 `docs_generated/`**，不會動到校對過的 `docs/`。
- **`check_drug_docs.py` 只比對每個數字有沒有出現。** 數字配錯成分它抓不到，要看 PDF 核對。
- **審查基準講的是「某一類指示藥可以含哪些成分、劑量上限、警語」。** 它不是個別產品的仿單。
- **校對時需要人工確認的判讀**（詳見校對紀錄）：
  - 眼用製劑表三的框線範圍。
  - 外用抗黴菌劑 Terbinafine 的用法次數與適應症對應。
  - 外用抗痘劑表二兩個子欄的欄名：PDF 沒有印出，是推斷的。
  - 外用痔瘡劑 dl-Camphor 的項別。
