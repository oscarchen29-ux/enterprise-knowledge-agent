"""下載食藥署「電子結構化仿單」頁面(原始 HTML),給用藥知識庫用。

來源:食品藥物管理署開放資料「藥品仿單或外盒資料集」(data.gov.tw 資料集 9117),
政府資料開放授權條款第 1 版;使用時須標示出處。資料集裡的「仿單圖檔連結」有兩種:

- mcp.fda.gov.tw/exportpdf/<許可證字號>:結構化仿單頁,內容是分節的純文字
  (成分、適應症、注意事項、用法用量、警語…),這支程式只抓這一種。
- mcp.fda.gov.tw/insert/pdfcasefile/...:藥廠上傳的 PDF,中文抽不出文字,
  要文字辨識,之後另外處理。

只抓「有效許可證」(drug_kb/licences_active.jsonl 裡有的)。每次請求間隔
DELAY 秒,不對網站造成負擔;已經存在的檔案會跳過,中斷後重跑即可續抓。

輸出:drug_kb/source/inserts_raw/<許可證字號>.html.gz,以及同目錄的
fetch_log.tsv(許可證字號、網址、HTTP 狀態、下載時間、原始內容 SHA-256)。

用法:
    python scripts/fetch_drug_inserts.py            # 全部(約 1.1 萬頁)
    python scripts/fetch_drug_inserts.py --limit 20 # 先試 20 頁
"""

import argparse
import csv
import datetime
import gzip
import hashlib
import io
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
KB = os.path.join(ROOT, "drug_kb")
ZIP_PATH = os.path.join(KB, "source", "tfda_9117", "39_csv.zip")
LICENCES = os.path.join(KB, "licences_active.jsonl")
OUT_DIR = os.path.join(KB, "source", "inserts_raw")
LOG = os.path.join(OUT_DIR, "fetch_log.tsv")
DELAY = 1.0
USER_AGENT = "Mozilla/5.0 (research drug-information knowledge base)"


def targets():
    with zipfile.ZipFile(ZIP_PATH) as archive:
        text = archive.read(archive.namelist()[0]).decode("utf-8-sig")
    with io.open(LICENCES, encoding="utf-8") as f:
        active = {json.loads(line)["許可證字號"] for line in f}
    for row in csv.DictReader(io.StringIO(text)):
        url = row["仿單圖檔連結"].strip()
        if "/exportpdf/" in url and row["許可證字號"] in active:
            yield row["許可證字號"], url


def fetch(url: str) -> tuple[int, bytes]:
    parts = urllib.parse.urlsplit(url)
    safe_url = urllib.parse.urlunsplit(parts._replace(path=urllib.parse.quote(parts.path)))
    request = urllib.request.Request(safe_url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=60) as response:
        return response.status, response.read()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int)
    args = parser.parse_args()
    os.makedirs(OUT_DIR, exist_ok=True)
    todo = [(lic, url) for lic, url in targets()
            if not os.path.exists(os.path.join(OUT_DIR, f"{lic}.html.gz"))]
    if args.limit:
        todo = todo[:args.limit]
    print(f"待下載 {len(todo)} 頁")
    new_log = not os.path.exists(LOG)
    failures_in_a_row = 0
    with io.open(LOG, "a", encoding="utf-8", newline="") as log:
        writer = csv.writer(log, delimiter="\t")
        if new_log:
            writer.writerow(["許可證字號", "url", "status", "fetched_at", "sha256"])
        for n, (lic, url) in enumerate(todo, 1):
            fetched_at = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
            try:
                status, body = fetch(url)
            except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
                failures_in_a_row += 1
                writer.writerow([lic, url, f"ERR {e}", fetched_at, ""])
                log.flush()
                print(f"[{n}/{len(todo)}] {lic} 失敗:{e}")
                if failures_in_a_row >= 10:
                    print("連續 10 次失敗,停止。稍後重跑會從沒抓到的繼續。")
                    break
                time.sleep(DELAY * 30)
                continue
            failures_in_a_row = 0
            digest = hashlib.sha256(body).hexdigest()
            with gzip.open(os.path.join(OUT_DIR, f"{lic}.html.gz"), "wb") as f:
                f.write(body)
            writer.writerow([lic, url, status, fetched_at, digest])
            log.flush()
            if n % 200 == 0:
                print(f"[{n}/{len(todo)}] 進行中")
            time.sleep(DELAY)
    print("結束")


if __name__ == "__main__":
    main()
