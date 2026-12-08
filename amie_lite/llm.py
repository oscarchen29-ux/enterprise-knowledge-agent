# -*- coding: utf-8 -*-
"""所有模組跟模型說話的唯一入口。

為什麼多包這一層:
1. 醫師、病人、評論者、評分者都是同一個模型扮演的,只差在提示。
   每次呼叫都標明「現在是哪個角色」,才能事後算出每個角色各花了多少次呼叫與 token,
   也才能在測試時用假模型依角色回話,不必真的載入模型。
2. 模型偶爾會回空字串(思考型模型把字都花在思考上時會發生)。
   空的回答如果當成病人的話接下去,整場對話就壞了而且不會報錯,所以在這裡擋住。
"""

from __future__ import annotations

import os
import time

# 角色名稱:只用來記帳與測試,不會送給模型。
ROLE_PATIENT = "patient"
ROLE_DOCTOR = "doctor"            # 直接回話(不分步)的醫師
ROLE_ANALYSE = "doctor.analyse"   # 分步推理第一步:整理資訊
ROLE_DRAFT = "doctor.draft"       # 第二步:擬回應
ROLE_REFINE = "doctor.refine"     # 第三步:修正回應
ROLE_DDX = "doctor.ddx"           # 問診結束後列出鑑別診斷
ROLE_MODERATOR = "moderator"     # 判斷對話是否結束
ROLE_CRITIC = "critic"
ROLE_LESSONS = "lessons"
ROLE_JUDGE = "judge"

EMPTY_RETRIES = 2
RETRY_TEMPERATURE = 0.3


class EmptyReply(RuntimeError):
    """模型連續回空字串。"""


class LLM:
    def __init__(self, provider):
        self.provider = provider
        self.calls: list[dict] = []   # 每次呼叫一筆:角色、token 數、秒數

    def ask(self, role: str, system: str, messages: list[dict]) -> str:
        """送出一次請求,回傳文字。messages 是 OpenAI 風格的對話紀錄(不含 system)。"""
        full = [{"role": "system", "content": system}, *messages]
        options = getattr(self.provider, "options", None)
        base_seed = options.get("seed") if isinstance(options, dict) else None
        for attempt in range(EMPTY_RETRIES + 1):
            started = time.perf_counter()
            # temperature 0 時模型每一步都取機率最高的字,同一個請求重送會得到同一個(空的)回答,
            # 只換 seed 也沒有用。所以重試時暫時把 temperature 調高並換 seed,試完再改回來。
            # (這個做法還沒有對真的模型驗證過;重試過的呼叫會在紀錄裡標上 retried。)
            saved = dict(options) if attempt and isinstance(options, dict) else None
            if saved is not None:
                options["temperature"] = RETRY_TEMPERATURE
                if base_seed is not None:
                    options["seed"] = base_seed + attempt
            try:
                reply = self.provider.generate(full)
            finally:
                if saved is not None:
                    options.clear()
                    options.update(saved)
            text = (reply.get("content") or "").strip()
            self.calls.append({
                "role": role,
                "prompt_tokens": reply.get("prompt_tokens"),
                "output_tokens": reply.get("output_tokens"),
                "sec": round(time.perf_counter() - started, 3),
                "empty": not text,
                "retried": bool(attempt),
                # 輸入長度逼近 context 上限時,Ollama 會無聲截掉前面的內容
                # (本專案吃過這個虧,見 providers/ollama_provider.py)。先記下來,跑完再報。
                "near_limit": self._near_limit(reply.get("prompt_tokens")),
            })
            if text:
                return text
        raise EmptyReply(f"角色 {role} 連續 {EMPTY_RETRIES + 1} 次得到空的回答")

    def _near_limit(self, prompt_tokens) -> bool:
        num_ctx = getattr(self.provider, "num_ctx", None)
        return bool(prompt_tokens and num_ctx and prompt_tokens >= 0.9 * num_ctx)

    def near_limit_count(self, since: int = 0) -> int:
        return sum(1 for call in self.calls[since:] if call.get("near_limit"))

    def usage(self, since: int = 0) -> dict:
        """統計第 since 次呼叫之後的用量,依角色分組。"""
        totals: dict[str, dict] = {}
        for call in self.calls[since:]:
            row = totals.setdefault(call["role"], {"calls": 0, "prompt_tokens": 0,
                                                   "output_tokens": 0, "sec": 0.0})
            row["calls"] += 1
            row["prompt_tokens"] += call["prompt_tokens"] or 0
            row["output_tokens"] += call["output_tokens"] or 0
            row["sec"] = round(row["sec"] + call["sec"], 3)
        return totals


def read_choice(answer: str, positive: tuple[str, ...], negative: tuple[str, ...]) -> bool | None:
    """從模型的回答讀出二選一的答案(是/否)。讀不出來回傳 None。

    小模型常常不只回一個字,而且句子裡的 no 不一定是答案(「there is no doubt: y」)。
    所以:先去掉它照抄題目的「y/n」「yes or no」;回答若以選項開頭就取開頭那一個,
    否則取最後出現的那一個(結論通常放在最後)。
    """
    import re
    words = positive + negative
    options = "|".join(sorted(words, key=len, reverse=True))
    text = answer.lower().replace("*", " ").replace("`", " ")
    text = re.sub(rf"\(?\b(?:{options})\s*(?:/|or)\s*(?:{options})\b\)?", " ", text)
    found = re.findall(rf"\b(?:{options})\b", text)
    if not found:
        return None
    start = re.match(rf"\W*({options})\b", text)
    choice = start.group(1) if start else found[-1]
    return choice in positive


class FakeLLM(LLM):
    """測試用:不連模型,依角色呼叫一個函式取得回答。

    handler(role, system, messages) -> str
    """

    def __init__(self, handler):
        super().__init__(provider=None)
        self.handler = handler

    def ask(self, role: str, system: str, messages: list[dict]) -> str:
        text = self.handler(role, system, messages)
        self.calls.append({"role": role, "prompt_tokens": 0, "output_tokens": 0,
                           "sec": 0.0, "empty": not text, "system": system,
                           "messages": [dict(m) for m in messages]})
        if not text:
            raise EmptyReply(f"角色 {role} 得到空的回答")
        return text


def make_llm(seed: int = 0, temperature: float = 0.0) -> LLM:
    """依環境變數建立模型(見 providers/__init__.py),並固定取樣參數。

    temperature=0 加固定的 seed:同一個病例重跑要得到同一場對話,
    否則兩種做法的差異會跟取樣的隨機性混在一起。
    """
    import sys
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if root not in sys.path:
        sys.path.insert(0, root)
    from providers import make_provider

    provider = make_provider()
    provider.options.update({"temperature": temperature, "seed": seed})
    return LLM(provider)


def describe(llm: LLM) -> dict:
    """把模型設定寫進紀錄檔,之後才知道這批結果是用什麼跑出來的。"""
    provider = llm.provider
    if provider is None:
        return {"model": "fake"}
    return {
        "model": getattr(provider, "model", None),
        "num_ctx": getattr(provider, "num_ctx", None),
        "think": getattr(provider, "think", None),
        "options": dict(getattr(provider, "options", {}) or {}),
    }
