# -*- coding: utf-8 -*-
"""讀取問卷定義(JSON)並檢查格式。

為什麼要檢查:
問卷是人工從官方表單抄錄的,抄錯一個選項代碼,後面所有的錯填率都會跟著錯,
而且不會有任何錯誤訊息。所以載入時就把能查的都查一遍,有問題直接報出來。

用法:
    python -m interview.questionnaire interview/questionnaires/xxx.json
"""

from __future__ import annotations

import json
import sys

from .schema import (KIND_NUMBER, KINDS, STAGES, Item, Option, Questionnaire)

_SOURCE_KEYS = ("name", "url", "retrieved", "version")


def _item(raw: dict) -> Item:
    options = tuple(
        Option(code=str(o["code"]), label=o["label"], aliases=tuple(o.get("aliases", ())))
        for o in raw.get("options", ())
    )
    return Item(
        id=raw["id"],
        text=raw["text"],
        kind=raw["kind"],
        options=options,
        unit=raw.get("unit"),
        minimum=raw.get("minimum"),
        maximum=raw.get("maximum"),
        definition=raw.get("definition", ""),
        definition_source=raw.get("definition_source", ""),
        clarify=dict(raw.get("clarify", {})),
        probe=raw.get("probe", ""),
        ask_if=raw.get("ask_if"),
        note=raw.get("note", ""),
    )


def problems(q: Questionnaire) -> list[str]:
    """回傳格式問題的清單;空清單表示沒問題。"""
    found = []
    for key in _SOURCE_KEYS:
        if not q.source.get(key):
            found.append(f"來源缺少 {key}:每份問卷都要能追溯到官方文件")

    seen = set()
    for it in q.items:
        where = f"題目 {it.id}"
        if it.id in seen:
            found.append(f"{where}:id 重複")
        if not it.text.strip():
            found.append(f"{where}:沒有題目文字")
        if it.kind not in KINDS:
            found.append(f"{where}:題型 {it.kind!r} 不在 {KINDS}")
        if it.kind == KIND_NUMBER:
            if it.options:
                found.append(f"{where}:數值題不該有選項")
            if not it.unit:
                found.append(f"{where}:數值題要寫單位")
        else:
            if len(it.options) < 2:
                found.append(f"{where}:選擇題至少要兩個選項")
            codes = [o.code for o in it.options]
            if len(set(codes)) != len(codes):
                found.append(f"{where}:選項代碼重複")
            # 同一個口語說法不能對到兩個選項,否則規則比對會填錯而不自知。
            owner = {}
            for o in it.options:
                for said in (o.label, *o.aliases):
                    if said in owner and owner[said] != o.code:
                        found.append(f"{where}:「{said}」同時對到選項 {owner[said]} 與 {o.code}")
                    owner[said] = o.code
        for stage in it.clarify:
            if stage not in STAGES:
                found.append(f"{where}:clarify 的鍵 {stage!r} 不在 {STAGES}")
        if it.definition and not it.definition_source:
            found.append(f"{where}:有定義卻沒寫出處")
        if it.ask_if is not None:
            target = it.ask_if.get("item")
            if target not in seen:
                found.append(f"{where}:ask_if 指向的題目 {target!r} 必須排在它前面")
            elif not it.ask_if.get("in"):
                found.append(f"{where}:ask_if 缺少 in(要問的條件)")
            else:
                valid = {o.code for o in q.item(target).options}
                bad = [c for c in it.ask_if["in"] if str(c) not in valid]
                if bad:
                    found.append(f"{where}:ask_if 的代碼 {bad} 不是 {target} 的選項")
        seen.add(it.id)
    return found


def load(path: str) -> Questionnaire:
    with open(path, encoding="utf-8") as handle:
        raw = json.load(handle)
    q = Questionnaire(
        id=raw["id"],
        title=raw["title"],
        source=dict(raw.get("source", {})),
        items=tuple(_item(r) for r in raw["items"]),
    )
    found = problems(q)
    if found:
        raise ValueError(f"{path} 有 {len(found)} 個格式問題:\n  " + "\n  ".join(found))
    return q


def should_ask(item: Item, answers: dict) -> bool:
    """依跳題條件判斷這題要不要問。answers 是 {題目 id: 已填入的值}。"""
    if item.ask_if is None:
        return True
    earlier = answers.get(item.ask_if["item"])
    return earlier is not None and str(earlier) in {str(c) for c in item.ask_if["in"]}


if __name__ == "__main__":
    for target in sys.argv[1:]:
        loaded = load(target)
        print(f"{target}: 正常,共 {len(loaded.items)} 題(來源:{loaded.source['name']})")
