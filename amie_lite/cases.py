# -*- coding: utf-8 -*-
"""讀取病例,並把病例固定分成「開發用」與「測試用」兩份。

為什麼要分兩份:
自我對弈會讓評論者看醫師代理的對話、給回饋,再把回饋整理成「心得」給醫師代理用。
如果心得是從某個病例學來的,又拿同一個病例來算正確率,等於考前看過考題。
所以心得只從開發用的病例產生,正確率只在測試用的病例上算。

為什麼依「疾病」分,而不是依病例分:
215 例裡有些診斷重複出現(Pneumonia 有三例)。如果同一個診斷一例在開發、一例在測試,
心得裡一句「老人發燒咳嗽要想到肺炎」就會把答案帶過去。
所以同一個疾病的病例一律分在同一邊。

「同一個疾病」怎麼認定:
先把名稱正規化(大小寫、標點、所有格、括號裡的縮寫),再查 DISEASE_GROUPS。
這張表是人工讀過全部 183 個診斷名稱後列的,把「同一個病的不同寫法」(Hemophilia / Hemophilia A)
和「同一組鑑別診斷裡的近親」(幾種思覺失調類疾病)歸成一組。
它是人工判斷,不保證沒有遺漏:兩邊仍然可能有相關但沒被歸在一起的疾病。

為什麼用雜湊而不是亂數:
分法只由疾病組的名稱決定,不依賴亂數種子、也不依賴檔案裡的順序,
任何人在任何機器上重跑都會得到同一份測試集。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(HERE, "data", "agentclinic", "agentclinic_medqa_extended.jsonl")
DATA_SHA256 = "d35d276481f3810f0fcb920c72f10b629ec4266d85ce5f8db1ae56467c9a5a34"

SPLIT_DEV = "dev"
SPLIT_TEST = "test"


@dataclass(frozen=True)
class Case:
    id: str            # "ac-000" 起,依檔案順序
    objective: str     # 給醫師的任務說明(只有主訴)
    patient: dict      # 病人設定:病人代理只看得到這一塊
    exam: dict         # 理學檢查結果(純問診模式不使用)
    tests: dict        # 檢驗結果(純問診模式不使用)
    diagnosis: str     # 正確診斷:只有評分時才讀
    split: str         # SPLIT_DEV 或 SPLIT_TEST


def diagnosis_key(diagnosis: str) -> str:
    """把診斷名稱正規化:去掉括號裡的縮寫、所有格、大小寫與標點。"""
    text = re.sub(r"\([^)]*\)", " ", diagnosis.lower())
    text = re.sub(r"[’']s\b", "", text)
    return " ".join(re.findall(r"[a-z0-9]+", text))


# 正規化後的診斷名稱 -> 疾病組。沒列在這裡的,自己一組。
DISEASE_GROUPS = {
    # 同一個病的不同寫法,或疾病與它的亞型
    "hemophilia a": "hemophilia",
    "neonatal respiratory distress syndrome": "respiratory distress syndrome",
    "varicella": "chickenpox",
    "progressive multifocal encephalopathy": "progressive multifocal leukoencephalopathy",
    "men1": "multiple endocrine neoplasia",
    "multiple endocrine neoplasia 2a": "multiple endocrine neoplasia",
    "acute hepatitis b": "hepatitis b",
    "active chronic hepatitis b infection": "hepatitis b",
    "perforated gastric peptic ulcer": "gastric peptic ulcer",
    "apical lung tumor": "lung cancer",
    # 同一組鑑別診斷裡的近親:問診要問的東西幾乎一樣
    "schizophrenia": "psychotic disorder",
    "schizophreniform disorder": "psychotic disorder",
    "schizoaffective disorder": "psychotic disorder",
    "brief psychotic disorder": "psychotic disorder",
    "schizoid personality disorder": "cluster a personality disorder",
    "schizotypal personality disorder": "cluster a personality disorder",
    "physiological neonatal jaundice": "neonatal jaundice",
    "breast milk jaundice": "neonatal jaundice",
    "situational syncope": "reflex syncope",
    "vasovagal syncope": "reflex syncope",
    "acute myelogenous leukemia": "acute leukemia",
    "acute lymphoblastic leukemia": "acute leukemia",
}


def group_key(diagnosis: str) -> str:
    """這個診斷屬於哪個疾病組。分割、以及統計時「哪些病例不獨立」都用它。"""
    key = diagnosis_key(diagnosis)
    return DISEASE_GROUPS.get(key, key)


def split_of(diagnosis: str) -> str:
    """約三分之一的疾病組歸開發用,其餘歸測試用。"""
    digest = hashlib.sha1(group_key(diagnosis).encode("utf-8")).hexdigest()
    return SPLIT_DEV if int(digest, 16) % 3 == 0 else SPLIT_TEST


def file_sha256(path: str = DATA) -> str:
    """資料檔的雜湊。先把 CRLF 換成 LF 再算:Windows 上的 Git 取出檔案時可能自動換行尾,
    內容沒變、雜湊卻不同,會被誤判成檔案被換掉。"""
    with open(path, "rb") as handle:
        return hashlib.sha256(handle.read().replace(b"\r\n", b"\n")).hexdigest()


def load(path: str = DATA, split: str | None = None) -> list[Case]:
    cases = []
    with open(path, encoding="utf-8") as handle:
        for index, line in enumerate(l for l in handle if l.strip()):
            raw = json.loads(line)["OSCE_Examination"]
            diagnosis = raw["Correct_Diagnosis"]
            cases.append(Case(
                id=f"ac-{index:03d}",
                objective=raw.get("Objective_for_Doctor", ""),
                patient=raw["Patient_Actor"],
                exam=raw.get("Physical_Examination_Findings") or {},
                tests=raw.get("Test_Results") or {},
                diagnosis=diagnosis,
                split=split_of(diagnosis),
            ))
    if split is not None:
        cases = [c for c in cases if c.split == split]
    return cases


def _render(value, depth: int = 0) -> list[str]:
    """把巢狀的 dict / list 攤平成縮排的文字行。

    病人設定的欄位型別不一致(Review_of_Systems 有的是字串、有的是 dict),
    所以不逐欄位寫死,一律用同一套規則轉成文字。
    """
    pad = "  " * depth
    lines = []
    if isinstance(value, dict):
        for key, inner in value.items():
            label = str(key).replace("_", " ")
            if isinstance(inner, (dict, list)):
                lines.append(f"{pad}{label}:")
                lines.extend(_render(inner, depth + 1))
            else:
                lines.append(f"{pad}{label}: {inner}")
    elif isinstance(value, list):
        for inner in value:
            if isinstance(inner, (dict, list)):
                lines.extend(_render(inner, depth + 1))
            else:
                lines.append(f"{pad}- {inner}")
    else:
        lines.append(f"{pad}{value}")
    return lines


def patient_sheet(case: Case) -> str:
    """病人代理看到的全部內容:病例的 Patient_Actor 區塊。

    不含 Physical_Examination_Findings、Test_Results 與診斷這三個欄位。
    但資料集本身有些病例把檢查所見寫進了 Patient_Actor(見 EXAM_IN_SHEET),
    那些內容病人代理看得到、也可能說出來。
    """
    return "\n".join(_render(case.patient))


# Patient_Actor 區塊裡夾有理學檢查、生命徵象或檢驗結果的病例。
# 來源:關鍵字掃描全部 215 例後逐一人工檢視(2026-11-30)。哪些算「檢查所見」有判斷的成分
# (例如鞏膜黃染、瘀點算進來了),而且是下限,可能還有沒掃到的。
# 這些病例的病人代理說得出「檢查發現有心雜音」之類的話,不算純問診。
# 對所有做法的影響相同;report.py 可以排除它們再算一次,確認結論不靠這些病例。
EXAM_IN_SHEET = frozenset(f"ac-{n:03d}" for n in (
    7, 9, 21, 25, 29, 32, 38, 58, 72, 75, 76, 82, 83, 98, 105, 119, 131, 138, 152, 157,
    158, 163, 165, 191,
))


if __name__ == "__main__":
    everything = load()
    dev = [c for c in everything if c.split == SPLIT_DEV]
    test = [c for c in everything if c.split == SPLIT_TEST]
    print(f"共 {len(everything)} 例:開發用 {len(dev)} 例,測試用 {len(test)} 例")
    print(f"疾病組:開發用 {len({group_key(c.diagnosis) for c in dev})} 組,"
          f"測試用 {len({group_key(c.diagnosis) for c in test})} 組")
    print(f"病人設定裡夾有檢查所見的病例:測試用 {sum(1 for c in test if c.id in EXAM_IN_SHEET)} 例,"
          f"開發用 {sum(1 for c in dev if c.id in EXAM_IN_SHEET)} 例")
    print(f"資料檔雜湊相符:{file_sha256() == DATA_SHA256}")
