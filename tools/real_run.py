#!/usr/bin/env python3
"""把 data/real/ 的影片丟進偵測模型，把每一幀的偵測結果存下來（給 tools/real_analyze.mjs 跑網站的自動分析）。

    python tools/real_run.py                       # 用 models/manifest.json 的預設模型
    python tools/real_run.py --model arclog-brb-c-auto

取樣密度、前處理、信心門檻、解碼和網站相同（web/js/ui/pipeline.js 的 strideFor、web/js/detect/worker.js）：
每秒至少看 20 幀；多類別模型每個類別各自 NMS。

輸出：data/real/_runs/<模型代號>/<影片>.json（不進版控）。影片含真人，不要提交、不要上傳。
"""
from __future__ import annotations

import argparse
import json
import math
import sys
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tools.real_inventory import key_of, list_videos  # noqa: E402


def stride_for(fps: float, per_second: float = 20) -> int:
    """和 web/js/ui/pipeline.js 的 strideFor 相同。"""
    return max(1, math.floor(fps / per_second + 1e-6))


def run_one(root_s: str, path_s: str, model: dict, out_dir_s: str, threads: int, force: bool) -> dict:
    import numpy as np
    import onnxruntime as ort

    from arclog.detector import PAD_VALUE
    from arclog.pipeline import fps_of
    from arclog.video import iter_frames
    from arclog.yolo import decode_multi, letterbox

    root, path, out_dir = Path(root_s), Path(path_s), Path(out_dir_s)
    key = key_of(root, path)
    out_path = out_dir / f"{key}.json"
    if out_path.exists() and not force:
        return json.loads(out_path.read_text(encoding="utf-8"))["summary"]

    so = ort.SessionOptions()
    so.intra_op_num_threads = threads
    so.add_session_config_entry("session.intra_op.allow_spinning", "0")
    sess = ort.InferenceSession(model["path"], sess_options=so, providers=["CPUExecutionProvider"])
    inp = sess.get_inputs()[0]
    in_h, in_w = int(inp.shape[2]), int(inp.shape[3])
    buf = np.full((1, 3, in_h, in_w), PAD_VALUE / 255.0, dtype=np.float32)

    # 幀率由快取的時間戳決定（real_inventory.py scan 已經解碼過一次）
    cache = root / "_cache" / f"{key}.npz"
    times_all = np.load(cache)["times"].tolist() if cache.exists() else None
    fps = fps_of(times_all) if times_all else None
    stride = stride_for(fps) if fps else None

    dets: list[dict] = []
    times: list[float] = []
    width = height = 0
    processed = 0
    lb = None
    t0 = time.time()
    warm = []

    def handle(fr) -> None:
        nonlocal processed, lb
        if fr.index % stride:
            return
        if lb is None:
            lb = letterbox(fr.width, fr.height, in_w, in_h)
        small = fr.to_rgb(size=(lb["newW"], lb["newH"]))
        buf[:] = PAD_VALUE / 255.0
        buf[0, :, lb["padY"]: lb["padY"] + lb["newH"], lb["padX"]: lb["padX"] + lb["newW"]] = small.transpose(2, 0, 1).astype(np.float32) / 255.0
        out = sess.run(None, {inp.name: buf})[0]
        for d in decode_multi(out, out.shape, model["classes"], conf=model["conf"], iou=0.5, max_det={"ball": 12}, lb=lb):
            dets.append({"f": fr.index, "t": round(fr.time, 5), "cls": d["cls"], "x": round(d["x"], 2), "y": round(d["y"], 2),
                         "w": round(d["w"], 2), "h": round(d["h"], 2), "conf": round(d["conf"], 4)})
        processed += 1

    for fr in iter_frames(path):
        times.append(fr.time)
        if not width:
            width, height = fr.width, fr.height
        if stride is None:
            warm.append(fr)
            if len(warm) < 30:
                continue
            stride = stride_for(fps_of(times))
            for w in warm:
                handle(w)
            warm = []
        else:
            handle(fr)
    if stride is None:
        stride = stride_for(fps_of(times))
        for w in warm:
            handle(w)

    counts: dict[str, int] = {}
    for d in dets:
        counts[d["cls"]] = counts.get(d["cls"], 0) + 1
    summary = {"path": str(path.relative_to(root)).replace("\\", "/"), "frames": len(times), "processed": processed, "stride": stride,
               "fps": fps_of(times), "detections": counts, "seconds": round(time.time() - t0, 1)}
    out_path.write_text(json.dumps({
        "summary": summary, "model": model["id"], "conf": model["conf"], "classes": model["classes"], "rimBox": model.get("rimBox") or "rim",
        "width": width, "height": height, "fps": summary["fps"], "frameCount": len(times), "duration": (times[-1] - times[0]) if times else 0,
        "dets": dets,
    }, ensure_ascii=False), encoding="utf-8")
    return summary


def resolve_model(want: str | None) -> dict:
    from arclog.detector import load_manifest

    if want and want.lower().endswith(".onnx"):
        side = Path(want).parent / "manifest.json"
        manifest = json.loads(side.read_text(encoding="utf-8"))
        base = Path(want).parent
        entry = next(m for m in manifest["models"] if m["file"] == Path(want).name)
    else:
        manifest = load_manifest()
        base = ROOT / "models"
        entry = next(m for m in manifest["models"] if m["id"] == (want or manifest["default"]))
    classes = entry.get("classes") or {"ball": entry["classIndex"]}
    return {"id": entry["id"], "path": str(base / entry["file"]), "classes": classes, "conf": entry.get("conf") or 0.15, "rimBox": entry.get("rimBox")}


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    ap = argparse.ArgumentParser(description="對 data/real/ 的影片逐幀偵測，存下偵測結果")
    ap.add_argument("--model", default=None, help="models/manifest.json 裡的代號，或 .onnx 的路徑（旁邊要有 manifest.json）")
    ap.add_argument("--root", default=str(ROOT / "data" / "real"))
    ap.add_argument("--workers", type=int, default=5)
    ap.add_argument("--threads", type=int, default=3, help="每個程序的推論執行緒數")
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()
    root = Path(args.root)
    model = resolve_model(args.model)
    out_dir = root / "_runs" / model["id"]
    out_dir.mkdir(parents=True, exist_ok=True)
    vids = list_videos(root)
    print(f"模型 {model['id']}（類別 {model['classes']}，信心門檻 {model['conf']}）；{len(vids)} 支影片", flush=True)
    t0 = time.time()
    done = 0
    with ProcessPoolExecutor(max_workers=args.workers) as ex:
        futs = {ex.submit(run_one, str(root), str(p), model, str(out_dir), args.threads, args.force): p for p in vids}
        for fut in as_completed(futs):
            done += 1
            try:
                s = fut.result()
                print(f"  {done}/{len(vids)} {s['path']}  看了 {s['processed']} 幀（每 {s['stride']} 幀一次）  {s['detections']}", flush=True)
            except Exception as err:  # noqa: BLE001
                print(f"  {done}/{len(vids)} {futs[fut].name}  [X] {type(err).__name__}: {err}", flush=True)
    print(f"[OK] {out_dir}，共 {time.time() - t0:.0f} 秒")
    return 0


if __name__ == "__main__":
    sys.exit(main())
