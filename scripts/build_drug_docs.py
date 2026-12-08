"""把食藥署「指示藥品審查基準」PDF 轉成用藥知識庫的純文字檔初稿(drug_kb/docs_generated/)。

來源:衛生福利部 115 年 6 月 2 日衛授食字第 1151403126 號公告的附件
「115年6月2日版『指示藥品審查基準』」,共 198 頁、18 類指示藥。
原始檔、網址、下載時間與 SHA-256 記在 drug_kb/source/MANIFEST.tsv。

為什麼要自己轉,不直接用 PDF 抽出的文字:
審查基準的核心是「有效成分表」(每個成分的 1 次/一日最大配合量、可用濃度、適應症)。
直接抽文字時,表格會被壓平成一欄一欄的數字,成分名和劑量相隔很遠(與學雜費
收費標準表同樣的問題,見 rewrite-broken-pdf-text-files)。這裡改用 PyMuPDF 的
表格偵測逐列取出,每一列寫成一段完整的句子,並在句首帶上藥品類別,所以任何
一塊被檢索出來時,都看得出是哪一類藥、哪一個表、哪一個成分。

輸出規則:
- 每類一個檔案:drug_kb/docs_generated/指示藥品審查基準_<類別>.txt
  (校對後的定稿在 drug_kb/docs/,見 OUT 的說明)
- 檔頭是出處區塊,【內容】之後才是正文(tools.py 只索引【內容】之後)。
- 「壹、貳、參…」與其下的「一、二、三…」前面各插入一段【類別|章】標題,
  tools._split() 會在【開頭的段落另起一塊,因此每塊都帶得到類別與章。
- 表格的每一列是一段;合併儲存格(列、項、適應症)向下補值,其餘欄位
  不補值,空白就不寫,絕不自行產生數字。

用法:
    python scripts/build_drug_docs.py
    python scripts/build_drug_docs.py --dry-run    # 只列出會產生的檔案與塊數
"""

import argparse
import csv
import io
import os
import re
import sys
import unicodedata

import pymupdf

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
KB = os.path.join(ROOT, "drug_kb")
SRC = os.path.join(KB, "source")
# 自動轉檔結果。複雜表格(多層表頭、跨列合併)仍可能排錯,所以這裡不直接寫進
# drug_kb/docs/;docs/ 是逐類對照 PDF 頁面校對過的版本,再用
# scripts/check_drug_docs.py 核對數字。重跑本程式不會覆蓋校對結果。
OUT = os.path.join(KB, "docs_generated")
MANIFEST = os.path.join(SRC, "MANIFEST.tsv")
PDF_NAME = "otc_standard/115年6月2日版指示藥品審查基準.pdf"

# 頁首頁尾:頁碼約在 y=790-830,右上角有一個空白區塊。
HEADER_Y = 45
FOOTER_Y = 780

CHAPTER_RE = re.compile(r"^(壹|貳|參|肆|伍|陸|柒|捌|玖|拾)、")
SECTION_RE = re.compile(r"^[一二三四五六七八九十]+、")
ENUM_RE = re.compile(
    r"^(?:(壹|貳|參|肆|伍|陸|柒|捌|玖|拾)、|[一二三四五六七八九十]+、|"
    r"（[一二三四五六七八九十]+）|\(?\d+\)|\d+、|\d+\.|表[一二三四五六七八九十]+|[◎○×※＊*]|註)"
)
SENTENCE_END = ("。", "：", ":", "；", ")", "）")
CJK = r"㐀-鿿豈-﫿　-〿＀-￯"


def clean(text: str) -> str:
    """合併 PDF 的換行。中文之間直接相接,英文單字之間補一個空白。"""
    text = text.replace("　", " ")
    parts = [p.strip() for p in text.split("\n")]
    joined = ""
    for part in parts:
        if not part:
            continue
        if joined and re.search(r"[A-Za-z0-9,]$", joined) and re.match(r"[A-Za-z(]", part):
            joined += " " + part
        else:
            joined += part
    # 表格儲存格因左右對齊產生的「暫 時 緩 解」之類空白
    joined = re.sub(rf"(?<=[{CJK}])\s+(?=[{CJK}])", "", joined)
    return re.sub(r"[ \t]+", " ", joined).strip()


def title_key(text: str) -> str:
    """目錄與內文的類別名稱寫法不一:「—」對「-」、半形括號對全形括號。"""
    text = unicodedata.normalize("NFKC", text)
    return re.sub(r"[‐-―\-－]", "-", text).replace(" ", "")


