import argparse
import json
import re
import sys

from opencc import OpenCC

# Windows 主控台預設 cp950,印不出簡體字。模型很常吐簡體(這正是要用 OpenCC 的原因),
# 而 log 裡會直接印出模型產生的查詢字串 —— 只要它送出「病假证明」這種查詢,
# 光是印出來就會 UnicodeEncodeError,整個請求當掉。輸出一律轉 UTF-8。
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

from providers.ollama_provider import OllamaProvider
from tools import ASK_MARKER, TOOLS_SCHEMA, TOOL_FUNCTIONS

# 模型(尤其是中國訓練的開源模型)常會吐出簡體字，就算 prompt 明確要求繁體也未必有效，
# 用 OpenCC 做後處理轉換比較穩定。用 s2tw(字形+基本詞彙)而非 s2twp，
# 因為 s2twp 的積極詞彙替換會誤轉一詞多義的字(例如「程序」誤轉成「程式」)。
_s2tw = OpenCC("s2tw")

SYSTEM_PROMPT = (
    "你是學校系所行政助理。使用者(學生/教師/系辦人員)會問跟系所規定相關的多步驟問題"
    "(例如選課、畢業門檻、獎學金申請、論文格式),你可以呼叫 search_documents 工具查詢"
    "系所規定文件,查到資料後再根據文件內容回答,不要憑空編造規定內容。"
    "務必全程使用繁體中文回答,不要出現簡體字。"
    "\n\n"
    # 很多規定依入學學年度或學制而不同,同一個問題對不同的人有不同的正確答案。
    # 沒有這段指示時,模型會把各屆的數字合併成「15 至 16 學分」這種範圍 ——
    # 對任何一個具體的學生來說都是錯的。寧可追問,不要給範圍。
    "重要:很多規定會因為入學學年度或學制而不同。如果缺少判斷所需的條件,"
    "請呼叫 ask_clarification 工具向使用者追問,不要自行猜測、也不要給出「15 至 16 學分」"
    "這種涵蓋多屆的範圍。必須追問的情況包括:問到學分或畢業條件卻沒說入學學年度;"
    "問到抵免或獎勵卻沒說學制;說「轉進來」卻沒說是轉系生還是轉學生。"
    "\n"
    "但如果檢索到的文件對所有屆別都一致,就直接回答,不需要追問。"
)

VERIFY_PROMPT = (
    "你是事實查核員。以下是查到的原始文件內容，以及助理草擬的回答。"
    "請逐項檢查回答中的每一項主張是否有文件依據：\n"
    "- 若某個主張文件中找不到根據，請刪除或改成「文件未提及」，不要保留編造內容。\n"
    "- 若文件確實支持，保留原意即可。\n"
    "- 若草稿中出現簡體字，一併改寫成繁體中文。\n"
    "只要輸出修正後的最終回答文字，全部使用繁體中文，不要加說明或前言。"
)

# 上面的 rewrite 模式要求查核員「輸出修正後的最終回答」,等於每個答案完整生成兩遍。
# 生成是逐 token 進行的,寫兩遍時間就大約兩倍,而多數草稿其實不需要修改。
# verdict 模式讓查核員在全部有依據時只回「通過」,只有要改時才重寫。
# 簡體字不必交給查核員:run_task 回傳前一律會經過 OpenCC 轉換。
# 查核員會不會因此放過該刪的主張,要重新跑 benchmark 評分才知道,所以預設仍是 rewrite。
VERIFY_PROMPT_VERDICT = (
    "你是事實查核員。以下是查到的原始文件內容，以及助理草擬的回答。"
    "請逐項檢查回答中的每一項主張是否有文件依據：\n"
    "- 若每一項主張都有文件依據，只輸出「通過」兩個字，不要輸出任何其他內容。\n"
    "- 若有任何主張在文件中找不到根據，請輸出修正後的完整最終回答：刪除該主張或改成「文件未提及」，"
    "有文件支持的部分保留原意。全部使用繁體中文，不要加說明或前言。"
)
VERIFY_MODE = "rewrite"
_VERDICT_PASS = re.compile(r"^[「『]?通過[」』]?[。！!.]?$")

