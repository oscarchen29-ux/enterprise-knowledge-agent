# -*- coding: utf-8 -*-
"""自我對弈:評論者看完一場問診後給回饋,醫師帶著回饋把同一個病例重來一次。

AMIE 的做法分內外兩圈:
    內圈  同一個病例:問診 -> 評論者給回饋 -> 重來。評論者**知道正確診斷**。
    外圈  把重來之後的對話拿去微調模型;AMIE 的設計靠這一步把自我對弈的經驗帶到新病例。

我們做得到內圈,做不到外圈(不能微調)。這帶來一個必須講清楚的問題:

    評論者知道答案,回饋裡可能直接寫出正確診斷;醫師帶著這份回饋重來同一個病例,
    第二次比較準並不代表醫師變好 —— 那可能只是洩題。
    所以「重來後的正確率」只能當成流程有在運作的證據,不能當成績。

要回答「自我對弈有沒有讓醫師代理變好」,只能在評論者沒看過的病例上量。
我們用「心得」取代微調:把評論者對開發用病例的回饋濃縮成幾條不提任何病名的通用心得,
放進醫師的提示詞,再到測試用病例上量(那裡沒有評論者)。
這是我們自己的替代做法,不是 AMIE 的方法,報告時要分開說。

跟論文的另一個差別:論文說評論與重來的過程「重複兩次」(是兩輪評論還是總共兩輪,寫得不清楚);
這裡固定是一次評論加一次重來。
"""

from __future__ import annotations

import re

from . import prompts
from .cases import Case
from .dialogue import Consultation, DoctorConfig, Turn, consult, render
from .llm import LLM, ROLE_CRITIC, ROLE_LESSONS
from .score import mentions

MAX_LESSONS = 10
BATCH = 10


def critique(llm: LLM, case: Case, turns: list[Turn], sees_truth: bool = True) -> str:
    """評論者的回饋。sees_truth=True 是 AMIE 的設定(評論者知道正確診斷)。"""
    system = prompts.CRITIC_SYSTEM.format(
        truth=prompts.CRITIC_TRUTH.format(diagnosis=case.diagnosis) if sees_truth else "",
        target=prompts.CRITIC_TARGET_TRUTH if sees_truth else prompts.CRITIC_TARGET_BLIND,
    )
    user = prompts.CRITIC_USER.format(transcript=render(turns))
    return llm.ask(ROLE_CRITIC, system, [{"role": "user", "content": user}]).strip()


def replay(llm: LLM, case: Case, cfg: DoctorConfig, first: Consultation, feedback: str,
           max_turns: int) -> Consultation:
    """帶著上一輪的對話與回饋,把同一個病例從頭再問一次。"""
    again = DoctorConfig(mode=cfg.mode, lessons=cfg.lessons,
                         previous=render(first.turns), feedback=feedback)
    return consult(llm, case, again, max_turns)


_BULLET = re.compile(r"^\s*(?:[-*•]|\d{1,2}[.)])\s+(.*\S)\s*$")


def parse_lessons(text: str) -> list[str]:
    lessons = []
    for line in text.splitlines():
        match = _BULLET.match(line)
        if match:
            lessons.append(match.group(1).replace("**", "").strip())
    return lessons


def _ask_lessons(llm: LLM, system: str, texts: list[str], limit: int) -> list[str]:
    body = "\n\n".join(f"[{i}] {t}" for i, t in enumerate(texts, start=1))
    raw = llm.ask(ROLE_LESSONS, system,
                  [{"role": "user", "content": prompts.LESSONS_USER.format(feedback=body)}])
    return parse_lessons(raw)[:limit]


def distil(llm: LLM, feedbacks: list[str], limit: int = MAX_LESSONS, batch: int = BATCH) -> list[str]:
    """把多份回饋濃縮成至多 limit 條心得。

    回饋太多時一次塞不進模型的輸入長度,所以分批:每一批先濃縮成幾條,再把各批的結果合併一次。
    某一批讀不出任何心得就跳過;全部都讀不出來時回傳空清單,不拿空白去問模型
    (模型會憑空編出幾條,看起來卻像是從回饋整理出來的)。
    """
    if not feedbacks:
        return []
    if len(feedbacks) <= batch:
        return _ask_lessons(llm, prompts.LESSONS_SYSTEM.format(n=len(feedbacks), limit=limit), feedbacks, limit)
    partial = []
    for start in range(0, len(feedbacks), batch):
        chunk = feedbacks[start:start + batch]
        lessons = _ask_lessons(llm, prompts.LESSONS_SYSTEM.format(n=len(chunk), limit=limit), chunk, limit)
        if lessons:
            partial.append("\n".join(f"- {l}" for l in lessons))
    if not partial:
        return []
    merge = prompts.LESSONS_MERGE_SYSTEM.format(n=len(partial), total=len(feedbacks), limit=limit)
    return _ask_lessons(llm, merge, partial, limit)


def named_diagnoses(text: str, cases: list[Case]) -> list[str]:
    """文字裡提到了哪些病例的診斷名稱(比對方式見 score.mentions)。"""
    found = []
    for case in cases:
        if case.diagnosis not in found and mentions(text, case.diagnosis):
            found.append(case.diagnosis)
    return found


def drop_leaky(lessons: list[str], cases: list[Case]) -> tuple[list[str], list[dict]]:
    """把提到任何病例診斷名稱的心得拿掉。回傳(留下的, 被拿掉的與原因)。

    提示詞已經要求心得不可提病名,但模型不一定照做。
    一條寫著「年輕女性複視要想到重症肌無力」的心得,就是把某個病例的答案寫進提示詞。

    這個篩選只抓得到照資料集寫法寫出來的病名;同義詞、不在資料集裡的病名、
    沒寫病名但明顯指向某個病的描述,都抓不到。
    所以它只是第一道篩選:心得檔還必須由人讀過、確認之後才能用(見 run.py 的 lessons 指令)。
    """
    kept, removed = [], []
    for lesson in lessons:
        hits = named_diagnoses(lesson, cases)
        if hits:
            removed.append({"lesson": lesson, "names": hits})
        else:
            kept.append(lesson)
    return kept, removed
