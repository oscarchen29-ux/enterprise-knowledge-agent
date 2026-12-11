# 校系行政助理 Agent:本地端中文行政法規問答的檢索設計與量化評估

> 專題後來轉向用藥諮詢,新的 repo 在 [medication-counseling-agent](https://github.com/oscarchen29-ux/medication-counseling-agent)。這裡保留校系行政助理的成果。

大三專題。本地部署的校系行政問答 Agent,以國立暨南國際大學資訊工程學系為場景。

「Agent」指的是:查詢關鍵字由模型自己決定、模型自己在「查文件」與「反問使用者」
兩個工具之間選擇、答完再自我查核。**不是指多步驟自主規劃** —— 實測 96 次執行中
92% 只呼叫一次檢索工具(平均 1.09 次),沒有任何一次跑到步數上限。
用 Ollama 跑本地開源模型,不需要把學生的提問送到外部雲端。
Provider 抽象層讓之後換成 Claude API 或 NVIDIA DGX Spark 的推論服務時,agent 邏輯不用重寫。

---

> **接手部署或修改之前,請先讀 [TROUBLESHOOTING.md](TROUBLESHOOTING.md)。**
> 這個專案踩過的坑大多是「不會報錯但結果是錯的」那一類 —— 尤其是
> **換模型**:換一個更大、榜單更漂亮的模型很可能反而不能跑,而且失敗是無聲的。

## 專案結構

```
agent.py              ReAct 迴圈。模型自己決定查什麼、何時反問、答完自我查核
tools.py              兩個工具:search_documents(檢索)、ask_clarification(反問)
providers/            模型供應者抽象層。換 Ollama / Claude API / DGX 不用動 agent 邏輯
scripts/              建知識庫與索引(build_docs.py、build_index.py、build_m3_index.py)
web/                  Flask 網頁介面

docs/                 知識庫:110 份官方法規轉成的純文字,821 段。檢索只讀這裡
docs_source/          來源 PDF 原件。每個 docs/ 檔都帶著來源網址、下載時間與 SHA-256
docs_raw/             PDF 未經整理的逐字內容,供人工查核用,不進索引
index/                產生物:BM25/向量索引與 bge-m3 的 dense+sparse 索引

forms/                行政程序的標註標準答案(Agent 讀不到,只有評分程式讀)
benchmark/            評測程式、題庫、RESULTS.md
benchmark/runs/       每次執行的原始產物(jsonl 與評分表)
archive/              已被取代但有紀錄價值的舊文件
```

四份說明文件的分工:

| 檔案 | 寫給誰 | 內容 |
|---|---|---|
| `README.md` | 要安裝或部署的人 | 怎麼跑起來、架構、換模型的硬性條件 |
| `REPORT.md` | 要了解專題的人 | 動機、發現、限制的敘事報告 |
| `TROUBLESHOOTING.md` | 要修改程式的人 | 踩過的坑,尤其是「不會報錯但結果是錯的」那一類 |
| `benchmark/RESULTS.md` | 要查數字的人 | 依日期排列的逐次量測紀錄,每個數字都可回查 |

---

## 快速開始

```bash
pip install -r requirements.txt
ollama serve
ollama pull qwen2.5:7b
ollama pull bge-m3            # 檢索用的 embedding 模型
python agent.py --task "資工系大三的必修有哪些?"
```

`index/` 已隨 repo 附上,不需要重建。**只有在改動 `docs/` 之後**才要重跑:

```bash
python scripts/build_index.py        # Ollama 版向量索引(BM25 + 向量 RRF 用)
python scripts/build_m3_index.py     # bge-m3 dense+sparse 索引(需要 PyTorch,見下)
```

### 檢索方式

預設使用 **bge-m3 的 dense + sparse 混合**(權重 0.2 : 0.8,取自 bge-m3 論文在長文件
測試集 MLDR 的設定)。Ollama 的 `/api/embed` 只提供 dense 向量,sparse 詞權重要用官方
套件 FlagEmbedding 才拿得到,因此這個模式需要額外安裝 PyTorch 與 FlagEmbedding
(見 `requirements.txt` 的選用區塊)。

沒有這兩個套件、索引不存在、或索引與 `docs/` 不一致時,系統會自動退回
**BM25 + 向量 RRF**(會印出提示),不會給出錯誤答案。設環境變數 `RETRIEVAL=rrf`
可強制使用舊方式,用於對照實驗。

以 benchmark 紀錄中模型實際寫出的查詢重放(`benchmark/compare_retrieval_modes.py`),
含答案的段落進入前 6 段的比率:

| 查詢來源 | BM25 + 向量 RRF | bge-m3 dense+sparse |
|---|---|---|
| gemma4:31b 的查詢(挑權重時看過) | 65.6% | 76.0% |
| qwen2.5:7b、gemma think-on 的查詢(沒看過) | 70.7% | 73.9% |

樣本只有 16 題(段落層級)與 26 題(文件層級),詳細數字與限制見 `benchmark/RESULTS.md`。

### 網頁介面

```bash
pip install flask
python web/app.py                  # http://127.0.0.1:5000
python web/app.py --host 0.0.0.0   # 開放區網或內網穿透存取
```

對話式介面(訊息串 + 底部輸入框),可以接續提問 —— 問完「大三必修有哪些」再問
「那大一呢」會被正確理解。脈絡只帶最近兩則**提問**,不帶答案(帶著上一個答案會讓
模型整段複述,而且答案本身可能是錯的)。

刻意做了三件事,都不是為了好看:

- **每則回答都標出依據哪幾份文件**,點開可以核對原文片段。這是使用者唯一能識破
  「引用了真文件、答案卻是錯的」那種錯誤的方法。
- **警告條釘在標題下方不會捲走**,明講這不是官方系統且會答錯。
- **每則回答各自有回報按鈕**,聊了幾輪之後還能回頭回報前面的答案。

檢索不到任何文件時,該則回答會直接標紅字「請不要採信」,而且不收合。

### 台灣口語與錯字

`web/normalize.py` 在送進模型前整理提問。動機是實測到的問題:「阿大一呢」的
「阿」被模型當成名字的一部分,連問三次都在反問「請問您要問的是阿大一的必修課程嗎?」。
這不是檢索或推理的問題,是**輸入端的在地化問題** —— 輸出端的簡體字已經有 OpenCC 處理,
輸入端的台灣口語一樣需要處理。

處理句首發語詞(阿、欸、齁、那個)、口語詞(蝦米、醬、咧)、注音簡寫(ㄉ、ㄅ、ㄇ)、
以及校務領域的常見錯字(學份、必休、專提)。三條原則:只改幾乎沒有歧義的
(「在/再」這種一律不碰);只在詞界安全的位置改(「阿拉伯數字」「醬油」不會被改壞);
剩下的交給向量檢索,它對錯字的容忍度比 BM25 高很多。

```bash
python web/normalize.py     # 看實際效果
```

### 附上檔案提問

介面可以附上 PDF 或純文字(成績單、課表等),用來問「我這樣還差多少學分」這種
光靠校方規定答不出來的問題。檔案只存在伺服器記憶體、不寫磁碟(多半是個人資料),
上限 5MB、抽取前 8000 字。

**這類回答風險更高。** 實測給它一份成績單問「還差多少學分」,它先說沒看到已修學分、
又拿大一必修學分去算,得出錯誤的差額。純規定查詢答錯還能靠出處核對,個人資料的
計算沒有出處可對,所以介面會對用到檔案的回答另外標示警告。

### 看使用者回報

回報寫進 `web/feedback.jsonl`,**只存在跑網頁的那台機器上**,不上傳、不進版控
(裡面是學生真實提問,屬個人資料)。兩種看法:

```bash
python scripts/show_feedback.py            # 摘要 + 所有被標為有誤的
python scripts/show_feedback.py --all      # 全部
python scripts/show_feedback.py --export questions.txt   # 只匯出提問,供設計題目用
```

或用瀏覽器看,但**必須自己開啟**(預設關閉,沒設 token 時該路徑一律回 404):

```bash
python web/app.py --admin-token 你自己設一組密碼
# 然後開 http://localhost:5000/admin/feedback?token=你自己設一組密碼
```

預設關閉是刻意的 —— 網頁會透過內網穿透開給全系,不能讓任何人打開網址就看到
學生的提問紀錄。

換模型之前**先驗相容性**(不是每個模型都能用,見下方「換模型的硬性條件」):

```bash
python scripts/check_model.py qwen2.5:14b
```

---

## 知識庫

`docs/` 有 110 份文字檔,全部由 `docs_source/` 的 89 份官方 PDF 自動轉出。

**每一份都可追溯來源。** `docs_source/MANIFEST.tsv` 記錄每個 PDF 的原始網址、下載時間、
SHA-256 與檔案大小;每個 `.txt` 開頭也帶著同樣的出處資訊。這是刻意的要求 ——
早期版本是手工摘要,出處只有檔案裡自己打的一行字,結果其中兩份被發現內容有誤
(學士班科目表停在 110 學年度,而且轉檔時整欄「開課年級」被丟掉),而且無從查證。

來源分布:

| 來源 | 份數 | 內容 |
|---|---|---|
| `www.csie.ncnu.edu.tw` | 24 | 學士/碩士/博士班科目表(依入學屆別各一份)、輔系、雙主修、課程地圖、修業規則、系上表單 |
| `assistance.ncnu.edu.tw` | 17 | 請假規則、獎懲、操行、申訴、各項獎助學金 |
| `regist.ncnu.edu.tw` | 16 | 學則、學位考試辦法、轉系、離校程序、請領證件 |
| `housing.ncnu.edu.tw` | 13 | 宿舍床位申請、住宿費收退、寒暑假住宿、宿舍公約 |
| `health.ncnu.edu.tw` | 7 | 健康檢查、緊急傷病處理、校安 |
| `ltrc.ncnu.edu.tw` | 4 | 畢業外語能力門檻、英檢與第二外語獎勵 |
| `admission.ncnu.edu.tw` | 4 | 碩士班優秀學生獎勵、學士班新生入學獎勵 |
| `curriculum.ncnu.edu.tw` | 3 | 學雜費收費標準、抵免作業日程與流程 |
| `b027.ncnu.edu.tw` | 1 | 學務處學生手冊(236 頁,依分篇切成 23 個檔案) |

### 屆別是一等公民

科目表、碩士班優秀學生獎勵辦法、學士班新生入學獎勵辦法都是**依入學學年度分版本發布**的,
規定確實不同 —— 例如學士班共同課程與通識學分,111、112 級是 15/16,113 級起改成 16/15。
因此知識庫保留各屆版本而非只留最新版,檔名與內文都標註適用屆別。

### 尚未尋獲

`學位論文格式與繳交注意事項`、`職涯暨實習優秀學生獎學金實施要點`、
`資工系產學共構學分學程規畫書` —— 在校內各處室網站上都沒找到公開全文。
未經查證的版本不放進知識庫。

---

## 架構

```
providers/
  base.py                # LLMProvider 抽象介面(OpenAI 風格的訊息格式)
  ollama_provider.py     # 本地 Ollama 實作,走原生 /api/chat
tools.py                 # 工具:bge-m3 dense+sparse 檢索(可退回 BM25 + 向量 RRF)、條件不足時的追問工具
index/                   # 向量索引(由 scripts/build_index.py 產生)
agent.py                 # planner-executor 主迴圈 + 自我驗證 + 繁簡後處理
docs/                    # 知識庫文字檔(由腳本產生,不要手改)
docs_source/             # 官方 PDF 原始檔 + MANIFEST.tsv 出處紀錄
scripts/
  build_docs.py          # docs_source/*.pdf -> docs/*.txt,可重跑
  fetch.py               # 下載並登記出處
  sources_*.py           # 各批次的來源清單
  check_model.py         # 換模型前的相容性檢查
benchmark/               # 評估題組與執行器(題目尚待依新知識庫重寫)
```

`docs/` 是產生物。要更新知識庫,是把新 PDF 放進 `docs_source/`(用 `scripts/fetch.py`
登記出處)然後重跑 `python scripts/build_docs.py`,不是直接編輯 `.txt`。

---

## 換模型的硬性條件

**不是任何 Ollama 模型都能直接換上去,而且「更強」不等於「更適合」。**
完整說明見 [TROUBLESHOOTING.md 第一節](TROUBLESHOOTING.md#一換模型更強不等於更適合)。

實測過的反例:`qwen2.5:14b`(9.0GB)比這台機器的顯卡(8.0GB)還大,會 offload 到
CPU;而且在本專案的測試裡,**14B 因工具呼叫格式錯誤而失敗,7B 反而答對**。

四個條件,缺一不可:

1. **必須支援 tool calling。** agent 每一步都靠它查文件。模型若不支援,Ollama 會
   直接忽略 `tools` 參數,agent 完全不會檢索,答案沒有任何文件依據 —— 而且不會報錯。
   用 `scripts/check_model.py` 看 `capabilities` 有沒有 `tools`。
2. **context 上限要 ≥ 16384。** 一次檢索回傳約 4~9k tokens。
3. **要塞得進 VRAM。** 開發機是 RTX 5070 Laptop 8GB;9GB 的 qwen2.5:14b 塞不進去,
   會 offload 到 CPU,慢很多。
4. **中文品質要夠。** 簡體字有 OpenCC 後處理接住,但理解與用詞品質沒有工具能補。

---

## 已知的坑(摘要,完整版見 [TROUBLESHOOTING.md](TROUBLESHOOTING.md))

- **Ollama 的 `num_ctx` 預設 2048**,不管模型宣稱支援多長。檢索回傳的文件會被無聲截掉
  七成以上。而且這個設定**無法透過 OpenAI 相容層傳入**(`extra_body` 無效),只有原生
  `/api/chat` 會生效 —— 這是 `ollama_provider.py` 不用 openai 套件的原因。
- **模型會把工具呼叫寫成純文字**(常伴隨無意義 token,例如「 Closet」),Ollama 不解析,
  agent 誤判為「不需要查文件」。`agent.py` 會把這種外洩的呼叫解析回來執行。
- **完全不查就作答**:另有一道保底檢索,模型沒查任何文件時強制查一次再重答。
- **Windows / Git Bash 會弄壞中文檔名**(觀察到「教育」被寫成「教灶」),所以下載與
  轉檔都走 Python,不用 shell heredoc 傳中文。主控台 cp950 也印不出部分字元,
  腳本一律把 stdout 轉成 UTF-8。

---

## 現況

- [x] Provider 抽象介面 + Ollama 實作(原生 API,可控 `num_ctx`)
- [x] planner-executor 迴圈 + tool calling,含外洩呼叫救回與保底檢索
- [x] 自我驗證步驟(已用 ablation 驗證有效:開啟 13/15、關閉 10/15)
- [x] 知識庫改由官方 PDF 自動轉出,全部可追溯出處
- [x] BM25 切塊檢索(取代原本回傳整份文件的關鍵字比對)
- [x] 向量檢索(bge-m3)+ BM25 混合,以 RRF 融合
- [x] 改用 bge-m3 自己的 dense + sparse 混合檢索(0.2 : 0.8),缺套件時自動退回 RRF
- [x] 條件不足時主動追問(屆別、身分)
- [x] benchmark 依新知識庫重寫;v3.2 擴充為 42 題,其中推論題 15 題
- [ ] 人工評分,取得答案正確率與幻覺率
- [ ] 接 Claude API 做雲端對照組
- [ ] 接 DGX Spark 推論服務
- [ ] 質化訪談

---

## 給部署者的提醒

這個系統**會答錯**。實測同一個問題三次,可能一次正確、一次誤答「文件未提及」、
一次把相鄰條文的內容混進來。上線給學生使用時建議:

- **顯示出處**(`search_documents` 回傳的片段已標註檔名與段號),讓使用者能自行核對
- 明確標示這不是官方系統,以系辦公告為準
- 提供回報管道 —— 真實提問與錯誤回報,正是這個專題最需要的評估資料
- 8GB 顯卡一次只能處理一個請求,並發時需要排隊