MAX_STEPS = 5

# run_task 回傳的是字串,呼叫端無從分辨那是答案還是追問 —— 網頁層曾因此把
# 模型的追問當成一般答案顯示,還套上「這個回答沒有查到任何文件」的警告,
# 對使用者是誤導。改回傳型別會動到 CLI 與 benchmark,所以用一個模組層旗標:
# 每次 run_task 開頭清掉,走到追問路徑時設起來,呼叫端讀它即可。
LAST_WAS_CLARIFICATION = False

# 每次呼叫模型各花多少時間。一次請求分兩段:讀完整個輸入(prompt_*)、再逐 token
# 生成(output_*),兩段受限於不同的硬體條件,混在總延遲裡看不出瓶頸在哪。
# stage 是 step0、step1…(agent 迴圈)或 verify(自我驗證)。每次 run_task 開頭清空。
MODEL_CALLS = []

# RQ1 要回答「資訊不足時模型選哪一條路」,所以必須知道它實際呼叫了哪些工具。
# 原本只記 MODEL_CALLS(每次向模型送出的請求),工具呼叫只印在畫面上、沒有留下來,
# 因此「模型未主動使用 lookup_student_record」目前只有兩個個案觀察,無法統計。
# 這裡與 MODEL_CALLS 同樣在 run_task 開頭清空,一題一份。
TOOL_CALLS = []


def _generate(provider, messages, stage, tools=None):
    result = provider.generate(messages, tools=tools)
    MODEL_CALLS.append({
        "stage": stage,
        **{key: result.get(key) for key in
           ("prompt_tokens", "prompt_sec", "output_tokens", "output_sec", "total_sec")},
    })
    return result

# 模型有時不走 OpenAI 相容 API 的 tool_calls 欄位,而是把呼叫請求當成一般文字吐在
# content 裡(常伴隨無意義的 token,例如「 Closet」「portun」)。Ollama 的相容層不會
# 幫忙解析,結果 result["tool_calls"] 是空的,這一輪就被誤判成「模型不需要查文件」,
# 直接拿模型記憶作答 —— 而且因為 retrieved_context 是空的,自我驗證也一併被跳過。
# 31 題 x 3 次的基線測試裡,93 次執行有 35 次(38%)是這樣壞掉的,全程不報錯。
_LEAKED_CALL_RE = re.compile(r'\{\s*"name"\s*:\s*"(?P<name>[\w.\-]+)"')


def _recover_leaked_tool_calls(content: str) -> list[dict]:
    """把寫進一般文字裡的工具呼叫解析回來,格式與 provider 回傳的 tool_calls 相同。

    模型其實判斷對了(知道該查文件、也想好了查詢字串),只是寫錯欄位,沒必要浪費。
    """
    if not content:
        return []

    decoder = json.JSONDecoder()
    recovered = []
    for match in _LEAKED_CALL_RE.finditer(content):
        try:
            payload, _ = decoder.raw_decode(content, match.start())
        except ValueError:
            # 模型可能把括號寫壞或被截斷(觀察到「..."query": "退學 學分"}大大小」),
            # 這種情況退而求其次,只把 query 字串撈出來。
            query = re.search(r'"query"\s*:\s*"(.*?)"', content[match.start():])
            if not query:
                continue
            payload = {"name": match.group("name"), "arguments": {"query": query.group(1)}}

        arguments = payload.get("arguments")
        if isinstance(arguments, str):  # 有時 arguments 自己又被包成 JSON 字串
            try:
                arguments = json.loads(arguments)
            except ValueError:
                continue
        if not isinstance(arguments, dict):
            continue

        recovered.append({
            "id": f"recovered_{len(recovered)}",
            "name": payload.get("name") or match.group("name"),
            "arguments": arguments,
        })
    return recovered


