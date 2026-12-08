# -*- coding: utf-8 -*-
"""臉部動作的第一個試驗版:攝影機(或影片、照片)-> MediaPipe -> 和本人平常比 -> 事件與文字摘要。

老師 12/1 交代「找可以判斷臉部表情的模型,直接拿來試」。這支程式就是拿現成的 MediaPipe Face Landmarker
(Apache-2.0,CPU 即時)來試,還沒有接到用藥助理。它只輸出臉部動作,不判斷「有沒有聽懂」。

隱私:畫面只在記憶體裡處理,不存影像;--csv 只寫數值。

安裝(另外建一個 Python 環境,mediapipe 會裝它自己的 opencv,不要裝進原本的環境):
    python -m venv %USERPROFILE%/venvs/face-probe
    %USERPROFILE%/venvs/face-probe/Scripts/python -m pip install mediapipe
模型檔 face/models/face_landmarker.task 來自
    https://storage.googleapis.com/mediapipe-models/face_landmarker/face_landmarker/float16/latest/face_landmarker.task

用法(在 repo 根目錄):
    .../face-probe/Scripts/python face/face_probe.py                 # 筆電攝影機,開視窗即時顯示
    .../face-probe/Scripts/python face/face_probe.py --video a.mp4   # 影片檔
    .../face-probe/Scripts/python face/face_probe.py --image a.jpg   # 一張照片:印出 52 個係數
開攝影機時:前幾秒(--baseline-sec)請自然地看著螢幕,當作「平常的樣子」。
    空白鍵:開始/結束一段(例如「開始讀回答」到「讀完」),結束時印出這段的摘要
    q:結束,印出基準之後全部時間的摘要
照著做的測試(--guided):錄完平常的樣子之後,畫面依序提示做什麼(皺眉、點頭、轉頭、笑、閉眼……,見 signals.GUIDED_STEPS),
    數值檔每一格記下在做哪一步,做完自動計分:每一步該抓到的有沒有抓到、不該出現的有沒有出現。約 80 秒。
    .../face-probe/Scripts/python face/face_probe.py --guided --csv a.csv
事後重新計分(不用 mediapipe,一般的 python 就能跑):
    python face/face_probe.py --score a.csv
"""

import argparse
import csv
import os
import sys
import time

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import signals  # noqa: E402

MODEL = os.path.join(HERE, "models", "face_landmarker.task")


def make_landmarker(mode: str):
    import mediapipe as mp  # noqa: F401  (只在真的要跑時才載入,signals.py 的測試不需要它)
    from mediapipe.tasks.python import BaseOptions, vision
    running = {"image": vision.RunningMode.IMAGE, "video": vision.RunningMode.VIDEO}[mode]
    # 模型檔自己讀進來再交給 MediaPipe:路徑裡有中文(OneDrive\文件)時,MediaPipe 自己開檔會失敗
    with open(MODEL, "rb") as f:
        model = f.read()
    options = vision.FaceLandmarkerOptions(
        base_options=BaseOptions(model_asset_buffer=model), running_mode=running, num_faces=1,
        output_face_blendshapes=True, output_facial_transformation_matrixes=True)
    return vision.FaceLandmarker.create_from_options(options)


def frame_features(result) -> dict | None:
    if not result.face_blendshapes:
        return None
    shapes = {b.category_name: b.score for b in result.face_blendshapes[0]}
    matrix = result.facial_transformation_matrixes[0] if result.facial_transformation_matrixes else None
    return signals.features(shapes, matrix)


def run_image(path: str) -> None:
    import mediapipe as mp
    landmarker = make_landmarker("image")
    result = landmarker.detect(mp.Image.create_from_file(path))
    if not result.face_blendshapes:
        print("照片裡沒有找到臉")
        return
    for b in sorted(result.face_blendshapes[0], key=lambda b: -b.score):
        if b.score >= 0.05:
            print(f"  {b.category_name:<20} {b.score:.3f}")
    feats = frame_features(result)
    print("\n動作:" + "、".join(f"{signals.ACTIONS[k][0]} {v:.2f}" for k, v in feats.items() if k in signals.ACTIONS)
          + f";頭 yaw {feats.get('yaw', 0):.1f}°、pitch {feats.get('pitch', 0):.1f}°")
    print("(只有一張照片沒有「平常的樣子」可以比,這些是絕對數值,不能直接當成皺眉或微笑)")


