#!/usr/bin/env python3
"""在自己的電腦上下載 Roboflow Universe 的公開資料集（和 Colab notebook 的 6-B3 那一格做同樣的事）。

金鑰只從環境變數 ROBOFLOW_API_KEY 讀，不接受命令列參數、不寫進任何檔案、不印出來
（連錯誤訊息裡的金鑰也會先遮掉）。PowerShell：

    $env:ROBOFLOW_API_KEY = Read-Host "Roboflow 金鑰" -MaskInput
    python training/fetch_public.py
    Remove-Item Env:ROBOFLOW_API_KEY

預設下載三類別（球、籃框、籃板）要用的兩個資料集，放在 datasets/（不進版控）。
授權和類別由 training/prepare_public.py 在下一步核對。
"""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

#: 和 training/arclog_train.ipynb 的 PUBLIC_DATASETS_3 相同
DEFAULT = [
    "the-university-of-arizona-th1yv/basketball-shooting-robot",
    "basket-ball-netyu/detectionwithbackboard",
]


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    ap = argparse.ArgumentParser(description="下載公開資料集（金鑰從環境變數 ROBOFLOW_API_KEY 讀）")
    ap.add_argument("--dataset", action="append", default=[], help="workspace/project 或 workspace/project/版本；可以給很多次（預設是三類別用的兩個）")
    ap.add_argument("--out", default=str(ROOT / "datasets"))
    args = ap.parse_args()
    key = os.environ.get("ROBOFLOW_API_KEY", "").strip()
    if not key:
        print("[X] 沒有設定環境變數 ROBOFLOW_API_KEY（用法見這支程式最上面的說明）")
        return 1
    scrub = lambda s: str(s).replace(key, "***")  # noqa: E731

    from roboflow import Roboflow

    quiet = io.StringIO()
    try:
        with contextlib.redirect_stdout(quiet), contextlib.redirect_stderr(quiet):
            rf = Roboflow(api_key=key)
    except Exception as err:  # noqa: BLE001
        print(f"[X] 登入 Roboflow 失敗：{scrub(err)}")
        return 1
    out_root = Path(args.out)
    done = []
    failed = []
    for spec in args.dataset or DEFAULT:
        parts = spec.strip("/").split("/")
        ws, proj_name = parts[0], parts[1]
        ver = int(parts[2]) if len(parts) > 2 else None
        try:
            with contextlib.redirect_stdout(quiet), contextlib.redirect_stderr(quiet):
                proj = rf.workspace(ws).project(proj_name)
                if ver is None:
                    ids = [str(v.get("id", "")) for v in proj.get_version_information()]
                    ver = max(int(i.rsplit("/", 1)[-1]) for i in ids if i.rsplit("/", 1)[-1].isdigit())
            dest = out_root / f"{proj_name}-{ver}"
            if (dest / "data.yaml").exists():
                print(f"{ws}/{proj_name} v{ver}：已經下載過（{dest}）")
            else:
                last = None
                for fmt in ("yolo26", "yolov11", "yolov8"):
                    try:
                        with contextlib.redirect_stdout(quiet), contextlib.redirect_stderr(quiet):
                            proj.version(ver).download(fmt, location=str(dest))
                        last = None
                        break
                    except Exception as err:  # noqa: BLE001
                        last = err
                if last is not None:
                    raise last
                print(f"{ws}/{proj_name} v{ver}：下載完成（{dest}）")
            done.append({"workspace": ws, "project": proj_name, "version": ver, "path": str(dest)})
        except Exception as err:  # noqa: BLE001
            print(f"[X] {ws}/{proj_name}：{type(err).__name__}: {scrub(err)}")
            failed.append(spec)
    (out_root / "fetched.json").parent.mkdir(parents=True, exist_ok=True)
    (out_root / "fetched.json").write_text(json.dumps(done, ensure_ascii=False, indent=1), encoding="utf-8")
    del rf, key
    return 1 if failed and not done else 0


if __name__ == "__main__":
    sys.exit(main())
