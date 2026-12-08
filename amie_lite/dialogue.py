# -*- coding: utf-8 -*-
"""一場模擬問診:醫師代理與病人代理輪流說話,直到主持人判定結束或達到上限。

流程:
    醫師用固定的一句話開場 -> 病人回答 -> 主持人判斷是否結束 -> 醫師回應 -> …
    (以上照 AMIE 論文 2.2.1 節的模擬對話。)
    結束後,另外請醫師依對話紀錄列出 10 個鑑別診斷(elicit_ddx)。
    (這一步取自論文 3.2.2 節真人評估時的問卷。AMIE 的模擬對話只用來產生訓練資料,
     沒有拿來評分;把兩者接起來當成評估方式,是我們自己的組合。)

誰看得到什麼(這是整個實驗有沒有洩題的關鍵,測試會逐項檢查):
    病人代理  只看得到病例的病人設定(不含診斷、理學檢查欄、檢驗結果欄)與對話
    醫師代理  只看得到對話;事先對病人一無所知
    主持人    只看得到對話
    列診斷    只看得到對話(包含醫師自己在對話裡說過的話)

醫師有兩種做法:
    plain  每一輪呼叫模型一次,直接產生回應(基準)
    cot    每一輪呼叫三次:分析 -> 擬稿 -> 修正(AMIE 的 chain-of-reasoning)
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from . import prompts
from .cases import Case, patient_sheet
from .llm import (LLM, EmptyReply, ROLE_ANALYSE, ROLE_DDX, ROLE_DOCTOR, ROLE_DRAFT, ROLE_MODERATOR,
                  ROLE_PATIENT, ROLE_REFINE, read_choice)
from .score import parse_ddx

DOCTOR = "doctor"
PATIENT = "patient"

MODE_PLAIN = "plain"
MODE_COT = "cot"
MODES = (MODE_PLAIN, MODE_COT)

# 醫師最多回幾則(不含開場)。論文沒有提到模擬對話有回合上限,平均約 21 個回合;
# AgentClinic 預設 20,並指出上限太低時醫師來不及下診斷。這裡設上限只為了控制運算時間。
DEFAULT_MAX_TURNS = 20

# 鑑別診斷少於這個數目就重問一次(AMIE 的問卷要求至少 3 項)。
MIN_DDX = 3


@dataclass
class Turn:
    speaker: str
    text: str
    # 只有 cot 的醫師回合會有:{"analysis": 第一步的結果, "draft": 第二步的結果}。
    # 這些不會給病人看,留下來是為了事後檢查三步推理實際做了什麼。
    notes: dict = field(default_factory=dict)


@dataclass(frozen=True)
class DoctorConfig:
    mode: str = MODE_PLAIN
    lessons: tuple[str, ...] = ()   # 心得(見 selfplay.py);沒有就留空
    previous: str = ""              # 同一個病例重來時:上一輪的對話紀錄
    feedback: str = ""              # 同一個病例重來時:評論者的回饋


@dataclass
class Consultation:
    turns: list[Turn]
    doctor_turns: int     # 醫師回了幾則(不含開場)
    ended_by: str         # "moderator"(主持人判定結束)或 "limit"(達到上限)


def render(turns: list[Turn]) -> str:
    return "\n".join(f"{'Doctor' if t.speaker == DOCTOR else 'Patient'}: {t.text}" for t in turns)


_NAMES = {DOCTOR: r"(?:doctor|dr\.?|clinician|physician)", PATIENT: r"patient"}


def _label(speaker: str, anchor: str) -> re.Pattern:
    return re.compile(anchor + r"[*_]*\s*" + _NAMES[speaker] + r"\s*[*_]*\s*[:：]\s*[*_]*\s*", re.IGNORECASE)


def clean(text: str, speaker: str) -> str:
    """整理模型的回話,讓它能當成對話裡 speaker 的一則訊息。

    模型常見的毛病:
    1. 在開頭加上自己的標籤(「Doctor:」)—— 去掉,否則紀錄裡會變成「Doctor: Doctor: …」。
    2. 先替對方寫一句、再寫自己的(「Doctor: …\nPatient: 我的回答」)—— 只取自己那一段。
    3. 寫完自己的話之後,接著把對方的下一句也寫出來 —— 從對方的標籤處截斷。
       不截斷的話,等於病人替醫師發問、或醫師替病人編造回答,而且不會報錯。
    最後把換行壓成空白:對話紀錄一則一行,換行會讓下一輪分不清是誰說的。
    整理後如果什麼都不剩,回傳原文(壓成一行),不回傳空字串。
    """
    other = PATIENT if speaker == DOCTOR else DOCTOR
    original = " ".join(text.split())
    # 先把連續的空白行壓成一個換行:模型偶爾會吐出一長串空行,不先壓掉的話下面的比對會慢到像當機。
    body = re.sub(r"[ \t]*\n\s*", "\n", text.strip())
    if _label(other, r"^\s*").match(body):
        mine = _label(speaker, r"(?:^|\n|(?<=[.?!])\s+)").search(body)
        body = body[mine.end():] if mine else ""
    else:
        body = _label(speaker, r"^\s*").sub("", body, count=1)
    theirs = _label(other, r"(?:\n\s*|(?<=[.?!])\s+)").search(body)
    if theirs:
        body = body[:theirs.start()]
    body = " ".join(body.split()).strip('"“” ')
    return body or original


def _user(content: str) -> list[dict]:
    # 每次呼叫都只送「系統提示 + 一則 user 訊息」,對話紀錄以文字放在 user 訊息裡。
    # 不用 assistant / user 交替的格式,是因為對話由醫師開場:
    # 對醫師來說第一則會是 assistant 訊息,有些模型的對話模板不接受這種順序。
    return [{"role": "user", "content": content}]


def _context(cfg: DoctorConfig, sent: int, limit: int) -> str:
    parts = []
    if cfg.lessons:
        parts.append(prompts.LESSONS_BLOCK.format(lessons="\n".join(f"- {l}" for l in cfg.lessons)))
    if cfg.feedback:
        parts.append(prompts.REPLAY_BLOCK.format(previous=cfg.previous, feedback=cfg.feedback))
    parts.append(prompts.BUDGET_LAST if sent + 1 >= limit
                 else prompts.BUDGET.format(sent=sent, limit=limit))
    return "".join(parts)


def _trimmed(raw: str, cleaned: str) -> dict:
    """整理時如果刪掉了一段內容(不只是標籤),記下來,之後才查得到哪些訊息被截過。"""
    return {"trimmed": True} if len(" ".join(raw.split())) - len(cleaned) > 15 else {}


def patient_reply(llm: LLM, case: Case, turns: list[Turn]) -> Turn:
    system = prompts.PATIENT_SYSTEM.format(sheet=patient_sheet(case))
    raw = llm.ask(ROLE_PATIENT, system, _user(prompts.PATIENT_USER.format(transcript=render(turns))))
    text = clean(raw, PATIENT)
    return Turn(PATIENT, text, _trimmed(raw, text))


def doctor_reply(llm: LLM, cfg: DoctorConfig, turns: list[Turn], sent: int, limit: int) -> Turn:
    """產生醫師的下一則訊息。sent 是醫師已經回了幾則(不含開場)。"""
    if cfg.mode not in MODES:
        raise ValueError(f"不認得的醫師做法:{cfg.mode!r}")
    transcript = render(turns)
    context = _context(cfg, sent, limit)

    if cfg.mode == MODE_PLAIN:
        text = llm.ask(ROLE_DOCTOR, prompts.DOCTOR_SYSTEM.format(context=context),
                       _user(prompts.DOCTOR_USER.format(transcript=transcript)))
        cleaned = clean(text, DOCTOR)
        return Turn(DOCTOR, cleaned, _trimmed(text, cleaned))

    # 第一步:分析。輸入只有對話(加上心得、回饋、剩餘則數)。
    analysis = llm.ask(ROLE_ANALYSE, prompts.ANALYSE_SYSTEM.format(context=context),
                       _user(prompts.ANALYSE_USER.format(transcript=transcript)))
    # 第二步:擬稿。輸入是對話加第一步的結果。
    draft = llm.ask(ROLE_DRAFT, prompts.DOCTOR_SYSTEM.format(context=context),
                    _user(prompts.DRAFT_USER.format(transcript=transcript, analysis=analysis)))
    # 第三步:修正。輸入是對話加前兩步的結果;只有這一步的輸出會給病人看。
    last = prompts.BUDGET_LAST if sent + 1 >= limit else ""
    final = llm.ask(ROLE_REFINE, prompts.REFINE_SYSTEM.format(context=last),
                    _user(prompts.REFINE_USER.format(transcript=transcript, analysis=analysis,
                                                     draft=clean(draft, DOCTOR))))
    cleaned = clean(final, DOCTOR)
    return Turn(DOCTOR, cleaned, {"analysis": analysis, "draft": clean(draft, DOCTOR),
                                  **_trimmed(final, cleaned)})


_CLOSING = re.compile(
    r"\b(?:good\s?bye|bye|take care|farewell|thanks?|thank you|that(?:'s| is) (?:all|clear|everything)|"
    r"no (?:more|other|further) questions?|nothing else)\b", re.IGNORECASE)


def may_have_ended(turns: list[Turn]) -> bool:
    """先用規則篩一次,只有「看起來可能結束了」才去問主持人。

    AMIE 的主持人每一輪都問模型;照做的話每一輪多一次呼叫,而問診中途的答案幾乎都是「還沒」。
    所以只在下列情況才問:醫師最新的一則沒有問句,或任一方說了道謝、道別、沒有其他問題之類的話。
    這個篩選是我們為了省時間加的,AMIE 沒有。它可能讓對話比 AMIE 的規則晚一點結束
    (例如病人用篩選沒列到的說法表示沒問題了),所以報表會列出「達到上限才停」的病例數。
    """
    doctor = next(t for t in reversed(turns) if t.speaker == DOCTOR)
    patient = turns[-1]
    return "?" not in doctor.text or bool(_CLOSING.search(doctor.text)) or bool(_CLOSING.search(patient.text))


def has_ended(llm: LLM, turns: list[Turn]) -> bool:
    if not may_have_ended(turns):
        return False
    answer = llm.ask(ROLE_MODERATOR, prompts.MODERATOR_SYSTEM,
                     _user(prompts.MODERATOR_USER.format(transcript=render(turns))))
    # 模型可能回「Answer: Yes」「Yes, it has.」;讀不出是或否就當成還沒結束。
    return read_choice(answer, ("yes",), ("no",)) is True


def consult(llm: LLM, case: Case, cfg: DoctorConfig, max_turns: int = DEFAULT_MAX_TURNS) -> Consultation:
    turns = [Turn(DOCTOR, prompts.OPENING)]
    sent = 0
    while True:
        turns.append(patient_reply(llm, case, turns))
        if has_ended(llm, turns):
            return Consultation(turns, sent, "moderator")
        if sent >= max_turns:
            return Consultation(turns, sent, "limit")
        turns.append(doctor_reply(llm, cfg, turns, sent, max_turns))
        sent += 1


def elicit_ddx(llm: LLM, turns: list[Turn]) -> tuple[list[str], str]:
    """問診結束後,依對話紀錄列出鑑別診斷。回傳(清單, 模型的原始回答)。

    這一步不分做法、不給心得也不給回饋,提示詞完全相同,只看對話紀錄。
    所以兩種做法的正確率如果不同,差別來自對話紀錄 —— 包括問到了什麼資訊,
    也包括醫師在對話裡說過什麼(醫師最後會告訴病人最可能的診斷,這一步讀得到)。
    因此它量的是「整個問診加推理」的效果,不能單獨歸因於「問得比較好」。
    """
    user = prompts.DDX_USER.format(transcript=render(turns))
    raw = llm.ask(ROLE_DDX, prompts.DDX_SYSTEM, _user(user))
    items = parse_ddx(raw)
    if len(items) < MIN_DDX:
        # 小模型偶爾不照格式回答。清單讀不出來會被當成全錯,所以給一次重來的機會。
        try:
            retry = llm.ask(ROLE_DDX, prompts.DDX_SYSTEM, _user(user + prompts.DDX_RETRY))
        except EmptyReply:
            return items, raw   # 重問失敗就用第一次讀到的(即使不足),不讓整場問診作廢
        again = parse_ddx(retry)
        if len(again) > len(items):
            items, raw = again, retry
    return items, raw
