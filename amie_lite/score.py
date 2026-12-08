# -*- coding: utf-8 -*-
"""評分:醫師代理列出的鑑別診斷清單裡,正確診斷排在第幾位。

指標是 top-k 正確率:正確診斷出現在清單前 k 項的病例比例(k = 1、3、5、10)。
AMIE 論文報告的也是這個指標。

「清單第 3 項算不算就是正確診斷」有兩種判定方式,兩種都算、分開報告:

1. 字面比對(lexical_rank):名稱的字完全相同才算(忽略大小寫、標點、所有格)。
   不需要模型、可重現,但同義詞一律算錯(Heart attack 對 Myocardial infarction),
   所以它是保守的下限。
2. 模型判定(judge.py):請模型判斷兩個名稱是不是同一個診斷。
   抓得到同義詞,但模型可能判錯。所以另外輸出人工抽查表,讓人核對模型判得對不對。

兩個做法比較時用的是同一批病例,所以用成對的檢定(McNemar),
不用把兩組當成獨立樣本的檢定。
"""

from __future__ import annotations

import math
import random
import re
import unicodedata

KS = (1, 3, 5, 10)
# 事先指定的主要指標。四個 k 都檢定的話,碰巧有一個 p < 0.05 的機會遠高於 5%;
# 所以只把 top-3 當成主要結果,其餘的 k 列出來供參考。
# 選 3 是因為 AMIE 論文的自動評分分析(依對話回合截斷)用的就是 top-3。
PRIMARY_K = 3
MAX_DDX = 10

# 編號後面:「.」「)」「:」之後可以直接接字(1.Asthma);只有破折號的寫法(1 - Asthma)前後要有空白。
_NUMBERED = re.compile(r"^(\s*)(?:[-•+>#]+\s*)*\(?(\d{1,2})(?:[.):]+\s*(?=\D)|\s+[-–—]\s+)(.+?)\s*$")
_EXPLANATION = re.compile(r"\s+[-–]\s+|\s*—\s*|:\s+")
# 病名前面的標籤(「Most likely: 病名」「Diagnosis - 病名」):要留的是標籤後面那一段。
# 只認完整的標籤用語;「Primary sclerosing cholangitis」這種以 primary 開頭的病名不能被當成標籤。
_LABEL = re.compile(r"^(?:(?:the\s+)?(?:most\s+|more\s+|less\s+|least\s+)?(?:likely|probable|possible)"
                    r"(?:\s+(?:diagnosis|cause))?|(?:primary|final|leading|top|working|differential|alternative)"
                    r"\s+diagnosis|diagnosis|dx|ddx)$", re.IGNORECASE)
_TRAILING_ABBREVIATION = re.compile(r"^(.*\S)\s*\(([A-Z][A-Z0-9-]{1,9})\)\s*$")


def tokens(text: str) -> list[str]:
    """把文字拆成小寫的英數詞。括號裡的字照樣保留。

    所有格的 's 去掉(Crohn's disease 與 Crohn disease 視為同名),重音符號也去掉(Calvé -> calve)。
    """
    text = unicodedata.normalize("NFKD", text)
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = re.sub(r"[’']s\b", "", text.lower())
    return re.findall(r"[a-z0-9]+", text)


def normalise(name: str) -> str:
    return " ".join(tokens(name))


def _initials_match(short: str, main: str) -> bool:
    """縮寫的字母是不是本體各個詞的字首(依序)。COPD 對 chronic obstructive pulmonary disease。"""
    letters = iter(word[0] for word in main.split())
    return bool(short) and all(any(ch == first for first in letters) for ch in short.replace(" ", ""))


def forms(name: str, trusted: bool = True) -> tuple[str, str | None]:
    """一個病名的本體,以及結尾括號裡的縮寫(沒有就是 None)。

    "Chronic obstructive pulmonary disease (COPD)" -> ("chronic obstructive pulmonary disease", "copd")
    "Multiple endocrine neoplasia (MEN) 2A"        -> ("multiple endocrine neoplasia men 2a", None)
    "Pneumonia (viral)"                            -> ("pneumonia viral", None)

    只有「放在結尾、全大寫」的括號才當成縮寫。其他括號是在修飾病名(viral、type 1),
    去掉它們會讓不同的診斷看起來同名。

    trusted=False 用在模型寫的病名:括號裡的字母必須真的是本體的字首才算縮寫。
    否則「Pneumonia (TB)」「Asthma (UNLIKELY)」會被當成 Pneumonia、Asthma。
    資料集自己的寫法不做這個檢查(它把 Progressive multifocal encephalopathy 縮寫成 PML)。
    """
    match = _TRAILING_ABBREVIATION.match(name.strip())
    if match:
        main, short = normalise(match.group(1)), normalise(match.group(2))
        if trusted or _initials_match(short, main):
            return main, short
    return normalise(name), None