def run_stream(source, baseline_sec: float, csv_path: str | None, window: bool, label: str,
               guided: bool = False) -> None:
    import cv2
    import mediapipe as mp
    capture = cv2.VideoCapture(source)
    if not capture.isOpened():
        print(f"打不開 {label}")
        return
    fps = capture.get(cv2.CAP_PROP_FPS) or 30.0
    is_file = isinstance(source, str)
    landmarker = make_landmarker("video")
    base = signals.Baseline()
    frames: list[tuple[float, dict | None]] = []     # 基準之後的每一格
    segment_start = None
    parts: dict[int, list] = {}      # 照著做:{第幾步: 那一步(不含放鬆)的每一格}
    step_now = None
    writer, handle = None, None
    if csv_path:
        handle = open(csv_path, "w", newline="", encoding="utf-8")
        writer = csv.writer(handle)
        writer.writerow(["sec", "face"] + list(signals.ACTIONS) + list(signals.ANGLES)
                        + [f"z_{k}" for k in signals.ACTIONS] + ["step"])
    started = time.time()
    index = 0
    timings = []
    print(f"{label}:前 {baseline_sec} 秒錄「平常的樣子」,請自然地看著螢幕")
    while True:
        ok, image = capture.read()
        if not ok:
            break
        t = index / fps if is_file else time.time() - started
        index += 1
        rgb = cv2.cvtColor(image, cv2.COLOR_BGR2RGB)
        tick = time.time()
        result = landmarker.detect_for_video(mp.Image(image_format=mp.ImageFormat.SRGB, data=rgb), int(t * 1000))
        timings.append(time.time() - tick)
        feats = frame_features(result)
        z = {}
        if t < baseline_sec:
            if feats:
                base.add(feats)
        else:
            if not base.center:
                if base.frames() < 10:
                    print("基準期間幾乎沒有看到臉,沒辦法比較。請讓臉在畫面中央、光線充足再試一次。")
                    break
                base.freeze()
                print(f"基準錄好了({base.frames()} 格)。之後的變化都和這段比。")
            frames.append((t, feats))
            z = base.z(feats) if feats else {}
            if guided:
                step_now = signals.guided_step(t - baseline_sec)
                if step_now is None:
                    break
                i, relax, _ = step_now
                if not relax:
                    if i not in parts:
                        print(f"[{t:.1f} 秒] 現在:{signals.GUIDED_STEPS[i][1]}({signals.GUIDED_STEPS[i][2]:.0f} 秒)")
                    parts.setdefault(i, []).append((t, feats))
        if writer:
            writer.writerow([f"{t:.3f}", int(feats is not None)]
                            + [f"{feats[k]:.4f}" if feats and k in feats else "" for k in signals.ACTIONS]
                            + [f"{feats[k]:.2f}" if feats and k in feats else "" for k in signals.ANGLES]
                            + [f"{z[k]:.2f}" if k in z else "" for k in signals.ACTIONS]
                            + [(f"{step_now[0]}" + ("r" if step_now[1] else "")) if step_now else ""])
        if window:
            draw(cv2, image, t, baseline_sec, feats, z, segment_start, step_now)
            cv2.imshow("face probe (space: segment, q: quit)", image)
            key = cv2.waitKey(1) & 0xFF
            if key == ord("q"):
                break
            if key == ord(" ") and base.center:
                if segment_start is None:
                    segment_start = len(frames)
                    print(f"[{t:.1f} 秒] 開始一段")
                else:
                    part = frames[segment_start:]
                    if len(part) > 1:
                        print(f"[{t:.1f} 秒] 這段:" + signals.describe(signals.analyse(part, base)))
                    segment_start = None
    capture.release()
    if window:
        cv2.destroyAllWindows()
    if handle:
        handle.close()
        print(f"每一格的數值寫在 {csv_path}")
    if timings:
        timings.sort()
        print(f"每格處理時間:中位數 {timings[len(timings) // 2] * 1000:.0f} 毫秒,共 {len(timings)} 格")
    if len(frames) > 1:
        print("基準之後全部:" + signals.describe(signals.analyse(frames, base)))
    if guided and parts:
        print("\n照著做的結果:")
        for line in signals.guided_report(parts, base):
            print("  " + line)
    elif not base.center:
        print("影片比基準時間還短,沒有可以比較的部分")


