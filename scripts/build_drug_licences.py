"""把食藥署「全部藥品許可證資料集」整理成藥名查詢表(drug_kb/licences_active.jsonl)。

來源:食品藥物管理署開放資料,data.gov.tw 資料集 9122(每週更新),
政府資料開放授權條款第 1 版。原始 ZIP、下載時間與 SHA-256 記在
drug_kb/source/MANIFEST.tsv。使用時須標示:衛生福利部食品藥物管理署,全部藥品許可證資料集。

為什麼不放進向量索引:
- 有效許可證約 2 萬張,同一成分常有幾十家廠商,放進語意檢索只會讓前幾名
  被同成分的不同品牌佔滿。
- 這份資料回答的是「這個藥名是什麼藥」:成分、藥品類別(處方藥/指示藥/成藥)、
  核准適應症。這是精確查詢,用藥名比對就好,不需要向量。
- 「用法用量」只有約三成有實際內容,其餘寫「詳見仿單」,所以「怎麼吃」要另外
  靠仿單(仿單網站要求重製前先取得食藥署同意,尚未取得)。

用法:
    python scripts/build_drug_licences.py                 # 從 ZIP 重建查詢表
    python scripts/build_drug_licences.py --query 普拿疼   # 查詢(品名、英文名、成分)
"""

import argparse
import csv
import io
import json
import os
import sys
import zipfile

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ZIP_PATH = os.path.join(ROOT, "drug_kb", "source", "tfda_9122", "36_csv.zip")
OUT = os.path.join(ROOT, "drug_kb", "licences_active.jsonl")

# 只留回答病人問題用得到的欄位;申請商地址、統一編號、通關簽審編號等不需要
FIELDS = ["許可證字號", "中文品名", "英文品名", "藥品類別", "主成分略述", "適應症",
          "劑型", "用法用量", "管制藥品分類級別", "申請商名稱", "有效日期"]


def build():
    with zipfile.ZipFile(ZIP_PATH) as archive:
        name = archive.namelist()[0]
        text = archive.read(name).decode("utf-8-sig")
    rows = list(csv.DictReader(io.StringIO(text)))
    # 註銷狀態不為空 = 已註銷;已註銷的許可證不能再販售,不應被當成現行藥品回答
    active = [r for r in rows if not r["註銷狀態"].strip()]
    # 同一張許可證會因多個製造廠或包裝而出現好幾列,查詢表只需要一筆
    seen, unique = set(), []
    for row in active:
        if row["許可證字號"] not in seen:
            seen.add(row["許可證字號"])
            unique.append(row)
    print(f"有效列數 {len(active)},去除同一許可證的重複列後 {len(unique)} 張")
    active = unique
    with io.open(OUT, "w", encoding="utf-8") as f:
        for row in active:
            record = {k: row[k].strip() for k in FIELDS}
            if record["用法用量"].startswith(("詳見", "詳如")):
                record["用法用量"] = ""      # 沒有實際內容,避免模型把「詳見仿單」當答案
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
    categories = {}
    for row in active:
        categories[row["藥品類別"]] = categories.get(row["藥品類別"], 0) + 1
    print(f"全部 {len(rows)} 張許可證,有效 {len(active)} 張,寫入 {OUT}")
    for category, count in sorted(categories.items(), key=lambda item: -item[1]):
        print(f"  {category or '(空白)'}:{count}")


def query(term: str, limit: int = 10):
    term_lower = term.lower()
    hits = []
    with io.open(OUT, encoding="utf-8") as f:
        for line in f:
            record = json.loads(line)
            haystack = " ".join([record["中文品名"], record["英文品名"].lower(),
                                 record["主成分略述"].lower()])
            if term in haystack or term_lower in haystack:
                hits.append(record)
    print(f"「{term}」符合 {len(hits)} 張有效許可證,列出前 {min(limit, len(hits))} 張:")
    for record in hits[:limit]:
        print(json.dumps(record, ensure_ascii=False, indent=1))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--query")
    args = parser.parse_args()
    if args.query:
        query(args.query)
    else:
        build()


if __name__ == "__main__":
    main()
