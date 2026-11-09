# -*- coding: utf-8 -*-
"""界定知識庫範圍:挑出「學生要辦某件事時會適用的規定」。

為什麼需要這一步:
docs/ 底下的 110 份是把學校公開法規整批抓下來的結果,其中有三類不該進索引。
一是學務處學生手冊 —— 它是彙編本,內容與個別法規重複,留著會讓同一條規定
出現兩次,檢索時互相排擠。二是設施管理與自治組織(宿舍修繕 SOP、冷暖氣、
小冰箱申請、自治幹部評分),學生不會為了這些來問「我符不符合資格」。
三是委員會設置要點與衛生急救規定,屬於學校內部組織與緊急應變,不是申請案件。

這不只是範圍界定:已量到正確法規排名第一的比率僅 21~23%,候選文件變少
之後該比率應會上升,因此收窄本身就是一項可量測的改善。

輸出 docs_scope.txt,一行一個檔名(不含副檔名)。
"""

import os, re, sys
sys.stdout.reconfigure(encoding="utf-8", errors="replace")
files = sorted(os.listdir("docs"))

# 排除規則:不是「學生要辦某件事時會適用的規定」
EXCLUDE = [
    (r"^學務處學生手冊", "學生手冊彙編本(內容與個別法規重複)"),
    (r"設置要點|委員會|會報|小組", "組織章程與委員會設置"),
    (r"衛生|健康檢查|緊急傷病|防疫|膳食", "衛生與緊急醫療"),
    (r"宿舍修繕|冷暖氣|簡易廚房|小冰箱|自治幹部|公益服務生|宿舍公約", "宿舍設施與自治(非申請)"),
    (r"校園安全", "校安"),
]
keep, drop = [], []
for f in files:
    n = f[:-4]
    for pat, why in EXCLUDE:
        if re.search(pat, n):
            drop.append((n, why)); break
    else:
        keep.append(n)

print(f"保留 {len(keep)} 份、排除 {len(drop)} 份（原 {len(files)} 份）\n")
from collections import Counter
print("排除的理由分布：")
for why, c in Counter(w for _, w in drop).most_common():
    print(f"   {c:3} 份  {why}")
print("\n保留的分類：")
系上 = [n for n in keep if n.startswith("資工系")]
print(f"   {len(系上):3} 份  系上自訂（修業規則、科目表、課程地圖等）")
print(f"   {len(keep)-len(系上):3} 份  校級但學生會辦的（學則、轉系、抵免、獎助、宿舍、請假等）")
print("\n兩張測試表單的來源文件還在嗎：")
for k in ["學生參與英語能力檢測獎勵要點", "學生宿舍床位申請作業要點", "資工系英文獎勵辦法申請表", "學生住宿輔導辦法"]:
    print(("   OK  " if any(k in n for n in keep) else "   XX  ") + k)
io_path = "docs_scope.txt"
with open(io_path, "w", encoding="utf-8") as fh:
    fh.write("\n".join(keep) + "\n")
print(f"\n清單已寫到 {io_path}")
