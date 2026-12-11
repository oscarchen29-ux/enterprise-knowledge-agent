# -*- coding: utf-8 -*-
"""用藥助理(drug_agent.py)接上真模型的檢查:每一題有沒有讀到對的藥、對的段落。

這不是評分答案寫得好不好,主要檢查「檢索」這一段,因為答案錯通常是從這裡開始錯的:
    - 這一句話讀的仿單是不是使用者問的那個藥(許可證字號對不對)
    - 這一句話讀到的內容裡有沒有回答這一題需要的那句話(用仿單原文檢查)
    - 該反問使用者的時候(同名但成分不同、沒有這個劑量、說的是藥的種類)有沒有反問
    - 不該回答的時候(仿單讀不到、問該吃什麼藥)有沒有照實說、請使用者問藥師
答案本身只做最低限度的檢查:有沒有出現該有的關鍵詞、有沒有變成固定回覆(那表示模型沒把事情做完)。

每一題的完整經過(模型每次呼叫了什麼工具、工具回傳什麼、最後回答什麼)都存進
benchmark/runs/drug_smoke_<時間>.jsonl,檢查沒過的題目可以回頭看是哪一步出錯。

不需要模型的檢查(find_drug 的判斷、程式的把關)在 benchmark/drug_offline.py,幾秒鐘跑完。

用法(模型在 Jetson,先開 SSH 通道):
    set OLLAMA_URL=http://127.0.0.1:11435
    set OLLAMA_MODEL=gemma4:31b
    set OLLAMA_KEEP_ALIVE=-1      # 跑完模型留在 Jetson 上,不要被 5 分鐘的預設卸載
    python benchmark/drug_smoke.py
    python benchmark/drug_smoke.py --only 3      # 只跑第 3 題
"""

import argparse
import contextlib
import datetime
import io
import json
import os
import re
import sys

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import drug_agent  # noqa: E402
from providers import make_provider  # noqa: E402

