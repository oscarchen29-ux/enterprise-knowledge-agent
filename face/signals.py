# -*- coding: utf-8 -*-
"""把每一格畫面的臉部數值,整理成「和這個人平常比,變了什麼」。

這個檔案只做計算,不碰攝影機、不碰模型(face_probe.py 負責那些),所以沒有攝影機也能測。

輸入:MediaPipe Face Landmarker 每一格給的
    52 個表情係數(blendshapes,0~1)   例:browDownLeft = 左眉下壓的程度
    臉的轉動矩陣(4x4)                  算出頭往左右轉(yaw)、上下點(pitch)幾度
輸出:
    幾個臉部動作的數值(和 FACS 動作單元 AU 大致對應,但 MediaPipe 的係數沒有經過 FACS 驗證,只算近似)
    相對於「這個人自己的平常」高了幾個標準差(z 值)
    一段時間裡發生了哪些事件(皺眉、視線離開、點頭、搖頭),以及一段給人(或給語言模型)看的文字摘要

為什麼要「和自己平常比」:老師 12/1 說的「有人天生就是皺眉」。實測 MediaPipe 的範例照片(一個在笑的人),
browDown(皺眉)是 0.84 —— 笑的時候眼睛瞇起來、眉毛也跟著往下,絕對數值會把笑臉當成皺眉。
所以先錄一段這個人平常的樣子當基準,之後只看「比基準高出多少」;笑的時候不算皺眉。

這裡輸出的是臉部動作,不是「有沒有聽懂」。從臉部動作推到聽懂與否,文獻上準確度很低
(見 Downloads/臉部判斷聽懂_開源模型調查_20261201.md),要用回授法(teach-back)的結果當標準答案來量。
"""

import math

# 臉部動作:(顯示的名字, 用到的係數)。左右兩邊取平均。
ACTIONS = {
    "brow_down": ("皺眉", ("browDownLeft", "browDownRight")),          # 約 AU4
    "brow_inner_up": ("眉頭上揚", ("browInnerUp",)),                     # 約 AU1
    "eye_squint": ("瞇眼", ("eyeSquintLeft", "eyeSquintRight")),        # 約 AU7
    "smile": ("微笑", ("mouthSmileLeft", "mouthSmileRight")),           # 約 AU12
    "mouth_press": ("抿嘴", ("mouthPressLeft", "mouthPressRight")),     # 約 AU24
    "blink": ("閉眼", ("eyeBlinkLeft", "eyeBlinkRight")),
}
ANGLES = ("yaw", "pitch")   # 頭左右轉、上下點(度)

# 基準的標準差下限:平常幾乎不動的人,標準差很小,一點點變化 z 值就爆大
STD_FLOOR = {"yaw": 3.0, "pitch": 3.0}
STD_FLOOR_ACTION = 0.04

Z_ON = 2.5            # 高出平常幾個標準差,才算「有這個動作」
MIN_EVENT_SEC = 0.6   # 至少持續多久才算一次(擋掉一瞬間的雜訊)
SMILE_Z = 2.0         # 這時候在笑(比平常高 2 個標準差以上),皺眉、瞇眼不算
AWAY_DEG = 25.0       # 頭轉開(相對於平常)幾度以上,算視線離開螢幕
NOD_DEG = 7.0         # 點頭/搖頭:往一邊轉這麼多度、再轉回來
NOD_MAX_SEC = 1.2     # 一次點頭(去、回)在這個時間內完成
BLINK_ON = 0.5        # 閉眼係數超過這個值算閉著


def angles(matrix) -> tuple[float, float]:
    """4x4 轉動矩陣 -> (yaw, pitch) 度。yaw 正 = 往畫面一側轉;pitch 正 = 抬頭。只用前 3x3。"""
    r = [[float(matrix[i][j]) for j in range(3)] for i in range(3)]
    pitch = math.degrees(math.asin(max(-1.0, min(1.0, -r[1][2]))))
    yaw = math.degrees(math.atan2(r[0][2], r[2][2]))
    return yaw, pitch


