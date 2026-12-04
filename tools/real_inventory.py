#!/usr/bin/env python3
"""實拍影片清單：逐支檢查 data/real/ 裡的影片，產出 data/real/_inventory.csv（不進版控）。

三個步驟，可以分開跑（PowerShell，一行一個）：

    python tools/real_inventory.py scan      # 逐幀解碼：時間戳、畫面指紋、鏡頭晃動量、代表畫面（存在 data/real/_cache/）
    python tools/real_inventory.py match     # 用畫面指紋比對「片段是從哪一支長片剪出來的」
    python tools/real_inventory.py write     # 寫出 _inventory.csv，並印出統計

「對應的原始拍攝」不靠檔名：把每支影片的每一幀縮成很小的灰階圖當指紋，
拿片段的幾幀到每一支比它長的影片裡找「時間間隔也對得上」的位置，差異夠小、而且明顯比其他位置小才算對到。

需要人看畫面才知道的欄位（室內外、鏡頭角度、回收網、籃框數…）從 data/real/_scene.csv 併進來
（以原始拍攝為單位，一列一個；沒有這個檔時那些欄位留空）。

影片含真人：這個工具的輸出全部寫在 data/real/ 底下（已被 .gitignore 排除），不要提交、不要上傳。
需要 requirements.txt 的套件，加上 opencv-python-headless（量鏡頭晃動用）。
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import sys
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

VIDEO_EXT = {".mov", ".mp4", ".m4v"}
THUMB_LONG = 96          # 指紋的長邊（像素）
MOTION_W = 480           # 量晃動用的畫面寬
MOTION_DT = 0.2          # 每隔幾秒量一次晃動
MATCH_OK = 2.0           # 指紋平均差（灰階 0–255）小於這個值才算同一段畫面
MATCH_MARGIN = 2.0       # 而且別的位置的差至少要是它的幾倍


def list_videos(root: Path) -> list[Path]:
    out = []
    for p in sorted(root.rglob("*")):
        if not p.is_file() or p.suffix.lower() not in VIDEO_EXT:
            continue
        if any(part.startswith("_") for part in p.relative_to(root).parts):
            continue
        out.append(p)
    return out


def key_of(root: Path, p: Path) -> str:
    """快取檔名：路徑裡的分隔符號換掉（Windows 檔名不分大小寫，IMG_9796.MOV 和 IMG_9796.mov 在不同資料夾，不會撞）。"""
    return str(p.relative_to(root)).replace("\\", "__").replace("/", "__")


# ── scan ───────────────────────────────────────────────────────────────────────

def scan_one(root_s: str, path_s: str, force: bool = False) -> dict:
    import av
    import cv2
    import numpy as np
    from PIL import Image

    from arclog.video import iter_frames

    root, path = Path(root_s), Path(path_s)
    cache = root / "_cache"
    frames_dir = root / "_frames"
    cache.mkdir(exist_ok=True)
    frames_dir.mkdir(exist_ok=True)
    key = key_of(root, path)
    meta_path = cache / f"{key}.json"
    npz_path = cache / f"{key}.npz"
    if meta_path.exists() and npz_path.exists() and not force:
        return json.loads(meta_path.read_text(encoding="utf-8"))

    info: dict = {"path": str(path.relative_to(root)).replace("\\", "/"), "bytes": path.stat().st_size}
    with av.open(str(path)) as c:
        s = c.streams.video[0]
        cc = s.codec_context
        info.update(codec=cc.name, profile=cc.profile, pix_fmt=cc.pix_fmt, audio=len(c.streams.audio),
                    header_fps=float(s.average_rate) if s.average_rate else None,
                    header_dur=float(s.duration * s.time_base) if s.duration else (c.duration or 0) / 1e6)
        md = c.metadata
        info["creation_time"] = md.get("creation_time")
        info["device"] = md.get("com.apple.quicktime.model") or ""
        info["software"] = md.get("com.apple.quicktime.software") or md.get("encoder") or ""
        info["major_brand"] = md.get("major_brand", "").strip()
        f0 = next(c.decode(s))
        info["trc"] = str(getattr(f0, "color_trc", "") or "")

    times: list[float] = []
    thumbs: list = []
    steps: list[tuple[float, float, float, float]] = []   # (t, dx, dy, 追蹤到的點佔比)
    prev_gray = None
    prev_pts = None
    next_motion_t = -1.0
    dur = info["header_dur"] or 0
    want_shots = [dur * q for q in (0.1, 0.5, 0.9)]
    saved = 0
    width = height = 0
    tw = th = mh = 0
    decode_error = None
    try:
        for fr in iter_frames(path):
            if not width:
                width, height = fr.width, fr.height
                k = THUMB_LONG / max(width, height)
                tw, th = max(2, round(width * k)), max(2, round(height * k))
                mh = round(height * MOTION_W / width)
            times.append(fr.time)
            small = fr.to_rgb(size=(tw, th))
            thumbs.append((small[..., 0].astype(np.uint16) * 77 + small[..., 1].astype(np.uint16) * 150 + small[..., 2].astype(np.uint16) * 29 >> 8).astype(np.uint8))
            if fr.time >= next_motion_t:
                next_motion_t = fr.time + MOTION_DT
                gray = cv2.cvtColor(fr.to_rgb(size=(MOTION_W, mh)), cv2.COLOR_RGB2GRAY)
                if prev_gray is not None and prev_pts is not None and len(prev_pts) >= 20:
                    nxt, st, _ = cv2.calcOpticalFlowPyrLK(prev_gray, gray, prev_pts, None, winSize=(21, 21), maxLevel=3)
                    ok = st.reshape(-1) == 1
                    if ok.sum() >= 15:
                        d = (nxt[ok] - prev_pts[ok]).reshape(-1, 2)
                        steps.append((fr.time, float(np.median(d[:, 0])), float(np.median(d[:, 1])), float(ok.mean())))
                prev_gray = gray
                prev_pts = cv2.goodFeaturesToTrack(gray, maxCorners=400, qualityLevel=0.01, minDistance=8)
            if saved < len(want_shots) and fr.time >= want_shots[saved]:
                k = min(1.0, 1280 / max(width, height))
                img = Image.fromarray(fr.to_rgb(size=(round(width * k), round(height * k))))
                img.save(frames_dir / f"{key}__{saved}.jpg", quality=88)
                saved += 1
    except Exception as err:  # noqa: BLE001 - 讀不動要記下來，不是當掉
        decode_error = f"{type(err).__name__}: {err}"

    n = len(times)
    dts = sorted(b - a for a, b in zip(times, times[1:]))
    med = dts[len(dts) // 2] if dts else 0
    info.update(
        width=width, height=height, frames=n, decode_error=decode_error,
        duration=(times[-1] - times[0] + med) if n else 0,
        fps=(1 / med) if med > 0 else None,
        # 可變幀率：幀間隔偏離中位數 20% 以上的比例
        vfr_frac=(sum(1 for d in dts if abs(d - med) > 0.2 * med) / len(dts)) if dts else 0,
        max_gap=dts[-1] if dts else 0,
    )
    if steps:
        arr = np.array(steps)
        mag = np.hypot(arr[:, 1], arr[:, 2])
        path_xy = np.cumsum(arr[:, 1:3], axis=0)
        info.update(
            motion_samples=len(steps),
            motion_step_med=float(np.median(mag)), motion_step_p95=float(np.percentile(mag, 95)), motion_step_max=float(mag.max()),
            motion_drift=float(np.hypot(np.ptp(path_xy[:, 0]), np.ptp(path_xy[:, 1]))),
            motion_track_frac=float(arr[:, 3].mean()),
        )
    else:
        info.update(motion_samples=0)
    np.savez_compressed(npz_path, times=np.array(times), thumbs=np.array(thumbs, dtype=np.uint8) if thumbs else np.zeros((0, 1, 1), np.uint8))
    meta_path.write_text(json.dumps(info, ensure_ascii=False, indent=1), encoding="utf-8")
    return info


def cmd_scan(root: Path, args) -> int:
    vids = list_videos(root)
    print(f"掃描 {len(vids)} 支影片（{args.workers} 個同時跑）…", flush=True)
    done = 0
    with ProcessPoolExecutor(max_workers=args.workers) as ex:
        futs = {ex.submit(scan_one, str(root), str(p), args.force): p for p in vids}
        for fut in as_completed(futs):
            done += 1
            p = futs[fut]
            try:
                info = fut.result()
                flag = f"  [讀取失敗：{info['decode_error']}]" if info.get("decode_error") else ""
                print(f"  {done}/{len(vids)} {key_of(root, p)}  {info['frames']} 幀{flag}", flush=True)
            except Exception as err:  # noqa: BLE001
                print(f"  {done}/{len(vids)} {key_of(root, p)}  [X] {err}", flush=True)
    return 0


# ── match ──────────────────────────────────────────────────────────────────────

def load_cache(root: Path, p: Path):
    import numpy as np

    key = key_of(root, p)
    meta = json.loads((root / "_cache" / f"{key}.json").read_text(encoding="utf-8"))
    z = np.load(root / "_cache" / f"{key}.npz")
    return meta, z["times"], z["thumbs"]


def match_pair(ta, A, tb, B, k_probe: int = 10) -> dict | None:
    """在 B 裡找 A。回傳最好的位置、那個位置的平均差、以及「離那個位置 1 秒以外」最好的差。"""
    import numpy as np

    if A.shape[1:] != B.shape[1:] or len(A) < 4 or len(B) <= len(A) * 0.9:
        return None
    span_a = ta[-1] - ta[0]
    if tb[-1] - tb[0] < span_a * 0.98:
        return None
    idx = np.unique(np.linspace(0, len(A) - 1, k_probe).round().astype(int))
    Bf = B.reshape(len(B), -1).astype(np.int16)
    # 每個探測幀對 B 的每一幀的平均絕對差
    D = np.stack([np.abs(Bf - A[i].reshape(1, -1).astype(np.int16)).mean(axis=1) for i in idx])   # (k, nB)
    rel = ta[idx] - ta[0]
    # 候選位置：A 的第一幀對到 B 的第 j 幀
    last = np.searchsorted(tb, tb[-1] - span_a, side="right")
    cost = np.full(len(B), np.inf)
    for j in range(max(1, last)):
        jj = np.searchsorted(tb, tb[j] + rel)
        jj = np.clip(jj, 0, len(B) - 1)
        # 取最近的那一幀（searchsorted 給的是右邊那一幀）
        left = np.clip(jj - 1, 0, len(B) - 1)
        use_left = np.abs(tb[left] - (tb[j] + rel)) < np.abs(tb[jj] - (tb[j] + rel))
        jj = np.where(use_left, left, jj)
        cost[j] = D[np.arange(len(idx)), jj].mean()
    best = int(np.argmin(cost))
    far = np.abs(tb - tb[best]) > 1.0
    other = float(cost[far & np.isfinite(cost)].min()) if (far & np.isfinite(cost)).any() else float("inf")
    return {"offset": float(tb[best] - ta[0]), "t_in": float(tb[best]), "t_out": float(tb[best] + span_a), "diff": float(cost[best]), "other": other}


def cmd_match(root: Path, args) -> int:
    vids = list_videos(root)
    data = {p: load_cache(root, p) for p in vids}
    out = {}
    for a in vids:
        ma, ta, A = data[a]
        cands = []
        for b in vids:
            if b == a:
                continue
            mb, tb, B = data[b]
            r = match_pair(ta, A, tb, B)
            if r is None:
                continue
            r["source"] = mb["path"]
            cands.append(r)
        cands.sort(key=lambda r: r["diff"])
        best = cands[0] if cands else None
        ok = bool(best and best["diff"] <= MATCH_OK and best["other"] >= MATCH_MARGIN * max(best["diff"], 0.25)
                  and (len(cands) < 2 or cands[1]["diff"] >= MATCH_MARGIN * max(best["diff"], 0.25)))
        out[ma["path"]] = {"matched": ok, "best": best, "second": cands[1] if len(cands) > 1 else None, "candidates": len(cands)}
        if best:
            sec = f"，第二名 {cands[1]['source']} 差 {cands[1]['diff']:.2f}" if len(cands) > 1 else ""
            print(f"{'[對到]' if ok else '[沒有]'} {ma['path']}  ←  {best['source']} @ {best['t_in']:.2f}–{best['t_out']:.2f} 秒  差 {best['diff']:.2f}（同一支的其他位置最好 {best['other']:.2f}{sec}）")
        else:
            print(f"[原始] {ma['path']}（沒有比它長、畫面大小相同的影片可比）")
    (root / "_cache" / "_match.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    return 0


# ── write ──────────────────────────────────────────────────────────────────────

def parse_time(s: str | None):
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


def steadiness(m: dict) -> str:
    """固定或手持：看每 0.2 秒整個畫面移動多少（寬 480 像素的尺度）和整段的漂移。門檻見 docs/REAL_FOOTAGE_2.md。"""
    if not m.get("motion_samples"):
        return ""
    p95, drift = m["motion_step_p95"], m["motion_drift"]
    if p95 < 0.25 and drift < 2.0:
        return "固定"
    if p95 < 1.0 and drift < 8.0:
        return "大致固定（有輕微晃動或被碰到）"
    return "手持或移動"


SCENE_COLS = ["室內外", "鏡頭角度", "回收網", "籃框數", "介面或邊框", "備註"]
COLS = ["路徑", "資料夾", "原始拍攝", "同時段群組", "是原始檔", "片段在原始檔的位置(秒)", "比對差異", "長度(秒)", "寬", "高", "幀率", "可變幀率",
        "方向", "編碼", "像素格式", "HDR", "讀取", "轉檔", "裝置", "拍攝時間(UTC)", "固定或手持", "晃動p95", "漂移", "練投或對打", "進球標籤"] + SCENE_COLS


def cmd_write(root: Path, args) -> int:
    vids = list_videos(root)
    metas = {}
    for p in vids:
        m, _, _ = load_cache(root, p)
        metas[m["path"]] = m
    match = json.loads((root / "_cache" / "_match.json").read_text(encoding="utf-8"))
    scene = {}
    scene_path = root / "_scene.csv"
    if scene_path.exists():
        with scene_path.open(encoding="utf-8-sig", newline="") as fh:
            for r in csv.DictReader(fh):
                scene[r["原始拍攝"]] = r

    # 原始拍攝：對到長片的用長片；其餘自己就是原始檔
    shoot_of = {}
    for path in metas:
        m = match.get(path, {})
        shoot_of[path] = m["best"]["source"] if m.get("matched") else path
    # 連鎖（片段的片段）收斂到最上游
    for path in shoot_of:
        seen = set()
        while shoot_of[shoot_of[path]] != shoot_of[path] and shoot_of[path] not in seen:
            seen.add(shoot_of[path])
            shoot_of[path] = shoot_of[shoot_of[path]]

    # 同時段群組：不同裝置的原始檔，拍攝時間重疊（同一球被兩支手機拍到）就併成一組
    originals = sorted({s for s in shoot_of.values()})
    span = {}
    for o in originals:
        t0 = parse_time(metas[o].get("creation_time"))
        if t0 and metas[o].get("device"):
            span[o] = (t0, t0 + timedelta(seconds=metas[o]["duration"]))
    parent = {o: o for o in originals}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for i, a in enumerate(originals):
        for b in originals[i + 1:]:
            if a in span and b in span and metas[a]["device"] != metas[b]["device"]:
                if span[a][0] <= span[b][1] + timedelta(seconds=args.overlap_slack) and span[b][0] <= span[a][1] + timedelta(seconds=args.overlap_slack):
                    parent[find(a)] = find(b)
    groups: dict[str, list[str]] = {}
    for o in originals:
        groups.setdefault(find(o), []).append(o)
    group_name = {}
    for members in groups.values():
        name = "+".join(sorted(Path(x).stem for x in members))
        for x in members:
            group_name[x] = name

    rows = []
    for path, m in sorted(metas.items()):
        folder = path.split("/")[0] if "/" in path else "（最上層）"
        mt = match.get(path, {})
        shoot = shoot_of[path]
        is_orig = shoot == path
        best = mt.get("best") if mt.get("matched") else None
        hdr = "HLG" if m.get("trc") in ("18", "arib-std-b67") else ("PQ" if m.get("trc") in ("16", "smpte2084") else "否")
        conv = root / "_converted" / (key_of(root, root / path).rsplit(".", 1)[0] + ".mp4")
        sc = scene.get(shoot, {})
        kind = "對打" if folder == "對打" else sc.get("練投或對打", "") or ("練投" if folder in ("正確", "錯誤") else "")
        rows.append({
            "路徑": path, "資料夾": folder, "原始拍攝": shoot, "同時段群組": group_name.get(shoot, Path(shoot).stem),
            "是原始檔": "是" if is_orig else "否",
            "片段在原始檔的位置(秒)": f"{best['t_in']:.2f}–{best['t_out']:.2f}" if best else "",
            "比對差異": f"{best['diff']:.2f}" if best else "",
            "長度(秒)": f"{m['duration']:.2f}", "寬": m["width"], "高": m["height"],
            "幀率": f"{m['fps']:.2f}" if m.get("fps") else "", "可變幀率": "是" if m.get("vfr_frac", 0) > 0.02 else "否",
            "方向": "橫式" if m["width"] >= m["height"] else "直式",
            "編碼": m["codec"], "像素格式": m["pix_fmt"], "HDR": hdr,
            "讀取": "失敗：" + m["decode_error"] if m.get("decode_error") else "正常",
            "轉檔": str(conv.relative_to(root)).replace("\\", "/") if conv.exists() else "",
            "裝置": m.get("device", ""), "拍攝時間(UTC)": m.get("creation_time") or "",
            "固定或手持": steadiness(m), "晃動p95": f"{m.get('motion_step_p95', 0):.2f}" if m.get("motion_samples") else "",
            "漂移": f"{m.get('motion_drift', 0):.1f}" if m.get("motion_samples") else "",
            "練投或對打": kind, "進球標籤": {"正確": "進", "錯誤": "沒進"}.get(folder, ""),
            **{c: sc.get(c, "") for c in SCENE_COLS},
        })
    out = root / "_inventory.csv"
    with out.open("w", encoding="utf-8-sig", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=COLS)
        w.writeheader()
        w.writerows(rows)
    print(f"[OK] {out}（{len(rows)} 支）")
    print(f"原始拍攝 {len(originals)} 個、同時段群組 {len(set(group_name.values()))} 個")
    for name in sorted(set(group_name.values())):
        members = [r for r in rows if r["同時段群組"] == name]
        print(f"  {name}: {len(members)} 支（" + "、".join(f"{f}×{sum(1 for r in members if r['資料夾'] == f)}" for f in sorted({r['資料夾'] for r in members})) + "）")
    return 0


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    ap = argparse.ArgumentParser(description="實拍影片清單（輸出只寫在 data/real/ 底下，不進版控）")
    ap.add_argument("cmd", choices=["scan", "match", "write"])
    ap.add_argument("--root", default=str(ROOT / "data" / "real"))
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--force", action="store_true", help="scan：忽略快取重新解碼")
    ap.add_argument("--overlap-slack", type=float, default=0.0, help="write：兩支手機的時鐘可能差幾秒（判斷同時段時放寬）")
    args = ap.parse_args()
    root = Path(args.root)
    if not root.exists():
        print(f"[X] 找不到 {root}")
        return 1
    return {"scan": cmd_scan, "match": cmd_match, "write": cmd_write}[args.cmd](root, args)


if __name__ == "__main__":
    sys.exit(main())
