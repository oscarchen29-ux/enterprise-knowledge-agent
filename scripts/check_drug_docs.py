"""核對用藥知識庫的文字檔和「指示藥品審查基準」PDF 原文,數字有沒有對上。

校對改寫表格時最怕兩件事:漏掉一個劑量,或寫出原文沒有的數字。這支程式把每個
文字檔標明的 PDF 頁範圍抽出來,比較兩邊出現的數字(含小數、範圍、分數):

- 原文有、檔案沒有  → 可能漏抄
- 檔案有、原文沒有  → 可能抄錯或自己產生的數字(最嚴重)

比的是「有沒有出現」,不比次數(表格向下補值會讓同一個列號重複出現)。
所以它抓得到漏抄的數字和多出來的數字,抓不到「數字都在、但配錯成分」,
那種錯要看 PDF 頁面核對。「檔案有、原文沒有」理應是空的。

用法:
    python scripts/check_drug_docs.py                    # 檢查 drug_kb/docs/ 全部
    python scripts/check_drug_docs.py 抗過敏劑 眼用製劑   # 只檢查指定類別
    python scripts/check_drug_docs.py --dir drug_kb/docs_generated
"""

import argparse
import collections
import io
import os
import re
import sys

import pymupdf

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PDF = os.path.join(ROOT, "drug_kb", "source", "otc_standard", "115年6月2日版指示藥品審查基準.pdf")
NUMBER = re.compile(r"\d+(?:\.\d+)?")
PAGES = re.compile(r"PDF 第 (\d+)–(\d+) 頁")


def numbers(text: str) -> collections.Counter:
    text = text.replace(",", "")
    return collections.Counter(NUMBER.findall(text))


def body_of(content: str) -> str:
    return content.split("【內容】", 1)[-1]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("categories", nargs="*")
    parser.add_argument("--dir", default=os.path.join(ROOT, "drug_kb", "docs"))
    args = parser.parse_args()

    doc = pymupdf.open(PDF)
    problems = 0
    for name in sorted(os.listdir(args.dir)):
        if not name.endswith(".txt"):
            continue
        if args.categories and not any(c in name for c in args.categories):
            continue
        with io.open(os.path.join(args.dir, name), encoding="utf-8") as f:
            content = f.read()
        match = PAGES.search(content)
        if not match:
            print(f"{name}:檔頭找不到「PDF 第 x–y 頁」,無法核對")
            problems += 1
            continue
        first, last = int(match.group(1)), int(match.group(2))
        # 頁首頁尾(頁碼)不算內容
        source_text = "\n".join(block[4] for i in range(first - 1, last)
                                for block in doc[i].get_text("blocks") if 45 <= block[1] <= 780)
        # 比「有沒有出現」而不比次數:表格向下補值會讓「列 A、項 1」重複出現,屬正常
        source = set(numbers(source_text))
        ours = set(numbers(body_of(content)))
        extra = ours - source
        missing = source - ours
        status = "OK" if not extra else "要檢查"
        print(f"\n{name}(PDF 第 {first}–{last} 頁):{status}")
        if extra:
            problems += 1
            print("  檔案有、原文沒有:" + ", ".join(sorted(extra)))
        if missing:
            print("  原文有、檔案沒有:" + ", ".join(sorted(missing)))
    sys.exit(1 if problems else 0)


if __name__ == "__main__":
    main()