def features(blendshapes: dict, matrix=None) -> dict:
    """一格畫面的數值。blendshapes:{係數名: 0~1};matrix:4x4(沒有就不算角度)。"""
    out = {}
    for key, (_, names) in ACTIONS.items():
        values = [blendshapes[n] for n in names if n in blendshapes]
        if values:
            out[key] = sum(values) / len(values)
    if matrix is not None:
        out["yaw"], out["pitch"] = angles(matrix)
    return out


def _median(values: list[float]) -> float:
    s = sorted(values)
    n = len(s)
    return s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2


class Baseline:
    """這個人平常的樣子:每個數值的中位數,和用 MAD 估的標準差(眨眼、一瞬間的動作不會把基準拉走)。"""

    def __init__(self):
        self.samples: dict[str, list[float]] = {}
        self.center: dict[str, float] = {}
        self.spread: dict[str, float] = {}

    def add(self, feats: dict) -> None:
        for key, value in feats.items():
            self.samples.setdefault(key, []).append(value)

    def frames(self) -> int:
        return max((len(v) for v in self.samples.values()), default=0)

    def freeze(self) -> None:
        for key, values in self.samples.items():
            center = _median(values)
            mad = _median([abs(v - center) for v in values]) * 1.4826
            self.center[key] = center
            self.spread[key] = max(mad, STD_FLOOR.get(key, STD_FLOOR_ACTION))

    def z(self, feats: dict) -> dict:
        return {k: (v - self.center[k]) / self.spread[k] for k, v in feats.items() if k in self.center}

    def offset(self, feats: dict) -> dict:
        """角度相對於平常差幾度(視線離開、點頭用度數比較直觀,不用 z 值)。"""
        return {k: feats[k] - self.center[k] for k in ANGLES if k in feats and k in self.center}


def _runs(flags: list[tuple[float, bool]], min_sec: float) -> list[tuple[float, float]]:
    """[(時間, 有沒有)] -> 持續夠久的區間 [(開始, 結束)]。"""
    runs, start, last = [], None, None
    for t, on in flags:
        if on and start is None:
            start = t
        if not on and start is not None:
            if last - start >= min_sec:
                runs.append((start, last))
            start = None
        last = t
    if start is not None and last - start >= min_sec:
        runs.append((start, last))
    return runs


def _swings(series: list[tuple[float, float]], deg: float, max_sec: float) -> list[float]:
    """點頭/搖頭:角度離開平常超過 deg、在 max_sec 內又回到一半以內。回傳每一次的時間。"""
    events, out_at, stuck = [], None, False
    for t, value in series:
        if stuck:
            # 轉過去就沒回來:是轉頭、看別的地方,不是點頭。要先回到平常附近,才開始算下一次
            stuck = abs(value) > deg / 2
            continue
        if out_at is None and abs(value) >= deg:
            out_at = t
        elif out_at is not None:
            if abs(value) <= deg / 2:
                if t - out_at <= max_sec:
                    events.append(out_at)
                out_at = None
            elif t - out_at > max_sec:
                out_at, stuck = None, True
    return events