def same_name(gold: str, predicted: str) -> bool:
    """字面上是不是同一個名稱:本體相同,或一方的縮寫等於另一方的本體。"""
    gold_main, gold_short = forms(gold)
    predicted_main, predicted_short = forms(predicted, trusted=False)
    checked_short = predicted_short   # 通過字首檢查的縮寫
    if predicted_short is None and gold_short is not None:
        # 預測照抄了資料集的寫法(含它自己的縮寫)也要認得
        loose_main, loose_short = forms(predicted)
        if loose_short == gold_short:
            predicted_main, predicted_short = loose_main, loose_short
    if not gold_main or not predicted_main:
        return False
    return (gold_main == predicted_main
            or (gold_short is not None and gold_short == predicted_main)
            or (predicted_short is not None and predicted_short == gold_main)
            # 兩邊附的縮寫相同。預測的縮寫已確認是它本體的字首,所以不會是別的病借用同一個縮寫。
            # (資料集把 PML 寫成 Progressive multifocal encephalopathy,模型寫的是正確的
            #  leukoencephalopathy;兩者的縮寫都是 PML。)
            or (gold_short is not None and gold_short == checked_short))


def _stem(words: list[str]) -> list[str]:
    """粗略去掉字尾,讓單複數與常見的字尾變化視為相同。

    pneumonias -> pneumonia、keratoses / keratosis -> keratos、cardiomyopathies / -y -> cardiomyopath。
    只用在「文字裡有沒有提到這個病名」:寧可多抓,不要漏抓。
    """
    out = []
    for word in words:
        if len(word) > 4:
            for suffix in ("ies", "es", "is", "s", "y"):
                if word.endswith(suffix) and not word.endswith("ss"):
                    word = word[:-len(suffix)]
                    break
            word = word.rstrip("e")
        out.append(word)
    return out


def _contains(haystack: list[str], needle: list[str]) -> bool:
    return bool(needle) and any(haystack[i:i + len(needle)] == needle
                                for i in range(len(haystack) - len(needle) + 1))


def mentions(text: str, diagnosis: str) -> bool:
    """一段文字裡有沒有提到這個診斷名稱。

    用在兩個地方:心得有沒有寫出病名、病人有沒有自己說出診斷。
    比對方式:病名的詞依序連續出現在文字中(忽略單複數等字尾變化),
    或病名的縮寫以大寫整詞出現(COPD)。縮寫只認大寫,否則 MEN 會對到一般的 men。
    病名中間有括號時(Multiple endocrine neoplasia (MEN) 2A),
    去掉括號的寫法與只留括號內容的寫法(MEN 2A)也都算。

    這只抓得到「照著資料集的寫法」寫出來的病名;同義詞(chicken pox 對 Varicella)抓不到。
    所以它只能當第一道篩選,不能當成「沒有洩題」的保證。
    """
    main, short = forms(diagnosis)
    variants = [main.split()]
    inner = re.search(r"\(([^)]*)\)\s*(\S.*)$", diagnosis)
    if inner:   # 括號在中間
        variants.append(tokens(re.sub(r"\([^)]*\)", " ", diagnosis)))
        variants.append(tokens(inner.group(1) + " " + inner.group(2)))
    haystack = _stem(tokens(text))
    if any(_contains(haystack, _stem(variant)) for variant in variants):
        return True
    if short is not None and re.search(rf"\b{re.escape(short.upper())}\b", text):
        return True
    return False


def _name_of(item: str) -> str:
    """從「1.」後面的那段文字取出病名:去掉前面的標籤與後面的說明。"""
    parts = [p.strip() for p in _EXPLANATION.split(item) if p.strip()]
    while len(parts) > 1 and _LABEL.match(parts[0]):
        parts.pop(0)
    return parts[0].strip(" .;,") if parts else ""


