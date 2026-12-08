# -*- coding: utf-8 -*-
"""長時間批次:幾種做法每 N 個病例交替跑,跑完把模型從伺服器卸載。

為什麼交替跑:
整批要跑一兩天,中途可能被打斷。如果先把基準做法跑完再跑三步推理,
中斷時兩組手上的病例不一樣,沒辦法成對比較。每 10 例交替一次,
不論停在哪裡,兩組幾乎都是同一批病例。

為什麼要防睡眠:
筆電一進入睡眠,SSH 通道就斷、批次就停。這裡用 Windows 的 SetThreadExecutionState
向系統要求「這個程式在跑時不要自動睡眠」,程式結束就自動解除,不會改動任何系統設定。
(闔上螢幕或手動選「睡眠」仍然會睡。)

用法(中斷後重下同一行會接著跑):
    python -m amie_lite.batch --doctors plain cot --split test --chunk 10
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.request

from . import cases as C
from . import run

HERE = os.path.dirname(os.path.abspath(__file__))


def keep_awake() -> None:
    if sys.platform != "win32":
        return
    import ctypes
    ES_CONTINUOUS, ES_SYSTEM_REQUIRED = 0x80000000, 0x00000001
    ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)


def unload(model: str, base_url: str) -> None:
    """請伺服器把模型從記憶體卸載。

    實驗室 Jetson 設定成模型載入後永不卸載;以前兩個模型常駐 17 天,把整台機器拖垮過
    (benchmark/RESULTS.md「關於執行環境的紀錄」)。所以跑完一定要自己送 keep_alive=0。
    """
    body = json.dumps({"model": model, "keep_alive": 0}).encode("utf-8")
    try:
        urllib.request.urlopen(urllib.request.Request(f"{base_url.rstrip('/')}/api/generate", body,
                                                      {"Content-Type": "application/json"}), timeout=60)
        print(f"已請伺服器卸載 {model}。", flush=True)
    except OSError as exc:
        print(f"卸載 {model} 失敗({exc});請自行確認伺服器的記憶體。", file=sys.stderr, flush=True)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="python -m amie_lite.batch")
    parser.add_argument("--doctors", nargs="+", default=["plain", "cot"])
    parser.add_argument("--split", default=C.SPLIT_TEST)
    parser.add_argument("--chunk", type=int, default=10)
    parser.add_argument("--max-turns", type=int, default=None)
    parser.add_argument("--runs-dir", default=os.path.join(HERE, "runs"))
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    keep_awake()
    total = len(C.load(split=args.split))
    model = os.environ.get("OLLAMA_MODEL", "gemma4:12b")
    try:
        for limit in range(args.chunk, total + args.chunk, args.chunk):
            for doctor in args.doctors:
                out = os.path.join(args.runs_dir, f"{args.split}_{doctor}.jsonl")
                command = ["consult", "--doctor", doctor, "--split", args.split,
                           "--limit", str(min(limit, total)), "--out", out]
                if args.max_turns:
                    command += ["--max-turns", str(args.max_turns)]
                if args.dry_run:
                    command.insert(0, "--dry-run")
                print(f"=== {doctor}:前 {min(limit, total)} 例 ===", flush=True)
                run.main(command)
    finally:
        if not args.dry_run:
            unload(model, os.environ.get("OLLAMA_URL", "http://localhost:11434"))


if __name__ == "__main__":
    main()
