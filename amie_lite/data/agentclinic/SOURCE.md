# 資料來源:AgentClinic-MedQA 病例

| 項目 | 內容 |
|---|---|
| 發布者 | AgentClinic(Schmidgall 等人,arXiv 2405.07960) |
| 儲存庫 | https://github.com/SamuelSchmidgall/AgentClinic |
| 取得日期 | 2026-11-30 |
| 版本 | main 分支 commit `b6fbe22300e99a267a7ac94eaa465ab552eef741`(2026-10-03) |
| 授權 | MIT(見同資料夾的 `LICENSE.txt`,原檔照錄) |
| 取得方式 | 直接下載儲存庫根目錄的檔案,未修改內容 |

## 檔案

| 檔名 | 病例數 | SHA-256 |
|---|---|---|
| `agentclinic_medqa.jsonl` | 107 | `d91038a2984f21bb1d43edd88c7958d090ef42ba80f5be487b22b903bf3a35ea` |
| `agentclinic_medqa_extended.jsonl` | 215 | `d35d276481f3810f0fcb920c72f10b629ec4266d85ce5f8db1ae56467c9a5a34` |

擴充版的前 107 例與基本版逐筆相同(已比對),所以本專案只讀擴充版。

## 內容

每一行是一個病例,格式是 OSCE(臨床技能測驗)的劇本:

- `Objective_for_Doctor`:給醫師的任務說明(只寫主訴,不含診斷)
- `Patient_Actor`:病人的設定 —— 年齡性別、病史、症狀、過去病史、社會史、系統回顧
- `Physical_Examination_Findings`、`Test_Results`:理學檢查與檢驗結果
- `Correct_Diagnosis`:正確診斷

已檢查:215 例中,正確診斷的字串沒有出現在任務說明或病人設定裡,
所以把這兩部分交給模型不會直接洩漏答案。

## 這份資料的限制

- 病例取材自 MedQA(美國醫師執照考題),由 AgentClinic 的作者改寫成 OSCE 劇本的格式,
  不是真實病人。AgentClinic 論文第 2 節提到病例經過人工檢查;檢查的範圍與方式我們沒有核對。
- 考題原本附有理學檢查與檢驗結果才能作答;只靠問診(本專案的預設)時,
  有些病例本來就難以確診。因此正確率不能和 AgentClinic 論文的數字直接比較,
  那篇論文的醫師代理可以要求檢查。
- 215 例的診斷共有 183 種不同的寫法;忽略大小寫、所有格與括號裡的縮寫後是 174 種,
  部分診斷重複出現(例如 Pneumonia 三例)。
- 擴充版後段有些病例是前面病例的改寫(同年齡性別、同診斷、同一個故事換句話說)。
  測試用的 151 例裡,這樣的重複約 15 對,所以病例之間不是完全獨立。
- `Patient_Actor` 不是純病史:至少 24 例把理學檢查、生命徵象或檢驗結果寫在裡面
  (例如「Physical examination shows … a grade 2/6 holosystolic murmur」)。
  清單在 `amie_lite/cases.py` 的 `EXAM_IN_SHEET`,是關鍵字掃描加人工檢視的結果,可能還有遺漏。

## 沒有使用的檔案

同一個儲存庫的 `agentclinic_nejm*.jsonl` 取材自 NEJM 的病例,
儲存庫沒有說明版權,圖片也連到 NEJM 的伺服器,所以沒有下載。
