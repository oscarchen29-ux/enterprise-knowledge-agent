# -*- coding: utf-8 -*-
"""把紀錄檔整理成表格:各做法的 top-k 正確率、成對比較、問診過程的統計。

用法:
    # 出表(每兩個做法之間都會成對比較)
    python -m amie_lite.report table amie_lite/runs/test_plain.jsonl amie_lite/runs/test_cot.jsonl \
           --judge amie_lite/runs/judge_gemma.json --out amie_lite/runs/report.md

    # 輸出人工抽查表(看不到模型的判定),human 欄留空給人填 y 或 n
    python -m amie_lite.report audit amie_lite/runs/test_plain.jsonl amie_lite/runs/test_cot.jsonl \
           --judge amie_lite/runs/judge_gemma.json --out amie_lite/runs/audit.csv

    # 填完之後,算模型判定與人工的一致程度
    python -m amie_lite.report agreement amie_lite/runs/audit.csv

讀表時要記得:
    - 失敗的病例(連線中斷、模型回空)算成沒命中,不從分母拿掉。
    - 主要指標是 top-3;其他 k 只供參考。檢定很多次時,碰巧有一個 p < 0.05 並不稀奇。
    - 「模型判定」的數字取決於評分模型判得準不準,要搭配人工抽查的結果一起看。
    - 「字面比對」同義詞一律算錯,是保守的下限。
    - 自我對弈「重來」那一欄:評論者知道正確診斷時,重來的正確率是洩題,不是成績。
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import random
import sys

from . import cases as C
from . import judge as J
from .run import read_records
from .score import (KS, MAX_DDX, PRIMARY_K, format_p, lexical_rank, mcnemar, paired_bootstrap, tokens,
                    wilson)

LEAK_NOTE = "同一病例重來,評論者知道正確診斷:這是洩題,不是成績"
REPLAY_NOTE = "同一病例重來,醫師看得到上一次的完整對話與回饋:不是新病例上的成績"
FAILED_ROW = {"ddx": [], "lexical_rank": None, "failed": True}


def conditions(path: str) -> list[dict]:
    """把一個紀錄檔拆成一個或兩個「做法」。

    每個做法:{name, note, meta, rows: {病例編號: 一場問診}}。
    只留下 error 紀錄的病例也放進 rows(failed=True、清單為空),之後算成沒命中。
    """
    records = read_records(path)
    name = os.path.splitext(os.path.basename(path))[0]
    meta = records[0] if records and records[0].get("type") == "meta" else {}
    finished, failed = {}, {}
    for record in records:
        if record.get("type") == "error":
            failed[record["case_id"]] = record
        elif record.get("type") in ("case", "selfplay"):
            finished[record["case_id"]] = record
    failed = {cid: r for cid, r in failed.items() if cid not in finished}
    # 舊格式的 error 紀錄沒有 gold:依病例編號從病例檔補上(編號是固定的)。
    known = {case.id: case.diagnosis for case in C.load()}
    failed_rows = {cid: {**FAILED_ROW, "gold": r.get("gold") or known.get(cid, "")} for cid, r in failed.items()}

    if meta.get("command") == "selfplay" or any(r.get("type") == "selfplay" for r in finished.values()):
        sees_truth = meta.get("config", {}).get("critic_sees_truth", True)
        out = []
        for part, label in (("first", "第一次"), ("second", "重來")):
            rows = {cid: {**r[part], "gold": r["gold"]} for cid, r in finished.items()}
            rows.update(failed_rows)
            note = "" if part == "first" else (LEAK_NOTE if sees_truth else REPLAY_NOTE)
            out.append({"name": f"{name}#{label}", "note": note, "meta": meta, "rows": rows})
        return out
    return [{"name": name, "note": "", "meta": meta, "rows": {**finished, **failed_rows}}]


def without(cond: dict, case_ids) -> dict:
    return {**cond, "rows": {cid: row for cid, row in cond["rows"].items() if cid not in case_ids}}


def ranks(cond: dict, pairs: dict | None) -> dict[str, int | None]:
    """每個病例的名次。pairs 為 None 時用字面比對,否則用模型判定。失敗的病例是 None。"""
    if pairs is None:
        # 不用紀錄裡存的 lexical_rank,每次依清單重算:比對規則修正之後,舊紀錄也照新規則算。
        return {cid: lexical_rank(row["gold"], row["ddx"]) for cid, row in cond["rows"].items()}
    return {cid: J.judged_rank(pairs, row["gold"], row["ddx"]) for cid, row in cond["rows"].items()}


def _pct(hits: int, n: int) -> str:
    if n == 0:
        return "—"
    low, high = wilson(hits, n)
    return f"{100 * hits / n:.1f}% ({100 * low:.0f}–{100 * high:.0f})"


def _k_label(k: int) -> str:
    return f"top-{k}(主要)" if k == PRIMARY_K else f"top-{k}"


def settings_table(conds: list[dict]) -> list[str]:
    lines = ["| 做法 | 病例 | 模型 | 醫師 | 回合上限 | 心得 | 完成 | 失敗 |", "|---|---|---|---|---|---|---|---|"]
    for cond in conds:
        config, model = cond["meta"].get("config", {}), cond["meta"].get("model", {})
        failed = sum(1 for r in cond["rows"].values() if r.get("failed"))
        lines.append(f"| {cond['name']} | {config.get('split', '?')} | {model.get('model', '?')} | "
                     f"{config.get('doctor', '?')} | {config.get('max_turns', '?')} | "
                     f"{len(config.get('lessons') or [])} 條 | {len(cond['rows']) - failed} | {failed} |")
    return lines


def setting_warnings(conds: list[dict]) -> list[str]:
    """做法之間不該不同的設定如果不同,要講出來;否則差別可能來自設定,不是做法。"""
    warnings = []
    for label, pick in (("模型或取樣設定", lambda m: json.dumps(m.get("model", {}), sort_keys=True)),
                        ("回合上限", lambda m: m.get("config", {}).get("max_turns")),
                        ("病例檔版本", lambda m: m.get("data_sha256")),
                        ("病例(開發用 / 測試用)", lambda m: m.get("config", {}).get("split"))):
        if len({pick(c["meta"]) for c in conds}) > 1:
            warnings.append(f"- **{label}不一致**:這些做法不是在同一組設定下跑的,彼此的數字不能直接比較。")
    return warnings


def accuracy_table(conds: list[dict], pairs: dict | None) -> list[str]:
    lines = ["| 做法 | 病例數 | " + " | ".join(_k_label(k) for k in KS) + " |",
             "|---|---|" + "---|" * len(KS)]
    for cond in conds:
        values = list(ranks(cond, pairs).values())
        cells = [_pct(sum(1 for r in values if r is not None and r <= k), len(values)) for k in KS]
        lines.append(f"| {cond['name']} | {len(values)} | " + " | ".join(cells) + " |")
    return lines


_CASES: dict[str, C.Case] = {}


def _patient_named(case_id: str, row: dict) -> bool:
    """依對話紀錄重算「病人在醫師之前說出診斷」(規則可能比紀錄寫入時新)。"""
    from .dialogue import Turn
    from .run import patient_named_diagnosis
    if not _CASES:
        _CASES.update({case.id: case for case in C.load()})
    case = _CASES.get(case_id)
    if case is None or "turns" not in row:
        return bool(row.get("patient_named_diagnosis"))
    return patient_named_diagnosis(case, [Turn(t["speaker"], t["text"]) for t in row["turns"]])


def process_table(conds: list[dict]) -> list[str]:
    lines = ["| 做法 | 醫師平均回合 | 主持人結束 / 達上限 | 清單不足 10 項 | 病人說出診斷 | 設定夾有檢查所見 | 被截過的訊息 | 每例平均呼叫 | 每例平均秒 |",
             "|---|---|---|---|---|---|---|---|---|"]
    for cond in conds:
        rows = [r for r in cond["rows"].values() if not r.get("failed")]
        n = len(rows) or 1
        turns = sum(r["doctor_turns"] for r in rows) / n
        by_moderator = sum(1 for r in rows if r["ended_by"] == "moderator")
        short = sum(1 for r in rows if len(r["ddx"]) < MAX_DDX)
        named = sum(1 for cid, r in cond["rows"].items() if not r.get("failed") and _patient_named(cid, r))
        exam = sum(1 for cid, r in cond["rows"].items() if cid in C.EXAM_IN_SHEET)
        trimmed = sum(r.get("trimmed_turns", 0) for r in rows)
        calls = sum(sum(v["calls"] for v in r.get("usage", {}).values()) for r in rows) / n
        secs = [r["sec"] for r in rows if r.get("sec") is not None]
        sec = f"{sum(secs) / len(secs):.0f}" if secs else "—"
        lines.append(f"| {cond['name']} | {turns:.1f} | {by_moderator} / {len(rows) - by_moderator} | "
                     f"{short} | {named} | {exam} | {trimmed} | {calls:.0f} | {sec} |")
    return lines


def paired_table(conds: list[dict], pairs: dict | None) -> tuple[list[str], list[str]]:
    """每兩個做法之間的成對比較。回傳(表格, 附註)。"""
    lines = ["| 比較(B 對 A) | k | 共同病例 | 只有 A 命中 | 只有 B 命中 | B − A(95% 區間) | p |",
             "|---|---|---|---|---|---|---|"]
    remarks = []
    all_ranks = [ranks(c, pairs) for c in conds]
    for i in range(len(conds)):
        for j in range(i + 1, len(conds)):
            a_cond, b_cond, a_ranks, b_ranks = conds[i], conds[j], all_ranks[i], all_ranks[j]
            title = f"{b_cond['name']} 對 {a_cond['name']}"
            shared = sorted(set(a_ranks) & set(b_ranks))
            if not shared:
                remarks.append(f"- {title}:沒有共同的病例,無法比較。")
                continue
            if len(shared) < len(a_ranks) or len(shared) < len(b_ranks):
                remarks.append(f"- {title}:只比較兩邊都有的 {len(shared)} 例"
                               f"(A 有 {len(a_ranks)} 例、B 有 {len(b_ranks)} 例),"
                               "所以這裡的差距不等於上面兩列正確率相減。")
            groups = [C.group_key(a_cond["rows"][cid]["gold"]) for cid in shared]
            for k in KS:
                a = [a_ranks[c] is not None and a_ranks[c] <= k for c in shared]
                b = [b_ranks[c] is not None and b_ranks[c] <= k for c in shared]
                test = mcnemar(a, b)
                low, high = paired_bootstrap(a, b, groups)
                diff = (sum(b) - sum(a)) / len(shared)
                lines.append(f"| {title} | {_k_label(k)} | {len(shared)} | {test['only_a']} | {test['only_b']} | "
                             f"{100 * diff:+.1f} ({100 * low:+.1f} ~ {100 * high:+.1f}) | {format_p(test['p'])} |")
    return lines, remarks


PAIRED_NOTES = [
    f"- 主要指標是 top-{PRIMARY_K};其餘的 k 只供參考。表中每一列都是一次檢定,沒有做多重比較校正:"
    "列數愈多,碰巧出現 p < 0.05 的機會愈高。",
    "- p 是 McNemar 精確檢定;區間是以疾病組為單位重抽的 bootstrap(同一個病的病例不獨立)。"
    "兩者算法不同,在 0.05 附近可能一個顯著、一個不顯著,這時應視為沒有定論。",
    "- 約 150 個病例時,這個檢定大致只偵測得到 10 個百分點以上的差距。"
    "p > 0.05 的意思是「沒有顯示出差別」,不是「證明沒有差別」;請以差距的區間為主要結果。",
]


def build_report(paths: list[str], judge_path: str | None, exclude_exam: bool = False) -> str:
    conds = [c for path in paths for c in conditions(path)]
    pairs = J.load_pairs(judge_path) if judge_path else None
    out = []
    if exclude_exam:
        removed = [sum(1 for cid in c["rows"] if cid in C.EXAM_IN_SHEET) for c in conds]
        conds = [without(c, C.EXAM_IN_SHEET) for c in conds]
        out += ["> 已排除病人設定裡夾有檢查所見的病例(清單見 cases.EXAM_IN_SHEET,整個資料集共 "
                f"{len(C.EXAM_IN_SHEET)} 例)。各做法實際排除:"
                + "、".join(f"{c['name']} {n} 例" for c, n in zip(conds, removed)) + "。", ""]
    out += ["## 各做法的設定", "", *settings_table(conds), "", *setting_warnings(conds), "",
            "失敗的病例(連線中斷、模型回空)在以下各表都算成沒命中。", ""]
    if pairs is not None:
        out += ["## 正確率:模型判定(括號內為 95% 信賴區間)", "", *accuracy_table(conds, pairs), ""]
        unreadable = sum(1 for cond in conds for row in cond["rows"].values() for item in row["ddx"]
                         if pairs.get(J.key(row["gold"], item), {}).get("verdict") == J.UNREADABLE)
        if unreadable:
            out += [f"評分模型有 {unreadable} 項的回答讀不出是或否,這些都當成不符。數量多的話,上表會低估正確率。", ""]
    out += ["## 正確率:字面比對(保守下限)", "", *accuracy_table(conds, None), ""]
    out += ["## 問診過程(只算完成的病例)", "", *process_table(conds), ""]
    if len(conds) > 1:
        label = "模型判定" if pairs is not None else "字面比對"
        table, remarks = paired_table(conds, pairs)
        out += [f"## 成對比較({label})", "", *table, "", *remarks, *PAIRED_NOTES, ""]
    notes = [f"- {c['name']}:{c['note']}" for c in conds if c["note"]]
    if notes:
        out += ["## 注意", "", *notes, ""]
    return "\n".join(out)


# ---------------------------------------------------------------------------
# 人工抽查
# ---------------------------------------------------------------------------

# 很多病名都有的字:共有這些字不代表兩個病相近。
_GENERIC = frozenset("""disease disorder syndrome acute chronic infection primary secondary deficiency
    congenital benign malignant tumor cancer carcinoma failure injury rupture induced related
    associated idiopathic severe recurrent unspecified""".split())


def _near_miss(entry: dict) -> bool:
    """預測與正確診斷有沒有共同的實詞(不算 disease、syndrome 這類通用字)。
    有的話,這一對比較可能是模型判錯的地方。"""
    shared = set(tokens(entry["gold"])) & set(tokens(entry["predicted"]))
    return any(len(word) >= 5 and word not in _GENERIC for word in shared)


def audit_rows(paths: list[str], pairs: dict, size: int, seed: int = 0) -> list[dict]:
    """抽出要人工核對的(正確診斷, 預測診斷)。只抽由模型判定的;字面相同的不用核對。

    模型判「符合」的很少、判「不符」的很多,而且「不符」的絕大多數是一眼就知道不同的病。
    隨機抽的話幾乎抽不到值得看的。所以:
        一半抽模型判「符合」的(看它有沒有把不該算對的算對);
        另一半抽模型判「不符」的,其中優先抽與正確診斷有共同字詞的(看它有沒有漏判)。
    """
    used = {}
    for path in paths:
        for record in read_records(path):
            for ddx in J.ddx_lists(record):
                for item in ddx:
                    k = J.key(record["gold"], item)
                    entry = pairs.get(k)
                    if entry and entry["by"] == "model":
                        used[k] = entry
    rng = random.Random(seed)
    ordered = sorted(used.values(), key=lambda e: (e["gold"], e["predicted"]))
    yes = [e for e in ordered if e["verdict"] == J.YES]
    near = [e for e in ordered if e["verdict"] != J.YES and _near_miss(e)]
    far = [e for e in ordered if e["verdict"] != J.YES and not _near_miss(e)]
    for group in (yes, near, far):
        rng.shuffle(group)
    half = size // 2
    chosen_yes = yes[:half]
    chosen = chosen_yes + (near + far)[:size - len(chosen_yes)]
    rng.shuffle(chosen)
    return [{"id": str(n), "gold": e["gold"], "predicted": e["predicted"], "judge": e["verdict"],
             "near_miss": e["verdict"] != J.YES and _near_miss(e)} for n, e in enumerate(chosen, start=1)]


def write_audit(rows: list[dict], out: str) -> None:
    """寫出抽查表與對照檔。抽查表上沒有模型的判定:先看到模型怎麼判,人的判斷會被帶著走。

    對照檔記著每一列的正確答案,和抽查表是一對。已經有人填過的抽查表、或落單的對照檔,都不覆寫:
    對照檔一旦被新的抽樣蓋掉,舊抽查表填的內容就對不上了。
    """
    key_path = out + ".key.json"
    filled = False
    if os.path.exists(out):
        with open(out, encoding="utf-8-sig", newline="") as handle:
            filled = any((r.get("human") or "").strip() for r in csv.DictReader(handle))
    if filled:
        raise SystemExit(f"{out} 已經有人工填寫的內容,不覆寫。請換一個 --out 檔名"
                         "(舊的抽查表和它的 .key.json 要放在一起,不要分開搬動)。")
    if os.path.exists(key_path) and not os.path.exists(out):
        raise SystemExit(f"{key_path} 已存在,但找不到對應的抽查表(可能被搬走了)。"
                         "不覆寫這個對照檔;請換一個 --out 檔名。")
    with open(out, "w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=["id", "gold", "predicted", "human"])
        writer.writeheader()
        writer.writerows({"id": r["id"], "gold": r["gold"], "predicted": r["predicted"], "human": ""} for r in rows)
    with open(key_path, "w", encoding="utf-8") as handle:
        json.dump({r["id"]: {"judge": r["judge"], "near_miss": r["near_miss"],
                             "gold": r["gold"], "predicted": r["predicted"]} for r in rows},
                  handle, ensure_ascii=False, indent=1)


def agreement(path: str) -> str:
    key_path = path + ".key.json"
    if not os.path.exists(key_path):
        return f"找不到對照檔 {key_path}。抽查表和它的 .key.json 必須放在同一個資料夾、檔名對應。"
    with open(key_path, encoding="utf-8") as handle:
        answers = json.load(handle)
    with open(path, encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        if not {"id", "gold", "predicted", "human"} <= set(reader.fieldnames or ()):
            return f"{path} 的欄位不對(需要 id、gold、predicted、human 四欄;另存時請維持逗號分隔)。"
        raw = [{k: (v or "").strip() for k, v in r.items() if k} for r in reader]
    rows, other, mismatched = [], 0, 0
    for r in raw:
        human = r.get("human", "").lower()
        if not human:
            continue
        answer = answers.get(r.get("id", ""))
        # 抽查表的內容要和對照檔是同一批;對不上表示對照檔被別次的抽樣蓋掉了。
        if answer is None or (answer.get("gold"), answer.get("predicted")) != (r.get("gold"), r.get("predicted")):
            mismatched += 1
        elif human in ("y", "n"):
            rows.append((answer, human))
        else:
            other += 1
    if mismatched:
        return (f"{path} 有 {mismatched} 列和對照檔對不上(對照檔可能屬於另一次抽樣)。"
                "沒有計算一致程度,以免算出錯的數字。")
    if not rows:
        return "抽查表的 human 欄還沒有填(請填 y 或 n)。" + (f"有 {other} 列填的不是 y 或 n。" if other else "")
    said_yes = [(a, h) for a, h in rows if a["judge"] == J.YES]
    said_no = [(a, h) for a, h in rows if a["judge"] != J.YES]
    near_no = [(a, h) for a, h in said_no if a.get("near_miss")]
    lines = [f"已核對 {len(rows)} 對(模型判「符合」的 {len(said_yes)} 對,判「不符」的 {len(said_no)} 對)。"]
    if other:
        lines.append(f"另有 {other} 列填的不是 y 或 n,沒有計入。")
    lines += [
        f"模型判「符合」而人工也認為符合:{_pct(sum(1 for _, h in said_yes if h == 'y'), len(said_yes))}",
        f"模型判「不符」而人工也認為不符:{_pct(sum(1 for _, h in said_no if h == 'n'), len(said_no))}",
        f"  其中與正確診斷有共同字詞的 {len(near_no)} 對:{_pct(sum(1 for _, h in near_no if h == 'n'), len(near_no))}",
        "這兩個比例要分開看,不能合成一個整體一致率(兩種是分開抽的,比例與實際不同)。",
        "第二個比例偏樂觀:多數「不符」是一眼可辨的不同疾病。它不能當成模型的漏判率,"
        "也看不出模型有沒有偏好某一個做法的用詞。",
    ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="python -m amie_lite.report")
    sub = parser.add_subparsers(dest="command", required=True)
    table = sub.add_parser("table", help="正確率與成對比較")
    table.add_argument("files", nargs="+")
    table.add_argument("--judge", help="judge.py 的快取檔;不給就只出字面比對")
    table.add_argument("--exclude-exam-cases", action="store_true",
                       help="排除病人設定裡夾有檢查所見的病例,確認結論不靠它們")
    table.add_argument("--out", help="把報表寫成 UTF-8 的檔案(在 PowerShell 用 > 導向會變亂碼)")
    audit = sub.add_parser("audit", help="輸出人工抽查表")
    audit.add_argument("files", nargs="+")
    audit.add_argument("--judge", required=True)
    audit.add_argument("--out", required=True)
    audit.add_argument("--size", type=int, default=120)
    agree = sub.add_parser("agreement", help="依填好的抽查表算一致程度")
    agree.add_argument("file")
    args = parser.parse_args(argv)

    from .run import safe_console
    safe_console()
    if args.command == "table":
        text = build_report(args.files, args.judge, args.exclude_exam_cases)
        if args.out:
            with open(args.out, "w", encoding="utf-8") as handle:
                handle.write(text + "\n")
            print(f"已寫出 {args.out}")
        else:
            print(text)
    elif args.command == "audit":
        rows = audit_rows(args.files, J.load_pairs(args.judge), args.size)
        write_audit(rows, args.out)
        print(f"已寫出 {len(rows)} 對到 {args.out}(對照檔 {args.out}.key.json,填寫前請不要打開)。"
              "請在 human 欄填 y(同一個診斷,或預測是它更具體的形式)或 n。")
    else:
        print(agreement(args.file))


if __name__ == "__main__":
    main()