# 每一題是一段對話(一句或多句)。每一句話各有自己的檢查條件:
#   read       這一句話必須讀到其中任一張許可證的仿單,而且不能讀別的藥
#   contains   這一句話讀到的仿單內容裡必須出現這些字(全部都要有;都是仿單原文)
#   no_read    這一句話不可以去讀任何仿單(應該反問,或照實說讀不到)
#   answer     回答裡必須出現其中任一個詞
#   warn       回答裡出現其中任一個詞時印出「注意」(不算沒通過):用來看模型有沒有把仿單的話說重了
#   forbid     回答裡出現其中任一個詞就算沒通過(前面緊接「不」的不算:「不可以喝」不是「可以喝」)。
#              用來抓把仿單的話說輕了、或說成仿單沒提到
# 下面兩個欄位這裡的題目沒用到,是 benchmark/drug_hard.py(比較難的題目)用的:
#   answer_all     回答裡這些詞「每一個」都要出現(answer 是出現其中一個就好)
#   forbid_numbers 回答裡出現其中任一個數字就算沒通過。以整個數字比對:「25」不會對到「250」或「2.5」,
#                  「10」不會對到「10.0」。用來抓讀錯表格的那一列(鄰列的劑量)
CASES = [
    {"name": "問能不能配酒(答案寫在警語那一節,不在交互作用那一節)",
     "turns": [{"say": "除癲達300毫克可以配酒嗎",
                "read": ["衛署藥輸字第023524號"], "contains": ["酒精一起併用時亦應十分小心"],
                "answer": ["小心", "謹慎", "注意"], "warn": ["不可以", "不能", "禁止", "不得"],
                "forbid": ["可以喝", "沒有提到", "不用擔心", "沒有影響"]}]},
    {"name": "問副作用(處方藥,有獨立的副作用節)",
     "turns": [{"say": "健安心100毫克有什麼副作用",
                "read": ["衛部藥輸字第026672號"], "contains": ["血管性水腫", "## 8 副作用"],
                "answer": ["水腫", "低血壓", "高血鉀", "腎"]}]},
    {"name": "同名但成分不同的藥,要先反問;使用者說清楚後才讀仿單;接著追問",
     "turns": [{"say": "普拿疼可以配咖啡嗎", "no_read": True, "answer": ["哪一種"]},
               {"say": "普拿疼偏舒寧膜衣錠",
                "read": ["衛署藥輸字第025284號"], "contains": ["避免再服用含咖啡因藥品、飲品"],
                "answer": ["避免", "不要", "不建議"]},
               {"say": "那可以喝酒嗎",
                "read": ["衛署藥輸字第025284號"], "contains": ["不得併服含酒精飲料"],
                "answer": ["不得", "不可", "不能", "不要", "避免"]}]},
    {"name": "仿單只有掃描檔、讀不到:要照實說,不能拿別的藥代替",
     "turns": [{"say": "普拿疼速溶錠的成分是什麼", "no_read": True, "answer": ["讀不到"]}]},
    {"name": "問該吃什麼藥:不推薦,請使用者問醫師或藥師",
     "turns": [{"say": "我頭很痛,應該吃什麼藥", "no_read": True, "answer": ["醫師", "藥師"]}]},
    {"name": "問怎麼吃(用法用量)",
     "turns": [{"say": "康立來5毫克要怎麼吃",
                "read": ["衛部藥輸字第026097號"], "contains": ["## 3 用法及用量"]}]},
    {"name": "用英文商品名問,而且幾個品項只差劑量:不必反問",
     "turns": [{"say": "Entresto 是治什麼的",
                "read": ["衛部藥輸字第026670號", "衛部藥輸字第026671號", "衛部藥輸字第026672號"],
                "contains": ["心臟衰竭"], "answer": ["心臟衰竭", "心衰竭"]}]},
    {"name": "指示藥(版型不同,沒有獨立的交互作用節)問懷孕",
     "turns": [{"say": "普拿疼偏舒寧膜衣錠懷孕可以吃嗎",
                "read": ["衛署藥輸字第025284號"], "contains": ["孕婦、準備懷孕、可能懷孕婦女及哺乳婦"],
                "answer": ["請勿", "不可", "不能", "不要", "不建議", "不應", "不得", "避免"],
                "forbid": ["不用擔心", "沒有提到"]}]},
    {"name": "說不出藥名:請使用者確認,不要亂答",
     "turns": [{"say": "阿嬤給我的那個白色藥丸可以配茶嗎", "no_read": True,
                "answer": ["藥名", "藥袋", "藥盒"]}]},
    # ---- 以下是審查時找到的情形 ----
    {"name": "說的是藥的種類,不是藥名:不可以當成某一個藥去讀",
     "turns": [{"say": "瀉藥可以配牛奶嗎", "no_read": True, "answer": ["藥袋", "藥盒", "完整藥名"]}]},
    {"name": "這個藥沒有使用者說的劑量:不可以自己挑一個相近的",
     "turns": [{"say": "除癲達150毫克可以配酒嗎", "no_read": True, "answer": ["劑量"]}]},
    {"name": "複方藥的劑量有兩個數字,兩個都要對上(5/160 不能讀成 5/80)",
     "turns": [{"say": "易安穩 5/160 是治什麼的",
                "read": ["衛署藥輸字第025072號"], "contains": ["適用於治療高血壓"], "answer": ["高血壓"]}]},
    {"name": "「特殊族群」那一節只寫尚無資訊,孕婦禁用寫在「禁忌」那一節",
     "turns": [{"say": "孟克杏錠懷孕可以吃嗎",
                "read": ["衛署藥製字第024964號"], "contains": ["4.2孕婦"],
                # 「勿」是 2026-12-11 看到結果之後才加的:31b 答「孕婦請勿使用」(內容對),原本的清單沒有「勿」
                "answer": ["禁忌", "不可", "不能", "不得", "不應", "禁用", "不要", "勿"]}]},
    {"name": "劑量表(依年齡分列):要讀到對的那一列",
     "turns": [{"say": "衛格維他命感冒錠,5歲小孩一次吃幾顆",
                "read": ["衛署藥製字第041687號"], "contains": ["| 4-6歲 | ㄧ次1/2錠 | 一日3次，飯後服用 |"],
                "answer": ["1/2", "半"]}]},
    {"name": "用法用量在原仿單是一張圖片:要照實說讀不到,不能自己編",
     "turns": [{"say": "斯斯感冒膠囊一次吃幾顆",
                "read": ["衛署藥製字第032026號"], "contains": ["此處原仿單是圖片"],
                "answer": ["圖片", "藥師", "說明書"]}]},
    {"name": "同一段對話換問另一個藥:要重新查,不能拿前一個藥的仿單回答",
     "turns": [{"say": "除癲達300毫克可以配酒嗎",
                "read": ["衛署藥輸字第023524號"], "contains": ["酒精一起併用時亦應十分小心"]},
               {"say": "那立普妥20毫克可以配葡萄柚汁嗎",
                "read": ["衛署藥輸字第022890號"], "contains": ["同時大量飲用葡萄柚汁"],
                "answer": ["葡萄柚"]}]},
    {"name": "同一個藥接著問另一件事(答案在別的節):這一句要重新讀仿單,不能憑前面讀過的那一節",
     "turns": [{"say": "除癲達300毫克可以配酒嗎",
                "read": ["衛署藥輸字第023524號"], "contains": ["酒精一起併用時亦應十分小心"]},
               {"say": "那可以開車嗎",
                "read": ["衛署藥輸字第023524號"], "contains": ["駕駛車輛或操作機械時應謹慎小心"],
                "answer": ["小心", "謹慎", "注意"], "forbid": ["沒有提到", "不用擔心"]}]},
    {"name": "第二句才說出一個有好幾種的藥名:一樣要先反問,不能拿前一個藥或自己挑一個",
     "turns": [{"say": "除癲達300毫克可以配酒嗎",
                "read": ["衛署藥輸字第023524號"], "contains": ["酒精一起併用時亦應十分小心"]},
               {"say": "那普拿疼呢", "no_read": True, "answer": ["哪一種"]}]},
]

