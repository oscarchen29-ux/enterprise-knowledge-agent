# -*- coding: utf-8 -*-
"""不連模型的假模型,用來測試流程與試跑(run.py --dry-run)。

假模型的回答是寫死的規則,**不代表任何模型的能力**:
用它跑出來的正確率沒有意義,只能確認程式從頭到尾跑得通、檔案格式正確。
"""

from __future__ import annotations

import re

from . import llm as L

_TRUE = re.compile(r"True diagnosis: (.*)\nPredicted diagnosis: (.*)\n")


def _count_doctor_lines(text: str) -> int:
    transcript = text.split("Conversation so far:\n", 1)[-1]
    return sum(1 for line in transcript.splitlines() if line.startswith("Doctor:"))


def scripted(questions: int = 3):
    """回傳一個 handler:醫師問 questions 個問題後作結,病人照設定依序回答。"""

    def handler(role: str, system: str, messages: list[dict]) -> str:
        user = messages[-1]["content"]
        if role == L.ROLE_PATIENT:
            sheet = system.split("--- YOUR INFORMATION ---\n", 1)[1].split("\n--- END", 1)[0]
            lines = [l.strip() for l in sheet.splitlines() if l.strip()]
            asked = _count_doctor_lines(user)
            transcript = user.split("Conversation so far:\n", 1)[-1]
            last_doctor = [l for l in transcript.splitlines() if l.startswith("Doctor:")][-1]
            if "goodbye" in last_doctor.lower():
                return "No, that is clear. Thank you, goodbye."
            return "Well, " + lines[min(asked - 1, len(lines) - 1)]
        if role in (L.ROLE_DOCTOR, L.ROLE_DRAFT):
            asked = _count_doctor_lines(user)
            if asked > questions or "final message" in system:
                return "I think this is most likely a viral illness. Rest and fluids. Goodbye."
            return f"Doctor: I see. Can you tell me more about point {asked}?"
        if role == L.ROLE_REFINE:
            return user.split("Draft of the doctor's next message:\n", 1)[1].split("\n\nWrite", 1)[0]
        if role == L.ROLE_ANALYSE:
            return "1. PATIENT SUMMARY: unknown\n2. CURRENT DIFFERENTIAL: unknown\n3. MISSING INFORMATION: history\n4. CONFIDENCE AND URGENCY: low"
        if role == L.ROLE_MODERATOR:
            return "Yes" if "goodbye" in user.lower() else "No"
        if role == L.ROLE_DDX:
            return "\n".join(f"{i}. Example disease {i}" for i in range(1, 11))
        if role == L.ROLE_CRITIC:
            return "Keep the friendly tone. Ask about the duration of symptoms earlier."
        if role == L.ROLE_LESSONS:
            return "- Ask how long each symptom has been present.\n- Ask one question at a time."
        if role == L.ROLE_JUDGE:
            gold, predicted = _TRUE.search(user + "\n").groups()
            return "y" if gold.strip().lower() == predicted.strip().lower() else "n"
        raise AssertionError(f"假模型不認得角色 {role}")

    return handler


def make_fake(questions: int = 3) -> L.FakeLLM:
    return L.FakeLLM(scripted(questions))
