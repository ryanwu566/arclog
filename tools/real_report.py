#!/usr/bin/env python3
"""把 tools/real_analyze.mjs 的結果整理成統計表（Markdown），只有數字，沒有畫面、沒有人名。

    python tools/real_report.py --run arclog-ball-a-coco --hoop teacher
    python tools/real_report.py --run arclog-ball-a-coco --hoop teacher --compare arclog-brb-c-auto:auto

答案只來自「正確／錯誤」資料夾的片段（正確＝進球、錯誤＝沒進，每支一次出手）。
長片、對打、螢幕錄影沒有答案，只列出流程跑出什麼，不算準確度。

輸出：data/real/_runs/<模型>/_report[.hoop-xxx].md 和同名的 .json（不進版控；要放進 docs/ 的內容請自己貼過去）。
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def load(root: Path, run: str, hoop: str) -> dict:
    name = {"auto": "_analysis.json", "nostab": "_analysis.nostab.json"}.get(hoop, f"_analysis.hoop-{hoop}.json")
    return {r["path"]: r for r in json.loads((root / "_runs" / run / name).read_text(encoding="utf-8"))}


def inventory(root: Path) -> dict:
    with (root / "_inventory.csv").open(encoding="utf-8-sig", newline="") as fh:
        return {r["路徑"]: r for r in csv.DictReader(fh)}


def score_clip(rec: dict, truth_made: bool) -> dict:
    """一支有答案的片段：實際是一次出手。"""
    n = len(rec["shots"])
    out = {"n": n, "detected": n >= 1, "exact": n == 1, "extra": max(0, n - 1), "made_pred": None, "made_ok": None, "uncertain": False}
    if n == 1:
        s = rec["shots"][0]
        out.update(made_pred=s["made"], made_ok=s["made"] == truth_made, uncertain=s["uncertain"], madeBy=s["madeBy"], angle=s["angle"])
    return out


def pct(a: int, b: int) -> str:
    return f"{a}/{b}（{a / b:.0%}）" if b else "0/0"


def table(header: list[str], rows: list[list]) -> str:
    out = ["| " + " | ".join(header) + " |", "|" + "|".join("---" for _ in header) + "|"]
    out += ["| " + " | ".join(str(c) for c in r) + " |" for r in rows]
    return "\n".join(out)


def summarize(recs: dict, inv: dict) -> dict:
    clips = []
    for path, r in inv.items():
        if r["資料夾"] not in ("正確", "錯誤") or path not in recs:
            continue
        truth = r["資料夾"] == "正確"
        clips.append({"path": path, "truth": truth, "inv": r, "rec": recs[path], **score_clip(recs[path], truth)})
    return {"clips": clips}


def group_rows(clips: list[dict], key) -> list[list]:
    groups: dict[str, list[dict]] = {}
    for c in clips:
        groups.setdefault(key(c), []).append(c)
    rows = []
    for name in sorted(groups):
        g = groups[name]
        one = [c for c in g if c["exact"]]
        rows.append([name, len(g), pct(sum(c["detected"] for c in g), len(g)), pct(len(one), len(g)), sum(c["extra"] for c in g),
                     pct(sum(1 for c in one if c["made_ok"]), len(one)) if one else "—", pct(sum(1 for c in one if c["made_ok"]), len(g))])
    return rows


HEAD = ["分組", "片段數", "有找到出手", "剛好一次", "多算的出手", "進球判定（只看剛好一次的）", "出手和進球都對（全部片段）"]


def render(run: str, hoop: str, recs: dict, inv: dict) -> tuple[str, dict]:
    s = summarize(recs, inv)
    clips = s["clips"]
    md = [f"### {run}（{ {'auto': '籃框由模型自己找，有手持補償', 'nostab': '籃框由模型自己找，關掉手持補償'}.get(hoop, '籃框：老師模型的框代替使用者點兩下') }）", ""]
    total = group_rows(clips, lambda c: "全部")
    md += [table(HEAD, total), ""]
    md += ["依答案：", "", table(HEAD, group_rows(clips, lambda c: "進球（正確）" if c["truth"] else "沒進（錯誤）")), ""]
    md += ["依來源：", "", table(HEAD, group_rows(clips, lambda c: f"{c['inv']['裝置'] or '來源不明'}、{round(float(c['inv']['幀率'] or 0))} fps、{'原始檔' if c['inv']['是原始檔'] == '是' else '剪出來的片段'}")), ""]
    md += ["依原始拍攝（同時段群組）：", "", table(HEAD, group_rows(clips, lambda c: c["inv"]["同時段群組"])), ""]
    md += ["依固定或手持：", "", table(HEAD, group_rows(clips, lambda c: c["inv"]["固定或手持"] or "未量")), ""]
    md += ["依鏡頭角度分級（流程自己判斷的）：", "", table(HEAD, group_rows(clips, lambda c: c["rec"].get("grade") or "沒有走到這一步")), ""]
    # 進球判定的對照
    one = [c for c in clips if c["exact"]]
    tp = sum(1 for c in one if c["truth"] and c["made_pred"])
    fn = sum(1 for c in one if c["truth"] and not c["made_pred"])
    fp = sum(1 for c in one if not c["truth"] and c["made_pred"])
    tn = sum(1 for c in one if not c["truth"] and not c["made_pred"])
    md += ["進球判定對照（只看剛好找到一次出手的片段）：", "", table(["", "判成進球", "判成沒進"], [["實際進球", tp, fn], ["實際沒進", fp, tn]]), ""]
    # 失敗在哪一步
    steps: dict[str, int] = {}
    for c in clips:
        r = c["rec"]
        if c["n"] == 0:
            k = f"{r.get('step')}：{r.get('reason')}"
        elif c["n"] > 1:
            k = "分球：多算了出手"
        elif not c["made_ok"]:
            k = f"進球判定錯（依據 {c.get('madeBy')}）"
        else:
            k = "正確"
        steps[k] = steps.get(k, 0) + 1
    md += ["每支片段的結果落在哪裡：", "", table(["結果", "片段數"], sorted(([k, v] for k, v in steps.items()), key=lambda x: -x[1])), ""]
    rej: dict[str, int] = {}
    for c in clips:
        if c["n"] == 0 and c["rec"].get("rejected"):
            for k, v in c["rec"]["rejected"].items():
                rej[k] = rej.get(k, 0) + v
    if rej:
        md += ["沒找到出手的片段裡，候選軌跡被排除的原因（次數）：" + "、".join(f"{k}×{v}" for k, v in sorted(rej.items(), key=lambda x: -x[1])), ""]
    # 沒有答案的影片：只列跑出什麼
    others = [(p, r) for p, r in sorted(recs.items()) if p in inv and inv[p]["資料夾"] not in ("正確", "錯誤")]
    rows = []
    for i, (p, r) in enumerate(others):
        v = inv[p]
        rows.append([f"{v['資料夾']} #{i + 1}", v["練投或對打"] or "—", v["長度(秒)"], "走得完" if r["ok"] else f"卡在{r['step']}（{r['reason']}）", len(r["shots"]),
                     sum(1 for x in r["shots"] if x["made"]), r.get("grade") or "—", r.get("devDeg") if r.get("devDeg") is not None else "—"])
    md += ["沒有答案的影片（長片、對打、螢幕錄影、轉傳的舊片）：只列流程跑出什麼，**不是準確度**。", "",
           table(["影片", "類型", "長度(秒)", "流程", "找到出手", "判成進球", "角度分級", "偏角(度)"], rows), ""]
    data = {"run": run, "hoop": hoop, "clips": [{k: c[k] for k in ("path", "truth", "n", "detected", "exact", "extra", "made_pred", "made_ok", "uncertain")} for c in clips]}
    return "\n".join(md), data


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    ap = argparse.ArgumentParser()
    ap.add_argument("--run", required=True)
    ap.add_argument("--hoop", default="auto")
    ap.add_argument("--compare", default=None, help="另一次結果，格式 模型代號:hoop（例如 arclog-brb-c-auto:auto），並排比較每支片段")
    ap.add_argument("--root", default=str(ROOT / "data" / "real"))
    args = ap.parse_args()
    root = Path(args.root)
    inv = inventory(root)
    recs = load(root, args.run, args.hoop)
    md, data = render(args.run, args.hoop, recs, inv)
    if args.compare:
        run2, hoop2 = args.compare.split(":")
        md2, data2 = render(run2, hoop2, load(root, run2, hoop2), inv)
        a = {c["path"]: c for c in data["clips"]}
        b = {c["path"]: c for c in data2["clips"]}
        good = lambda c: bool(c["exact"] and c["made_ok"])  # noqa: E731
        both = sum(1 for p in a if good(a[p]) and good(b[p]))
        fixed = sum(1 for p in a if not good(a[p]) and good(b[p]))
        broke = sum(1 for p in a if good(a[p]) and not good(b[p]))
        neither = sum(1 for p in a if not good(a[p]) and not good(b[p]))
        md += "\n\n" + md2 + "\n\n### 逐支比較（出手和進球都對才算對）\n\n" + table(
            ["", "片段數"], [["兩邊都對", both], ["前面錯、後面對（進步）", fixed], ["前面對、後面錯（退步）", broke], ["兩邊都錯", neither]]) + "\n"
    suffix = "" if args.hoop == "auto" else f".hoop-{args.hoop}"
    out = root / "_runs" / args.run / f"_report{suffix}{'.compare' if args.compare else ''}.md"
    out.write_text(md, encoding="utf-8")
    (out.with_suffix(".json")).write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    print(md)
    print(f"\n[OK] {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
