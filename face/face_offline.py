# -*- coding: utf-8 -*-
"""face/signals.py 的離線檢查:用造出來的數值序列,確認「和平常比」「事件」「摘要」算得對。
不需要攝影機、不需要 mediapipe,一般的 python 就能跑:  python face/face_offline.py
"""

import math
import os
import random
import sys

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import signals  # noqa: E402

results = []


def check(name: str, ok: bool, detail="") -> None:
    results.append(bool(ok))
    print(f"  {'通過' if ok else '沒通過'}  {name}" + (f"\n          {detail}" if not ok else ""))


FPS = 30
rng = random.Random(7)


def person(seconds: float, start: float = 0.0, brow=0.30, smile=0.05, yaw=0.0, pitch=0.0, change=None):
    """一個人的序列:平常的皺眉值 brow(有人天生就高)、小小的雜訊;change(t, feats) 可以改某幾格。"""
    frames = []
    for i in range(int(seconds * FPS)):
        t = start + i / FPS
        f = {"brow_down": brow + rng.gauss(0, 0.02), "brow_inner_up": 0.05 + rng.gauss(0, 0.01),
             "eye_squint": 0.2 + rng.gauss(0, 0.02), "smile": smile + rng.gauss(0, 0.01),
             "mouth_press": 0.1 + rng.gauss(0, 0.01), "blink": 0.05,
             "yaw": yaw + rng.gauss(0, 0.8), "pitch": pitch + rng.gauss(0, 0.8)}
        if change:
            f = change(t, f)
        frames.append((t, f))
    return frames


def baseline_of(frames):
    base = signals.Baseline()
    for _, f in frames:
        if f:
            base.add(f)
    base.freeze()
    return base


print("一、角度")
yaw, pitch = signals.angles([[1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 1, 0], [0, 0, 0, 1]])
check("沒有轉動 -> yaw 0、pitch 0", abs(yaw) < 1e-6 and abs(pitch) < 1e-6, (yaw, pitch))
a = math.radians(20)
yaw, _ = signals.angles([[math.cos(a), 0, math.sin(a), 0], [0, 1, 0, 0], [-math.sin(a), 0, math.cos(a), 0], [0, 0, 0, 1]])
check("繞垂直軸轉 20 度 -> yaw 20", abs(yaw - 20) < 1e-6, yaw)
_, pitch = signals.angles([[1, 0, 0, 0], [0, math.cos(a), -math.sin(a), 0], [0, math.sin(a), math.cos(a), 0], [0, 0, 0, 1]])
check("繞水平軸轉 20 度 -> |pitch| 20", abs(abs(pitch) - 20) < 1e-6, pitch)
f = signals.features({"browDownLeft": 0.8, "browDownRight": 0.6, "mouthSmileLeft": 0.1})
check("左右取平均;只有一邊也算", abs(f["brow_down"] - 0.7) < 1e-9 and abs(f["smile"] - 0.1) < 1e-9 and "yaw" not in f, f)

print("\n二、和本人平常比")
calm = person(8)
base = baseline_of(calm)
check("基準用中位數:平常 0.30 的人,基準就是 0.30 左右", abs(base.center["brow_down"] - 0.30) < 0.02, base.center)
later = person(10, start=8)
result = signals.analyse(later, base)
check("之後還是平常的樣子 -> 沒有事件", not result["events"] and not result["away"] and result["nods"] == 0
      and result["shakes"] == 0, result)

frowner = baseline_of(person(8, brow=0.75))
result = signals.analyse(person(10, start=8, brow=0.75), frowner)
check("天生眉毛就低(平常皺眉值 0.75)的人,一直這樣 -> 不算皺眉", "brow_down" not in result["events"], result["events"])


def frown(t0, t1, value=0.65):
    return lambda t, f: {**f, "brow_down": value + rng.gauss(0, 0.02)} if t0 <= t < t1 else f


result = signals.analyse(person(10, start=8, change=frown(11, 13)), base)
runs = result["events"].get("brow_down", [])
check("11~13 秒皺眉(0.30 -> 0.65)-> 抓到一次,約 2 秒", len(runs) == 1 and 1.7 <= runs[0][1] - runs[0][0] <= 2.1, runs)
result = signals.analyse(person(10, start=8, change=frown(11, 11.3)), base)
check("皺眉只有 0.3 秒(一瞬間)-> 不算", "brow_down" not in result["events"], result["events"])


def smile_frown(t0, t1):
    return lambda t, f: {**f, "brow_down": 0.8, "eye_squint": 0.7, "smile": 0.9} if t0 <= t < t1 else f