def analyse(frames: list[tuple[float, dict | None]], base: Baseline) -> dict:
    """一段時間的每一格 [(秒, 數值或 None=沒看到臉)] -> 事件和統計。"""
    seen = [(t, f) for t, f in frames if f]
    result = {"seconds": round(frames[-1][0] - frames[0][0], 1) if len(frames) > 1 else 0.0,
              "face_seconds": 0.0, "events": {}, "peak_z": {}, "nods": 0, "shakes": 0, "away": [], "blinks": 0}
    if not seen:
        result["away"] = [(frames[0][0], frames[-1][0])] if frames else []
        return result
    step = [b[0] - a[0] for a, b in zip(frames, frames[1:])]
    dt = _median(step) if step else 0.0
    result["face_seconds"] = round(len(seen) * dt, 1)
    zs = [(t, base.z(f)) for t, f in seen]
    offs = [(t, base.offset(f)) for t, f in seen]
    smiling = {t: z.get("smile", 0.0) >= SMILE_Z for t, z in zs}
    for key in ("brow_down", "brow_inner_up", "eye_squint", "mouth_press"):
        def on(t, z):
            if z.get(key, 0.0) < Z_ON:
                return False
            # 笑的時候眉毛、眼睛也會跟著動:不算皺眉、瞇眼
            return not (key in ("brow_down", "eye_squint") and smiling[t])
        runs = _runs([(t, on(t, z)) for t, z in zs], MIN_EVENT_SEC)
        if runs:
            result["events"][key] = runs
        peaks = [z[key] for t, z in zs if key in z and not (key in ("brow_down", "eye_squint") and smiling[t])]
        if peaks:
            result["peak_z"][key] = round(max(peaks), 1)
    smile_runs = _runs([(t, smiling[t]) for t, _ in zs], MIN_EVENT_SEC)
    if smile_runs:
        result["events"]["smile"] = smile_runs
    # 視線離開:頭轉開太多,或根本沒看到臉
    away = [(t, f is None or any(abs(o) >= AWAY_DEG for o in base.offset(f).values())) for t, f in frames]
    result["away"] = _runs(away, MIN_EVENT_SEC)
    result["nods"] = len(_swings([(t, o["pitch"]) for t, o in offs if "pitch" in o], NOD_DEG, NOD_MAX_SEC))
    result["shakes"] = len(_swings([(t, o["yaw"]) for t, o in offs if "yaw" in o], NOD_DEG, NOD_MAX_SEC))
    closed = [f.get("blink", 0.0) >= BLINK_ON for _, f in seen]
    result["blinks"] = sum(1 for a, b in zip(closed, closed[1:]) if b and not a)
    return result


def describe(result: dict) -> str:
    """analyse 的結果 -> 一段中文摘要。之後要接到對話時,可以把這段文字交給語言模型。"""
    parts = [f"這段 {result['seconds']} 秒(看到臉 {result['face_seconds']} 秒)"]
    for key, (name, _) in ACTIONS.items():
        runs = result["events"].get(key)
        if not runs:
            continue
        total = sum(b - a for a, b in runs)
        peak = result["peak_z"].get(key)
        parts.append(f"{name} {len(runs)} 次,共 {total:.1f} 秒" + (f"(最高比平常多 {peak} 個標準差)" if peak else ""))
    if result["away"]:
        parts.append(f"視線離開螢幕 {len(result['away'])} 次,共 {sum(b - a for a, b in result['away']):.1f} 秒")
    if result["nods"]:
        parts.append(f"點頭 {result['nods']} 次")
    if result["shakes"]:
        parts.append(f"搖頭 {result['shakes']} 次")
    minutes = result["face_seconds"] / 60
    if minutes > 0:
        parts.append(f"眨眼 {result['blinks']} 次(每分鐘約 {result['blinks'] / minutes:.0f} 次)")
    if len(parts) == 1:
        parts.append("沒有明顯的臉部動作")
    return parts[0] + ":" + ";".join(parts[1:]) + "。"