def manifest_row(local_name: str) -> dict:
    with io.open(MANIFEST, "r", encoding="utf-8") as f:
        for row in csv.DictReader(f, delimiter="\t"):
            if row["file"] == local_name:
                return row
    raise SystemExit(f"MANIFEST.tsv 沒有 {local_name} 的紀錄,先記錄出處再轉檔")


def toc_categories(doc) -> list[str]:
    """目錄頁(第 2 頁)列出的 18 個類別名稱。"""
    names = []
    for block in doc[1].get_text("blocks"):
        text = block[4]
        match = re.match(r"\s*(\S+?)…", text)
        if match:
            names.append(match.group(1).strip())
    return names


HEADER_WORDS = re.compile(r"列|項|有效成分|種類|配合|用途|適應症|製劑|濃度|含量|規則|係數|備註|劑型|成分|部位|副作用")


def is_header(row: list[str]) -> bool:
    """表頭列:有表頭用語,而且沒有任何像劑量的數字(例如 4、0.01-0.03、30mL)。"""
    cells = [c.replace(" ", "") for c in row if c]
    if not cells:
        return False
    has_word = any(HEADER_WORDS.search(c) for c in cells)
    has_value = any(re.fullmatch(r"[\d.\-~～/≦≧%()（）a-zA-Z]+", c) and re.search(r"\d", c) for c in cells)
    return has_word and not has_value and not any(len(c) > 30 for c in cells)


def merge_headers(header_rows: list[list[str]]) -> list[str]:
    """把一到多列表頭合成一列。上層的合併儲存格只填在最左格,往右補給被合併的欄。"""
    width = len(header_rows[0])
    merged = [""] * width
    for row in header_rows:
        carried = ""
        for i, cell in enumerate(row):
            cell = cell.replace(" ", "")
            if cell:
                carried = cell
            elif row is header_rows[0] and len(header_rows) > 1:
                cell = carried            # 只有上層會橫跨多欄
            if cell and cell not in merged[i]:
                merged[i] = f"{merged[i]}/{cell}" if merged[i] else cell
    return [h or f"第{i + 1}欄" for i, h in enumerate(merged)]


def render_table(table, category: str, caption: str, state: dict) -> list[str]:
    rows = [[clean(c or "") for c in r] for r in table.extract()]
    if not rows:
        return []
    width = len(rows[0])
    if not (state.get("header") and len(state["header"]) == width):
        state["header"] = None            # 欄數不同就不是同一張表的續表
    lines = []
    pending_headers = []
    for row in rows:
        if is_header(row):
            pending_headers.append(row)
            continue
        if pending_headers:
            state["header"] = merge_headers(pending_headers)
            state["fill"] = [""] * width
            pending_headers = []
        if not state.get("header"):
            state["header"] = [f"第{i + 1}欄" for i in range(width)]
            state["fill"] = [""] * width
        header, fill = state["header"], state["fill"]
        # 只有分組用的合併儲存格向下補值:列、項、類別、用途/適應症。數值欄一律不補。
        fillable = [i for i, h in enumerate(header)
                    if (i < 2 and re.fullmatch(r"列|項|類別|第[12]欄", h)) or re.search(r"用途|適應症", h)]
        for i in fillable:
            if row[i]:
                fill[i] = row[i]
                if i == 0 and 1 in fillable and not row[1]:
                    fill[1] = ""          # 換了「列」,底下的「項」重新開始
            else:
                row[i] = fill[i]
        pairs = [f"{h}:{v}" for h, v in zip(header, row) if v]
        if pairs:
            lines.append(f"{category}{caption}|" + ";".join(pairs))
    if pending_headers:                   # 表頭在頁尾、內容在下一頁
        state["header"] = merge_headers(pending_headers)
        state["fill"] = [""] * width
    return lines