result = signals.analyse(person(10, start=8, change=smile_frown(11, 14)), base)
check("笑的時候眉毛、眼睛跟著動(MediaPipe 範例照片就是這樣)-> 算微笑,不算皺眉、瞇眼",
      "smile" in result["events"] and "brow_down" not in result["events"] and "eye_squint" not in result["events"],
      result["events"])

print("\n三、頭的動作")


def nods(t0, count, amp=12.0, period=0.8):
    def change(t, f):
        if t0 <= t < t0 + count * period:
            phase = (t - t0) / period
            return {**f, "pitch": -amp * math.sin(math.pi * (phase % 1.0))}
        return f
    return change


result = signals.analyse(person(10, start=8, change=nods(10, 3)), base)
check("點頭 3 次(往下 12 度再回來,每次 0.8 秒)-> 點頭 3 次", result["nods"] == 3 and result["shakes"] == 0, result)


def turn_away(t0, t1, deg=35.0):
    return lambda t, f: {**f, "yaw": deg} if t0 <= t < t1 else f


result = signals.analyse(person(10, start=8, change=turn_away(10, 13)), base)
check("轉頭看旁邊 3 秒(35 度)-> 視線離開 1 次;不算搖頭", len(result["away"]) == 1 and result["shakes"] == 0, result)
frames = person(10, start=8)
frames = [(t, None if 12 <= t < 14 else f) for t, f in frames]
result = signals.analyse(frames, base)
check("臉離開畫面 2 秒 -> 視線離開 1 次", len(result["away"]) == 1, result["away"])

print("\n四、摘要")
text = signals.describe(signals.analyse(person(10, start=8, change=frown(11, 13)), base))
check("摘要寫出皺眉的次數、秒數、比平常多幾個標準差", "皺眉 1 次" in text and "標準差" in text, text)
text = signals.describe(signals.analyse(person(10, start=8), base))
check("沒有動作 -> 說沒有明顯的臉部動作", "沒有明顯的臉部動作" in text or "眨眼" in text, text)

print("\n五、照著做的測試(--guided)的時間表和計分")
first = signals.GUIDED_STEPS[0][2]
check("時間表:第一步從 0 秒開始;做完接放鬆;再來是第二步;全部做完回傳 None",
      signals.guided_step(0)[:2] == (0, False) and signals.guided_step(first + 0.1)[:2] == (0, True)
      and signals.guided_step(first + signals.RELAX_SEC + 0.1)[:2] == (1, False)
      and signals.guided_step(signals.guided_total() + 0.1) is None)


def step_frames(i, change=None):
    """第 i 步那幾秒的格子(時間照時間表排)。"""
    start = sum(s[2] + signals.RELAX_SEC for s in signals.GUIDED_STEPS[:i])
    return person(signals.GUIDED_STEPS[i][2], start=8 + start, change=change)


index = {step[1]: i for i, step in enumerate(signals.GUIDED_STEPS)}
parts = {i: step_frames(i) for i in range(len(signals.GUIDED_STEPS))}
s = index["用力皺眉"]
start = parts[s][0][0]
parts[s] = step_frames(s, frown(start + 0.3, start + 2.7))
s = index["微笑"]
start = parts[s][0][0]
parts[s] = step_frames(s, smile_frown(start + 0.3, start + 2.7))
lines = signals.guided_report(parts, base)
frown_line = next(line for line in lines if line.startswith("用力皺眉"))
smile_line = next(line for line in lines if line.startswith("微笑"))
natural_line = next(line for line in lines if line.startswith("自然看螢幕"))
nod_line = next(line for line in lines if line.startswith("點頭兩下"))
check("計分:皺眉那一步有皺眉 ->「有抓到皺眉」;笑的時候眉毛跟著動 ->「有抓到微笑」、沒有「不該有卻出現」;"
      "自然看螢幕什麼都沒做 -> 沒有不該有的;點頭那一步沒點頭 ->「沒抓到點頭」;總計算對",
      "有抓到皺眉" in frown_line and "有抓到微笑" in smile_line and "不該有卻出現" not in smile_line
      and "沒有出現不該有的" in natural_line and "沒抓到點頭" in nod_line
      and lines[-1].startswith("總計:該抓到的 2/"), "\n".join(lines))
parts[index["閉上眼睛"]] = step_frames(index["閉上眼睛"], frown(0, 999, value=0.9))
lines = signals.guided_report(parts, base)
check("閉眼那一步皺眉值跳高 ->「不該有卻出現:皺眉」,總計多一項",
      "不該有卻出現:皺眉" in next(line for line in lines if line.startswith("閉上眼睛"))
      and "不該出現的出現了 1 項" in lines[-1], lines[-1])

print(f"\n臉部離線檢查:{sum(results)}/{len(results)} 項通過")
sys.exit(0 if all(results) else 1)