def verify_answer(draft: str, retrieved_context: list[str], provider) -> str:
    if not retrieved_context:
        return draft

    prompt = VERIFY_PROMPT_VERDICT if VERIFY_MODE == "verdict" else VERIFY_PROMPT
    messages = [
        {"role": "system", "content": prompt},
        {"role": "user", "content": f"【原始文件內容】\n{chr(10).join(retrieved_context)}\n\n【草擬回答】\n{draft}"},
    ]
    result = _generate(provider, messages, "verify")
    if VERIFY_MODE != "verdict":
        return result["content"] or draft

    content = (result["content"] or "").strip()
    if not content:
        return draft
    # 只看第一行:模型偶爾會在「通過」後面補一句理由,那句理由不該變成給使用者的答案
    if _VERDICT_PASS.match(content.splitlines()[0].strip()):
        print("[verify] 查核通過,沿用草稿")
        return draft
    print("[verify] 查核後改寫")
    return content


# 只有「答案真的會因為條件不同而不同」的題目才追問,否則每次都反問很煩人。
# 這裡的兩條規則都對應到實測過的錯誤:
#
# 1) 共同課程/通識學分:111、112 級是 15/16,113 級起是 16/15。實測問「畢業要修
#    幾學分」時模型檢索到五屆的表,回答「共同課程 15 至 16 學分」—— 對任何一個
#    具體的學生都是錯的。(總學分 128 與系必修 49 各屆相同,所以不觸發追問。)
#
# 2) 抵免:轉系生與轉學生適用《學生抵免學分辦法》第三條的不同款,轉學生不受
#    轉系生的上限限制。實測模型會把轉系生的規定套到轉學生身上。
#
# 模型自己也有 ask_clarification 工具可用,但 7B 判斷「我資訊夠不夠」很不可靠,
# 實測兩題都沒觸發,所以再加一層確定性的檢查。
# 年份數字必須跟著出現。原本單獨一個「入學」也算數,結果「學士班新生入學有什麼獎勵?」
# 被當成已經講了屆別 —— 這句話裡根本沒有年份。
_COHORT_HINT = re.compile(r"1\d{2}\s*(級|學年|入學)")
_CLARIFY_RULES = [
    (re.compile(r"(共同課程|通識).{0,10}(學分|幾學分)|學分.{0,10}(共同課程|通識)"),
     _COHORT_HINT,
     "共同課程與通識的學分數在 113 學年度調整過(111、112 級是共同 15、通識 16;"
     "113 級起是共同 16、通識 15)。請問你是哪一學年度入學的?"),
    (re.compile(r"抵免"),
     re.compile(r"轉系|轉學|重考|在職|碩士|博士|研究所"),
     "抵免規定會因為身分而不同,轉系生與轉學生適用的條款不一樣。"
     "請問你是轉系生、轉學生,還是其他情況(例如重考入學、碩博班)?"),
]


def needs_clarification(task: str) -> str | None:
    """條件不足時回傳要追問的問題,否則回傳 None。"""
    for topic, disambiguator, question in _CLARIFY_RULES:
        if topic.search(task) and not disambiguator.search(task):
            return question
    return None


# 上面擋的是「該追問卻沒追問」,下面擋的是反過來的「不該追問卻追問」。
#
# 7B 判斷「我資訊夠不夠」兩個方向都不準。benchmark v3 裡 B01、F04 兩題三次執行
# 全部以追問收尾、從未給出答案:
#
#   F04「我是轉學生,大二轉進資工系,最多可以抵免多少學分?」
#       -> 模型問「請問您是轉系生還是轉學生呢?」。題目第一句就寫了。
#   B01「我是轉系生,轉入資工系三年級,最多可以抵免多少學分?畢業總共要修滿多少?」
#       -> 模型問「請問您是哪一學年度入學的呢?」。題目確實沒說,但抵免上限與
#          畢業總學分各屆相同(128 學分、系必修 49),屆別不影響答案。
#
# 追問本身是對的設計 —— 給「15 至 16 學分」這種涵蓋多屆的範圍更糟。問題在於
# 模型是照 SYSTEM_PROMPT 和工具描述裡的關鍵字在觸發,沒有真的檢查「這個條件
# 題目給了沒有」以及「這個條件會不會改變答案」。所以在追問送回使用者之前,
# 用確定性的規則把這兩種多餘的追問駁回,讓迴圈繼續去查文件。

