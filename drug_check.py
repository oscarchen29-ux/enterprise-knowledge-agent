# -*- coding: utf-8 -*-
"""回答交給使用者之前的最後一關:拿回答和這一輪讀到的仿單原文,一句一句比對。

為什麼要這一關
    drug_agent.run_turn 前面的檢查,看的都是「有沒有讀到對的仿單、對的段落」。
    段落讀對了、意思卻講反(仿單「請勿突然停藥」,回答「可以自己慢慢減量」),那些檢查都會放行:
    意思反了,用字串比對看不出來。所以這裡再呼叫一次模型,只做一件事:校對。

    給校對的只有三樣東西:使用者問了什麼、讀到的仿單原文、編了號的回答句子。
    不給整段對話 —— 不然它會順著剛才寫回答時的想法,替回答找理由。

    這不是新方法:把回答拆成一句一句、逐句拿檢索到的原文核對,是 FActScore(Min et al., EMNLP 2023)、
    RARR(Gao et al., ACL 2023)、MiniCheck(Tang et al., EMNLP 2024)這類「回答有沒有根據」檢查的做法。
    這裡用同一個模型當校對,沒有另外訓練。

校對的判斷也可能錯,所以程式再核對:
    - 說「意思相反」時,要照抄仿單裡對應的那一句;抄的那句在讀到的原文裡找不到,這一條不算數
      (可能是它自己編的,不能拿來擋回答,更不能拿去給病人看)。
    - 句子編號要真的存在。
    - 校對沒有回、回的不是 JSON:這一關當作沒檢查(放行,並記下來)。前面的檢查都已經過了,
      不因為校對本身出錯就把對的回答換掉。

只有「意思相反」會擋下回答;「說得太肯定」「原文沒寫」先記下來,量多常發生、誤判多少,再決定要不要擋。
"""

import bisect
import json
import re
import time
import unicodedata

import drug_tools

# 校對的判斷:英文代號,程式比對用;中文說明在 CHECK_SYSTEM 裡
VERDICTS = ("supported", "contradicted", "overstated", "not_in_text", "skip")

CHECK_SYSTEM = (
    "你是藥品說明書(仿單)的校對員。你會拿到:使用者的問題、從仿單讀到的原文、一段準備交給使用者的回答"
    "(已經拆成編了號的句子)。你的工作是找出回答裡和仿單原文「意思不一樣」的句子。\n"
    "\n"
    "只根據下面給的仿單原文判斷,不要用你自己的醫藥知識判斷對錯。逐句看,每一句給一個判斷:\n"
    "- supported:原文有寫這件事,意思一樣。換句話說、講得比較白話、只講了原文的一部分,都算 supported。\n"
    "- contradicted:原文寫的意思和這句不一樣。例如:\n"
    "  原文「請勿突然停藥」,回答「可以自己慢慢減量停藥」;\n"
    "  原文「每日一次」,回答「每天兩次」;原文「增加血中濃度」,回答「會降低」;\n"
    "  原文要小心、避免、禁用,回答卻說可以、沒關係、不用擔心;\n"
    "  把原文寫給別的對象或情況的內容(例如預防用的劑量、成人的劑量)套到使用者問的情況;\n"
    "  回答說說明書「沒有提到」某件事,原文卻寫了那件事。\n"
    "- overstated:原文只寫了事實或可能性,回答講成一定、絕對、完全不行"
    "(例如原文「可能引起嗜睡」,回答「一定會想睡」)。\n"
    "- not_in_text:這句在講藥品的內容,但下面的原文找不到這件事。\n"
    "- skip:不是在講藥品的內容(打招呼、請使用者詢問醫師或藥師、說明資料來源、問使用者剛才的說明有沒有聽懂、"
    "要不要再說明一次)。問句或提議裡帶了藥品內容(劑量、可不可以、會不會怎樣),照那個內容判斷,不算 skip。\n"
    "\n"
    "只輸出 JSON,格式:\n"
    '{"results": [{"n": 1, "verdict": "supported"}, '
    '{"n": 2, "verdict": "contradicted", "quote": "仿單裡對應的那一句,一字不改照抄", "why": "一句話說明哪裡不一樣"}]}\n'
    "每一句都要有一項。contradicted 和 overstated 一定要填 quote 和 why;其他判斷不用填。"
)

# 給校對的仿單原文最多幾個字。read_insert 一次最多回幾千字,一輪可能讀好幾次(問兩個藥時各讀兩節);
# 太長會超過模型的 num_ctx,被 Ollama 無聲截斷。超過時每一段讀到的原文分到差不多的字數(見 fit_passages)。
MAX_PASSAGE_CHARS = 10000
CUT_NOTE = "(這一段太長,後面省略)"

# 回答拆句:換行、句號、驚嘆號、問號、分號。條列的「- 」「1. 」和粗體的 ** 拿掉,只留句子本身。
# 「1.」後面緊接數字的是小數(「**2.5 毫克**」),不是條列編號:拿掉會把 2.5 變成 5。
_SPLIT = re.compile(r"(?<=[。!！?？;；])|\n")
# 「(1)」「（2）」和 markdown 標題「### 2. 」也拿掉:留著的話編號會被當成數字(見 QUANTITY)
# 「①」「1）」「１．」「1️⃣」也是編號(NFKC 會把 ① 變成 1)
_BULLET = re.compile(r"^\s*(?:#+\s*)?(?:[-*•・]|[(（]\d+[)）]|[①-⑳]|\d️?⃣|\d+[.、)）．:：](?!\d))?\s*")


def split_sentences(answer: str) -> list[str]:
    sentences = []
    for piece in _SPLIT.split(answer or ""):
        text = _BULLET.sub("", piece.replace("**", "")).strip()
        if re.search(r"[\w\u4e00-\u9fff]", text):
            sentences.append(text)
    return sentences