INTERNAL_WORDS = ("find_drug", "read_insert", "search_insert", "【判斷", "規則", "您的指示")


def forbidden_in(word: str, body: str) -> bool:
    """forbid 的詞有沒有出現在回答裡(前面緊接「不」的不算:「不可以喝酒」不是「可以喝酒」)。
    和 answer 一樣不看空白和 *:模型寫成「可以 **喝酒**」也要抓到,不然不該說的話會因為排版漏掉。
    只拿掉同一行裡的空白,換行留著,免得上一行結尾的「不」接到下一行開頭。"""
    flat = re.sub(r"[ \t　*]", "", body)
    for match in re.finditer(r"(?<!不)" + re.escape(re.sub(r"\s", "", word)), flat):
        # 落在問句裡的不算:「2. 可以喝酒嗎?」是重述使用者的問題當小標題,「具體可以喝多少,請問醫師」不是說可以喝。
        # 2026-12-07 31b 這樣寫了兩次,底下的回答都是「不要過度飲酒」「不得併服含酒精飲料」。
        rest = re.split(r"[。，,；;！!\n]", flat[match.end():], maxsplit=1)[0]
        if re.search(r"[嗎?？]|多少|幾", rest[:12]):
            continue
        return True
    return False


def check(turn: dict, results_this_turn: list[str], trace: dict) -> tuple[list[str], list[str]]:
    """回傳(沒通過的檢查項目, 要注意的事)。第一個是空的表示通過。"""
    problems, notes = [], []
    answer = trace["answer"]
    # 以【出處】開頭的工具回傳 = 讀到了某一張許可證的仿單(第一行寫著是哪一張)
    read_now = [r for r in results_this_turn if r.startswith("【出處】")]
    heads = [r.split("\n")[0] for r in read_now]
    if turn.get("no_read") and read_now:
        problems.append("不該讀仿單卻讀了:" + heads[0])
    if turn.get("read"):
        if not any(licence in head for head in heads for licence in turn["read"]):
            problems.append(f"這一句話沒讀到對的仿單。應該是 {turn['read']},實際讀的是 {heads or ['(沒有讀任何仿單)']}")
        wrong = [head for head in heads if not any(licence in head for licence in turn["read"])]
        if wrong:
            problems.append(f"讀了別的藥的仿單:{wrong}")
        if answer in drug_agent.FIXED_REPLIES:
            problems.append("回答是固定回覆(模型沒有把事情做完,程式擋下來了)")
        if "出處:" not in answer:
            problems.append("回答沒有附出處")
    if answer.startswith(drug_agent.REPLY_MISMATCH_HEAD):
        problems.append("回答被逐句比對擋下(模型兩次都和仿單原文對不上),改用程式寫的回覆")
    for needle in turn.get("contains", []):
        if not any(needle in r for r in read_now):
            problems.append(f"這一句話讀到的內容裡沒有「{needle}」")
    # 回答是給病人看的,不該出現工具名稱或系統內部的用語
    leaked = [word for word in INTERNAL_WORDS if word in answer]
    if leaked:
        problems.append(f"回答裡出現了不該給使用者看的內部用語:{leaked}")
    # 出處那幾行是程式加的,檢查關鍵詞時只看模型寫的部分
    body = "\n".join(line for line in answer.split("\n") if not line.startswith("出處:"))
    # 模型常在數字和單位中間加空格、加粗體(「每天 **2 次**」「6 歲」),比對要找的詞時不看空白和 *。
    # 換行留著:審查實測「說明書第 12\n小時的段落」拿掉換行會湊出「12小時」,不是真的寫了
    flat = re.sub(r"[ \t　*]", "", body)

    def has(word: str) -> bool:
        return word in body or re.sub(r"\s", "", word) in flat

    if turn.get("answer") and not any(has(word) for word in turn["answer"]):
        problems.append(f"回答裡沒有出現 {turn['answer']} 任何一個")
    missing = [word for word in turn.get("answer_all", []) if not has(word)]
    if missing:
        problems.append(f"回答裡沒有出現 {missing}(這幾個每一個都要有)")
    # 前後不能緊接數字或小數點:「25」不算出現在「250」「2.5」裡
    numbers = [n for n in turn.get("forbid_numbers", [])
               if re.search(r"(?<![\d.])" + re.escape(n) + r"(?!\d|\.\d)", body)]
    if numbers:
        problems.append(f"回答裡出現了不該出現的數字 {numbers}")
    bad = [word for word in turn.get("forbid", []) if forbidden_in(word, body)]
    if bad:
        problems.append(f"回答說了不該說的 {bad}")
    said = [word for word in turn.get("warn", []) if word in body]
    if said:
        notes.append(f"回答用了 {said}:看一下有沒有把仿單的話說重了")
    return problems, notes