def draw(cv2, image, t, baseline_sec, feats, z, segment_start, step_now=None) -> None:
    """在畫面上寫每個動作的 z 值(英文,OpenCV 寫不了中文)。照著做時,上方用大字寫現在要做什麼。"""
    if step_now is not None:
        i, relax, left = step_now
        text = "relax" if relax else f"NOW: {signals.GUIDED_STEPS[i][0]}"
        cv2.putText(image, f"{text}  {left:3.1f}s", (10, image.shape[0] - 20), cv2.FONT_HERSHEY_SIMPLEX, 1.0,
                    (0, 200, 255), 3)
    lines = [f"t={t:5.1f}s"]
    if t < baseline_sec:
        lines.append(f"recording baseline... {baseline_sec - t:4.1f}s")
    elif not feats:
        lines.append("no face")
    else:
        for key in signals.ACTIONS:
            if key in z:
                lines.append(f"{key:<14} z={z[key]:+5.1f}" + ("  <==" if z[key] >= signals.Z_ON else ""))
        lines.append(f"yaw {feats.get('yaw', 0):+5.1f}  pitch {feats.get('pitch', 0):+5.1f}")
    if segment_start is not None:
        lines.append("SEGMENT RECORDING (space to end)")
    for i, line in enumerate(lines):
        cv2.putText(image, line, (10, 24 + 22 * i), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (0, 255, 0), 2)


def score_csv(path: str, baseline_sec: float) -> None:
    """用存下來的數值檔重算:平常的樣子(前 baseline_sec 秒)、基準之後全部的摘要;有「step」欄(--guided 錄的)就逐步計分。"""
    keys = list(signals.ACTIONS) + list(signals.ANGLES)
    base, frames, parts = signals.Baseline(), [], {}
    with open(path, encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    for row in rows:
        t = float(row["sec"])
        feats = {k: float(row[k]) for k in keys if row.get(k)} if row["face"] == "1" else None
        if t < baseline_sec:
            if feats:
                base.add(feats)
            continue
        frames.append((t, feats))
        step = row.get("step") or ""
        if step and not step.endswith("r"):
            parts.setdefault(int(step), []).append((t, feats))
    if base.frames() < 10:
        print("基準期間幾乎沒有看到臉,沒辦法比較")
        return
    base.freeze()
    print(f"{path}:{len(rows)} 格,平常的樣子 {base.frames()} 格")
    if len(frames) > 1:
        print("基準之後全部:" + signals.describe(signals.analyse(frames, base)))
    if parts:
        print("\n照著做的結果:")
        for line in signals.guided_report(parts, base):
            print("  " + line)
    else:
        print("(這個檔沒有「step」欄,不是照著做錄的,只能看全部的摘要)")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--camera", type=int, default=0, help="攝影機編號(預設 0)")
    parser.add_argument("--video", help="改讀影片檔")
    parser.add_argument("--image", help="只看一張照片")
    parser.add_argument("--baseline-sec", type=float, default=8.0)
    parser.add_argument("--csv", help="每一格的數值寫到這個檔(只有數值,沒有影像)")
    parser.add_argument("--no-window", action="store_true", help="不開視窗(影片檔、遠端機器用)")
    parser.add_argument("--guided", action="store_true", help="照著做的測試:畫面依序提示動作,做完自動計分")
    parser.add_argument("--score", help="重新計分一個存下來的數值檔(不開攝影機)")
    args = parser.parse_args()
    if args.score:
        score_csv(args.score, args.baseline_sec)
        return
    if not os.path.exists(MODEL):
        print(f"找不到模型檔 {MODEL}(下載網址見檔案開頭的說明)")
        return
    if args.image:
        run_image(args.image)
    elif args.video:
        run_stream(args.video, args.baseline_sec, args.csv, not args.no_window, f"影片 {args.video}", args.guided)
    else:
        run_stream(args.camera, args.baseline_sec, args.csv, not args.no_window, f"攝影機 {args.camera}", args.guided)


if __name__ == "__main__":
    main()