# 會因入學屆別而不同的主題 = docs/ 裡依屆別分檔或分版本的規定。原本只列共同課程與
# 通識,其餘一律駁回屆別追問,還回饋模型「只有共同課程與通識會因屆別不同」——
# 這句話不成立:碩士班優秀學生獎勵辦法分 112 含以前 / 113 起,學士班新生入學獎勵
# 辦法分 114 含以前 / 115 起,科目表、課程地圖、輔系、雙主修也都按屆別分檔
# (總學分相同,但必修哪些課不一定相同)。問到這些主題時,屆別是必要條件。
_COHORT_SENSITIVE = re.compile(r"共同課程|通識|必修|選修|科目表|課程地圖|輔系|雙主修|獎勵|獎學金|優秀學生")
# 模型問的是哪一類條件
_ASKS_COHORT = re.compile(r"學年度|入學年|哪一屆|哪一級|入學時間")
_ASKS_TRANSFER_KIND = re.compile(r"轉系.{0,6}轉學|轉學.{0,6}轉系")
_ASKS_PROGRAM = re.compile(r"學士.{0,8}碩士|碩士.{0,8}博士|哪一個?學制|大學部.{0,8}研究所")
# 抵免上限是依「轉入年級」訂的(學則:轉入二年級以一年級應修學分總數為原則,
# 轉入三年級以一、二年級為原則),跟原本就讀哪個系無關。模型問過這個。
_ASKS_ORIGIN_DEPT = re.compile(r"哪一個?(科)?系|原(本的)?(科)?系|原就讀|從哪個系")
_ASKS_CREDIT_CAP = re.compile(r"抵免")
_HAS_ENTRY_YEAR = re.compile(r"大[一二三四]|[一二三四1234]\s*年級")
# 題目裡已經給了對應條件的證據
_HAS_TRANSFER_KIND = re.compile(r"轉系|轉學|重考")
_HAS_PROGRAM = re.compile(r"學士|大學部|大[一二三四]|碩士|博士|研究所|在職專班")

# 在職專班要跟一般學制分開看,不能併進 _ASKS_PROGRAM。
# _HAS_PROGRAM 只要看到「碩士」就算講過學制,但使用者說「我是碩士生」時,
# 模型問「在職專班還是一般碩士班」是**該問的** —— 併進去會把該問的也擋掉。
# 這條只在「問在職 vs 一般」且「使用者已經講明是哪一種」時才駁回。
_ASKS_INSERVICE = re.compile(r"在職專班.{0,12}(一般|日間)|(一般|日間).{0,12}在職專班")
_HAS_INSERVICE = re.compile(r"在職專班|日間部|一般生")


def redundant_clarification(question: str, task: str) -> str | None:
    """模型想追問但其實不必問時,回傳駁回的理由;該問則回傳 None。

    理由字串會回饋給模型當作工具結果,所以要寫成模型看得懂的一句話。
    """
    if _ASKS_TRANSFER_KIND.search(question) and _HAS_TRANSFER_KIND.search(task):
        return f"使用者已經在問題中說明了身分別({_HAS_TRANSFER_KIND.search(task).group()}生)。"
    if _ASKS_INSERVICE.search(question) and _HAS_INSERVICE.search(task):
        return f"使用者已經在問題中說明了學制({_HAS_INSERVICE.search(task).group()})。"
    if _ASKS_PROGRAM.search(question) and _HAS_PROGRAM.search(task):
        return f"使用者已經在問題中說明了學制({_HAS_PROGRAM.search(task).group()})。"
    if (_ASKS_ORIGIN_DEPT.search(question) and _ASKS_CREDIT_CAP.search(task)
            and _HAS_ENTRY_YEAR.search(task)):
        return ("抵免學分的上限是依轉入年級決定的,與原本就讀的科系無關,"
                f"而使用者已經說明了轉入年級({_HAS_ENTRY_YEAR.search(task).group()})。")
    if _ASKS_COHORT.search(question):
        if _COHORT_HINT.search(task):
            return "使用者已經在問題中說明了入學學年度。"
        if not _COHORT_SENSITIVE.search(task):
            # 這段文字會被模型當成事實讀進去,所以只陳述能確定的事、不下全稱斷言,
            # 並留一條退路:查到的文件若本身依屆別分列,就分別說明,不要只挑一版。
            return ("這一題的主題不屬於依入學學年度分版本的規定(科目表、課程地圖、"
                    "共同與通識學分、獎勵辦法),先不必追問屆別,請直接查詢。若查到的"
                    "文件本身依入學學年度分列不同標準,請在回答中分別說明,不要只挑一個版本。")
    return None


