"""量測 Agent 實際呼叫了哪些工具 —— RQ1 的第一份統計。

為什麼需要這支程式
------------------
RQ1 問的是「資訊不足時,Agent 應查法規、查校務資料,還是反問使用者」。
要回答它,前提是知道模型**實際上**選了哪一條路。但現有的量測全部出自
precondition_probe.py,那是單輪檢索探測程式:文件是腳本自己檢索好貼進
提示裡的,模型根本沒有機會呼叫工具。因此「模型未主動使用
lookup_student_record」至今只有兩個個案觀察,沒有統計。

這支程式走的是真正的 agent.py:run_task() 會跑完整的工具迴圈,
agent.TOOL_CALLS 會留下每一次呼叫。

跑完得到什麼
------------
每個工具的呼叫率(有呼叫過的題數 / 總題數)與平均呼叫次數,以及
「一次工具都沒呼叫」的題數。lookup_student_record 的呼叫率就是
計畫書 4.7 節缺的那個數字。

用法
----
    python benchmark/tool_usage_probe.py                    # 全部表單
    python benchmark/tool_usage_probe.py --form 英語檢測獎勵
    python benchmark/tool_usage_probe.py --limit 3          # 先跑三題試水溫

需要模型服務(Jetson 的 ollama,預設 http://localhost:11435)。
"""

import argparse
import io
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
for p in (ROOT, HERE):
    if p not in sys.path:
        sys.path.insert(0, p)

from forms_config import FORMS  # noqa: E402


def load_cases(cfg):
    """forms_config 裡的 cases 欄位存的是檔名,案例本身在 forms/ 底下。"""
    path = os.path.join(ROOT, "forms", cfg["cases"])
    with io.open(path, encoding="utf-8") as fh:
        return json.load(fh)["cases"]


def iter_cases(only_form=None, limit=None):
    """產生 (表單名, 案例編號, 開場白) —— 開場白就是模擬使用者最初說的那句話。"""
    for form, cfg in FORMS.items():
        if only_form and form != only_form:
            continue
        for n, case in enumerate(load_cases(cfg)):
            if limit and n >= limit:
                break
            yield form, case["id"], case["opening"]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--form", help="只跑這一張表單")
    ap.add_argument("--limit", type=int, help="每張表單最多跑幾題")
    ap.add_argument("--out", help="逐題輸出的 jsonl(預設寫到 benchmark/runs/)")
    args = ap.parse_args()

    import agent
    from providers import make_provider

    provider = make_provider()
    runs_dir = os.path.join(HERE, "runs")
    os.makedirs(runs_dir, exist_ok=True)
    out_path = args.out or os.path.join(
        runs_dir, f"tool_usage_{time.strftime('%Y%m%d_%H%M%S')}.jsonl")

    rows = []
    with io.open(out_path, "w", encoding="utf-8") as fh:
        for form, case_id, opening in iter_cases(args.form, args.limit):
            t0 = time.time()
            try:
                answer = agent.run_task(opening, provider)
                error = None
            except Exception as exc:                 # 一題炸掉不要讓整批停掉
                answer, error = "", f"{type(exc).__name__}: {exc}"
            calls = list(agent.TOOL_CALLS)
            row = {
                "form": form,
                "case": case_id,
                "opening": opening,
                "tool_calls": [c["name"] for c in calls],
                "n_calls": len(calls),
                "asked_user": agent.LAST_WAS_CLARIFICATION,
                "elapsed": round(time.time() - t0, 1),
                "error": error,
                "answer_head": answer[:120],
            }
            rows.append(row)
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
            fh.flush()
            print(f"  {form} {case_id}: {row['tool_calls'] or '（沒呼叫工具）'}"
                  f"  {row['elapsed']}s")

    summarise(rows, out_path)


def summarise(rows, out_path):
    if not rows:
        print("沒有任何案例被執行 —— 檢查 forms_config 裡的 cases 有沒有 opening 欄位。")
        return

    names = sorted({n for r in rows for n in r["tool_calls"]})
    total = len(rows)
    print(f"\n共 {total} 題，紀錄寫到 {out_path}\n")
    print(f"{'工具':<24}{'呼叫率':>10}{'總次數':>10}")
    print("-" * 44)
    for name in names:
        hit = sum(1 for r in rows if name in r["tool_calls"])
        cnt = sum(r["tool_calls"].count(name) for r in rows)
        print(f"{name:<24}{hit}/{total} ({hit / total:>4.0%}){cnt:>10}")

    silent = sum(1 for r in rows if not r["tool_calls"])
    asked = sum(1 for r in rows if r["asked_user"])
    errs = sum(1 for r in rows if r["error"])
    print("-" * 44)
    print(f"{'一次工具都沒呼叫':<24}{silent}/{total} ({silent / total:>4.0%})")
    print(f"{'最後回到追問使用者':<24}{asked}/{total} ({asked / total:>4.0%})")
    if errs:
        print(f"{'執行失敗':<24}{errs}/{total}")


if __name__ == "__main__":
    main()