# ---- 照著做的測試(face_probe.py --guided)----
# 第一次讓使用者自己按空白鍵分段(2026-12-08):摘要只印在終端機、數值檔裡沒有分段,事後對不上哪一段在做什麼,
# 就沒辦法算「哪幾項抓對」。照著做:畫面依序提示做什麼(倒數),數值檔每一格記下這時候在做哪一步,做完自動計分。
# 每一步:(畫面上的英文提示(OpenCV 寫不了中文), 中文名稱, 秒數, 該抓到的, 不該出現的)。
# 名稱用 analyse 結果裡的:ACTIONS 的動作、"nods"、"shakes"、"away"。
# 每一步後面接 RELAX_SEC 秒放鬆(不計分),下一步才不會算到上一步的尾巴。
RELAX_SEC = 3.0
GUIDED_STEPS = [
    ("FROWN hard", "用力皺眉", 3.0, {"brow_down"}, set()),
    ("NOD twice", "點頭兩下", 4.0, {"nods"}, set()),
    ("SHAKE head twice", "搖頭兩下", 4.0, {"shakes"}, set()),
    # 第一次試:瞇眼的格子有八成是頭轉開的時候(角度讓眼睛看起來變細),所以轉頭時不該出現瞇眼、皺眉
    ("TURN head to the side", "頭轉向旁邊", 3.0, {"away"}, {"brow_down", "eye_squint"}),
    ("SMILE", "微笑", 3.0, {"smile"}, {"brow_down"}),
    ("LAUGH, show teeth", "大笑、露出牙齒", 3.0, {"smile"}, {"brow_down"}),
    # 第一次試:皺眉最高的那幾格(比平常多 8 個標準差以上),16 格有 15 格眼睛幾乎閉著。閉眼本身會不會被當成皺眉
    ("CLOSE your eyes", "閉上眼睛", 3.0, set(), {"brow_down", "eye_squint"}),
    ("SQUINT, read tiny text", "瞇眼(像在看很小的字)", 3.0, {"eye_squint"}, set()),
    ("PRESS lips together", "抿嘴", 3.0, {"mouth_press"}, set()),
    ("RAISE inner brows, puzzled", "眉頭上揚(疑惑)", 3.0, {"brow_inner_up"}, set()),
    ("look at screen, NATURAL", "自然看螢幕", 6.0, set(),
     {"brow_down", "brow_inner_up", "eye_squint", "smile", "mouth_press", "nods", "shakes", "away"}),
]
NAMES = {key: name for key, (name, _) in ACTIONS.items()} | {"nods": "點頭", "shakes": "搖頭", "away": "視線離開"}


def guided_total() -> float:
    return sum(step[2] + RELAX_SEC for step in GUIDED_STEPS)


def guided_step(elapsed: float):
    """錄完平常的樣子之後過了幾秒 -> (第幾步, 是不是在放鬆, 這一段還剩幾秒);全部做完回傳 None。"""
    start = 0.0
    for i, step in enumerate(GUIDED_STEPS):
        if elapsed < start + step[2]:
            return i, False, start + step[2] - elapsed
        start += step[2]
        if elapsed < start + RELAX_SEC:
            return i, True, start + RELAX_SEC - elapsed
        start += RELAX_SEC
    return None


def detected(result: dict) -> set:
    """analyse 的結果裡出現了哪些(名稱同 GUIDED_STEPS)。"""
    found = set(result["events"])
    for key in ("nods", "shakes", "away"):
        if result[key]:
            found.add(key)
    return found


def guided_report(parts: dict, base: Baseline) -> list[str]:
    """parts:{第幾步: 那一步(不含放鬆)的每一格}。每一步一行:該抓到的有沒有抓到、不該出現的有沒有出現,最後一行總計。"""
    lines, caught, expected, wrong = [], 0, 0, 0
    for i, (_, name, _, should, should_not) in enumerate(GUIDED_STEPS):
        frames = parts.get(i) or []
        if len(frames) < 2:
            lines.append(f"{name}:沒有錄到")
            continue
        result = analyse(frames, base)
        found = detected(result)
        missed, bad = should - found, should_not & found
        caught += len(should) - len(missed)
        expected += len(should)
        wrong += len(bad)
        verdict = []
        if should:
            verdict.append(("沒抓到" if missed else "有抓到") + "、".join(NAMES[k] for k in sorted(should)))
        verdict.append(("不該有卻出現:" + "、".join(NAMES[k] for k in sorted(bad))) if bad else "沒有出現不該有的")
        lines.append(f"{name}:" + ";".join(verdict) + f"({describe(result)})")
    lines.append(f"總計:該抓到的 {caught}/{expected} 項抓到;不該出現的出現了 {wrong} 項")
    return lines