def parse_ddx(text: str) -> list[str]:
    """從模型的回答取出編號清單,最多 MAX_DDX 項。

    只收「1. 病名」這種編號行,其餘(前言、說明)一律忽略。處理幾種常見的格式:
    粗體(**1. 病名**)、「1) 病名」、「1 - 病名」、「1.病名」、前面有標籤(「1. Most likely: 病名」)、
    病名後面接說明(「病名 - 因為…」只留病名)。
    比第一個編號行縮排深兩格以上的編號行當成子項目,不算診斷。
    同一個病名重複出現只留第一次,否則重複的項目會白占名額。
    """
    items, seen, indent = [], set(), None
    for line in text.expandtabs(4).splitlines():
        match = _NUMBERED.match(re.sub(r"[*_`\\]", "", line))
        if not match:
            continue
        if indent is None:
            indent = len(match.group(1))
        elif len(match.group(1)) >= indent + 2:
            continue
        name = _name_of(match.group(3))
        key = normalise(name)
        if not key or key in seen:
            continue
        seen.add(key)
        items.append(name)
        if len(items) == MAX_DDX:
            break
    return items


def lexical_rank(gold: str, ddx: list[str]) -> int | None:
    """正確診斷在清單中的名次(從 1 起算);不在清單中回傳 None。"""
    for position, item in enumerate(ddx, start=1):
        if same_name(gold, item):
            return position
    return None


def topk(ranks: list[int | None], k: int) -> float:
    """前 k 項內命中的比例。ranks 每個病例一個值,None 表示沒命中。"""
    if not ranks:
        return float("nan")
    return sum(1 for r in ranks if r is not None and r <= k) / len(ranks)


def wilson(hits: int, n: int, z: float = 1.96) -> tuple[float, float]:
    """比例的 95% 信賴區間(Wilson 法)。

    病例只有一百多個,用「正確率 ± 1.96 個標準誤」在接近 0 或 1 時會算出超過界線的區間,
    Wilson 法沒有這個問題。
    """
    if n == 0:
        return (float("nan"), float("nan"))
    p = hits / n
    centre = (p + z * z / (2 * n)) / (1 + z * z / n)
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / (1 + z * z / n)
    return (max(0.0, centre - half), min(1.0, centre + half))


def mcnemar(a: list[bool], b: list[bool]) -> dict:
    """成對比較:同一批病例上,做法 a 與做法 b 各自命中與否。

    只看兩者結果不同的病例:
        only_a  a 命中、b 沒命中的病例數
        only_b  b 命中、a 沒命中的病例數
    如果兩個做法一樣好,這兩個數字應該差不多。p 值是精確的二項檢定(雙尾):
    在「一樣好」的前提下,出現這麼懸殊或更懸殊的機率。
    """
    if len(a) != len(b):
        raise ValueError("兩組結果的病例數不同,無法成對比較")
    only_a = sum(1 for x, y in zip(a, b) if x and not y)
    only_b = sum(1 for x, y in zip(a, b) if y and not x)
    n = only_a + only_b
    if n == 0:
        p_value = 1.0
    else:
        tail = sum(math.comb(n, i) for i in range(0, min(only_a, only_b) + 1)) / 2 ** n
        p_value = min(1.0, 2 * tail)
    return {"only_a": only_a, "only_b": only_b, "p": p_value}


def paired_bootstrap(a: list[bool], b: list[bool], groups: list | None = None,
                     rounds: int = 10000, seed: int = 0) -> tuple[float, float]:
    """b 的正確率減 a 的正確率,其 95% 信賴區間。

    groups 給定時以「組」為單位重抽(同一組的病例一起被抽到或一起沒被抽到)。
    資料集裡有些病例是同一個病例的改寫,彼此不獨立;把它們當成獨立的病例重抽,區間會太窄。
    """
    if len(a) != len(b):
        raise ValueError("兩組結果的病例數不同,無法成對比較")
    n = len(a)
    if n == 0:
        return (float("nan"), float("nan"))
    diffs = [int(y) - int(x) for x, y in zip(a, b)]
    if groups is None:
        groups = list(range(n))
    if len(groups) != n:
        raise ValueError("groups 的長度必須等於病例數")
    clusters: dict = {}
    for diff, group in zip(diffs, groups):
        total, count = clusters.get(group, (0, 0))
        clusters[group] = (total + diff, count + 1)
    units = list(clusters.values())
    rng = random.Random(seed)
    means = []
    for _ in range(rounds):
        total = count = 0
        for _ in range(len(units)):
            unit_total, unit_count = units[rng.randrange(len(units))]
            total += unit_total
            count += unit_count
        means.append(total / count)
    means.sort()
    return (means[int(0.025 * rounds)], means[int(0.975 * rounds) - 1])


def format_p(p: float) -> str:
    return "<0.001" if p < 0.001 else f"{p:.3f}"
