#!/usr/bin/env python3
"""把「球不是圓的」的影像從資料集拿掉。

有些公開資料集把影像壓成正方形，而且原本的長寬比每支影片不一樣（橫式、直式都有），
用同一個比例還原之後，一部分影像的球還是扁的或瘦的。那些影像會教模型認橢圓形的球，直接不用。

    python training/filter_round_balls.py --dataset datasets/public3 --prefix shotwi85e3_

判斷：影像裡每一個球框的寬高比（像素）要在 --lo 到 --hi 之間；沒有球的影像保留。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    ap = argparse.ArgumentParser(description="拿掉球不是圓的影像")
    ap.add_argument("--dataset", required=True)
    ap.add_argument("--prefix", default="", help="只檢查檔名開頭是這個的影像（prepare_public.py 會在檔名前面加來源代號）")
    ap.add_argument("--lo", type=float, default=0.75)
    ap.add_argument("--hi", type=float, default=1.33)
    args = ap.parse_args()
    from PIL import Image

    ds = Path(args.dataset)
    out = {}
    for split in ("train", "val", "test"):
        img_dir = ds / "images" / split
        if not img_dir.is_dir():
            continue
        kept = dropped = 0
        for p in sorted(img_dir.iterdir()):
            if args.prefix and not p.name.startswith(args.prefix):
                continue
            lab = ds / "labels" / split / f"{p.stem}.txt"
            rows = [ln.split() for ln in lab.read_text(encoding="utf-8").splitlines() if ln.strip()] if lab.exists() else []
            balls = [r for r in rows if r[0] == "0"]
            ok = True
            if balls:
                with Image.open(p) as im:
                    W, H = im.size
                for r in balls:
                    w, h = float(r[3]) * W, float(r[4]) * H
                    if h <= 0 or not (args.lo <= w / h <= args.hi):
                        ok = False
                        break
            if ok:
                kept += 1
            else:
                dropped += 1
                p.unlink()
                lab.unlink(missing_ok=True)
        out[split] = {"kept": kept, "dropped": dropped}
        print(f"{split}：留 {kept} 張、拿掉 {dropped} 張（球不是圓的）")
    src = ds / "sources.json"
    if src.exists():
        info = json.loads(src.read_text(encoding="utf-8"))
        info.setdefault("filters", []).append({"what": "round_balls", "prefix": args.prefix, "lo": args.lo, "hi": args.hi, "stats": out})
        src.write_text(json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
