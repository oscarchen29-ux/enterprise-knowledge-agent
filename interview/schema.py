# -*- coding: utf-8 -*-
"""問卷訪問代理共用的資料結構。

為什麼先定這個檔:
問卷內容、線索計算、判斷與流程控制是分開寫的,彼此只靠這裡的結構溝通。
結構一旦各寫各的,串起來時才會發現欄位對不上。

整體分工(對應計畫書的設計):
    線索(cues.py)      -> 回答「何時該介入」:停頓、遲疑、答太快
    判斷(diagnose.py)  -> 回答「錯在哪個環節」:只看對話文字與題目
    流程(policy.py)    -> 依上面兩者決定下一步;問不問、停不停不交給模型決定
"""

from __future__ import annotations

from dataclasses import dataclass, field

# 作答歷程的四個環節(Tourangeau 等人的作答歷程模型)。
# 用中文當值,是因為這些字會直接出現在紀錄檔與人工標註表上。
STAGE_COMPREHENSION = "理解"   # 題意或用詞沒弄懂(例:家族病史算不算堂兄弟)
STAGE_RECALL = "回憶"          # 想不起來或記不清(例:過去一個月喝了幾次)
STAGE_JUDGMENT = "估計"        # 想得起來但數量說不準(例:「偶爾抽」是一天幾支)
STAGE_MAPPING = "對應"         # 心裡有答案,但落在選項之間或不知道選哪個
STAGES = (STAGE_COMPREHENSION, STAGE_RECALL, STAGE_JUDGMENT, STAGE_MAPPING)

# 題型
KIND_SINGLE = "single"   # 單選
KIND_YESNO = "yesno"     # 是 / 否(仍用 options 表示,方便統一處理)
KIND_NUMBER = "number"   # 數值(支數、年數、次數)
KINDS = (KIND_SINGLE, KIND_YESNO, KIND_NUMBER)


@dataclass(frozen=True)
class Option:
    code: str                       # 填入表單的代碼,例如 "1"
    label: str                      # 表單上的選項文字,原文照錄
    aliases: tuple[str, ...] = ()   # 口語說法,例如 ("沒有", "不抽", "從來沒抽過")


@dataclass(frozen=True)
class Item:
    id: str
    text: str                       # 題目原文,照表單上的字
    kind: str
    options: tuple[Option, ...] = ()
    unit: str | None = None         # 數值題的單位,例如 "支/天"
    minimum: float | None = None
    maximum: float | None = None
    # 官方的填表說明或名詞定義,原文照錄;沒有就留空字串,不可自行撰寫。
    definition: str = ""
    definition_source: str = ""     # 定義出自哪一份文件的哪一處
    # 四個環節各自可用的澄清素材。鍵是 STAGES 之一。
    # 這些是代理念給受訪者聽的話,所以要口語、簡短;內容必須能回溯到 definition
    # 或題目本身,不可加入表單上沒有的醫療判斷。
    clarify: dict = field(default_factory=dict)
    # 查證型追問:回答看起來有效時,用來確認對方理解無誤的一句話。沒有就留空。
    probe: str = ""
    # 跳題條件。None 表示一定要問;否則形如
    #   {"item": "smoking", "in": ["2", "3"]}   -> 前面那題答了 2 或 3 才問
    ask_if: dict | None = None
    # 為什麼這題容易答錯(給人看的註記,程式不讀)。
    note: str = ""


@dataclass(frozen=True)
class Questionnaire:
    id: str
    title: str
    # 來源必須可追溯:{"name": 發布單位與文件名, "url": 網址, "retrieved": 取得日期,
    #                "version": 版本或公告日期}
    source: dict
    items: tuple[Item, ...]

    def item(self, item_id: str) -> Item:
        for it in self.items:
            if it.id == item_id:
                return it
        raise KeyError(item_id)


@dataclass(frozen=True)
class Word:
    """語音辨識輸出的一個詞(或一個字)與它的起訖時間,單位是秒。"""
    text: str
    start: float
    end: float


@dataclass(frozen=True)
class Utterance:
    """受訪者的一次回答。

    時間一律以「這一輪開始」為零點、單位是秒:
        prompt_end  代理把題目念完的時刻
        words       每個詞的起訖時刻(文字模式沒有就留空)
    文字模式下 words 可以是空的,這時只有 text 可用,線索計算要能處理這種情況。
    """
    text: str
    words: tuple[Word, ...] = ()
    prompt_end: float | None = None


@dataclass(frozen=True)
class Cues:
    """從一次回答算出的副語言線索。算不出來的欄位是 None,不是 0。"""
    latency: float | None = None         # 題目念完到開口的秒數
    longest_pause: float | None = None   # 回答中最長的一段沉默
    filler_count: int = 0                # 遲疑詞(嗯、呃、那個…)的數量
    repair_count: int = 0                # 改口(不是…是…、應該說…)的數量
    duration: float | None = None        # 從開口到說完的秒數
    chars_per_sec: float | None = None   # 語速
    # 以下三個是判斷結果,由 cues.py 依門檻算出;門檻見該檔。
    slow: bool = False        # 回答時間長到超出正常範圍(可能卡住)
    fast: bool = False        # 回答時間短到超出正常範圍(可能沒聽完或敷衍)
    hesitant: bool = False    # 遲疑或改口達到門檻


@dataclass(frozen=True)
class Diagnosis:
    """對一次回答的判斷,只依對話文字與題目內容。"""
    valid: bool                     # 這個回答能不能直接填入
    value: str | None = None        # 能填入時:選項代碼,或數值的字串
    stage: str | None = None        # 不能填入時:問題出在哪個環節(STAGES 之一),判斷不出來是 None
    asked_for_help: bool = False    # 受訪者明白表示不懂或要求說明
    evidence: str = ""              # 判斷依據(給人看、寫進紀錄)


# 代理的動作
ACT_ASK = "ask"            # 念題目
ACT_CLARIFY = "clarify"    # 澄清(附 stage;stage 為 None 表示通用說明)
ACT_PROBE = "probe"        # 查證型追問
ACT_CONFIRM = "confirm"    # 複誦答案請對方確認
ACT_ACCEPT = "accept"      # 接受答案、進下一題(不出聲)
ACT_HANDOFF = "handoff"    # 澄清後仍無法確認,轉交護理人員


@dataclass(frozen=True)
class Action:
    kind: str
    item_id: str
    text: str = ""              # 要對受訪者說的話(accept 時為空)
    stage: str | None = None    # clarify 時使用
    value: str | None = None    # accept / confirm 時要填入或確認的值
    reason: str = ""            # 為什麼做這個動作(寫進紀錄)
