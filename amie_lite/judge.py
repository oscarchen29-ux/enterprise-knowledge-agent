# -*- coding: utf-8 -*-
"""用模型判定「清單裡的某一項」與「正確診斷」是不是同一個診斷。

形式照 AMIE 的自動評分:每一項單獨問一次,只給兩個診斷名稱(不給病例內容),回答 y 或 n;
預測比正確診斷更具體也算對。提示詞裡其餘的判定規則是我們自己訂的(見 prompts.JUDGE_SYSTEM 的說明)。

三件要知道的事:

1. 判定結果存在一個快取檔裡,以(正確診斷, 預測診斷)為鍵。
   同一對名稱不管出現在哪個做法的結果裡,判定都一樣 —— 比較兩個做法時,
   不會因為同一對名稱這次判對、下次判錯而多算或少算。
2. 字面上是同一個名稱的(見 score.same_name),直接算對、不問模型。
3. 這個評分者沒有經過人工驗證。AMIE 論文也只說自動評分的趨勢與專科醫師「大致相符」,
   沒有報告逐項的一致率。所以 report.py 會輸出人工抽查表,核對後才能報告一致程度。
   評分者跟醫師代理是同一個模型時,可能偏好自己的用詞;
   可以用環境變數換一個模型來評分(每個模型各用一個快取檔)。

用法:
    python -m amie_lite.judge amie_lite/runs/test_plain.jsonl amie_lite/runs/test_cot.jsonl \
           --cache amie_lite/runs/judge_gemma.json
"""

from __future__ import annotations

import argparse
import json
import os
from . import prompts
from .llm import LLM, ROLE_JUDGE, EmptyReply, describe, make_llm, read_choice
from .score import same_name

YES, NO, UNREADABLE = "y", "n", "?"

def read_verdict(answer: str) -> str:
    """從模型的回答讀出 y 或 n(規則見 llm.read_choice);讀不出來回傳 UNREADABLE。"""
    choice = read_choice(answer, ("y", "yes"), ("n", "no"))
    return UNREADABLE if choice is None else (YES if choice else NO)


def ask_verdict(llm: LLM, gold: str, predicted: str) -> tuple[str, str]:
    """問模型一次;答案讀不出來就提醒格式再問一次。回傳(判定, 來源)。

    來源是 "model"(模型有回答)或 "empty"(模型兩次都回空)。
    回空多半是暫時的狀況,所以那一對下次執行時會再問一次,不會永遠被當成不符。
    """
    user = prompts.JUDGE_USER.format(gold=gold, predicted=predicted)
    answered = False
    for attempt in range(2):
        content = user if attempt == 0 else user + "\nReply with one letter only."
        try:
            answer = llm.ask(ROLE_JUDGE, prompts.JUDGE_SYSTEM, [{"role": "user", "content": content}])
        except EmptyReply:
            continue
        answered = True
        verdict = read_verdict(answer)
        if verdict != UNREADABLE:
            return verdict, "model"
    return UNREADABLE, ("model" if answered else "empty")


def key(gold: str, predicted: str) -> str:
    return " ".join(gold.lower().split()) + "\t" + " ".join(predicted.lower().split())


class Cache:
    def __init__(self, path: str, model: dict):
        self.path = path
        self.pairs: dict[str, dict] = {}
        self.model = model
        if os.path.exists(path):
            with open(path, encoding="utf-8") as handle:
                saved = json.load(handle)
            if saved.get("model") != model:
                raise SystemExit(f"{path} 是另一個模型(或另一組設定)的判定結果。每個評分模型請各用一個快取檔。")
            self.pairs = saved["pairs"]

    def save(self) -> None:
        # 先寫到暫存檔再換名:寫到一半被中斷時,原本的快取不會壞掉。
        os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
        temporary = self.path + ".tmp"
        with open(temporary, "w", encoding="utf-8") as handle:
            json.dump({"model": self.model, "pairs": self.pairs}, handle, ensure_ascii=False, indent=1)
        os.replace(temporary, self.path)

    def verdict(self, llm: LLM, gold: str, predicted: str) -> str:
        k = key(gold, predicted)
        if k not in self.pairs or self.pairs[k].get("by") == "empty":
            if same_name(gold, predicted):
                self.pairs[k] = {"gold": gold, "predicted": predicted, "verdict": YES, "by": "lexical"}
            else:
                verdict, by = ask_verdict(llm, gold, predicted)
                self.pairs[k] = {"gold": gold, "predicted": predicted, "verdict": verdict, "by": by}
        return self.pairs[k]["verdict"]


def load_pairs(path: str) -> dict[str, dict]:
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)["pairs"]


def judged_rank(pairs: dict[str, dict], gold: str, ddx: list[str]) -> int | None:
    """依快取裡的判定,正確診斷在清單中的名次。有任何一項還沒判定就報錯,不默默當成不符。"""
    for position, item in enumerate(ddx, start=1):
        k = key(gold, item)
        if k not in pairs:
            raise KeyError(f"還沒判定:{gold!r} 對 {item!r}。請先跑 judge.py。")
        if pairs[k]["verdict"] == YES:
            return position
    return None


def ddx_lists(record: dict) -> list[list[str]]:
    """一筆紀錄裡所有需要判定的清單(自我對弈的紀錄有前後兩份;失敗的紀錄沒有)。"""
    if record.get("type") == "case":
        return [record["ddx"]]
    if record.get("type") == "selfplay":
        return [record["first"]["ddx"], record["second"]["ddx"]]
    return []


def judge_files(llm: LLM, paths: list[str], cache: Cache, save_every: int = 25) -> int:
    from .run import read_records
    asked = 0
    try:
        for path in paths:
            for record in read_records(path):
                for ddx in ddx_lists(record):
                    for item in ddx:
                        known = cache.pairs.get(key(record["gold"], item), {}).get("by")
                        cache.verdict(llm, record["gold"], item)
                        if known in (None, "empty"):
                            asked += 1
                            if asked % save_every == 0:
                                cache.save()
    finally:
        cache.save()   # 中途出錯(例如連線中斷)也把已經判定的存下來
    return asked


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="python -m amie_lite.judge", description="用模型比對診斷名稱")
    parser.add_argument("files", nargs="+", help="run.py 產生的紀錄檔")
    parser.add_argument("--cache", required=True, help="判定結果的快取檔(每個評分模型一個)")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    from .run import safe_console
    safe_console()
    if args.dry_run:
        from .fake import make_fake
        llm = make_fake()
    else:
        llm = make_llm()
    cache = Cache(args.cache, describe(llm))
    added = judge_files(llm, args.files, cache)
    unreadable = sum(1 for p in cache.pairs.values() if p["verdict"] == UNREADABLE)
    print(f"新判定 {added} 對,快取共 {len(cache.pairs)} 對;其中 {unreadable} 對模型的回答讀不出來(當成不符)。")


if __name__ == "__main__":
    main()
