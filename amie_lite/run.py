# -*- coding: utf-8 -*-
"""跑模擬問診,把每一場的對話與鑑別診斷寫進紀錄檔(JSONL)。

三個指令:

    consult   每個病例問診一次,列出鑑別診斷。用來量正確率。
    selfplay  每個病例:問診 -> 評論者給回饋 -> 帶著回饋重來。只用在開發用病例。
    lessons   把 selfplay 的回饋濃縮成心得,寫成一個 JSON 檔,之後交給 consult --lessons。

典型的順序(模型在 Jetson 上,先開好通道並設好 OLLAMA_URL、OLLAMA_MODEL):

    python -m amie_lite.run consult  --doctor plain --split test --out amie_lite/runs/test_plain.jsonl
    python -m amie_lite.run consult  --doctor cot   --split test --out amie_lite/runs/test_cot.jsonl
    python -m amie_lite.run selfplay --doctor cot   --out amie_lite/runs/dev_selfplay.jsonl
    python -m amie_lite.run lessons  --from amie_lite/runs/dev_selfplay.jsonl --out amie_lite/runs/lessons.json
    (人讀過 lessons.json,確認沒有提到或暗示任何特定疾病,把 "approved" 改成 true)
    python -m amie_lite.run consult  --doctor cot --lessons amie_lite/runs/lessons.json \
                                     --split test --out amie_lite/runs/test_cot_lessons.jsonl

之後用 judge.py 比對診斷、report.py 出表。

不連模型試跑(只檢查流程,正確率沒有意義):加 --dry-run。
中斷後重跑同一行指令會接著跑:已經完成的病例會跳過,失敗的病例會重試。

防呆(都是為了避免洩題):
    selfplay 只接受開發用病例;lessons 只接受全部來自開發用病例的回饋;
    consult 帶心得時只能跑測試用病例,而且心得檔必須經人確認。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
import urllib.request

from . import cases as C
from . import dialogue as D
from . import selfplay as S
from .llm import LLM, describe, make_llm
from .score import lexical_rank, mentions


def _turns_json(turns: list[D.Turn]) -> list[dict]:
    return [{"speaker": t.speaker, "text": t.text, **({"notes": t.notes} if t.notes else {})}
            for t in turns]


_SAME_DISEASE: dict[str, list[str]] = {}


def _names_for(case: C.Case) -> list[str]:
    """這個病例的診斷,加上同一個疾病組裡其他病例的寫法(有的帶縮寫、有的沒有)。"""
    if not _SAME_DISEASE:
        for other in C.load():
            names = _SAME_DISEASE.setdefault(C.group_key(other.diagnosis), [])
            if other.diagnosis not in names:
                names.append(other.diagnosis)
    names = list(_SAME_DISEASE.get(C.group_key(case.diagnosis), []))
    return names if case.diagnosis in names else [case.diagnosis, *names]


def patient_named_diagnosis(case: C.Case, turns: list[D.Turn]) -> bool:
    """病人代理有沒有在醫師提到之前,自己把診斷名稱說出來。

    病人的設定裡沒有診斷,但模型可能從症狀猜出來並說出口,那等於直接告訴醫師答案。
    醫師說出診斷之後,病人跟著問「PML 是什麼?」是正常的,不算。
    只抓得到照資料集寫法說出來的名稱(見 score.mentions),同義詞抓不到,所以是下限。
    """
    names = _names_for(case)
    for turn in turns:
        said = any(mentions(turn.text, name) for name in names)
        if said and turn.speaker == D.DOCTOR:
            return False
        if said and turn.speaker == D.PATIENT:
            return True
    return False


def finish(llm: LLM, case: C.Case, result: D.Consultation) -> dict:
    """問診結束後列出診斷,整理成可以寫進紀錄檔的 dict。"""
    ddx, raw = D.elicit_ddx(llm, result.turns)
    return {
        "turns": _turns_json(result.turns),
        "doctor_turns": result.doctor_turns,
        "ended_by": result.ended_by,
        "ddx": ddx,
        "ddx_raw": raw,
        "lexical_rank": lexical_rank(case.diagnosis, ddx),
        "patient_named_diagnosis": patient_named_diagnosis(case, result.turns),
        # 模型的回話被截掉一段的訊息數(例如它接著替對方說話);太多的話對話品質有問題,要去看紀錄。
        "trimmed_turns": sum(1 for t in result.turns if t.notes.get("trimmed")),
    }


def _parse_lines(path: str) -> tuple[list[dict], int | None]:
    """逐行解析。回傳(紀錄, 第一個壞掉的行號或 None)。以位元組讀取:
    中斷可能剛好切在一個中文字的中間,用文字模式開檔會在解析之前就先出錯。"""
    with open(path, "rb") as handle:
        lines = [line for line in handle.read().splitlines() if line.strip()]
    records = []
    for number, line in enumerate(lines, start=1):
        try:
            records.append(json.loads(line.decode("utf-8")))
        except (ValueError, UnicodeDecodeError):
            if number != len(lines):
                raise SystemExit(f"{path} 的第 {number} 行不是完整的紀錄(而且不是最後一行)。"
                                 "檔案可能被改過,請檢查後再繼續。")
            return records, number
    return records, None


def read_records(path: str) -> list[dict]:
    """讀紀錄檔。最後一行如果不完整(程式在寫到一半時被中斷),略過它並提醒。"""
    if not os.path.exists(path):
        return []
    records, broken = _parse_lines(path)
    if broken is not None:
        print(f"注意:{path} 的最後一行不完整(可能是上次中斷時寫到一半),已略過。", file=sys.stderr)
    return records


def _drop_broken_tail(path: str) -> None:
    """接著寫之前,先把不完整的最後一行切掉;否則新的紀錄會接在半行後面,兩筆都壞掉。
    只動最後一行;其他行壞掉時 _parse_lines 會直接停止,不會刪任何東西。"""
    records, broken = _parse_lines(path)
    with open(path, "rb") as handle:
        data = handle.read()
    if broken is None and data.endswith(b"\n"):
        return
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        for record in records:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")


def _open_output(path: str, meta: dict) -> set[str]:
    """準備輸出檔,回傳已經完成的病例編號。

    檔案已存在時,設定(做法、模型、上限…)必須跟上次完全相同才接著寫;
    不同的設定混在同一個檔案裡,算出來的數字就不知道代表什麼了。
    """
    if os.path.exists(path) and os.path.getsize(path) > 0:
        # 先確認它真的是這支程式寫的紀錄檔,才去動它。
        # 不小心把別的檔案(例如心得檔)填在 --out 時,要停下來,不能把它清掉。
        with open(path, "rb") as handle:
            first = handle.readline()
        try:
            is_run_file = json.loads(first.decode("utf-8")).get("type") == "meta"
        except (ValueError, UnicodeDecodeError, AttributeError):
            is_run_file = False
        if not is_run_file:
            raise SystemExit(f"{path} 已存在,但不是這支程式產生的紀錄檔。沒有更動它;請換一個輸出檔名。")
        _drop_broken_tail(path)
    existing = read_records(path)
    if existing:
        old = existing[0]
        if old.get("config") != meta["config"] or old.get("model") != meta["model"]:
            raise SystemExit(f"{path} 已存在,但設定或模型與這次不同。請換一個輸出檔名,或刪掉舊檔。")
        return {r["case_id"] for r in existing if r.get("type") in ("case", "selfplay")}
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(meta, ensure_ascii=False) + "\n")
    return set()


def _append(path: str, record: dict) -> None:
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False) + "\n")


def _meta(command: str, config: dict, llm: LLM) -> dict:
    return {"type": "meta", "command": command, "config": config, "model": describe(llm),
            "data_sha256": C.DATA_SHA256, "created": time.strftime("%Y-%m-%d %H:%M:%S")}


def _select(split: str, limit: int | None) -> list[C.Case]:
    if C.file_sha256() != C.DATA_SHA256:
        raise SystemExit("病例檔與紀錄的版本不同(雜湊不符),請確認 amie_lite/data/agentclinic/ 的檔案。")
    chosen = C.load(split=split)
    return chosen[:limit] if limit else chosen


SERVER_POLL_SEC = 60
SERVER_MAX_WAIT_SEC = 24 * 3600


def server_reachable(llm: LLM) -> bool:
    base = getattr(llm.provider, "base_url", None)
    if not base:
        return False
    try:
        with urllib.request.urlopen(f"{base}/api/tags", timeout=15):
            return True
    except OSError:
        return False


def wait_for_server(llm: LLM, poll: float = SERVER_POLL_SEC, limit: float = SERVER_MAX_WAIT_SEC) -> None:
    """連不上模型時停下來等,直到連得上為止(最多 limit 秒)。

    整批要跑一兩天,SSH 通道或網路中途斷掉是常態。連不上時如果照常把病例記成失敗、換下一例,
    斷線的那段時間會把一整串病例都記成失敗。所以改成原地等待,恢復之後重跑同一個病例。
    """
    waited = 0.0
    print(f"連不上模型服務,每 {poll:.0f} 秒檢查一次(請確認 SSH 通道還開著)……", file=sys.stderr, flush=True)
    while not server_reachable(llm):
        if waited >= limit:
            raise SystemExit(f"等了 {waited / 3600:.1f} 小時仍連不上模型服務,停止。已完成的病例都保留著,之後重下同一行指令會接著跑。")
        time.sleep(poll)
        waited += poll
    print(f"模型服務恢復了(等了 {waited / 60:.0f} 分鐘),繼續。", file=sys.stderr, flush=True)


def _loop(llm: LLM, todo: list[C.Case], done: set[str], out: str, work) -> None:
    """逐一處理病例。單一病例出錯(模型回空、格式錯誤)只記錄下來,不中斷整批。

    失敗的病例會留下一筆 error 紀錄(含正確診斷),報表把它算成「沒命中」:
    如果直接把失敗的病例從分母拿掉,比較容易失敗的做法反而會顯得比較準。
    連線類的錯誤不算失敗:停下來等模型服務恢復,再重跑同一個病例(見 wait_for_server)。
    """
    total = len(todo)
    for number, case in enumerate(todo, start=1):
        if case.id in done:
            continue
        base = {"case_id": case.id, "split": case.split, "gold": case.diagnosis}
        while True:
            mark, started = len(llm.calls), time.perf_counter()
            try:
                record = work(case)
            except OSError as exc:   # 連線中斷、逾時(urllib 的錯誤都屬於 OSError)
                if llm.provider is None:
                    raise
                print(f"[{number}/{total}] {case.id} 連線錯誤:{type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
                wait_for_server(llm)
                continue
            except Exception as exc:  # noqa: BLE001 —— 其他錯誤只影響這一個病例
                _append(out, {"type": "error", **base, "error": f"{type(exc).__name__}: {exc}"})
                print(f"[{number}/{total}] {case.id} 失敗:{type(exc).__name__}: {exc}", flush=True)
                record = None
            break
        if record is None:
            continue
        record.update({**base, "usage": llm.usage(mark), "near_limit_calls": llm.near_limit_count(mark),
                       "sec": round(time.perf_counter() - started, 1)})
        _append(out, record)
        print(f"[{number}/{total}] {case.id} 完成,{record['sec']} 秒", flush=True)


def _sha256(path: str) -> str:
    with open(path, "rb") as handle:
        return hashlib.sha256(handle.read()).hexdigest()


def load_lessons(path: str) -> tuple[str, ...]:
    """讀心得檔,並檢查它能不能用。任何一項不符就停止,不默默當成沒有心得。"""
    try:
        with open(path, encoding="utf-8-sig") as handle:   # 用記事本或 PowerShell 存檔可能帶 BOM
            saved = json.load(handle)
    except ValueError as exc:
        raise SystemExit(f"{path} 不是合法的 JSON(手動修改時可能少了逗號或引號):{exc}")
    raw = saved.get("lessons") if isinstance(saved, dict) else None
    if not isinstance(raw, list) or not all(isinstance(item, str) for item in raw):
        raise SystemExit(f'{path} 的 "lessons" 必須是字串的清單。')
    lessons = tuple(item.strip() for item in raw if item.strip())
    if not lessons:
        raise SystemExit(f"{path} 裡沒有任何心得。不帶心得請不要加 --lessons,否則跑出來的其實是沒有心得的做法。")
    if len(lessons) != len(raw):
        raise SystemExit(f"{path} 裡有空白的心得。要拿掉某一條請整條刪除,不要只把文字清空。")

    # 來源:必須是 lessons 指令用現在這份病例檔、全部由開發用病例產生的。
    # 分割方式改過之後,舊的心得檔可能混進了現在屬於測試用的病例,所以每次都重新核對。
    case_ids = saved.get("case_ids")
    if not isinstance(case_ids, list) or not case_ids or saved.get("data_sha256") != C.DATA_SHA256:
        raise SystemExit(f"{path} 沒有來源紀錄(case_ids、data_sha256),或不是用現在這份病例檔產生的。"
                         "請用 lessons 指令重新產生。")
    split = {case.id: case.split for case in C.load()}
    outside = sorted(cid for cid in case_ids if split.get(cid) != C.SPLIT_DEV)
    if outside:
        raise SystemExit(f"{path} 的心得來自不是開發用的病例({outside[:5]}…),不能用在測試用病例上。")

    if saved.get("approved") is not True:
        raise SystemExit(
            f"{path} 還沒有經過人工確認。請讀過每一條心得,確認沒有提到或暗示任何特定疾病、藥物或個別病例,"
            '然後把檔案裡的 "approved" 改成 true。(自動篩選只抓得到照資料集寫法寫出來的病名。)')
    _, removed = S.drop_leaky(list(lessons), C.load())
    if removed:
        names = "; ".join(f"{r['lesson']!r} 提到 {r['names']}" for r in removed)
        raise SystemExit(f"{path} 的心得提到了病例的診斷名稱,不能使用:{names}")
    return lessons


def cmd_consult(args, llm: LLM) -> None:
    lessons: tuple[str, ...] = ()
    if args.lessons:
        if args.split != C.SPLIT_TEST:
            raise SystemExit("心得是從開發用病例學來的,帶著心得只能跑測試用病例(--split test)。")
        lessons = load_lessons(args.lessons)
    cfg = D.DoctorConfig(mode=args.doctor, lessons=lessons)
    # --limit 不算設定:先試跑幾例、之後不加 --limit 重跑同一行,會接著把剩下的跑完。
    config = {"doctor": args.doctor, "lessons": list(lessons),
              "lessons_sha256": _sha256(args.lessons) if args.lessons else None,
              "split": args.split, "max_turns": args.max_turns}
    done = _open_output(args.out, _meta("consult", config, llm))
    _loop(llm, _select(args.split, args.limit), done, args.out,
          lambda case: {"type": "case", **finish(llm, case, D.consult(llm, case, cfg, args.max_turns))})


def cmd_selfplay(args, llm: LLM) -> None:
    cfg = D.DoctorConfig(mode=args.doctor)
    sees_truth = not args.critic_blind
    config = {"doctor": args.doctor, "split": C.SPLIT_DEV, "max_turns": args.max_turns,
              "critic_sees_truth": sees_truth}

    def measured(case: C.Case, run_consultation):
        """問診一次並列診斷,附上這一次自己的用量與秒數(第一次與重來要分開記)。"""
        mark, started = len(llm.calls), time.perf_counter()
        result = run_consultation()
        record = finish(llm, case, result)
        record.update({"usage": llm.usage(mark), "sec": round(time.perf_counter() - started, 1)})
        return result, record

    def work(case: C.Case) -> dict:
        first, first_record = measured(case, lambda: D.consult(llm, case, cfg, args.max_turns))
        feedback = S.critique(llm, case, first.turns, sees_truth)
        _, second_record = measured(case, lambda: S.replay(llm, case, cfg, first, feedback, args.max_turns))
        return {"type": "selfplay", "first": first_record, "feedback": feedback, "second": second_record}

    done = _open_output(args.out, _meta("selfplay", config, llm))
    _loop(llm, _select(C.SPLIT_DEV, args.limit), done, args.out, work)


def cmd_lessons(args, llm: LLM) -> None:
    records = [r for r in read_records(args.source) if r.get("type") == "selfplay"]
    if not records:
        raise SystemExit(f"{args.source} 裡沒有自我對弈的紀錄。")
    # 不相信紀錄裡寫的 split:依病例編號查現在的病例檔,用現在的分割方式重新核對。
    known = {case.id: case for case in C.load()}
    outside = sorted({r["case_id"] for r in records
                      if r["case_id"] not in known or known[r["case_id"]].split != C.SPLIT_DEV
                      or known[r["case_id"]].diagnosis != r.get("gold")})
    if outside:
        raise SystemExit(f"這些病例不是開發用的(或與現在的病例檔對不上),不能拿來產生心得:{outside[:5]}…")
    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    feedbacks = [r["feedback"] for r in records]
    raw = S.distil(llm, feedbacks, limit=args.max_lessons)
    kept, removed = S.drop_leaky(raw, C.load())
    if not kept:
        raise SystemExit(f"沒有整理出可用的心得(模型給了 {len(raw)} 條,{len(removed)} 條因提到病名被拿掉)。沒有寫出檔案。")
    payload = {"approved": False, "lessons": kept, "removed": removed,
               "source": args.source, "source_sha256": _sha256(args.source),
               "case_ids": sorted(r["case_id"] for r in records), "n_feedback": len(feedbacks),
               "data_sha256": C.DATA_SHA256, "model": describe(llm),
               "created": time.strftime("%Y-%m-%d %H:%M:%S")}
    with open(args.out, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
    print(f"從 {len(feedbacks)} 份回饋整理出 {len(kept)} 條心得,拿掉 {len(removed)} 條提到病名的。")
    for lesson in kept:
        print("  -", lesson)
    print(f'請讀過以上每一條,確認沒有提到或暗示任何特定疾病,再把 {args.out} 裡的 "approved" 改成 true。')


def build_parser() -> argparse.ArgumentParser:
    # --dry-run 與 --seed 寫在指令前面或後面都可以。
    # 子指令這一份用 SUPPRESS 當預設值,才不會把寫在前面的值蓋掉。
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--dry-run", action="store_true", default=argparse.SUPPRESS,
                        help="不連模型,用寫死的假模型試跑流程")
    common.add_argument("--seed", type=int, default=argparse.SUPPRESS)

    parser = argparse.ArgumentParser(prog="python -m amie_lite.run", description=__doc__.split("\n")[0])
    parser.add_argument("--dry-run", action="store_true", help="不連模型,用寫死的假模型試跑流程")
    parser.add_argument("--seed", type=int, default=0)
    sub = parser.add_subparsers(dest="command", required=True)

    consult = sub.add_parser("consult", parents=[common], help="每個病例問診一次並列出鑑別診斷")
    consult.add_argument("--doctor", choices=D.MODES, default=D.MODE_PLAIN)
    consult.add_argument("--split", choices=(C.SPLIT_DEV, C.SPLIT_TEST), default=C.SPLIT_TEST)
    consult.add_argument("--lessons", help="lessons 指令產生、並經人確認的 JSON 檔")
    consult.add_argument("--max-turns", type=int, default=D.DEFAULT_MAX_TURNS)
    consult.add_argument("--limit", type=int, help="只跑前幾個病例(試跑用)")
    consult.add_argument("--out", required=True)

    selfplay = sub.add_parser("selfplay", parents=[common], help="開發用病例:問診、評論、重來")
    selfplay.add_argument("--doctor", choices=D.MODES, default=D.MODE_COT)
    selfplay.add_argument("--critic-blind", action="store_true",
                          help="評論者看不到正確診斷(AMIE 的設定是看得到)")
    selfplay.add_argument("--max-turns", type=int, default=D.DEFAULT_MAX_TURNS)
    selfplay.add_argument("--limit", type=int)
    selfplay.add_argument("--out", required=True)

    lessons = sub.add_parser("lessons", parents=[common], help="把自我對弈的回饋濃縮成心得")
    lessons.add_argument("--from", dest="source", required=True)
    lessons.add_argument("--max-lessons", type=int, default=S.MAX_LESSONS)
    lessons.add_argument("--out", required=True)
    return parser


def safe_console() -> None:
    """輸出被導向檔案或管線時,Windows 預設用 cp950 編碼,遇到編不出來的字會丟例外。
    進度訊息不值得讓整批中斷,所以編不出來的字改印成問號。"""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    safe_console()
    if args.dry_run:
        from .fake import make_fake
        llm = make_fake()
    else:
        llm = make_llm(seed=args.seed)
    {"consult": cmd_consult, "selfplay": cmd_selfplay, "lessons": cmd_lessons}[args.command](args, llm)
    risky = llm.near_limit_count()
    if risky:
        print(f"注意:有 {risky} 次呼叫的輸入長度超過 context 上限的九成,可能被截斷。"
              "請調高 OLLAMA_NUM_CTX 或調低 --max-turns。", file=sys.stderr)


if __name__ == "__main__":
    main()
