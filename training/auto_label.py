#!/usr/bin/env python3
"""用比較大的「老師」模型離線自動標註實拍影片（取代人工標註），並用物理規則過濾。

老師模型（都在這台電腦上跑，影片不會離開電腦；來源和授權見 docs/DATA.md 4c）：
  - 籃框、籃板：Google OWLv2（google/owlv2-large-patch14-ensemble，Apache-2.0），先看整張、再放大籃框附近重看一次
  - 球、人：Ultralytics YOLO26x（COCO 預訓練，AGPL-3.0），用 1920 的輸入看 4K 畫面

步驟（PowerShell，一行一個）：

    python training/auto_label.py rim       # 每支影片抽 16 幀找籃框、籃板（全部影片；給清單和基準測試用）
    python training/auto_label.py list      # 哪些影片可以當訓練資料、哪些不行和原因
    python training/auto_label.py balls     # 只對「可以當訓練資料」的影片逐幀找球和人，順便量鏡頭的移動
    python training/auto_label.py build     # 物理規則過濾 → 挑幀 → 老師框籃框和籃板 → data/auto_labels/ → 抽 30 張拼圖
    python training/auto_label.py public    # 替公開資料集補上籃板框（公開資料集沒有籃板標註）
    python training/auto_label.py rimfix    # 公開資料的模型訓練好之後：把自動標註的籃框換成人標的畫法（老師框得太寬，見 cmd_rimfix）

哪些影片可以當訓練資料：data/real/_inventory.csv 裡，原始拍攝不屬於「正確／錯誤」任何一支片段的影片
（有答案的片段和它們的原始長片只用來評估，不可以進訓練資料）；來源不明、沒辦法確認和評估片段無關的也不用。

物理規則（不符合的丟掉）。影片是手持的、鏡頭會跟著球轉，所以先量每一幀「整個畫面移動了多少」（背景特徵點位移的中位數），
球和籃框的座標都扣掉鏡頭的累計移動之後再檢查：
  1. 球：同一次飛行的球心要能擬合成拋物線（水平等速、垂直等加速度，加速度的大小要和重力換算成像素後對得上）。
     沒有落在拋物線上的球，只有老師很有把握（信心 0.6 以上）、大小又合理時才留；
     信心不上不下的球框所在的整張畫面不用；飛行途中老師漏掉球的那幾幀也不用（畫面裡有一顆沒標的球）。
  2. 籃框：扣掉鏡頭移動之後位置要穩定（和前後 3 秒內的畫面比，偏離超過四分之一個框寬就不用）；
     前後都有籃框、照鏡頭的移動它應該還在畫面裡卻沒框到的畫面不用；籃框在畫面裡、籃板卻沒框到的畫面也不用。
     老師會把球、地上的小球門、籃板上的方框叫成籃框：只收「高寬差不多、緊貼著籃板、寬度約是籃板高度四成」的那一個。
  3. 大小：球的直徑要和籃框寬度成合理比例（同一個深度是 0.5 倍左右；球員離鏡頭比籃框近或遠，放寬到 0.2–1.3 倍）。

輸出都在 data/ 底下（不進版控）。抽查用的拼圖 data/real/_review/auto_labels_30.jpg 含真人，只在這台電腦看。
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import random
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tools.real_inventory import key_of, list_videos  # noqa: E402

OWL_ID = "google/owlv2-large-patch14-ensemble"
YOLO_TEACHER = "yolo26x.pt"
RIM_OUTER_M = 0.486
BALL_M = 0.24
G = 9.81

#: OWLv2 的文字提示 → 我們的類別。每個類別給幾種說法，取分數最高的。
OWL_PROMPTS = {
    "rim": ["a basketball rim with net", "a basketball hoop"],
    "backboard": ["a basketball backboard"],
    # 干擾項：讓「球」「球門」「人」有自己的說法可以對，才不會被歸到籃框（抽查時看到球和地上的小球門被當成籃框）
    "other": ["a basketball", "a soccer goal", "a metal barrier fence", "a person", "a pole"],
}
OWL_CONF = {"rim": 0.15, "backboard": 0.15, "other": 0.15}


# ── 讀幀 ───────────────────────────────────────────────────────────────────────

def frames_at(path: Path, want_idx: set[int]):
    """依序走過影片，只把需要的幀轉成 RGB（全尺寸）。"""
    from arclog.video import iter_frames

    last = max(want_idx) if want_idx else -1
    for fr in iter_frames(path):
        if fr.index in want_idx:
            yield fr.index, fr.time, fr.to_rgb()
        if fr.index >= last:
            break


def load_inventory(root: Path) -> list[dict]:
    with (root / "_inventory.csv").open(encoding="utf-8-sig", newline="") as fh:
        return list(csv.DictReader(fh))


def training_videos(root: Path) -> tuple[list[dict], list[dict]]:
    """回傳（可以當訓練資料的, 不能用的＋原因）。"""
    rows = load_inventory(root)
    eval_groups = {r["同時段群組"] for r in rows if r["資料夾"] in ("正確", "錯誤")}
    eval_shoots = {r["原始拍攝"] for r in rows if r["資料夾"] in ("正確", "錯誤")}
    ok, no = [], []
    for r in rows:
        if r["資料夾"] in ("正確", "錯誤"):
            no.append({**r, "原因": "有答案的評估片段"})
        elif r["原始拍攝"] in eval_shoots or r["路徑"] in eval_shoots or r["同時段群組"] in eval_groups:
            no.append({**r, "原因": "評估片段的原始長片（或同一時段另一支手機拍的）"})
        elif not r["裝置"]:
            no.append({**r, "原因": "來源不明（轉傳或螢幕錄影），沒辦法確認和評估片段無關"})
        else:
            ok.append(r)
    return ok, no


# ── OWLv2：籃框、籃板 ──────────────────────────────────────────────────────────

class Owl:
    def __init__(self, device: str = "cuda"):
        import torch
        from transformers import Owlv2ForObjectDetection, Owlv2Processor

        self.torch = torch
        self.device = device
        self.proc = Owlv2Processor.from_pretrained(OWL_ID)
        self.model = Owlv2ForObjectDetection.from_pretrained(OWL_ID, torch_dtype=torch.float16 if device == "cuda" else torch.float32).to(device).eval()
        self.texts = [t for ts in OWL_PROMPTS.values() for t in ts]
        self.cls_of = [c for c, ts in OWL_PROMPTS.items() for _ in ts]

    def detect(self, rgb) -> list[dict]:
        """回傳 [{'cls','x0','y0','x1','y1','conf'}]（rgb 的像素座標）。"""
        import numpy as np
        from PIL import Image

        torch = self.torch
        h, w = rgb.shape[:2]
        inputs = self.proc(text=[self.texts], images=Image.fromarray(rgb), return_tensors="pt").to(self.device)
        if self.device == "cuda":
            inputs["pixel_values"] = inputs["pixel_values"].half()
        with torch.no_grad():
            out = self.model(**inputs)
        # OWLv2 的前處理把圖補成正方形（補在右邊和下面），所以換回座標時要用長邊
        side = max(h, w)
        res = self.proc.post_process_grounded_object_detection(out, threshold=min(OWL_CONF.values()), target_sizes=torch.tensor([[side, side]], device=self.device))[0]
        boxes = res["boxes"].float().cpu().numpy()
        scores = res["scores"].float().cpu().numpy()
        labels = res["labels"].cpu().numpy()
        dets = []
        for b, s, l in zip(boxes, scores, labels):
            cls = self.cls_of[int(l)]
            if s < OWL_CONF[cls]:
                continue
            x0, y0, x1, y1 = (float(v) for v in b)
            x0, x1 = max(0.0, x0), min(float(w), x1)
            y0, y1 = max(0.0, y0), min(float(h), y1)
            if x1 - x0 < 2 or y1 - y0 < 2:
                continue
            dets.append({"cls": cls, "x0": x0, "y0": y0, "x1": x1, "y1": y1, "conf": float(s)})
        return [d for d in nms_per_class(dets, 0.5) if d["cls"] != "other"]


def iou(a: dict, b: dict) -> float:
    ix = max(0.0, min(a["x1"], b["x1"]) - max(a["x0"], b["x0"]))
    iy = max(0.0, min(a["y1"], b["y1"]) - max(a["y0"], b["y0"]))
    inter = ix * iy
    ua = (a["x1"] - a["x0"]) * (a["y1"] - a["y0"]) + (b["x1"] - b["x0"]) * (b["y1"] - b["y0"]) - inter
    return inter / ua if ua > 0 else 0.0


def nms_per_class(dets: list[dict], thr: float) -> list[dict]:
    out = []
    for cls in {d["cls"] for d in dets}:
        keep: list[dict] = []
        for d in sorted((d for d in dets if d["cls"] == cls), key=lambda d: -d["conf"]):
            if all(iou(d, k) <= thr for k in keep):
                keep.append(d)
        out.extend(keep)
    return out


def pick_rim(dets: list[dict], min_conf: float = 0.25) -> tuple[dict | None, dict | None]:
    """從一幀的框裡挑出「真的籃框」和它的籃板。

    老師會把很多東西叫成籃框（籃板上的小方框、整個籃架、地上的小球門、甚至球）。真的籃框（鐵圈＋球網）有兩個特徵：
    高度和寬度差不多；而且緊貼著籃板、寬度大約是籃板高度的四成（0.45 公尺對 1.05 公尺）。
    有籃板可以對的，信心 min_conf 以上就收；畫面裡找不到籃板的（籃板被切掉），要 0.5 以上。
    """
    boards = [d for d in dets if d["cls"] == "backboard" and d["conf"] >= 0.2]
    best = None
    for r in dets:
        if r["cls"] != "rim":
            continue
        w, h = r["x1"] - r["x0"], r["y1"] - r["y0"]
        if not (0.5 <= h / w <= 1.6):
            continue
        cx, cy = (r["x0"] + r["x1"]) / 2, (r["y0"] + r["y1"]) / 2
        board = None
        for b in sorted(boards, key=lambda d: -d["conf"]):
            bh = b["y1"] - b["y0"]
            if b["x0"] - w <= cx <= b["x1"] + w and b["y0"] <= cy <= b["y1"] + w and 0.15 <= w / bh <= 0.9:
                board = b
                break
        if r["conf"] < (min_conf if board else 0.5):
            continue
        score = r["conf"] + (0.3 if board else 0.0)
        if best is None or score > best[0]:
            best = (score, r, board)
    return (best[1], best[2]) if best else (None, None)


def refine(owl: Owl, rgb, dets: list[dict]) -> list[dict]:
    """挑出真的籃框，放大它附近再看一次：整張 4K 縮到模型輸入時籃框只剩幾十個像素，框的邊緣不夠準。

    回傳原本的框，被挑中的籃框和籃板多一個 picked=True（籃框換成放大後的框）。
    """
    h, w = rgb.shape[:2]
    rim, board = pick_rim(dets)
    out = []
    for d in dets:
        if d is rim:
            rw, rh = d["x1"] - d["x0"], d["y1"] - d["y0"]
            cx, cy = (d["x0"] + d["x1"]) / 2, (d["y0"] + d["y1"]) / 2
            half = max(4.0 * max(rw, rh), 160.0)
            x0, y0 = int(max(0, cx - half)), int(max(0, cy - half))
            x1, y1 = int(min(w, cx + half)), int(min(h, cy + half))
            best = None
            for c in owl.detect(rgb[y0:y1, x0:x1]):
                c = {**c, "x0": c["x0"] + x0, "x1": c["x1"] + x0, "y0": c["y0"] + y0, "y1": c["y1"] + y0}
                ch, cw = c["y1"] - c["y0"], c["x1"] - c["x0"]
                if c["cls"] == "rim" and iou(c, d) > 0.4 and 0.5 <= ch / cw <= 1.6 and (best is None or c["conf"] > best["conf"]):
                    best = c
            out.append({**(best or d), "conf": d["conf"], "picked": True, "refined": best is not None, "coarse": [d["x0"], d["y0"], d["x1"], d["y1"]]})
        elif d is board:
            out.append({**d, "picked": True})
        else:
            out.append(d)
    return out


def picked_det(dets: list[dict], cls: str) -> dict | None:
    return next((d for d in dets if d["cls"] == cls and d.get("picked")), None)


def cmd_rim(root: Path, args) -> int:
    vids = list_videos(root)
    out_dir = root / "_teacher"
    out_dir.mkdir(exist_ok=True)
    todo = [p for p in vids if args.force or not (out_dir / f"{key_of(root, p)}.rim.json").exists()]
    if not todo:
        print("都做過了（--force 重做）")
        return 0
    owl = Owl()
    import numpy as np

    t0 = time.time()
    for i, p in enumerate(todo):
        key = key_of(root, p)
        n = int(np.load(root / "_cache" / f"{key}.npz")["times"].shape[0])
        k = min(args.samples, max(3, n // 10))
        want = set(np.linspace(n * 0.03, n * 0.97, k).round().astype(int).tolist())
        per_frame = []
        for f, t, rgb in frames_at(p, want):
            per_frame.append({"f": f, "t": t, "dets": refine(owl, rgb, owl.detect(rgb))})
            height, width = rgb.shape[:2]
        nf = len(per_frame)
        rims = [r for r in (picked_det(fr["dets"], "rim") for fr in per_frame) if r]
        boards = [b for b in (picked_det(fr["dets"], "backboard") for fr in per_frame) if b]
        box = {k2: float(np.median([r[k2] for r in rims])) for k2 in ("x0", "y0", "x1", "y1")} if len(rims) >= max(2, 0.3 * nf) else None
        cxs = np.array([(r["x0"] + r["x1"]) / 2 for r in rims]) if rims else np.zeros(1)
        cys = np.array([(r["y0"] + r["y1"]) / 2 for r in rims]) if rims else np.zeros(1)
        mad = lambda a: float(np.median(np.abs(a - np.median(a))))  # noqa: E731
        rec = {
            "path": str(p.relative_to(root)).replace("\\", "/"), "width": width, "height": height, "sampled": nf,
            # 整支影片的籃框位置：抽樣幀的中位數。手持的影片籃框在畫面上會移動，這個值只是「大概在哪裡」
            "box": box, "rimBox": "rim+net", "seen": len(rims) / nf, "board_seen": len(boards) / nf,
            # 籃框中心在畫面上移動了多少（以框寬為單位）：固定鏡頭應該接近 0
            "spread": (1.4826 * max(mad(cxs), mad(cys)) / (box["x1"] - box["x0"])) if box else None,
            "frames": per_frame,
        }
        (out_dir / f"{key}.rim.json").write_text(json.dumps(rec, ensure_ascii=False), encoding="utf-8")
        desc = f"籃框出現率 {rec['seen']:.0%}、籃板 {rec['board_seen']:.0%}" + (f"；框寬 {box['x1'] - box['x0']:.0f} 像素、高寬比 {(box['y1'] - box['y0']) / (box['x1'] - box['x0']):.2f}、位置離散 {rec['spread']:.2f} 個框寬" if box else "；找不到籃框")
        print(f"  {i + 1}/{len(todo)} {rec['path']}  抽 {nf} 幀  {desc}", flush=True)
    print(f"[OK] {out_dir}，共 {time.time() - t0:.0f} 秒")
    return 0


# ── YOLO26x：球、人 ────────────────────────────────────────────────────────────

def cmd_balls(root: Path, args) -> int:
    import cv2
    import numpy as np
    from ultralytics import YOLO

    ok, no = training_videos(root)
    out_dir = root / "_teacher"
    print(f"可以當訓練資料的影片 {len(ok)} 支；不能用的 {len(no)} 支")
    model = YOLO(str(ROOT / "data" / "weights" / YOLO_TEACHER) if (ROOT / "data" / "weights" / YOLO_TEACHER).exists() else YOLO_TEACHER)
    from arclog.video import iter_frames

    t0 = time.time()
    for i, r in enumerate(ok):
        p = root / r["路徑"]
        key = key_of(root, p)
        out_path = out_dir / f"{key}.balls.json"
        if out_path.exists() and not args.force:
            continue
        fps = float(r["幀率"])
        stride = max(1, math.floor(fps / args.per_second + 1e-6))
        dets = []
        frames = []
        batch, meta = [], []

        def flush():
            if not batch:
                return
            # COCO：0 person、32 sports ball
            res = model.predict(batch, imgsz=args.imgsz, conf=0.05, iou=0.5, classes=[0, 32], device=0, half=True, verbose=False, max_det=60)
            for (f, t), rr in zip(meta, res):
                b = rr.boxes
                for xyxy, c, s in zip(b.xyxy.cpu().numpy(), b.cls.cpu().numpy(), b.conf.cpu().numpy()):
                    dets.append({"f": f, "t": t, "cls": "ball" if int(c) == 32 else "person", "x0": round(float(xyxy[0]), 1), "y0": round(float(xyxy[1]), 1),
                                 "x1": round(float(xyxy[2]), 1), "y1": round(float(xyxy[3]), 1), "conf": round(float(s), 4)})
            batch.clear()
            meta.clear()

        width = height = 0
        # 鏡頭的移動：手持的影片鏡頭會跟著球轉，球在畫面上的軌跡就不是拋物線。
        # 每一幀量「整個畫面移動了多少」（背景特徵點位移的中位數，球員只佔少數不影響），累加起來，之後把球的座標扣掉。
        prev_gray = None
        cum = [0.0, 0.0]
        for fr in iter_frames(p):
            if fr.index % stride:
                continue
            rgb = fr.to_rgb()
            height, width = rgb.shape[:2]
            gray = cv2.cvtColor(cv2.resize(rgb, (480, round(480 * height / width)), interpolation=cv2.INTER_AREA), cv2.COLOR_RGB2GRAY)
            if prev_gray is not None:
                pts = cv2.goodFeaturesToTrack(prev_gray, maxCorners=400, qualityLevel=0.01, minDistance=8)
                if pts is not None and len(pts) >= 20:
                    nxt, st, _ = cv2.calcOpticalFlowPyrLK(prev_gray, gray, pts, None, winSize=(21, 21), maxLevel=3)
                    okm = st.reshape(-1) == 1
                    if okm.sum() >= 15:
                        dxy = (nxt[okm] - pts[okm]).reshape(-1, 2)
                        cum[0] += float(np.median(dxy[:, 0])) * width / 480
                        cum[1] += float(np.median(dxy[:, 1])) * width / 480
            prev_gray = gray
            batch.append(rgb[..., ::-1])  # Ultralytics 吃 BGR 的 numpy 陣列
            meta.append((fr.index, round(fr.time, 5)))
            frames.append((fr.index, round(fr.time, 5), round(cum[0], 2), round(cum[1], 2)))
            if len(batch) >= args.batch:
                flush()
        flush()
        out_path.write_text(json.dumps({"path": r["路徑"], "width": width, "height": height, "fps": fps, "stride": stride, "frames": frames, "dets": dets}), encoding="utf-8")
        nb = sum(1 for d in dets if d["cls"] == "ball")
        print(f"  {i + 1}/{len(ok)} {r['路徑']}  {len(frames)} 幀  球 {nb} 個框、人 {len(dets) - nb} 個框  （累計 {time.time() - t0:.0f} 秒）", flush=True)
    return 0


# ── 物理規則過濾 ───────────────────────────────────────────────────────────────

def fit_flight(pts: list[dict], g_px: float, tol: float):
    """RANSAC：x 對 t 是直線、y 對 t 是二次式，而且 y 的加速度（往下為正）要和重力對得上。回傳 inlier 的索引。"""
    import numpy as np

    n = len(pts)
    if n < 6:
        return []
    t = np.array([p["t"] for p in pts])
    t = t - t[0]
    x = np.array([p["x"] for p in pts])
    y = np.array([p["y"] for p in pts])
    rng = random.Random(n * 7919 + int(x[0]))
    best: list[int] = []
    idx = list(range(n))
    for _ in range(80):
        s = sorted(rng.sample(idx, 3))
        if t[s[2]] - t[s[0]] < 0.1:
            continue
        A = np.stack([np.ones(3), t[s], t[s] ** 2], axis=1)
        try:
            cy = np.linalg.solve(A, y[s])
        except np.linalg.LinAlgError:
            continue
        acc = 2 * cy[2]
        if not (0.3 * g_px <= acc <= 3.0 * g_px):
            continue
        cx = np.polyfit(t[s], x[s], 1)
        err = np.hypot(x - np.polyval(cx, t), y - (cy[0] + cy[1] * t + cy[2] * t * t))
        inl = [i for i in idx if err[i] <= tol]
        if len(inl) > len(best):
            best = inl
    if len(best) < 6:
        return []
    # 用 inlier 重新擬合一次再檢查
    b = np.array(best)
    cy = np.polyfit(t[b], y[b], 2)
    cx = np.polyfit(t[b], x[b], 1)
    acc = 2 * cy[0]
    if not (0.3 * g_px <= acc <= 3.0 * g_px):
        return []
    err = np.hypot(x - np.polyval(cx, t), y - np.polyval(cy, t))
    inl = [i for i in idx if err[i] <= tol]
    if len(inl) < 6 or t[inl[-1]] - t[inl[0]] < 0.2:
        return []
    return inl


def link_tracks(balls: list[dict], max_speed: float, max_gap: float = 0.12) -> list[list[dict]]:
    tracks: list[list[dict]] = []
    active: list[list[dict]] = []
    for p in sorted(balls, key=lambda d: d["t"]):
        best, best_d = None, 1e18
        for tr in active:
            last = tr[-1]
            dt = p["t"] - last["t"]
            if not (0 < dt <= max_gap):
                continue
            d = math.hypot(p["x"] - last["x"], p["y"] - last["y"])
            if d <= max_speed * dt + 0.5 * p["d"] and d < best_d:
                best, best_d = tr, d
        if best is not None:
            best.append(p)
        else:
            tr = [p]
            tracks.append(tr)
            active.append(tr)
        active = [tr for tr in active if p["t"] - tr[-1]["t"] <= max_gap]
    return tracks


def analyze_balls(root: Path, row: dict, args) -> dict | None:
    """規則 1（拋物線）和規則 3（大小，先用整支影片的籃框寬度粗篩）。回傳每一幀的球和這一幀的分類。

    手持的影片鏡頭會跟著球轉，所以先把球的座標扣掉「鏡頭累計移動了多少」，在穩定下來的座標裡擬合拋物線。
    """
    import numpy as np

    key = key_of(root, root / row["路徑"])
    tdir = root / "_teacher"
    balls_path = tdir / f"{key}.balls.json"
    if not balls_path.exists():
        return None
    rim = json.loads((tdir / f"{key}.rim.json").read_text(encoding="utf-8"))
    bj = json.loads(balls_path.read_text(encoding="utf-8"))
    stats = {"path": row["路徑"], "frames": len(bj["frames"])}
    tops = []
    for fr in rim["frames"]:
        best = picked_det(fr["dets"], "rim")
        if best:
            tops.append(best["x1"] - best["x0"])
    if len(tops) < max(2, 0.3 * len(rim["frames"])):
        return {"stats": {**stats, "dropped_video": "抽樣的畫面裡大多找不到籃框"}, "frames": {}, "bj": bj}
    rim_w = float(np.median(tops))
    stats["rim_w"] = round(rim_w, 1)
    shift = {f: (cx, cy) for f, t, cx, cy in bj["frames"]}
    g_px = G * rim_w / RIM_OUTER_M

    cands = []
    size_drop = 0
    for d in bj["dets"]:
        if d["cls"] != "ball":
            continue
        w, h = d["x1"] - d["x0"], d["y1"] - d["y0"]
        dia = max(w, h)
        if not (args.size_lo <= dia / rim_w <= args.size_hi) or min(w, h) / dia < 0.5:
            size_drop += 1
            continue
        cx, cy = shift[d["f"]]
        cands.append({**d, "x": (d["x0"] + d["x1"]) / 2 - cx, "y": (d["y0"] + d["y1"]) / 2 - cy, "d": dia, "id": len(cands)})
    stats["ball_candidates"] = len(cands) + size_drop
    stats["ball_size_dropped"] = size_drop

    verified: set[int] = set()
    spans = []   # 每一條飛行軌跡的（開始時間, 結束時間, 有對到球的幀）
    for tr in link_tracks(cands, max_speed=14.0 * rim_w / RIM_OUTER_M):
        rest = tr
        while len(rest) >= 6:
            tol = max(4.0, args.fit_tol * float(np.median([p["d"] for p in rest])))
            inl = fit_flight(rest, g_px, tol)
            if not inl:
                break
            seg = [rest[i] for i in inl]
            move = math.hypot(seg[-1]["x"] - seg[0]["x"], seg[-1]["y"] - seg[0]["y"])
            if move >= 2.0 * float(np.median([p["d"] for p in seg])):
                verified.update(p["id"] for p in seg)
                spans.append((seg[0]["t"], seg[-1]["t"], {p["f"] for p in seg}))
            rest = [p for i, p in enumerate(rest) if i > inl[-1] or i < inl[0]]
    stats["flights"] = len(spans)
    stats["ball_verified"] = len(verified)

    by_frame: dict[int, list[dict]] = {}
    for c in cands:
        by_frame.setdefault(c["f"], []).append(c)
    people: dict[int, list[dict]] = {}
    for d in bj["dets"]:
        if d["cls"] == "person" and d["conf"] >= 0.5:
            people.setdefault(d["f"], []).append({"x0": d["x0"], "y0": d["y0"], "x1": d["x1"], "y1": d["y1"]})

    frames = {}
    drop = {"ambiguous": 0, "missed_in_flight": 0}
    for f, t, cx, cy in bj["frames"]:
        # 飛行途中、但這一幀老師沒有框到球：畫面裡有一顆沒標的球，不能用
        if any(a <= t <= b and f not in fs for a, b, fs in spans):
            drop["missed_in_flight"] += 1
            continue
        balls = []
        kind = "negative"
        ambiguous = False
        for c in by_frame.get(f, []):
            box = {"cls": "ball", "x0": c["x0"], "y0": c["y0"], "x1": c["x1"], "y1": c["y1"], "d": c["d"]}
            if c["id"] in verified:
                balls.append({**box, "why": "flight"})
                kind = "flight"
            elif c["conf"] >= args.sure_conf:
                balls.append({**box, "why": "confident"})
                if kind != "flight":
                    kind = "confident"
            elif c["conf"] >= args.amb_conf:
                ambiguous = True
        if ambiguous:
            drop["ambiguous"] += 1
            continue
        frames[f] = {"t": t, "shift": (cx, cy), "balls": balls, "kind": kind, "people": people.get(f, [])}
    stats["frames_dropped_ambiguous"] = drop["ambiguous"]
    stats["frames_dropped_missed_in_flight"] = drop["missed_in_flight"]
    for k in ("flight", "confident", "negative"):
        stats[f"frames_{k}"] = sum(1 for v in frames.values() if v["kind"] == k)
    return {"stats": stats, "frames": frames, "width": bj["width"], "height": bj["height"], "rim_w": rim_w}


def owl_on_frames(root: Path, path: str, want: set[int], owl_box: list, force: bool = False) -> dict:
    """對指定的幀跑 OWLv2（整張＋放大籃框附近），結果存快取。回傳 {幀號: [框]}。"""
    key = key_of(root, root / path)
    cache = root / "_teacher" / f"{key}.owl.json"
    have = {} if force or not cache.exists() else {int(k): v for k, v in json.loads(cache.read_text(encoding="utf-8")).items()}
    need = want - set(have)
    if need:
        if not owl_box:
            owl_box.append(Owl())
        owl = owl_box[0]
        for n, (f, t, rgb) in enumerate(frames_at(root / path, need)):
            have[f] = refine(owl, rgb, owl.detect(rgb))
            if (n + 1) % 100 == 0:   # 邊跑邊存，中斷了不用從頭來
                cache.write_text(json.dumps(have), encoding="utf-8")
        cache.write_text(json.dumps(have), encoding="utf-8")
    return {f: have[f] for f in want if f in have}


def check_static(res: dict, owl: dict, picked: list[int], args) -> tuple[dict, dict]:
    """規則 2：籃框（和籃板）扣掉鏡頭移動之後，位置要穩定；規則 3：球的大小和這一幀的籃框成比例。

    回傳（{幀號: 標註}, 丟掉的統計）。
    """
    import numpy as np

    W, H = res["width"], res["height"]
    info = {}
    for f in picked:
        fr = res["frames"][f]
        dets = owl.get(f, [])
        info[f] = {"fr": fr, "rim": picked_det(dets, "rim"), "board": picked_det(dets, "backboard"),
                   "boards": sorted((d for d in dets if d["cls"] == "backboard" and d["conf"] >= 0.3), key=lambda d: -d["conf"])}
    obs = []
    for f, it in info.items():
        r = it["rim"]
        if r:
            cx, cy = it["fr"]["shift"]
            obs.append((it["fr"]["t"], (r["x0"] + r["x1"]) / 2 - cx, (r["y0"] + r["y1"]) / 2 - cy, r["x1"] - r["x0"], f))
    obs.sort()
    ot = np.array([o[0] for o in obs]) if obs else np.zeros(0)
    drop = {"rim_moved": 0, "rim_missed": 0, "board_missing": 0, "ball_size": 0, "rim_isolated": 0}
    out = {}
    for f, it in info.items():
        fr = it["fr"]
        t = fr["t"]
        cx, cy = fr["shift"]
        near = [o for o in obs if o[4] != f and abs(o[0] - t) <= args.rim_window] if len(obs) else []
        r = it["rim"]
        labels = []
        if r:
            w = r["x1"] - r["x0"]
            if len(near) >= 2:
                mx, my, mw = (float(np.median([o[k] for o in near])) for k in (1, 2, 3))
                mdt = float(np.median([abs(o[0] - t) for o in near]))
                dev = math.hypot((r["x0"] + r["x1"]) / 2 - cx - mx, (r["y0"] + r["y1"]) / 2 - cy - my)
                if dev > (args.rim_tol + args.rim_drift * mdt) * mw or not (0.8 <= w / mw <= 1.25):
                    drop["rim_moved"] += 1
                    continue
            elif r["conf"] < 0.4:
                drop["rim_isolated"] += 1
                continue
            labels.append({"cls": "rim", "x0": r["x0"], "y0": r["y0"], "x1": r["x1"], "y1": r["y1"]})
            board = it["board"]
            if board:
                labels.append({"cls": "backboard", "x0": board["x0"], "y0": board["y0"], "x1": board["x1"], "y1": board["y1"]})
            elif min(r["x0"], W - r["x1"]) > 1.0 * w and r["y0"] > 1.0 * w:
                # 籃框沒有貼著畫面邊緣，籃板應該看得到，但老師沒框到：這一幀有沒標的籃板，不用
                # （第一次抽查時這個條件太鬆，約一半的畫面籃板沒標；改嚴之後才重做）
                drop["board_missing"] += 1
                continue
            # 球的大小（用這一幀的籃框寬度）
            if any(not (args.size_lo <= b["d"] / w <= args.size_hi) for b in fr["balls"]):
                drop["ball_size"] += 1
                continue
        else:
            close = [o for o in near if abs(o[0] - t) <= 1.0]
            if len(close) >= 2:
                px = float(np.median([o[1] for o in close])) + cx
                py = float(np.median([o[2] for o in close])) + cy
                mw = float(np.median([o[3] for o in close]))
                if 0.5 * mw < px < W - 0.5 * mw and 0.5 * mw < py < H - 0.5 * mw:
                    # 前後的畫面都有籃框、照鏡頭的移動算它應該還在畫面裡，但這一幀沒框到
                    drop["rim_missed"] += 1
                    continue
            b = it["boards"][0] if it["boards"] else None
            if b:
                labels.append({"cls": "backboard", "x0": b["x0"], "y0": b["y0"], "x1": b["x1"], "y1": b["y1"]})
        for b in fr["balls"]:
            labels.append({"cls": "ball", "x0": b["x0"], "y0": b["y0"], "x1": b["x1"], "y1": b["y1"], "why": b["why"]})
        out[f] = labels
    return out, drop


def to_rim_convention(lb: dict, convention: str) -> dict:
    """老師框的籃框是「鐵圈＋球網」；要和公開資料集的畫法一致時，可以換成只框鐵圈（上緣和寬度不變，高度取寬度的 0.22 倍）。"""
    if lb["cls"] != "rim" or convention == "rim+net":
        return lb
    w = lb["x1"] - lb["x0"]
    return {**lb, "y1": min(lb["y1"], lb["y0"] + 0.25 * w)}


def draw_sheet(items: list[dict], img_of, out_path: Path, cols: int = 6, cell_w: int = 640) -> None:
    from PIL import Image, ImageDraw

    cell_h = round(cell_w * items[0]["h"] / items[0]["w"])
    sheet = Image.new("RGB", (cols * cell_w, math.ceil(len(items) / cols) * cell_h), (20, 20, 20))
    color = {"ball": (255, 220, 0), "rim": (255, 40, 40), "backboard": (0, 220, 255)}
    for i, it in enumerate(items):
        img = img_of(it).convert("RGB").resize((cell_w, cell_h))
        d = ImageDraw.Draw(img)
        kx, ky = cell_w / it["w"], cell_h / it["h"]
        for p in it.get("people", []):
            d.rectangle([p["x0"] * kx, p["y0"] * ky, p["x1"] * kx, p["y1"] * ky], outline=(120, 255, 120), width=1)
        for lb in it["labels"]:
            pad = 3 if lb["cls"] == "ball" else 1
            d.rectangle([lb["x0"] * kx - pad, lb["y0"] * ky - pad, lb["x1"] * kx + pad, lb["y1"] * ky + pad], outline=color[lb["cls"]], width=2)
        d.text((6, 4), f"{i + 1} {it.get('kind', '')}", fill=(255, 255, 255), stroke_width=2, stroke_fill=(0, 0, 0))
        sheet.paste(img, ((i % cols) * cell_w, (i // cols) * cell_h))
    out_path.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(out_path, quality=90)


def cmd_build(root: Path, args) -> int:
    import shutil

    from PIL import Image

    ok, no = training_videos(root)
    out = ROOT / "data" / "auto_labels"
    rng = random.Random(args.seed)
    results = []
    for r in ok:
        res = analyze_balls(root, r, args)
        if res is None:
            print(f"  [略過] {r['路徑']}：還沒跑 balls")
            continue
        results.append((r, res))
    usable = [(r, res) for r, res in results if res["frames"]]
    if not usable:
        print("[X] 沒有可用的影片")
        return 1

    # 以原始拍攝切分：幾支留作驗證（訓練時挑模型用；不是準確度）
    shoots = sorted({r["原始拍攝"] for r, _ in usable})
    n_val = max(1, round(len(shoots) * args.val_frac)) if len(shoots) >= 3 else 0
    val_shoots = set(random.Random(args.seed).sample(shoots, n_val)) if n_val else set()

    owl_box: list = []
    index = []
    if out.exists() and args.clean:
        shutil.rmtree(out)
    for split in ("train", "val"):
        (out / "images" / split).mkdir(parents=True, exist_ok=True)
        (out / "labels" / split).mkdir(parents=True, exist_ok=True)
    cls_id = {"ball": 0, "rim": 1, "backboard": 2}
    for vi, (r, res) in enumerate(usable):
        split = "val" if r["原始拍攝"] in val_shoots else "train"
        fl = sorted(f for f, v in res["frames"].items() if v["kind"] == "flight")
        co = sorted(f for f, v in res["frames"].items() if v["kind"] == "confident")
        ne = sorted(f for f, v in res["frames"].items() if v["kind"] == "negative")
        take = fl[:: args.flight_every]
        take += rng.sample(co, min(len(co), max(10, int(len(take) * args.confident_ratio))))
        take += rng.sample(ne, min(len(ne), max(5, int(len(take) * args.negative_ratio))))
        picked = sorted(set(take))
        if args.max_per_video and len(picked) > args.max_per_video:
            picked = sorted(rng.sample(picked, args.max_per_video))
        owl = owl_on_frames(root, r["路徑"], set(picked), owl_box, force=args.force)
        labels, drop = check_static(res, owl, picked, args)
        s = res["stats"]
        s.update(picked=len(picked), kept=len(labels), **{f"drop_{k}": v for k, v in drop.items()}, split=split)
        print(f"  {s['path']}（{split}）：看了 {s['frames']} 幀，飛行軌跡 {s['flights']} 條；挑 {len(picked)} 張 → 通過 {len(labels)} 張；"
              f"丟掉：{', '.join(f'{k}={v}' for k, v in drop.items() if v)}；之前就丟掉：不確定的球 {s['frames_dropped_ambiguous']} 幀、飛行中沒框到球 {s['frames_dropped_missed_in_flight']} 幀、大小不合的球框 {s['ball_size_dropped']} 個", flush=True)
        tag = f"v{vi:02d}"
        for f, t, rgb in frames_at(root / r["路徑"], set(labels)):
            h, w = rgb.shape[:2]
            k = min(1.0, args.out_width / w)
            img = Image.fromarray(rgb).resize((round(w * k), round(h * k)), Image.LANCZOS) if k < 1 else Image.fromarray(rgb)
            name = f"{tag}_{f:06d}"
            img.save(out / "images" / split / f"{name}.jpg", quality=92)
            lbs = [to_rim_convention(lb, args.rim_convention) for lb in labels[f]]
            lines = [f"{cls_id[lb['cls']]} {(lb['x0'] + lb['x1']) / 2 / w:.6f} {(lb['y0'] + lb['y1']) / 2 / h:.6f} {(lb['x1'] - lb['x0']) / w:.6f} {(lb['y1'] - lb['y0']) / h:.6f}" for lb in lbs]
            (out / "labels" / split / f"{name}.txt").write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
            index.append({"name": name, "split": split, "video": r["路徑"], "f": f, "kind": res["frames"][f]["kind"], "labels": lbs,
                          "people": res["frames"][f]["people"], "w": w, "h": h})

    (out / "data.yaml").write_text(
        f"path: {out.as_posix()}\ntrain: images/train\nval: images/{'val' if val_shoots else 'train'}\nnames:\n  0: ball\n  1: rim\n  2: backboard\n", encoding="utf-8")
    counts = {c: sum(1 for i in index for lb in i["labels"] if lb["cls"] == c) for c in cls_id}
    manifest = {
        "kind": "auto_labels", "teacher": {"rim_backboard": OWL_ID, "ball_person": YOLO_TEACHER}, "labelledBy": "AI（老師模型自動標註＋物理規則過濾，沒有人工修正）",
        "split": "by_original_shoot", "valShoots": sorted(val_shoots), "rimBox": args.rim_convention,
        "images": {"train": sum(1 for i in index if i["split"] == "train"), "val": sum(1 for i in index if i["split"] == "val")},
        "boxes": counts, "videos": [res["stats"] for _, res in results],
        "excluded": [{"path": r["路徑"], "reason": r["原因"]} for r in no],
        "filters": {k: getattr(args, k) for k in ("size_lo", "size_hi", "sure_conf", "amb_conf", "fit_tol", "rim_conf", "rim_tol", "rim_drift", "rim_window")},
        "sources": [{"name": "auto_labels"}],
    }
    (out / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
    (out / "index.json").write_text(json.dumps(index, ensure_ascii=False), encoding="utf-8")

    sample = random.Random(args.seed + 1).sample(index, min(30, len(index)))
    review = root / "_review"
    draw_sheet(sample, lambda it: Image.open(out / "images" / it["split"] / f"{it['name']}.jpg"), review / "auto_labels_30.jpg")
    print(f"[OK] {out}：{len(index)} 張（訓練 {manifest['images']['train']}、驗證 {manifest['images']['val']}；驗證用的原始拍攝 {sorted(val_shoots)}）；框數 {counts}")
    print(f"[OK] 抽樣 30 張的拼圖：{review / 'auto_labels_30.jpg'}　黃＝球、紅＝籃框、藍＝籃板、綠細線＝人（只畫出來參考，不進訓練）")
    return 0


def cmd_public(root: Path, args) -> int:
    """公開資料集沒有籃板標註：用 OWLv2 補上籃板框（補不出來、或看起來有沒標到的籃框的影像整張不用）。

    對象是 training/prepare_public.py --classes ball,rim,backboard 的輸出（類別 0 球、1 籃框、2 籃板）。
    規則：每個「人工標的籃框」都要對得到一塊籃板（籃框在籃板下緣附近、籃板高度是籃框寬的 1.2 到 4.5 倍）；
    對不到就整張不用（不然模型會學到「沒標的籃板是背景」）。很遠的小籃框（寬不到 10 像素）不要求。
    老師很有把握、卻沒有籃框可以對的籃板，代表畫面裡可能有沒標到的籃框，也整張不用。
    """
    import numpy as np
    from PIL import Image

    ds = Path(args.dataset)
    owl = Owl()
    rng = random.Random(args.seed)
    stats = {}
    t0 = time.time()
    for split in ("train", "val", "test"):
        img_dir, lab_dir = ds / "images" / split, ds / "labels" / split
        if not img_dir.is_dir():
            continue
        imgs = sorted(p for p in img_dir.iterdir() if p.suffix.lower() in (".jpg", ".jpeg", ".png"))
        cap = args.max_train if split == "train" else args.max_val
        if cap and len(imgs) > cap:
            keep = set(rng.sample(imgs, cap))
            for p in imgs:
                if p not in keep:
                    p.unlink()
                    (lab_dir / f"{p.stem}.txt").unlink(missing_ok=True)
            imgs = sorted(keep)
        st = {"images": len(imgs), "kept": 0, "boards_added": 0, "dropped_no_board": 0, "dropped_extra_board": 0, "already": 0}
        for i, p in enumerate(imgs):
            lab = lab_dir / f"{p.stem}.txt"
            rows = [ln.split() for ln in lab.read_text(encoding="utf-8").splitlines() if ln.strip()] if lab.exists() else []
            if any(r[0] == "2" for r in rows):
                st["already"] += 1
                st["kept"] += 1
                continue
            rgb = np.asarray(Image.open(p).convert("RGB"))
            H, W = rgb.shape[:2]
            rims = []
            for r in rows:
                if r[0] == "1":
                    cx, cy, w, h = float(r[1]) * W, float(r[2]) * H, float(r[3]) * W, float(r[4]) * H
                    rims.append((cx, cy, w, h))
            boards = [d for d in owl.detect(rgb) if d["cls"] == "backboard" and d["conf"] >= 0.3]
            used: list[dict] = []
            bad = None
            for cx, cy, w, h in rims:
                hit = None
                for b in sorted(boards, key=lambda d: -d["conf"]):
                    bh = b["y1"] - b["y0"]
                    if b["x0"] - w <= cx <= b["x1"] + w and b["y0"] <= cy <= b["y1"] + 0.8 * w and 1.2 * w <= bh <= 4.5 * w:
                        hit = b
                        break
                if hit is None:
                    if w >= 10:
                        bad = "dropped_no_board"
                        break
                elif not any(hit is u for u in used):
                    used.append(hit)
            if bad is None and any(b["conf"] >= 0.5 and not any(b is u for u in used) and not any(iou(b, u) > 0.3 for u in used) for b in boards):
                bad = "dropped_extra_board"
            if bad:
                st[bad] += 1
                p.unlink()
                lab.unlink(missing_ok=True)
                continue
            for b in used:
                rows.append(["2", f"{(b['x0'] + b['x1']) / 2 / W:.6f}", f"{(b['y0'] + b['y1']) / 2 / H:.6f}", f"{(b['x1'] - b['x0']) / W:.6f}", f"{(b['y1'] - b['y0']) / H:.6f}"])
            lab.write_text("".join(" ".join(r[:5]) + "\n" for r in rows), encoding="utf-8")
            st["boards_added"] += len(used)
            st["kept"] += 1
            if (i + 1) % 1000 == 0:
                print(f"  {split} {i + 1}/{len(imgs)}（{time.time() - t0:.0f} 秒）", flush=True)
        stats[split] = st
        print(f"{split}：{st['images']} 張 → 留 {st['kept']} 張，補了 {st['boards_added']} 個籃板；丟掉：籃框對不到籃板 {st['dropped_no_board']}、有多出來的籃板 {st['dropped_extra_board']}", flush=True)
    src = ds / "sources.json"
    info = json.loads(src.read_text(encoding="utf-8")) if src.exists() else {}
    info["pseudo"] = {"class": "backboard", "by": OWL_ID, "stats": stats, "note": "籃板框是 AI 補標的，沒有人工確認"}
    for s in info.get("sources", []):
        s["missing"] = [m for m in s.get("missing", []) if m != "backboard"]
        s["pseudo"] = ["backboard"]
    src.write_text(json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0


def cmd_rimfix(root: Path, args) -> int:
    """把自動標註裡的籃框換成「人標的畫法」。

    第一次微調之後，用重力檢查比例（投籃平面上量到的重力 ÷ 9.81）只有 0.75 左右，應該接近 1：代表籃框框得太寬。
    放大看，OWLv2 框的「籃框」連固定籃框的支架一起框進去，比鐵圈寬兩成多。公開資料集的籃框是人標的、只框鐵圈，
    用它訓練出來的模型（--rim-model）框得對。所以：老師（OWLv2）負責確認「哪一個是籃框、位置穩不穩」，
    籃框的精確範圍改用 --rim-model 在同一張圖上找到、和老師的框重疊的那一個；找不到的畫面整張不用。
    """
    import numpy as np
    import onnxruntime as ort
    from PIL import Image

    from arclog.yolo import decode_multi, letterbox

    ds = ROOT / "data" / "auto_labels"
    index = json.loads((ds / "index.json").read_text(encoding="utf-8"))
    sess = ort.InferenceSession(args.rim_model, providers=["CPUExecutionProvider"])
    inp = sess.get_inputs()[0]
    in_h, in_w = int(inp.shape[2]), int(inp.shape[3])
    cls_id = {"ball": 0, "rim": 1, "backboard": 2}
    kept, ratios = [], []
    dropped = 0
    for it in index:
        img_path = ds / "images" / it["split"] / f"{it['name']}.jpg"
        lab_path = ds / "labels" / it["split"] / f"{it['name']}.txt"
        rim = next((lb for lb in it["labels"] if lb["cls"] == "rim"), None)
        if rim is not None and not rim.get("fixed"):
            img = Image.open(img_path).convert("RGB")
            W, H = img.size
            k = W / it["w"]   # 存下來的圖比原始畫面小，索引裡的座標是原始畫面的
            lb = letterbox(W, H, in_w, in_h)
            small = np.asarray(img.resize((lb["newW"], lb["newH"]), Image.BILINEAR))
            buf = np.full((1, 3, in_h, in_w), 114 / 255.0, dtype=np.float32)
            buf[0, :, lb["padY"]: lb["padY"] + lb["newH"], lb["padX"]: lb["padX"] + lb["newW"]] = small.transpose(2, 0, 1).astype(np.float32) / 255.0
            out = sess.run(None, {inp.name: buf})[0]
            best = None
            for d in decode_multi(out, out.shape, {"rim": 1}, conf=0.25, lb=lb):
                box = {"x0": (d["x"] - d["w"] / 2) / k, "y0": (d["y"] - d["h"] / 2) / k, "x1": (d["x"] + d["w"] / 2) / k, "y1": (d["y"] + d["h"] / 2) / k}
                # 和老師的框（已經裁成只剩上緣那一條）要重疊，而且不能比老師的框寬
                if iou(box, rim) > 0.3 and (box["x1"] - box["x0"]) <= 1.05 * (rim["x1"] - rim["x0"]) and (best is None or d["conf"] > best[0]):
                    best = (d["conf"], box)
            if best is None:
                dropped += 1
                img_path.unlink(missing_ok=True)
                lab_path.unlink(missing_ok=True)
                continue
            ratios.append((best[1]["x1"] - best[1]["x0"]) / (rim["x1"] - rim["x0"]))
            rim.update(best[1], fixed=True)
            w, h = it["w"], it["h"]
            lines = [f"{cls_id[b['cls']]} {(b['x0'] + b['x1']) / 2 / w:.6f} {(b['y0'] + b['y1']) / 2 / h:.6f} {(b['x1'] - b['x0']) / w:.6f} {(b['y1'] - b['y0']) / h:.6f}" for b in it["labels"]]
            lab_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        kept.append(it)
    (ds / "index.json").write_text(json.dumps(kept, ensure_ascii=False), encoding="utf-8")
    for cache in (ds / "labels").glob("*.cache"):
        cache.unlink()
    man_path = ds / "manifest.json"
    man = json.loads(man_path.read_text(encoding="utf-8"))
    man["images"] = {"train": sum(1 for i in kept if i["split"] == "train"), "val": sum(1 for i in kept if i["split"] == "val")}
    man["boxes"] = {c: sum(1 for i in kept for lb in i["labels"] if lb["cls"] == c) for c in cls_id}
    man["rimFix"] = {"model": Path(args.rim_model).name, "dropped": dropped, "widthRatioMedian": float(np.median(ratios)) if ratios else None,
                     "note": "籃框的範圍改用公開資料（人標）訓練的模型的框；老師的框連支架一起框，太寬"}
    man_path.write_text(json.dumps(man, ensure_ascii=False, indent=1), encoding="utf-8")
    sample = random.Random(args.seed + 1).sample(kept, min(30, len(kept)))
    draw_sheet(sample, lambda it: Image.open(ds / "images" / it["split"] / f"{it['name']}.jpg"), root / "_review" / "auto_labels_30.jpg")
    print(f"[OK] 籃框換成人標的畫法：留 {len(kept)} 張（訓練 {man['images']['train']}、驗證 {man['images']['val']}），找不到對應籃框而丟掉 {dropped} 張；"
          f"新的框寬是老師的 {man['rimFix']['widthRatioMedian']:.2f} 倍（中位數）")
    return 0


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    ap = argparse.ArgumentParser(description="老師模型自動標註＋物理規則過濾")
    ap.add_argument("cmd", choices=["rim", "balls", "build", "list", "public", "rimfix"])
    ap.add_argument("--rim-model", default=str(ROOT / "models" / "arclog-brb-b-public.onnx"), help="rimfix：用哪個模型的籃框（公開資料、人標的畫法）")
    ap.add_argument("--dataset", default=str(ROOT / "datasets" / "public3"), help="public：prepare_public.py 輸出的資料夾")
    ap.add_argument("--max-train", type=int, default=0, help="public：訓練組最多留幾張（0＝全部）")
    ap.add_argument("--max-val", type=int, default=1500, help="public：驗證、測試組最多各留幾張")
    ap.add_argument("--root", default=str(ROOT / "data" / "real"))
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--samples", type=int, default=16, help="rim：每支影片抽幾幀")
    ap.add_argument("--per-second", type=float, default=30, help="balls：每秒看幾幀")
    ap.add_argument("--imgsz", type=int, default=1920)
    ap.add_argument("--batch", type=int, default=8)
    ap.add_argument("--rim-conf", type=float, default=0.2, help="老師的籃框、籃板框至少要多少信心")
    ap.add_argument("--rim-tol", type=float, default=0.25, help="扣掉鏡頭移動後，籃框偏離前後畫面的中位數超過幾個框寬就不用")
    ap.add_argument("--rim-drift", type=float, default=0.15, help="鏡頭移動的累計誤差：每隔一秒多容許幾個框寬")
    ap.add_argument("--rim-window", type=float, default=3.0, help="和前後幾秒內的畫面比")
    ap.add_argument("--fit-tol", type=float, default=0.35, help="拋物線擬合的容許誤差（球的直徑為單位）")
    ap.add_argument("--rim-convention", choices=["rim+net", "rim"], default="rim", help="寫出資料集時籃框的畫法")
    ap.add_argument("--clean", action="store_true", help="build：先清掉舊的資料集")
    ap.add_argument("--size-lo", type=float, default=0.2)
    ap.add_argument("--size-hi", type=float, default=1.3)
    ap.add_argument("--sure-conf", type=float, default=0.6, help="不在拋物線上的球，老師的信心要多高才留")
    ap.add_argument("--amb-conf", type=float, default=0.2, help="信心在這個值和 sure-conf 之間、又不在拋物線上的球：整張畫面不用")
    ap.add_argument("--flight-every", type=int, default=4, help="飛行中的球每幾個取樣幀留一張（相鄰的幀幾乎一樣）")
    ap.add_argument("--max-per-video", type=int, default=350, help="每支影片最多挑幾張")
    ap.add_argument("--confident-ratio", type=float, default=0.4)
    ap.add_argument("--negative-ratio", type=float, default=0.15)
    ap.add_argument("--val-frac", type=float, default=0.25)
    ap.add_argument("--out-width", type=int, default=1920)
    ap.add_argument("--seed", type=int, default=0)
    args = ap.parse_args()
    root = Path(args.root)
    if args.cmd == "list":
        ok, no = training_videos(root)
        print(f"可以當訓練資料：{len(ok)} 支")
        for r in ok:
            print(f"  {r['路徑']}（{r['長度(秒)']} 秒）")
        print(f"不能用：{len(no)} 支")
        reasons: dict[str, int] = {}
        for r in no:
            reasons[r["原因"]] = reasons.get(r["原因"], 0) + 1
        for k, v in reasons.items():
            print(f"  {k}：{v} 支")
        return 0
    return {"rim": cmd_rim, "balls": cmd_balls, "build": cmd_build, "public": cmd_public, "rimfix": cmd_rimfix}[args.cmd](root, args)


if __name__ == "__main__":
    sys.exit(main())