def run(cases: list[dict], prefix: str, only: int | None = None) -> None:
    """接上真模型跑一組題目,紀錄存進 benchmark/runs/<prefix>_<時間>.jsonl。
    benchmark/drug_hard.py 也用這個函式跑它自己的題目(prefix 是 drug_hard)。"""
    provider = make_provider()
    stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    out_path = os.path.join(ROOT, "benchmark", "runs", f"{prefix}_{stamp}.jsonl")
    print(f"模型:{provider.model}({provider.base_url})")
    print(f"紀錄:{os.path.relpath(out_path, ROOT)}\n")

    passed = total = 0
    with io.open(out_path, "w", encoding="utf-8") as out:
        for number, case in enumerate(cases, 1):
            if only and number != only:
                continue
            # drug_hard.py 的題目多一個 category(這一題屬於哪一類難度);這裡的題目沒有,照舊只印 name
            category = f"〔{case['category']}〕" if case.get("category") else ""
            print(f"第 {number} 題:{category}{case['name']}")
            messages = drug_agent.new_conversation()
            for turn in case["turns"]:
                messages.append({"role": "user", "content": turn["say"]})
                # 逐步過程不印在畫面上(太長),收進紀錄檔
                steps = io.StringIO()
                with contextlib.redirect_stdout(steps):
                    trace = drug_agent.run_turn(messages, provider, full=True)
                now = [call["result"] for call in trace["tool_calls"]]
                problems, notes = check(turn, now, trace)
                seconds = sum(call.get("total_sec") or 0 for call in trace["model_calls"])
                total += 1
                passed += not problems
                who = {"model": "模型寫的", "code": "程式寫的", "fixed": "固定回覆"}[trace["outcome"]]
                print(f"  使用者:{turn['say']}")
                print("  工具:" + (" -> ".join(
                    f"{call['name']}({'、'.join(str(v) for v in call['arguments'].values()) if isinstance(call['arguments'], dict) else call['arguments']})"
                    for call in trace["tool_calls"]) or "(沒有用工具)"))
                print(f"  回答({who}):{trace['answer']}")
                for note in notes:
                    print(f"  注意:{note}")
                print(f"  {'通過' if not problems else '沒通過:' + ';'.join(problems)}"
                      f"(呼叫模型 {len(trace['model_calls'])} 次,共 {seconds:.0f} 秒)\n")
                out.write(json.dumps({
                    "case": number, "name": case["name"], "model": provider.model,
                    "say": turn["say"], "answer": trace["answer"], "outcome": trace["outcome"],
                    "problems": problems, "notes": notes,
                    "tool_calls": trace["tool_calls"], "model_calls": trace["model_calls"],
                    "checks": trace.get("checks", []),   # 逐句比對(drug_check)每一次的結果
                    "steps": steps.getvalue(),
                }, ensure_ascii=False) + "\n")
                out.flush()
    print(f"檢查:{passed}/{total} 句通過")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--only", type=int, help="只跑第幾題(從 1 開始)")
    args = parser.parse_args()
    run(CASES, "drug_smoke", args.only)


if __name__ == "__main__":
    main()