def convert(doc, first_page: int) -> dict[str, dict]:
    categories = {title_key(name) for name in toc_categories(doc)}
    result = {}
    current = None
    chapter = ""
    caption = ""
    table_state = {}

    def emit(paragraph: str, new_block: bool = False):
        doc_ = result[current]
        if paragraph.startswith("【") and doc_["paras"] and doc_["paras"][-1] == paragraph:
            return                        # 章標題後緊接「一、」時不重複插入
        if new_block or not doc_["paras"]:
            doc_["paras"].append(paragraph)
            return
        last = doc_["paras"][-1]
        # 跨頁或跨區塊的同一句話:前一段沒有句點、這一段也不是條列開頭,就接回去
        if (not last.startswith("【") and "|" not in last[:40]
                and not last.endswith(SENTENCE_END) and not ENUM_RE.match(paragraph)):
            doc_["paras"][-1] = last + paragraph
        else:
            doc_["paras"].append(paragraph)

    for page_index in range(first_page, len(doc)):
        page = doc[page_index]
        tables = page.find_tables().tables
        items = []
        for block in page.get_text("blocks"):
            x0, y0, x1, y1, text = block[:5]
            if y0 < HEADER_Y or y0 > FOOTER_Y or not text.strip():
                continue
            if any(t.bbox[0] - 2 <= x0 and t.bbox[1] - 2 <= y0 and x1 <= t.bbox[2] + 2
                   and y1 <= t.bbox[3] + 2 for t in tables):
                continue
            items.append((y0, "text", clean(text)))
        for table in tables:
            items.append((table.bbox[1], "table", table))
        items.sort(key=lambda item: item[0])

        for _, kind, payload in items:
            if kind == "text":
                text = payload
                if title_key(text) in categories:
                    current = text
                    chapter, caption, table_state = "", "", {}
                    result[current] = {"paras": [], "pages": [page_index + 1, page_index + 1]}
                    continue
                if current is None:
                    continue
                result[current]["pages"][1] = page_index + 1
                if CHAPTER_RE.match(text):
                    chapter = text.replace(" ", "")
                    caption, table_state = "", {}     # 表名不跨章沿用
                    emit(f"【{current}|{chapter}】", new_block=True)
                    continue
                if text.startswith("表") and re.match(r"^表[一二三四五六七八九十]+", text):
                    caption = re.sub(r"（續）|\(續\)", "", text)
                    caption = "|" + caption
                    if "（續）" not in text and "(續)" not in text:
                        table_state = {}
                    emit(f"【{current}|{chapter}|{text}】", new_block=True)
                    continue
                if SECTION_RE.match(text) and chapter:
                    # 「一、」可能是短標題,也可能是跨行的一整句;標題只放類別與章,
                    # 原文照常當內文輸出,讓被切到下一區塊的後半句能接回來。
                    emit(f"【{current}|{chapter}】", new_block=True)
                emit(text)
            else:
                if current is None:
                    continue
                result[current]["pages"][1] = page_index + 1
                for line in render_table(payload, current, caption, table_state):
                    emit(line, new_block=True)
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    source = manifest_row(PDF_NAME)
    doc = pymupdf.open(os.path.join(SRC, PDF_NAME))
    converted = convert(doc, first_page=2)
    if len(converted) != 18:
        print(f"警告:預期 18 類,實際 {len(converted)} 類:{list(converted)}")

    sys.path.insert(0, ROOT)
    from tools import _split  # noqa: E402

    os.makedirs(OUT, exist_ok=True)
    total = 0
    for category, data in converted.items():
        body = "\n\n".join(data["paras"])
        pages = data["pages"]
        content = (
            f"指示藥品審查基準:{category}\n\n"
            "【本檔案出處】\n"
            f"來源檔案:drug_kb/source/{PDF_NAME}(PDF 第 {pages[0]}–{pages[1]} 頁)\n"
            f"原始網址:{source['url']}\n"
            f"公告頁面:{source['page_url']}\n"
            f"公告:{source['note']}\n"
            f"下載時間:{source['fetched_at']}\n"
            f"SHA-256:{source['sha256'][:16]}...\n"
            "轉檔工具:scripts/build_drug_docs.py(表格逐列改寫,數值未經改動)\n\n"
            "【內容】\n"
            f"{body}\n"
        )
        chunks = len(_split(body))
        total += chunks
        print(f"{category}:PDF 第 {pages[0]}–{pages[1]} 頁,{len(body)} 字,{chunks} 塊")
        if not args.dry_run:
            path = os.path.join(OUT, f"指示藥品審查基準_{category}.txt")
            with io.open(path, "w", encoding="utf-8") as f:
                f.write(content)
    print(f"共 {len(converted)} 類,{total} 塊" + ("(dry run,未寫檔)" if args.dry_run else f",寫入 {OUT}"))


if __name__ == "__main__":
    main()