def run_task(task: str, provider) -> str:
    global LAST_WAS_CLARIFICATION
    LAST_WAS_CLARIFICATION = False
    MODEL_CALLS.clear()
    TOOL_CALLS.clear()

    question = needs_clarification(task)
    if question:
        print("[step -] 問題缺少關鍵條件,先向使用者追問")
        LAST_WAS_CLARIFICATION = True
        return question

    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": task},
    ]
    retrieved_context = []

    for step in range(MAX_STEPS):
        result = _generate(provider, messages, f"step{step}", tools=TOOLS_SCHEMA)
        tool_calls = result["tool_calls"]
        content = result["content"] or ""

        if not tool_calls:
            tool_calls = _recover_leaked_tool_calls(content)
            if tool_calls:
                print(f"[step {step}] 從文字中救回 {len(tool_calls)} 個外洩的工具呼叫")
                # 殘骸(亂碼 token + JSON 字串)不要留在對話紀錄裡污染後續生成
                content = ""

        if not tool_calls:
            # 模型既沒查文件、也沒產生任何內容。回傳空字串會讓使用者誤以為
            # 「系統查不到就是沒這條規定」,比明講失敗更危險。
            #
            # 但這裡原本是直接回傳失敗訊息,連底下的保底檢索都不做 —— 那是錯的。
            # 空白回應比「憑記憶作答」更該保底:沒有任何內容需要保留,重試的
            # 成本只有一次檢索。benchmark v3 剩下的靜默失敗(C01、D05、B01)
            # 全部走這條路,佔全部執行的 3%,而且它們並不是查不到資料。
            # 所以只有在「已經餵過文件、仍然給不出東西」時才放棄。
            if not content.strip():
                print(f"[step {step}] 模型回傳空白內容且未呼叫工具")
                if retrieved_context:
                    return ("模型未產生有效回答。已經查到相關文件但無法整理成答案,"
                            "請重新提問,或把問題描述得更具體。")

            # 保底檢索:模型有時直接憑記憶作答,一次工具都不呼叫,而且答得像模像樣
            # (實測它會編出《學生手冊》裡不存在的章節編號)。這種答案沒有任何文件
            # 依據,而且因為 retrieved_context 是空的,自我驗證也會被跳過 ——
            # 兩道防線同時失效。所以在真的要回答之前,至少強制查一次。
            #
            # 這是保底而不是每輪強制:模型自己決定查什麼仍然是主要路徑,只有它
            # 完全沒查時才介入,agent 的規劃行為得以保留。
            if not retrieved_context:
                print(f"[step {step}] 未經查詢即作答,強制檢索一次後重新回答")
                fallback = TOOL_FUNCTIONS["search_documents"](query=task)
                retrieved_context.append(fallback)
                messages.append({
                    "role": "user",
                    "content": f"以下是系統查到的相關文件:\n\n{fallback}\n\n"
                               f"請根據上述文件重新回答原本的問題。文件沒有提到的內容,"
                               f"請明確說「文件未提及」,不要自行補充。",
                })
                continue
            print(f"[step {step}] 草擬回答完成，進入自我驗證")
            verified = verify_answer(content, retrieved_context, provider)
            return _s2tw.convert(verified)

        messages.append({
            "role": "assistant",
            "content": content,
            "tool_calls": [
                {
                    "id": call["id"],
                    "type": "function",
                    "function": {"name": call["name"], "arguments": json.dumps(call["arguments"], ensure_ascii=False)},
                }
                for call in tool_calls
            ],
        })

        for call in tool_calls:
            print(f"[step {step}] 呼叫工具 {call['name']}({call['arguments']})")
            TOOL_CALLS.append({"step": step, "name": call["name"], "arguments": call["arguments"]})
            fn = TOOL_FUNCTIONS.get(call["name"])
            try:
                if fn is None:
                    raise ValueError(f"未知工具: {call['name']}")
                tool_result = fn(**call["arguments"])
            except TypeError as e:
                print(f"[step {step}] 工具參數格式錯誤: {e}")
                tool_result = f"工具呼叫失敗,參數格式不正確({e})。請改用正確格式重新呼叫 search_documents(query=...)。"
            else:
                # 模型判斷條件不足、要向使用者追問。直接把問題交還給使用者,
                # 不要繼續跑迴圈 —— 缺的資訊只有使用者能補。
                if isinstance(tool_result, str) and tool_result.startswith(ASK_MARKER):
                    question = tool_result[len(ASK_MARKER):].strip()
                    redundant = redundant_clarification(question, task)
                    if redundant is None:
                        print(f"[step {step}] 條件不足,向使用者追問")
                        LAST_WAS_CLARIFICATION = True
                        return _s2tw.convert(question)
                    # 多餘的追問。不要交還給使用者,改把理由回饋給模型,讓它繼續查。
                    # 這裡不進 retrieved_context —— 它不是文件內容,放進去會讓
                    # 自我驗證步驟拿它當作依據。
                    print(f"[step {step}] 駁回多餘的追問:{redundant}")
                    tool_result = (
                        f"不需要追問。{redundant}"
                        "請直接呼叫 search_documents 查詢相關規定並回答,"
                        "不要再呼叫 ask_clarification。"
                    )
                else:
                    retrieved_context.append(tool_result)
            messages.append({
                "role": "tool",
                "tool_call_id": call["id"],
                "content": tool_result,
            })

    # 步數用盡不代表沒有資料可用。實測「我是轉系生,轉入資工系三年級,最多可以抵免
    # 多少學分?」時,模型連查 9 次都在找一個知識庫裡根本不存在的數字 —— 科目表只
    # 列各年級的必修學分,沒有列「應修學分總數」—— 然後撞到上限,使用者拿到的是
    # 一句「任務未完成」,而手上明明有 9 次檢索的結果。
    #
    # 而且那題的標準答案本來就不需要那個數字:講出「以不超過該系一、二年級科目表
    # 規定應修學分總數為原則」這條原則、加上畢業 128 學分,就已經答對了。
    #
    # 這跟「完全沒查就作答」是同一類問題,處理方式也一樣是保底:那邊強制檢索一次
    # 再答,這邊強制用已經查到的資料作答。不給工具,避免它又跑去查。
    if retrieved_context:
        print(f"[step {MAX_STEPS}] 步數用盡,改用已查到的文件強制作答")
        messages.append({
            "role": "user",
            "content": "已達查詢次數上限,不要再呼叫任何工具。請根據前面已經查到的文件"
                       "回答原本的問題:先寫出文件明確記載的部分(原則、門檻、金額、"
                       "學分數),文件沒有記載的數字就明講文件未列出,不要再嘗試查詢。",
        })
        result = _generate(provider, messages, "forced-final", tools=None)
        content = (result["content"] or "").strip()
        if content:
            verified = verify_answer(content, retrieved_context, provider)
            return _s2tw.convert(verified)
    return "已達最大步驟數,任務未完成。"


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", default="qwen2.5:7b")
    # 命令列原本沒有這個選項,只有 web/app.py 有,結果同一個模型從兩個入口跑會得到
    # 不同行為:網頁是 --think off,命令列則沿用模型預設。gemma4:12b 與 qwen3.8 這類
    # 模型的思考預設是開的,單題實測跑到 6 分鐘以上,量出來的延遲不能拿來跟網頁比。
    parser.add_argument("--think", choices=["default", "on", "off"], default="default")
    parser.add_argument(
        "--task",
        default="我是轉系生,轉入資工系三年級,最多可以抵免多少學分?畢業總共需要修滿多少學分?",
    )
    args = parser.parse_args()

    think = {"default": None, "on": True, "off": False}[args.think]
    provider = OllamaProvider(model=args.model, think=think)
    answer = run_task(args.task, provider)
    print("\n=== 最終回答 ===")
    print(answer)
