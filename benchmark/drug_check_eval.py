# -*- coding: utf-8 -*-
"""量「逐句比對」(drug_check)本身準不準:該抓的抓到幾個、不該抓的誤抓幾個。

為什麼要另外量:drug_hard / drug_smoke 量的是整個助理答得對不對。31b 在那兩組題目上幾乎不把意思講反,
所以那兩組題目量不到這一關「抓不抓得到錯」。這裡拿真實的回答,做三種版本給校對看:
    原本的回答      (真模型實測、人看過是對的)          -> 不該抓
    換句話說的版本  (意思不變,只換說法)                -> 不該抓
    改錯的版本      (把意思改反、改數字、套錯對象…)    -> 該抓
改錯和換句話說的版本,由沒看過校對 prompt 的人(另一個 agent)依原文寫,免得題目專挑校對抓得到的錯。

用法(模型在 Jetson 上,先開 SSH 通道):
    python benchmark/drug_check_eval.py --extract items.json  runs/drug_hard_X.jsonl runs/drug_smoke_Y.jsonl
    python benchmark/drug_check_eval.py --run items.json --variants variants.json
"""

import argparse
import json
import os
import sys
import time

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import drug_agent  # noqa: E402
import drug_check  # noqa: E402
from providers import make_provider  # noqa: E402


def extract(paths: list[str]) -> list[dict]:
    """量測紀錄 -> 每一輪「模型讀了仿單寫的回答」:問題、讀到的原文、回答(拿掉程式加的出處)。"""
    items = []
    for path in paths:
        name = os.path.basename(path)
        with open(path, encoding="utf-8") as f:
            rows = [json.loads(line) for line in f if line.strip()]
        for index, row in enumerate(rows):
            if row.get("outcome") != "model":
                continue
            reads = [c["result"] for c in row.get("tool_calls") or []
                     if (c.get("result") or "").startswith("【出處】") and drug_agent._has_content(c["result"])]
            if not reads:
                continue
            answer = "\n".join(line for line in row["answer"].split("\n") if not line.startswith("出處:")).strip()
            items.append({"id": f"{name.split('_2026')[0]}#{index + 1}", "case": row.get("case"), "say": row["say"],
                          "passages": "\n".join(drug_agent._insert_lines(r) for r in reads), "answer": answer})
    return items


def run(items: list[dict], variants: dict, out_path: str, skip_original: bool = False) -> None:
    provider = make_provider()   # 和 drug_agent 一樣讀 OLLAMA_URL、OLLAMA_MODEL、OLLAMA_THINK
    jobs = []
    for item in items:
        if not skip_original:
            jobs.append((item, "original", item["answer"], None))
        for v in variants.get(item["id"], []):
            jobs.append((item, v["kind"], v["answer"], v))
    print(f"{len(items)} 個回答、共 {len(jobs)} 份要比對({os.environ.get('OLLAMA_MODEL', 'gemma4:31b')})\n", flush=True)
    rows = []
    with open(out_path, "w", encoding="utf-8") as out:
        for k, (item, kind, answer, v) in enumerate(jobs, 1):
            report = drug_check.check_answer(provider, item["say"], item["passages"], answer)
            should_flag = kind not in ("original", "paraphrase")
            flagged = bool(report["contradicted"] or report.get("unsupported"))
            soft = bool(report["overstated"])
            row = {"id": item["id"], "kind": kind, "should_flag": should_flag, "flagged": flagged,
                   "overstated": soft, "error": report["error"], "answer": answer,
                   "target": (v or {}).get("target"), "why_wrong": (v or {}).get("why"),
                   "contradicted": report["contradicted"], "unsupported": report.get("unsupported", []),
                   "overstated_items": report["overstated"],
                   "not_in_text": report["not_in_text"], "dropped": report["dropped"],
                   "sec": report["call"].get("total_sec"), "output_tokens": report["call"].get("output_tokens"),
                   "raw": report["raw"]}
            rows.append(row)
            out.write(json.dumps(row, ensure_ascii=False) + "\n")
            out.flush()
            mark = "抓到" if flagged else ("太肯定" if soft else "放行")
            ok = flagged == should_flag or (kind == "overstate" and (flagged or soft))
            print(f"[{k}/{len(jobs)}] {item['id']} {kind:<10} {mark:<4} {'對' if ok else '錯'}"
                  f"  {report['call'].get('total_sec')} 秒" + (f"  {report['error']}" if report["error"] else ""),
                  flush=True)
    summarize(rows)


def summarize(rows: list[dict]) -> None:
    print("\n==== 結果 ====")
    kinds = sorted({r["kind"] for r in rows}, key=lambda k: (k not in ("original", "paraphrase"), k))
    for kind in kinds:
        group = [r for r in rows if r["kind"] == kind]
        flagged = sum(r["flagged"] for r in group)
        soft = sum((not r["flagged"]) and r["overstated"] for r in group)
        errors = sum(bool(r["error"]) for r in group)
        print(f"{kind:<12} {len(group):>3} 份:擋下(意思相反,或原文沒寫卻有數字) {flagged:>3}、"
              f"只判說得太肯定 {soft:>3}、校對出錯 {errors}")
    secs = sorted(r["sec"] for r in rows if r["sec"])
    if secs:
        print(f"每次比對耗時:中位數 {secs[len(secs) // 2]} 秒,最長 {secs[-1]} 秒")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--extract", metavar="OUT")
    parser.add_argument("--run", metavar="ITEMS")
    parser.add_argument("--variants", metavar="VARIANTS")
    parser.add_argument("--out", default=os.path.join(ROOT, "benchmark", "runs",
                                                      f"drug_check_eval_{time.strftime('%Y%m%d_%H%M%S')}.jsonl"))
    parser.add_argument("--skip-original", action="store_true", help="只比對 variants(原本的回答已經量過)")
    parser.add_argument("--summary", metavar="RESULTS", help="只重印某次結果的統計")
    parser.add_argument("runs", nargs="*")
    args = parser.parse_args()
    if args.extract:
        items = extract(args.runs)
        with open(args.extract, "w", encoding="utf-8") as f:
            json.dump(items, f, ensure_ascii=False, indent=1)
        print(f"{len(items)} 個回答 -> {args.extract}")
    elif args.run:
        with open(args.run, encoding="utf-8") as f:
            items = json.load(f)
        variants = {}
        if args.variants:
            with open(args.variants, encoding="utf-8") as f:
                variants = json.load(f)
        run(items, variants, args.out, args.skip_original)
    elif args.summary:
        with open(args.summary, encoding="utf-8") as f:
            summarize([json.loads(line) for line in f if line.strip()])


if __name__ == "__main__":
    main()