def fit_passages(passages: list[str], limit: int = MAX_PASSAGE_CHARS) -> tuple[str, bool]:
    """讀到的每一段原文 -> 給校對看的文字。總長超過 limit 時,每一段分到差不多的字數(短的整段留著,
    剩下的額度給長的),截掉的地方寫明「後面省略」。只留最前面 limit 個字的話,問兩個藥時
    後面讀的那個藥、針對問題搜到的段落會整段不見,校對就看不到。回傳(文字, 有沒有截)。"""
    passages = [p for p in passages if (p or "").strip()]
    if sum(len(p) for p in passages) <= limit:
        return "\n".join(passages), False
    alloc = [0] * len(passages)
    remaining = limit
    order = sorted(range(len(passages)), key=lambda i: len(passages[i]))
    for k, i in enumerate(order):
        alloc[i] = min(len(passages[i]), remaining // (len(passages) - k))
        remaining -= alloc[i]
    parts = []
    for i, text in enumerate(passages):
        if alloc[i] >= len(text):
            parts.append(text)
            continue
        cut = text[:alloc[i]]
        if "\n" in cut:
            cut = cut[:cut.rindex("\n")]   # 截在行尾,不要把一行(表格的一列)切一半
        parts.append(cut + "\n" + CUT_NOTE)
    return "\n".join(parts), True


def build_messages(question: str, passages: str, sentences: list[str]) -> list[dict]:
    numbered = "\n".join(f"[{i}] {s}" for i, s in enumerate(sentences, 1))
    user = (f"使用者的問題:\n{question}\n\n"
            f"仿單原文:\n{passages}\n\n"
            f"準備交給使用者的回答(共 {len(sentences)} 句):\n{numbered}")
    return [{"role": "system", "content": CHECK_SYSTEM}, {"role": "user", "content": user}]


def _texts(value) -> list[str]:
    # 校對有時把 quote 寫成一串(["…", "…"]):每一句分開找;不是字串的一律不要(不能把 ['…'] 原樣給人看)。
    # 一個字串裡的換行不在這裡拆:換行當成「…」,在 locate 裡依序、隔得不遠才算(各自亂找會東拼西湊)
    if isinstance(value, list):
        values = [v for v in value if isinstance(v, str)]
    else:
        values = [value] if isinstance(value, str) else []
    return [v.strip() for v in values if v.strip()]


def _text(value) -> str:
    return "…".join(_texts(value))


def parse(content: str) -> list[dict] | None:
    """校對的回覆 -> [{n, verdict, quote, why}]。不是 JSON、沒有 results:回傳 None。
    模型常把 JSON 包在 ```json ... ``` 裡,或在前後多寫一兩句話:取第一個 { 到最後一個 }。"""
    text = content or ""
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        data = json.loads(text[start:end + 1])
    except ValueError:
        return None
    items = data.get("results") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return None
    out = []
    for item in items:
        if not isinstance(item, dict):
            continue
        try:
            n = int(item.get("n"))
        except (TypeError, ValueError):
            continue
        verdict = str(item.get("verdict") or "").strip().lower()
        if verdict not in VERDICTS:
            continue
        out.append({"n": n, "verdict": verdict, "quote": _text(item.get("quote")), "quotes": _texts(item.get("quote")),
                    "why": _text(item.get("why"))})
    return out


# 比對時不看的字:空白、引號、括號、常見標點(校對照抄時常把「，」寫成「,」、漏掉頓號、表格的 |)
_IGNORED = set("「」『』\"'“”‘’,，、。;；:：!！?？()（）[]【】〔〕*|")
# 夾在兩個數字中間時要留著:1.5 和 15、2-3 和 23 是不同的劑量。範圍的寫法很多(仿單裡 2〜3、2−3、2‑3 都有),
# 一律當成「-」(還有數學的「∼」:314 份仿單用它寫「每日3∼4次」);½ 經過 NFKC 變成 1⁄2,⁄ 當成「/」。
_RANGE = set("-~–—〜−‐‑―∼⁓")
_IN_NUMBER = set("./⁄") | _RANGE
# 「原文沒寫」的句子裡有數字:擋。實測(drug_check_eval,2026-12-07)124 次比對正確的回答和換句話說的版本,
# 校對一次都沒判過「原文沒寫」;唯一一次是把圖片裡才有的劑量編成「說明書寫明一次 2 顆」。
# 只擋有數字的:之後要「見人說人話」(用病人聽過的東西比喻),那些話本來就不在仿單裡,不能一律擋。
# 句子先 NFKC(「½」「２」)。中文數字後面可以隔一個「個」(兩個小時、一個禮拜)。
# 「三餐飯後」也是次數(一天三次),審查實測原文沒寫、回答卻寫「三餐飯後吃」沒被擋
_UNITS = ("顆|錠|粒|包|次|毫克|公克|公絲|微克|毫升|西西|cc|單位|劑|支|瓶|貼|片|滴|口|格|茶匙|湯匙|小匙|大匙|匙|杯"
          "|天|日|週|周|星期|禮拜|小時|鐘頭|分鐘|秒|歲|月|年|倍|公斤|餐")
QUANTITY = re.compile(r"\d|[〇零一二兩三四五六七八九十百千萬半幾]+\s*個?\s*(?:" + _UNITS + r")|每餐|加倍|雙倍|減半|一半")


def has_quantity(sentence: str) -> bool:
    return bool(QUANTITY.search(unicodedata.normalize("NFKC", sentence or "")))


# 藥名後面緊接的劑型、含量(「除癲達300毫克」「除癲達膜衣錠 300 mg」)是在說哪一個藥,不是劑量
_PRODUCT_TAIL = (r"\s*(?:(?:加強|長效|持續性藥效|緩釋|膜衣|糖衣|口服|軟)?(?:錠劑?|膠囊劑?|懸浮液|液|糖漿|顆粒))?"
                 r"\s*\d+(?:\.\d+)?(?:\s*/\s*\d+(?:\.\d+)?)*\s*(?:mg|毫克|公絲|mcg|μg|微克|g|公克|ml|毫升|%)")


_STRENGTH_UNIT = r"mg|毫克|公絲|mcg|μg|微克|g|公克|ml|毫升|%"
_STRENGTH = re.compile(r"\d+(?:\.\d+)?\s*(?:" + _STRENGTH_UNIT + r")?(?:\s*/\s*\d+(?:\.\d+)?\s*(?:" + _STRENGTH_UNIT + r")?)*",
                       re.I)
_UNIT_NAME = {"mg": "mg", "毫克": "mg", "公絲": "mg", "mcg": "mcg", "μg": "mcg", "微克": "mcg", "g": "g", "公克": "g",
              "ml": "ml", "毫升": "ml", "%": "%"}
# 句子裡有講到怎麼吃、吃多少(「每天最多只能吃除癲達300毫克就好」「每天早上起床後,吃除癲達300毫克」):
# 藥名後面的含量可能是在說吃多少,不是在說哪一個藥,不拿掉(第七輪審查)
_DOSE_TALK = re.compile(r"每次|每天|每日|一天|一日|(?<!說明|再說|再講)一次|每餐|三餐|早上|中午|晚上|睡前|飯前|飯後|空腹|起床"
                        r"|最多|最少|至少|只能|只可以?|只要|只需|頂多|超過|上限|就好|就可以|就夠|即可|以內|以下|以上|為限|左右")
# 仿單的第幾節(「這是說明書第5節寫的」)
_SECTION_REF = re.compile(r"第\d+(?:\.\d+)*[節章項]|(?<![\d.])\d+(?:\.\d+)+節")
_ROWS = None


def _strength_key(text: str) -> str:
    """「300 毫克」「300mg」-> 300mg;「5毫克/160毫克」「5/160 mg」-> 5/160mg;「6%」-> 6%。"""
    units = re.findall(_STRENGTH_UNIT, text, flags=re.I)
    return "/".join(re.findall(r"\d+(?:\.\d+)?", text)) + (_UNIT_NAME.get(units[-1].lower(), "") if units else "")


def _licence_row(licence: str) -> dict:
    global _ROWS
    if _ROWS is None:
        _ROWS = {row["許可證字號"]: row for row in drug_tools._load()[0]}
    return _ROWS.get(licence) or {}


def _licence_strengths(licence: str) -> set:
    """許可證品名(中文、英文)裡寫的含量,寫法統一(_strength_key)。"""
    row = _licence_row(licence)
    return {_strength_key(m.group(0)) for name in (row.get("中文品名"), row.get("英文品名"))
            for m in _STRENGTH.finditer(unicodedata.normalize("NFKC", name or ""))
            if re.search(_STRENGTH_UNIT, m.group(0), flags=re.I)}


def _skip_has_quantity(sentence: str, products=()) -> bool:
    """校對說「不是在講藥」(skip)的句子裡有沒有數字(skip_numbers 用)。這一輪讀的那張許可證(products)的完整品名、
    藥名後面接的它自己的含量,不算:「服用除癲達300毫克期間如有任何疑問,請詢問醫師或藥師。」「我重新查了除癲達300毫克的說明書。」
    「如果對普拿疼肌立12小時鎮痛乳膠還有疑問,請詢問藥師。」是請使用者問醫師、說明資料來源,以前被當成原文沒寫的數字擋下
    (2026-12-11 第六輪審查);仿單的第幾節(「這是說明書第5節寫的」)也不算(第七輪審查)。
    別的含量(讀的是 300 毫克,句子寫「除癲達600毫克」)、同樣的數字別的單位(「除癲達300毫升」、讀的是 6% 的藥水,
    句子寫「6毫升」)、句子在講怎麼吃(「每天最多只能吃除癲達300毫克就好」)照樣算數字(第七輪審查:以前只用 lookup 比,
    lookup 只看數字不看單位)。"""
    text = drug_tools._norm(sentence)
    products = set(products or ())
    if products and not _DOSE_TALK.search(text):
        # 完整的品名(「普拿疼肌立12小時鎮痛乳膠」「金舒胃得腸溶膜衣錠20毫克」):品名裡的數字不是劑量
        names = {name for licence in products for name in (drug_tools._without_maker(_licence_row(licence).get("中文品名")),
                                                            drug_tools._clean(_licence_row(licence).get("中文品名"))) if name}
        for name in sorted(names, key=len, reverse=True):
            text = text.replace(name, "藥品")
        # 藥名後面接劑型、含量(「除癲達300毫克」):含量(數字和單位)要是那張許可證自己的
        for name in sorted(drug_tools.mentioned(text), key=len, reverse=True):
            def label(match, name=name):
                info = drug_tools.lookup(match.group(0))
                strength = _strength_key(_STRENGTH.search(match.group(0)[len(name):]).group(0))
                own = [licence for licence in set(info["licences"]) & products if strength in _licence_strengths(licence)]
                return "藥品" if info["kind"] == "read" and own else match.group(0)
            text = re.sub(re.escape(name) + _PRODUCT_TAIL, label, text, flags=re.I)
    return has_quantity(_SECTION_REF.sub("某節", text))


MIN_PIECE = 4      # 照抄的原文(用「…」分開的每一段)至少要有一段這麼多字
MAX_GAP = 200      # 用「…」省略的中間,最多隔幾個字(超過就不是同一段話,是東拼西湊)
LONE_PIECE = 8     # 順序倒過來或隔很遠的幾句:每句都要這麼長,才各自找(小標題、半個格子不行)
# 找到的原文擴大到一句話的結尾。分號不算結尾:「以後可再增加劑量；但每天最高劑量不得超過80mg」,
# 分號後面常是限制和例外,截在分號會變成「可以一直加」
_SENTENCE_END = "。!！?？"
_CLOSERS = "」』)）”’\"'"
# 校對省略中間、或把幾句接在一起時的分隔:「…」、換行、句號分號(拿掉條列編號直接把兩項接起來)
_PIECE_SPLIT = re.compile(r"…+|\.{3,}|⋯+|\n|[。；;!！?？]")
# 工具自己加的字,不是仿單原文:搜尋結果每一處前面的「〔位置:…〕」那一行、引言前面的「〔上一句〕」。
# 比對不看它們,找到的原文也不能跨過它們(兩處搜尋結果、兩節的字不能接成一句)。
# 「〔上一句〕」後面的「…」不算記號:工具只在引言真的截短時才加(見 drug_tools._passages),它是截短的記號
# 「〔另一段〕」是這裡把兩次工具回傳接起來時加的(見 join_passages):兩次讀到的字(可能是兩個藥)也不能接成一句。
# 「〔藥品:…〕」:同一輪讀了兩個以上的藥時,drug_agent 在每一段前面標是哪個藥(見 _shared_rows)。
_MARKER = re.compile(r"^\s*〔(?:位置|藥品)[:：][^\n]*$|〔上一句〕|^〔另一段〕$", re.M)
PASSAGE_BREAK = "〔另一段〕"
# 「## 節名」那一行也是牆(不遮掉:引用可以從節名開始,但不能從上一節接過來)
_HEADING = re.compile(r"^[ \t]*##\s", re.M)


def join_passages(parts) -> str:
    """一段一段的原文接成一個字串,中間隔著 PASSAGE_BREAK(找原文時不能跨過)。"""
    return ("\n" + PASSAGE_BREAK + "\n").join(p for p in parts if (p or "").strip())
# 工具把太長的行截短時加的「…」:擴大原文時碰到它就停(截在數字中間:「人類最高建議劑量（100…」原文是 1000)
_CLIP = "…"
# 數字從截短的地方開始或結束:「…」和數字之間只隔著數字裡的符號(「…~50ml」原文是 30~50,「….5」是 0.5,
# 「2.…」是 2.5,「1,…」是 1,000)。「…」經過 NFKC 變成「...」,比對用的字串裡看不到,所以看原文。
# 不隔空白:工具截短的「…」一定緊貼著字;仿單自己的「Prednisolone …… 5 mg」中間有空白,不是截短
_NUMBER_MARKS = r"[.,/⁄～，．" + re.escape("".join(sorted(_RANGE))) + r"]*"
_CLIP_BEFORE = re.compile(_CLIP + _NUMBER_MARKS + r"$")
_CLIP_AFTER = re.compile(_NUMBER_MARKS + _CLIP)
# 仿單偶爾用注音的「ㄧ」當「一」(「ㄧ次1錠」)
_LOOKALIKE = str.maketrans({"ㄧ": "一"})


def _flat_map(text: str) -> tuple[str, list[int]]:
    """比對用的字串,和每個字在原文的位置(找到之後,要拿原文那一段給人看,不是校對抄的版本)。"""
    seq = [(c, i) for i, ch in enumerate(text or "")
           for c in unicodedata.normalize("NFKC", ch).lower().translate(_LOOKALIKE)]
    chars, index = [], []
    for k, (c, i) in enumerate(seq):
        if c.isspace() or c in _IGNORED:
            continue
        if c in _IN_NUMBER:
            if c in _RANGE:
                # 範圍符號看左右最近的非空白字:「0.5 - 4.0」和「0.5-4.0」要一樣
                before = next((seq[j][0] for j in range(k - 1, -1, -1) if not seq[j][0].isspace()), "")
                after = next((seq[j][0] for j in range(k + 1, len(seq)) if not seq[j][0].isspace()), "")
            else:
                # 小數點、分數線要緊貼著數字:「1. 2歲以下」的「.」是條列編號,不是 1.2
                before = seq[k - 1][0] if k > 0 else ""
                after = seq[k + 1][0] if k + 1 < len(seq) else ""
            if not (before.isdigit() and after.isdigit()):
                continue
            c = "." if c == "." else "/" if c in "/⁄" else "-"
        chars.append(c)
        index.append(i)
    return "".join(chars), index


def _joined(text: str, left: int, right: int) -> bool | None:
    """原文第 left、right 個字(兩個數字)是不是同一個數字:緊貼著,或只隔千分位的逗號(「1,800」:逗號後面剛好三位數)。
    隔了空白、換行、表格的 |、頓號、括號,就是兩個數字(「3.3.5 65歲以上」的 5 和 65);
    「分2,3或4次」的逗號後面只有一位數,是分開列的 2 和 3,不是 23。
    全形的「，」後面剛好三位數:看不出來,回傳 None(兩種都算對得上)。166 份仿單用它當千分位(「每日4，000毫克」),
    也有 71 處用它列舉(「200，400及800 mg/day」「75，150，300，600 mg/天」);當成千分位的話,
    校對抄「400及800」或改用頓號列,原文就找不到,沒有數字的錯句(「不會影響避孕藥」)就放過了(第六次審查)。"""
    gap = text[left + 1:right]
    if gap == "，":
        digits = re.match(r"\d+", text[right:right + 4])
        if digits is None or len(digits.group()) != 3:
            return False
        before = re.search(r"(?:，)?\d+$", text[max(0, left - 8):left + 1])
        if len(before.group().lstrip("，")) > 3:
            return False                      # 「1200，400」:千分位前面不會超過三位數
        if re.search(r"[.．]\d+$", text[max(0, left - 8):left + 1]):
            return False                      # 「38.9，101.7」:小數後面不會接千分位(第七次審查)
        after = text[right + 3:right + 5]
        if re.match(r"\s?(?:及|和|或|、|與)", after):
            return False                      # 「200，400及800」:列舉
        if before.group().startswith("，") or re.match(r"，\d", after):
            return None                       # 「75，150，300」「1，000，000」:看不出來
        # 前面只有一位數(「4，000」「1，800」)、或後面是 000:千分位。其他的看不出來(「250，500毫升塑膠瓶裝」),
        # 兩種都算對得上:以前當成千分位,校對從第二個數字開始抄(「500毫升塑膠瓶裝」)就找不到(第七次審查)
        if len(before.group()) == 1 or text[right:right + 3] == "000":
            return True
        return None
    gap = unicodedata.normalize("NFKC", gap)
    if gap != ",":
        return gap == ""
    digits = re.match(r"\d+", text[right:right + 4])
    return digits is not None and len(digits.group()) == 3


def _piece(text: str) -> tuple[str, frozenset, frozenset]:
    """校對抄的一段 -> (比對用的字串, 哪幾個位置的兩個數字其實是分開的, 哪幾個位置看不出來(全形「，」接三位數))。
    「13歲以下」和原文「1. 3歲以下」拿掉標點空白後一樣,但一個是 13 歲、一個是第 1 項的 3 歲。"""
    flat, index = _flat_map(text)
    pairs = {k: _joined(text, index[k], index[k + 1]) for k in range(len(flat) - 1)
             if flat[k].isdigit() and flat[k + 1].isdigit()}
    return (flat, frozenset(k for k, j in pairs.items() if j is False),
            frozenset(k for k, j in pairs.items() if j is None))


class _Flat:
    """一段原文的比對用版本(flat)、每個字在原文的位置(index)、原文本身(text)。"""

    def __init__(self, text: str):
        self.text = text or ""
        self.markers = [(m.start(), m.end()) for m in _MARKER.finditer(self.text)]
        masked = _MARKER.sub(lambda m: " " * len(m.group()), self.text)
        self.flat, self.index = _flat_map(masked)
        # 記號、「## 節名」在 flat 裡的位置:找到的原文不能跨過它
        heads = [m.start() for m in _HEADING.finditer(self.text)]
        self.walls = sorted({bisect.bisect_left(self.index, a) for a in [a for a, _ in self.markers] + heads})

    def wall_after(self, pos: int) -> int:
        """flat 第 pos 個字之後的第一道牆(記號)的位置;沒有就是結尾。"""
        k = bisect.bisect_right(self.walls, pos)
        return self.walls[k] if k < len(self.walls) else len(self.flat)

    def find(self, piece: tuple[str, frozenset], start: int, limit: int | None = None) -> int:
        """piece 從 start 開始、第一個對得上的位置;開頭超過 limit 就不找了。對得上是指:
        不是從數字中間切出來的(原文「0.25-0.5 mg」裡的「5mg」是別的數字的尾巴);
        裡面的數字分合和原文一樣(「13歲」對不上「1. 3歲」);沒有跨過工具加的記號。
        兩個數字是不是連在一起,看原文(拿掉空白、標點之後的 flat 看不出來)。"""
        flat, index, text = self.flat, self.index, self.text
        word, apart, loose = piece
        at = flat.find(word, start)
        while at >= 0 and (limit is None or at <= limit):
            end = at + len(word)
            # 工具截短的「…」貼著數字(中間只隔數字裡的符號),也算從數字中間切出來的(「（100…」原文是 1000)。
            # 「…」在 flat 裡看不到(NFKC 把它變成「...」,不夾在數字中間的點都拿掉了),所以看原文
            cut_start = word[0].isdigit() and (
                _CLIP_BEFORE.search(text, max(0, index[at] - 12), index[at]) is not None
                or (at > 0 and (flat[at - 1] in "./-"
                                or (flat[at - 1].isdigit() and _joined(text, index[at - 1], index[at])))))
            cut_end = word[-1].isdigit() and (
                _CLIP_AFTER.match(text, index[end - 1] + 1, index[end - 1] + 13) is not None
                or (end < len(flat) and (flat[end] in "./-"
                                         or (flat[end].isdigit() and _joined(text, index[end - 1], index[end])))))
            # 兩邊有一邊看不出來(全形「，」接三位數)的位置不比
            mixed = any(word[k].isdigit() and word[k + 1].isdigit() and k not in loose
                        and _joined(text, index[at + k], index[at + k + 1]) is (k in apart)
                        for k in range(len(word) - 1))
            if not (cut_start or cut_end or mixed or self.wall_after(at) < end):
                return at
            at = flat.find(word, at + 1)
        return -1

    def whole_spans(self, quote: str) -> list[tuple[int, int]]:
        """整句找得到的每一處(原文的位置)。"""
        whole, out = _piece(quote), []
        if len(whole[0]) >= MIN_PIECE:
            at = self.find(whole, 0)
            while at >= 0:
                out.append((self.index[at], self.index[at + len(whole[0]) - 1] + 1))
                at = self.find(whole, at + 1)
        return out

    def span(self, quote: str) -> tuple[int, int] | None:
        """校對抄的原文在原文裡的(開頭, 結尾)位置(原文的位置,結尾不含)。找不到回傳 None。
        先整句找(空白、換行不看,所以「老年人\n起始劑量…」這種小標題接內容的也找得到;
        仿單自己就有「Prednisolone …… 5 mg」這種寫法)。整句找不到,才當成省略了中間、或幾句接在一起:
        用「…」、換行、句號分號分開的每一段依序找、每段之間隔不到 MAX_GAP 個字、不跨過記號;
        至少一段有 MIN_PIECE 個字(「兒童」這種小標題可以短,但不能每段都短)。接得起來的有好幾處,取最短的。"""
        whole = _piece(quote)
        if len(whole[0]) >= MIN_PIECE:
            at = self.find(whole, 0)
            if at >= 0:
                return self.index[at], self.index[at + len(whole[0]) - 1] + 1
        pieces = [p for p in (_piece(part) for part in _PIECE_SPLIT.split(quote or "")) if p[0]]
        if len(pieces) < 2 or max(len(p[0]) for p in pieces) < MIN_PIECE:
            return None
        memo = {}

        def finish(i: int, end: int) -> int | None:
            # 第 i 段以後都接上時,最早可以在 flat 的哪裡結束(每段都試它在範圍內出現的每一處,不是只試第一處)
            if i == len(pieces):
                return end
            if (i, end) not in memo:
                wall = self.wall_after(end - 1)
                limit = min(end + MAX_GAP, wall - len(pieces[i][0]))
                best, at = None, self.find(pieces[i], end, limit)
                while at >= 0:
                    done = finish(i + 1, at + len(pieces[i][0]))
                    if done is not None and (best is None or done < best):
                        best = done
                    at = self.find(pieces[i], at + 1, limit)
                memo[(i, end)] = best
            return memo[(i, end)]

        best, start = None, self.find(pieces[0], 0)
        while start >= 0:
            end = finish(1, start + len(pieces[0][0]))
            if end is not None and (best is None or end - start < best[1] - best[0]):
                best = (start, end)
            start = self.find(pieces[0], start + 1)
        if best is None:
            return None
        return self.index[best[0]], self.index[best[1] - 1] + 1

    def widen(self, start: int, end: int) -> str:
        """找到的那一段擴大成完整的一列(表格)或完整的一句再給人看。
        只給一個格子、半句話,會漏掉前面的族群(「6歲以上未滿12歲」只剩「12歲」)、後面的例外
        (「…可同時接受疫苗接種,但活毒疫苗除外」),字是原文的,意思卻變了。
        不擴大進工具加的記號;碰到工具截短的「…」就不往那邊擴大(那裡可能截在數字中間)。"""
        text = self.text
        line_start = text.rfind("\n", 0, start) + 1
        line_end = text.find("\n", max(end - 1, 0))
        line_end = len(text) if line_end < 0 else line_end
        last_line = text[text.rfind("\n", 0, max(end - 1, 0)) + 1:line_end]
        if text[line_start:].lstrip().startswith("|"):
            new_start = line_start
        else:
            stops = [text.rfind(c, line_start, start) for c in _SENTENCE_END]
            new_start = max([line_start] + [s + 1 for s in stops if s >= 0])
        if last_line.lstrip().startswith("|"):
            new_end = line_end
        else:
            stops = [s for s in (text.find(c, end, line_end) for c in _SENTENCE_END) if s >= 0]
            new_end = min(stops) + 1 if stops else line_end
        for a, b in self.markers:
            if a < start and b > new_start:
                new_start = max(new_start, b)
            if b > end and a < new_end:
                new_end = min(new_end, a)
        if _CLIP in text[new_start:start]:
            new_start = start
        if _CLIP in text[end:new_end]:
            new_end = end
        while new_end < len(text) and text[new_end] in _CLOSERS:
            new_end += 1
        return text[new_start:new_end].strip()


def locate(quote: str, passages: str) -> str | None:
    """校對抄的仿單原文在讀到的原文裡的哪裡 -> 原文那一段(擴大成完整的一列或一句)。找不到回傳 None。
    回傳的是原文連續的一整段:用「…」省略的中間也照原文給(只給幾個片段再接起來,
    會把不同列、不同族群的字接成仿單沒寫過的話)。
    給人看(提醒模型、固定回覆)的一律是這裡回傳的原文,不是校對抄的字:校對抄錯一個小數點,就會變成十倍的劑量。"""
    source = _Flat(passages)
    found = source.span(quote)
    return None if found is None else source.widen(*found)


def quote_found(quote: str, passages: str) -> bool:
    return locate(quote, passages) is not None


# 好幾列共用一格時最多給幾列。同一張表只差在「誰」(年齡、體重)的列很少超過 6 列,全部給:
# 以前最多 3 列、照和回答共用的字排,問 2 歲小孩的拿到「12 歲以上」「6~12 歲」「3~6 歲」,
# 唯一適用的「3 歲以下 | 請洽醫師診治」被排掉(第六次審查)
MAX_SHARED_ROWS = 6
# 這幾種列一定要給:是在說「這些人不能照表吃」
_CAUTION_ROW = re.compile(r"請洽|洽詢|請教|諮詢|不建議|不宜|不可|禁用|禁止|勿|避免|不適用|安全性.{0,6}未")
# 表格的標題列(「| 年 齡 | 使 用 劑 量 | 通常一日3次… |」):轉檔時把共用的格子也寫進了標題列,看起來像一列資料。
# 天仁賜清風感冒加強液(衛署藥製字第025357號)的共用格子出現在 7 列,標題列佔掉一個名額,
# 唯一適用 2 歲小孩的「2 ～ 3 歲」被排掉(第八次審查)
_HEADER_WORDS = re.compile(r"年齡|劑量|用量|用法|服用量|使用量|對象|次數")
_HAS_WHO = re.compile(r"\d\s*(?:歲|個月|公斤|kg)|成人|兒童|嬰|幼|老人|孕")
# 列講的年齡範圍(比對用的字串,_flat_map 過:「2 ～ 3 歲」->「2-3歲」)
_AGE_RANGE = re.compile(r"(\d+(?:\.\d+)?)-(\d+(?:\.\d+)?)歲|(\d+(?:\.\d+)?)歲以上未滿(\d+(?:\.\d+)?)歲"
                        r"|(\d+(?:\.\d+)?)歲以下|未滿(\d+(?:\.\d+)?)歲|(\d+(?:\.\d+)?)歲以上")
# 回答那一句講的年齡(「2歲小孩」「6個月大」「3歲半」:半歲要算進去,不然 3 歲半會排到「2 ～ 3 歲」那一列,第八次審查)
_AGE_SAID = re.compile(r"(\d+(?:\.\d+)?)(?:足)?(歲|個月)(半)?")
# 單位的不同寫法(回答寫「毫升」,表格寫「ml」):比共用的字之前先統一
_UNIT_SAME = [(re.compile(r"毫升|西西|c\.?c\.?"), "ml"), (re.compile(r"公絲|毫克"), "mg"), (re.compile(r"公克"), "g")]


def _header_row(text: str, row: str) -> bool:
    """row 是表格的第一列,而且是標題(有「年齡」「劑量」這類字、沒有講是誰:幾歲、成人)。"""
    lines = text.split("\n")
    for k, line in enumerate(lines):
        if line.strip() == row.strip():
            first = k == 0 or not lines[k - 1].lstrip().startswith("|")
            flat = _flat_map(row)[0]
            return first and bool(_HEADER_WORDS.search(flat)) and not _HAS_WHO.search(flat)
    return False


def _age_fits(row: str, near: str) -> bool:
    """回答那一句講的年齡,落在這一列的年齡範圍裡(「2歲小孩」->「2 ～ 3 歲」那一列)。"""
    said = _AGE_SAID.search(_flat_map(near or "")[0])
    if not said:
        return False
    age = float(said.group(1)) / (12 if said.group(2) == "個月" else 1) + (0.5 if said.group(3) and said.group(2) == "歲" else 0)
    for m in _AGE_RANGE.finditer(_flat_map(row)[0]):
        a, b, c, d, below, under, above = (float(g) if g else None for g in m.groups())
        if (a is not None and a <= age <= b) or (c is not None and c <= age < d) or (below is not None and age <= below) \
                or (under is not None and age < under) or (above is not None and age >= above):
            return True
    return False


def _same_units(flat: str) -> str:
    for pattern, unit in _UNIT_SAME:
        flat = pattern.sub(unit, flat)
    return flat


def _shared_rows(source: _Flat, quote: str, near: str | None) -> list[str]:
    """抄的是好幾列共用的字(「一日3次，飯後服用」成人、7-14歲、4-6歲三列都有):只給第一列,
    問 5 歲小孩的會拿到成人那一列。整句找到好幾處、擴大後都是表格的列(而且不一樣)時,回傳這幾列;
    不是這種情形回傳 []。
    只給同一段(同一次工具回傳,〔另一段〕隔開)的列:同一輪讀了兩個藥、兩張表都有「一日3次，飯後服用」時,
    不能把明通治痛的列當成衛格維他命感冒錠的原文。是哪一段:那一段的開頭(【出處】藥名)、那幾列,
    和回答那一句共用的字最多的。列的順序:和回答那一句共用的字多的排前面,最多 MAX_SHARED_ROWS 列,
    「請洽醫師」「不建議」這種列一定給。"""
    breaks = [m.start() for m in re.finditer(re.escape(PASSAGE_BREAK), source.text)]
    found = list(dict.fromkeys((source.widen(*span), bisect.bisect_right(breaks, span[0]))
                               for span in source.whole_spans(quote)))
    rows = list(dict.fromkeys(row for row, _ in found))
    if len(rows) < 2 or not all(row.lstrip().startswith("|") for row in rows):
        return []
    key = _same_units(_flat_map(near or "")[0])

    def shared(text: str) -> int:
        flat = _same_units(_flat_map(text)[0])
        return sum(1 for k in range(len(flat) - 1) if flat[k:k + 2] in key)
    passages = list(dict.fromkeys(p for _, p in found))
    if len(passages) > 1:
        starts = [0] + [b + len(PASSAGE_BREAK) for b in breaks]

        def score(p: int) -> int:
            head = source.text[starts[p]:starts[p] + 120]
            return shared(head) + max(shared(row) for row, q in found if q == p)
        # 一樣高的(看不出是哪個藥)每一段的列都給。以前給第一個讀的藥:回答一個藥一行標題、下一行
        # 「5歲小孩一天吃2次」,這一句沒有藥名,拿到的是另一個藥的列(第七次審查;near 現在會帶上前面標題的藥名)
        best = max(score(p) for p in passages)
        rows = list(dict.fromkeys(row for row, p in found if score(p) == best))
    rows = [row for row in rows if not _header_row(source.text, row)] or rows
    # 年齡落在這一列範圍裡的排最前面,其他照和回答那一句共用的字(單位統一過)排,一樣多的照原文順序。
    # 以前只看共用的字:「2歲」不是「2-3歲」裡的兩個字、「毫升」和「ml」沒有共用的字,全部一樣多,
    # 照表格順序排,最年幼的那一列被排到第七個(第八次審查)
    rows.sort(key=lambda row: (not _age_fits(row, near), -shared(row)))
    # 同一張表裡「請洽醫師」「不建議」的列也給,沒有抄的那個格子也一樣:「7歲以下 | 請洽醫師診治 | 請洽醫師診治」
    # 沒有「一日3次，飯後服用」,以前問 5 歲小孩的只拿到 7-14 歲和成人那兩列(第七次審查)。這種列排最前面
    rows += [row for row in _table_rows(source.text, rows) if _CAUTION_ROW.search(row) and row not in rows]
    rows = [r for r in rows if _CAUTION_ROW.search(r)] + [r for r in rows if not _CAUTION_ROW.search(r)]
    return rows[:MAX_SHARED_ROWS]


def _table_rows(text: str, rows: list[str]) -> list[str]:
    """這幾列所在的表格(前後連著、以 | 開頭的行)的每一列,不含分隔線。"""
    lines = text.split("\n")
    out = []
    for row in rows:
        for k, line in enumerate(lines):
            if line.strip() != row.strip():
                continue
            top, bottom = k, k
            while top > 0 and lines[top - 1].lstrip().startswith("|"):
                top -= 1
            while bottom + 1 < len(lines) and lines[bottom + 1].lstrip().startswith("|"):
                bottom += 1
            out += [lines[j].strip() for j in range(top, bottom + 1)
                    if not re.fullmatch(r"\|[\s\-:|]*", lines[j].strip())]
    return list(dict.fromkeys(out))


_DRUG_LABEL = re.compile(r"〔藥品[:：]([^〕\n]+)〕")


def _near(sentences: list[str], n: int, passages: str) -> str:
    """給 _shared_rows 排列用的那一句回答。讀了兩個以上的藥、這一句沒有藥名時,前面加上最近一句講到藥名的
    (常見的寫法是一個藥一行標題,下面幾行才是內容:「**衛格維他命感冒錠**\\n5歲小孩一天吃2次。」)。"""
    sentence = sentences[n - 1]
    labels = list(dict.fromkeys(_DRUG_LABEL.findall(passages or "")))
    if len(labels) < 2:
        return sentence
    # 每個藥名「自己才有」的兩個字(別的藥名沒有;不算數字和劑型、單位:「錠」「毫克」「膜衣」每個藥都有)。
    # 以前要和藥名有兩組相同的兩個字才算講到那個藥:兩個字的簡稱(衛格、脈優、斯斯)只有一組,
    # 連「衛格5歲小孩一天吃2次」這一句自己都不算,往前找到另一個藥的全名,引用了明通的表(第八次審查)
    grams = {label: _name_grams(label) for label in labels}
    own = {label: grams[label] - set().union(*(grams[o] for o in labels if o != label)) for label in labels}
    # 只有一組「自己才有」的兩個字時,要是藥名開頭的那一組(品牌:衛格、明通、克流):藥名中間的兩個字常是普通的詞,
    # 「"明通"治痛真簡單錠」的「簡單」出現在 31b 常寫的「簡單來說，5歲小孩一天吃2次」,衛格標題下的這一句被標成明通,
    # 只引了明通的表(第九次審查)。兩組以上(「治痛真簡單」)照樣算
    heads = {label: _head_gram(label, own[label], grams[label]) for label in labels}
    full = _full_names(labels)
    for k in range(n - 1, -1, -1):
        text = _flat_map(sentences[k])[0]
        named = [label for label in labels if any(name in text for name in full[label])
                 or heads[label] in text or sum(1 for g in own[label] if g in text) >= 2]
        if not named:
            continue
        # 講到一個藥:標上那個藥(這一句自己講了簡稱也標,_shared_rows 才認得是哪一段);
        # 講到兩個以上:看不出是哪一個,照原樣(每一段的列都給)。只看最近一句講到藥名的,不越過它往前找
        return f"〔藥品:{named[0]}〕{sentence}" if len(named) == 1 else sentence
    return sentence


# 每個藥名都可能有的字(劑型、單位、「持續性藥效」):不拿來分辨是哪一個藥
_GENERIC_NAME_CHARS = set("錠膠囊膜衣糖液劑毫克公絲微持續性藥效口服懸浮粒散片顆軟膏注射用")


def _name_grams(label: str) -> set[str]:
    flat = _flat_map(label)[0]
    return {flat[k:k + 2] for k in range(len(flat) - 1)
            if all("一" <= c <= "鿿" and c not in _GENERIC_NAME_CHARS for c in flat[k:k + 2])}


def _full_names(labels: list[str]) -> dict[str, list[str]]:
    """每個藥名整個寫出來的樣子(去掉劑量、再去掉劑型):「普拿疼膜衣錠５００毫克」->「普拿疼膜衣錠500毫克」「普拿疼膜衣錠」。
    只留別的藥名裡沒有的(「普拿疼」也在「普拿疼止痛加強錠」裡,看不出是哪一個)。
    一個藥名整個在另一個藥名裡時,它的兩個字全部和另一個共用(普拿、拿疼),沒有「自己才有」的兩個字,
    一句話寫了「普拿疼膜衣錠8歲小孩一次2錠」也不算講到它,往前找到「普拿疼止痛加強錠」的標題,
    引用了止痛加強錠的「12歲以下 | 請勿使用」(第十次審查)。寫出整個藥名的就算講到那個藥。"""
    flats = {label: _flat_map(label)[0] for label in labels}
    names = {}
    for label, flat in flats.items():
        no_dose = re.sub(r"[\d.]+(?:毫克|公絲|微克|公克|毫升|mg|mcg|ml|g|%)?$", "", flat)
        no_form = no_dose.rstrip("".join(_GENERIC_NAME_CHARS))
        names[label] = [name for name in dict.fromkeys([flat, no_dose, no_form])
                        if len(name) >= 3 and not any(name in other for o, other in flats.items() if o != label)]
    return names


def _head_gram(label: str, own: set[str], grams: set[str]) -> str:
    """藥名「自己才有」的部分的開頭兩個字(品牌):照藥名的順序,第一組自己才有、而且第一個字不在和別的藥共用的字裡的。
    「普拿疼加強錠」和「普拿疼伏冒熱飲」一起讀時是「加強」,不是「疼加」。找不到就回傳回答裡不會有的字(\\x00)。"""
    flat = _flat_map(label)[0]
    shared = {c for g in grams - own for c in g}
    return next((flat[k:k + 2] for k in range(len(flat) - 1) if flat[k:k + 2] in own and flat[k] not in shared), "\x00")


def locate_parts(quotes: list[str], passages: str, near: str | None = None) -> list[str] | None:
    """校對給了好幾句原文(一串,或接在一起的幾句):每一句各自的原文(各自擴大成完整的一列或一句),
    全部找到才算。給人看時各自一個「」。
    接在一起的先當成同一段話找(依序、隔得不遠);找不到,而且每一句都夠長(LONE_PIECE),才各自找:
    校對常把仿單裡隔得遠、或順序倒過來的兩句完整的話接起來;小標題、半個格子就不能各自找。
    near:被判有問題的那一句回答(抄的是好幾列共用的字時,用來排哪一列先給,見 _shared_rows)。"""
    source = _Flat(passages)
    out = []
    for quote in quotes:
        found = source.span(quote)
        if found is not None:
            out.extend(_shared_rows(source, quote, near) or [source.widen(*found)])
            continue
        lines = [line for line in re.split(r"\n|(?<=[。！？!?])", quote or "") if _flat_map(line)[0]]
        if len(lines) < 2 or any(len(_flat_map(line)[0]) < LONE_PIECE for line in lines):
            return None
        spans = [source.span(line) for line in lines]
        if any(s is None for s in spans):
            return None
        out.extend(source.widen(*s) for s in spans)
    return list(dict.fromkeys(out)) or None


def locate_all(quotes: list[str], passages: str) -> str | None:
    parts = locate_parts(quotes, passages)
    return None if parts is None else "…".join(parts)


def check_answer(provider, question: str, passages, answer: str, earlier=(), strict: bool = False,
                 skip_numbers: bool = False, products=()) -> dict:
    """passages:這一輪讀到的仿單原文,一段一段的 list(或已經接好的一個字串)。
    earlier:前幾輪讀過的同一個藥的原文(模型在對話裡也看得到,回答可以照它寫)。平常不給校對看
    (每次比對都多幾千字,Jetson 上多十幾秒);第一次比對有判「原文沒寫」的句子時,
    才帶著它們再問一次(_recheck):這次相符的放行,和前幾輪的原文相反的照樣擋。
    第一次比對只看這一輪讀到的,引用的原文也只能是這一輪的;再問的時候,前幾輪的原文也可以引用。回傳:
        contradicted  意思相反、而且照抄的原文找得到的句子 [{n, sentence, quote, quote_parts, why}] —— 會擋回答。
                      quote / quote_parts 是讀到的原文裡的那一段(不是校對抄的字)
        unsupported   有數字(劑量、次數、天數,見 QUANTITY)、校對又說有問題的句子 —— 也會擋回答:
                      判「原文沒寫」的,或判「意思相反 / 說得太肯定」但抄的原文找不到的。quote 是 None
        overstated / not_in_text   記錄用(not_in_text 包含判「原文沒寫」的 unsupported)
        dropped       校對說有問題、但照抄的原文找不到的句子(有數字的也列在 unsupported)
                      not_in_text / dropped / unsupported 的 quote 都是 None;校對自己寫的字在 checker_quote(沒核對過)
        sentences     拆好的句子
        error         校對沒有成功的原因(None = 成功)
        truncated     原文太長,給校對看的有截掉
        raw           校對的原始回覆
        call          {prompt_tokens, output_tokens, total_sec}
        recheck       有再問一次時:{sentences(再問的句子編號), verdicts(每一句每次問的判斷), cleared(不再擋的),
                      added(新擋的), raw(每次的回覆), error, windows(前幾輪的原文分成幾段), unseen(有沒給校對看到的),
                      calls(每次的 {prompt_tokens, output_tokens, total_sec})};沒有是 None。
                      再問時新找到的 contradicted / overstated 多一個 earlier:引用的原文出自哪幾份前幾輪讀的原文
    strict:回答是在讀到這些原文之前寫的(模型不肯再讀,程式自己去搜,見 drug_agent 的 code_search):
            每一句都要有根據,判「原文沒寫」的句子沒有數字也擋(列在 unsupported)
    """
    report = {"contradicted": [], "unsupported": [], "overstated": [], "not_in_text": [], "dropped": [],
              "sentences": [], "error": None, "raw": "", "truncated": False, "recheck": None,
              "call": {"prompt_tokens": None, "output_tokens": None, "total_sec": None}}
    parts = [passages] if isinstance(passages, str) else list(passages or [])
    full = join_passages(parts)
    sentences = split_sentences(answer)
    report["sentences"] = sentences
    if not sentences or not full.strip():
        report["error"] = "沒有句子或沒有原文可以比對"
        return report
    shown, report["truncated"] = fit_passages(parts)
    started = time.time()
    try:
        result = provider.generate(build_messages(question, shown, sentences), tools=None)
    except Exception as exc:   # 連不上模型:這一關當作沒檢查(strict 時每一句都擋,見 _unchecked)
        report["error"] = f"校對呼叫失敗:{type(exc).__name__}: {exc}"
        report["call"]["total_sec"] = round(time.time() - started, 3)
        return _unchecked(report, strict)
    report["call"] = {k: result.get(k) for k in ("prompt_tokens", "output_tokens", "total_sec")}
    report["raw"] = result.get("content") or ""
    items = parse(report["raw"])
    if items is None:
        report["error"] = "校對的回覆不是約定的 JSON"
        return _unchecked(report, strict)
    seen = set()
    for item in items:
        n = item["n"]
        if not 1 <= n <= len(sentences) or n in seen:
            continue
        seen.add(n)
        # 校對寫的 quote 先當成沒核對過的(checker_quote);quote 只放程式在原文裡找到的那一段
        entry = {"n": n, "sentence": sentences[n - 1], "quote": None, "checker_quote": item["quote"], "why": item["why"]}
        # 有數字、校對又說有問題、卻沒有原文可以引用:擋(劑量、次數不能是原文以外的)。strict 時沒數字的也擋
        blocks = strict or has_quantity(entry["sentence"])
        if item["verdict"] in ("contradicted", "overstated"):
            # 照抄的原文要在讀到的全文裡(就算給校對看的有截掉,抄得出來的一定是原文;
            # 所以截掉與否不影響這裡:抄的找不到,就是抄錯或自己編的)
            found = locate_parts(item["quotes"], full, near=_near(sentences, n, full))
            if found is None:
                report["dropped"].append({**entry, "verdict": item["verdict"]})
                if blocks:
                    report["unsupported"].append({**entry, "verdict": item["verdict"]})
                continue
            report[item["verdict"]].append({**entry, "quote": "…".join(found), "quote_parts": found})
        elif item["verdict"] == "not_in_text" or (item["verdict"] == "skip" and skip_numbers and _skip_has_quantity(entry["sentence"], products)):
            # strict:句子裡有數字、校對卻說「不是在講藥」(「要不要我再說明一次為什麼一天最多可以吃 8 顆?」):
            # 當成原文沒寫(2026-12-11 第三輪審查)
            report["not_in_text"].append(entry)
            # 給校對看的原文有截掉時不擋:它說原文沒寫,可能只是沒給它看到(strict 照樣擋:回答本來就不是照原文寫的)
            if strict or (blocks and not report["truncated"]):
                report["unsupported"].append({**entry, "verdict": "not_in_text"})
    _unchecked(report, strict, seen)
    extra = [t for t in (earlier or []) if (t or "").strip() and t not in parts]
    # 第一次給校對看的有截掉時不再問:這一輪的原文就沒給完整,帶上前幾輪的只會截得更多
    # (strict 時照樣問:每一句都要有根據,前幾輪讀過的也算)
    if report["not_in_text"] and extra and (strict or not report["truncated"]):
        _recheck(provider, question, parts, extra, report, strict, skip_numbers, products)
    return report


def _unchecked(report: dict, strict: bool, judged=frozenset()) -> dict:
    """strict 時,校對沒給判斷的句子(校對呼叫失敗、回覆不是 JSON、results 裡漏了這一句)也擋:
    strict 的回答是讀到原文之前寫的,沒有確認過有根據就不能交出去。以前這三種情形什麼都不擋,
    憑記憶寫的「這個藥不會掉頭髮」就帶著「8 副作用/不良反應」的出處送出去(第六次審查)。
    不是 strict:照舊不擋(前面的檢查已經過了)。掃過 236 次實際的校對回覆,31b 沒有漏過句子。"""
    if strict:
        for n, sentence in enumerate(report["sentences"], 1):
            if n not in judged:
                report["unsupported"].append({"n": n, "sentence": sentence, "quote": None, "checker_quote": "",
                                              "why": "校對沒有給這一句判斷", "verdict": "unchecked"})
    return report


MAX_RECHECKS = 3     # 前幾輪的原文一次給不完時,最多分幾次給(每次多一次模型呼叫)
MIN_ROOM = 2000      # 這一輪的原文很長、剩下的字數不到這麼多:再問時只給前幾輪的(這一輪的,第一次比對已經看過)


def _blocked(report: dict) -> set[int]:
    return {item["n"] for item in report["contradicted"] + report["unsupported"]}


def _chunks(texts: list[str], size: int) -> list[str]:
    """前幾輪的原文 -> 一段一段、每段不超過 size 個字。在行尾分(表格的一列不切開);一行就超過 size 的才在行中間分。
    不同次讀到的原文中間隔著 PASSAGE_BREAK(不能把兩個藥的原文接成一段);開頭標了藥名(〔藥品:…〕)的,
    分到下一段時下一段開頭也標上(第七次審查)。"""
    chunks, lines, used = [], [], 0

    def flush() -> None:
        nonlocal lines, used
        if lines:
            chunks.append("\n".join(lines))
        lines, used = [], 0

    def add(piece: str) -> None:
        nonlocal used
        used += len(piece) + (1 if lines else 0)
        lines.append(piece)
    for text in texts:
        first = text.split("\n", 1)[0]
        label = first if _DRUG_LABEL.fullmatch(first.strip()) else ""
        if lines:
            if used + 1 + len(PASSAGE_BREAK) > size:
                flush()
            else:
                add(PASSAGE_BREAK)
        for k, line in enumerate(text.split("\n")):
            for piece in [line[i:i + size] for i in range(0, len(line), size)] or [""]:
                if lines and used + 1 + len(piece) > size:
                    flush()
                    if label and k > 0:
                        add(label)
                add(piece)
    flush()
    return [c for c in chunks if c.strip() and c.strip() != PASSAGE_BREAK]


def _recheck(provider, question: str, parts: list[str], extra: list[str], report: dict,
             strict: bool = False, skip_numbers: bool = False, products=()) -> None:
    """第一次比對判「原文沒寫」的句子,帶著前幾輪讀過的原文再問:回答可以照前幾輪讀到的寫,
    而前幾輪讀到的也可能和回答相反(這一輪沒讀那一節,第一次比對看不出來)。
    給校對看的是整個回答、照原本的編號(只給那幾句,會少了上一行「7到14歲的小孩:」這種前提),
    只看那幾句的判斷:
        相符、不用比 -> 放行
        意思相反 / 說得太肯定,照抄的原文(這一輪或前幾輪的)找得到 -> 和第一次一樣:意思相反的擋,說得太肯定的記錄
        意思相反 / 說得太肯定,抄的原文找不到 -> 有數字的擋(unsupported);沒數字的記在 dropped
        原文沒寫、沒回到這一句 -> 還沒有結論
    原文給法:這一輪的整段給,加上前幾輪的一段;前幾輪的太長,就分幾段、每段各問一次(最多 MAX_RECHECKS 次),
    還沒有結論的句子才繼續問。這一輪的太長(剩下不到 MIN_ROOM 字),每次只給前幾輪的一段。
    問完還是沒有結論的(每段都說原文沒寫、前幾輪的沒給完、校對出錯),照第一次比對的判斷:有數字的照樣擋。
    放行一定要校對真的看過那段原文、說相符;「數字在原文別處出現過」不算(第一節的 1、成人的劑量 600 到處都有)。"""
    targets = {item["n"]: item for item in report["not_in_text"]}
    current = join_passages(parts)
    room = MAX_PASSAGE_CHARS - len(current) - 1
    # 這一輪的和前幾輪的中間隔著 PASSAGE_BREAK:以前只隔一個換行,前幾輪普心寧的「老年病人應考慮從2.5mg開始」
    # 緊接在這一輪最後一段「〔藥品:驅異樂…〕」底下,看起來就是驅異樂的原文(第七次審查)
    windows = ([join_passages([current, chunk]) for chunk in _chunks(extra, room - len(PASSAGE_BREAK) - 2)]
               if room >= MIN_ROOM else _chunks(extra, MAX_PASSAGE_CHARS))
    full = join_passages([current] + list(extra))

    def blocks(sentence: str) -> bool:
        return strict or has_quantity(sentence)
    before = _blocked(report)
    info = {"sentences": sorted(targets), "verdicts": {n: [] for n in targets}, "cleared": [], "added": [],
            "raw": [], "error": None, "windows": len(windows), "unseen": len(windows) > MAX_RECHECKS, "calls": []}
    report["recheck"] = info
    undecided, decided, dropped = set(targets), {}, {}
    for window in windows[:MAX_RECHECKS]:
        if not undecided:
            break
        started = time.time()
        try:
            result = provider.generate(build_messages(question, window, report["sentences"]), tools=None)
        except Exception as exc:
            info["error"] = f"校對呼叫失敗:{type(exc).__name__}: {exc}"
            info["calls"].append({"prompt_tokens": None, "output_tokens": None,
                                  "total_sec": round(time.time() - started, 3)})
            break
        info["calls"].append({k: result.get(k) for k in ("prompt_tokens", "output_tokens", "total_sec")})
        info["raw"].append(result.get("content") or "")
        items = parse(info["raw"][-1])
        if items is None:
            info["error"] = "校對的回覆不是約定的 JSON"
            break
        picked = {}
        for item in items:
            if item["n"] in undecided and item["n"] not in picked:
                picked[item["n"]] = item
        for n, item in sorted(picked.items()):
            verdict = item["verdict"]
            info["verdicts"][n].append(verdict)
            # strict:有數字的句子再問還是說「不是在講藥」(skip),和第一次比對一樣不放行(2026-12-11 第四輪審查:
            # 前幾輪讀過同一個藥時,「要不要我再說明一次為什麼一天最多可以吃 8 顆?」在這裡被當成相符放行)
            if verdict == "supported" or (verdict == "skip" and not (skip_numbers and _skip_has_quantity(targets[n]["sentence"], products))):
                decided[n] = ("cleared", item, None)
            elif verdict in ("contradicted", "overstated"):
                found = locate_parts(item["quotes"], full, near=_near(report["sentences"], n, full))
                if found is not None:
                    decided[n] = (verdict, item, found)
                elif blocks(targets[n]["sentence"]):
                    decided[n] = ("unsupported", item, None)
                else:
                    dropped.setdefault(n, item)   # 沒數字、抄的原文找不到:記錄,後面幾段原文還要問
                    continue
            else:
                continue                          # 原文沒寫:後面幾段原文還要問
            undecided.discard(n)
    unsupported = [u for u in report["unsupported"] if u["n"] not in targets]
    not_in_text = []
    for n, first in sorted(targets.items()):
        if n not in decided:
            # 沒有結論:照第一次比對的判斷(有數字的照樣擋)
            not_in_text.append(first)
            # 第一次比對就擋了的照樣擋(有數字的;strict 時每一句)
            if any(u["n"] == n for u in report["unsupported"]) or blocks(first["sentence"]):
                unsupported.append({**first, "verdict": "not_in_text"})
            if n in dropped:
                item = dropped[n]
                report["dropped"].append({**first, "checker_quote": item["quote"], "why": item["why"],
                                          "verdict": item["verdict"]})
            continue
        kind, item, found = decided[n]
        entry = {"n": n, "sentence": first["sentence"], "quote": None, "checker_quote": item["quote"], "why": item["why"]}
        if kind == "unsupported":
            report["dropped"].append({**entry, "verdict": item["verdict"]})
            unsupported.append({**entry, "verdict": item["verdict"]})
        elif kind != "cleared":
            # 引用的原文有前幾輪才讀到的:記下是哪一份(出處要寫那一節,不能只寫這一輪讀的)
            outside = [p for p in found if locate(p, current) is None]
            sources = [t for t in extra if any(locate(p, t) is not None for p in outside)]
            report[kind].append({**entry, "quote": "…".join(found), "quote_parts": found, "earlier": sources})
    report["not_in_text"] = not_in_text
    report["unsupported"] = sorted(unsupported, key=lambda u: u["n"])
    for kind in ("contradicted", "overstated", "dropped"):
        report[kind].sort(key=lambda u: u["n"])
    after = _blocked(report)
    info["cleared"], info["added"] = sorted(before - after), sorted(after - before)
