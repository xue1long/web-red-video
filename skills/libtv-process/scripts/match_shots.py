"""把成片的每一秒对到它来自哪个生成视频节点（V1..V8 及其变体）。

为什么要这一步：官方画布记录的是「生成单元」，拆解记录的是「镜头」，两者单位不同。
先做画面比对，才有资格说"这一镜头是从 V4 来的"，否则对比表只能停在维度层面。

做法：
1. 从每个视频节点抽 1fps 缩略帧（ffmpeg），签名 = 16×16 灰度向量做均值方差归一化
   （对整体调色不敏感；dHash 那种结构哈希在成片做过调色/裁切后掉到 60%）
2. 成片也 1fps 抽帧，每帧找最相似的 V 帧
3. 5 帧中值平滑压掉切镜处抖动，连续同源合并成段

用法：
    python match_shots.py --case out/libtv-xxx [--final files/out/final_720p.mp4] [--breakdown breakdown.json]
产物：<case>/_raw/match.json（分段、各节点覆盖率、可选的镜头号）
"""
import argparse
import json
import pathlib
import re
import subprocess
from collections import Counter, defaultdict

import numpy as np
from PIL import Image

N = 16          # 签名边长
WORKERS_TAG = "libtv-process"


def sig(path):
    im = Image.open(path).convert("L").resize((N, N), Image.LANCZOS)
    v = np.asarray(im, dtype=np.float32).ravel()
    v -= v.mean()
    n = np.linalg.norm(v)
    return v / n if n else v


def apron(video, dst, fps=1):
    dst.mkdir(parents=True, exist_ok=True)
    if list(dst.glob("*.jpg")):
        return
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(video),
                    "-vf", f"fps={fps},scale=320:-1", "-q:v", "5", str(dst / "%04d.jpg")], check=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--case", required=True)
    ap.add_argument("--final", default=None, help="成片，默认 files/out/final_720p.mp4 或 final.mp4")
    ap.add_argument("--breakdown", default=None, help="rea-video 的 breakdown.json，给了就标镜头号")
    args = ap.parse_args()

    case = pathlib.Path(args.case)
    proc = json.loads((case / "process.json").read_text(encoding="utf-8"))
    vdir = case / "_raw" / "vframes"
    fdir = case / "_raw" / "fframes"

    final = pathlib.Path(args.final) if args.final else None
    for cand in (case / "files" / "out" / "final_720p.mp4", case / "files" / "out" / "final.mp4"):
        if final is None and cand.exists():
            final = cand
    if final is None or not final.exists():
        raise SystemExit("找不到成片，用 --final 指定")

    # 视频节点文件 -> (节点名, nodeKey)
    keymap = {}
    for n in proc["nodes"]:
        if n["type"] == "video":
            safe = re.sub(r"[^\w\u4e00-\u9fa5-]", "_", n["name"])
            keymap[f"{safe}__{n['key']}__1"] = (n["name"], n["key"])

    # 抽帧
    vids = sorted((case / "files" / "out").glob("*.mp4"))
    vids = [v for v in vids if not v.name.startswith("final")]
    for v in vids:
        sub = vdir / v.stem
        apron(v, sub)
    apron(final, fdir)

    vfiles, vsigs = [], []
    for sub in sorted(p for p in vdir.iterdir() if p.is_dir()):
        hit = next((v for k, v in keymap.items() if sub.name.startswith(k)), None)
        for p in sorted(sub.glob("*.jpg")):
            vfiles.append(hit or (sub.name, ""))
            vsigs.append(sig(p))
    V = np.array(vsigs)
    ffiles = sorted(fdir.glob("*.jpg"))
    print(f"V 帧 {len(vfiles)}，成片帧 {len(ffiles)}")

    picks, margins = [], []
    for p in ffiles:
        s = sig(p)
        sims = V @ s
        order = np.argsort(-sims)
        picks.append(int(order[0]))
        margins.append(float(sims[order[0]] - sims[order[1]]))

    sm = []
    for i in range(len(picks)):
        lo, hi = max(0, i - 2), min(len(picks), i + 3)
        sm.append(Counter(picks[lo:hi]).most_common(1)[0][0])

    segs = []
    for t, k in enumerate(sm):
        node = vfiles[k]
        if segs and segs[-1]["node"] == node and t - segs[-1]["to"] <= 2:
            segs[-1]["to"] = t
            segs[-1]["n"] += 1
        else:
            segs.append({"node": node, "from": t, "to": t, "n": 1})

    cov = defaultdict(float)
    for s in segs:
        cov[s["node"]] += s["n"]
    total = sum(cov.values()) or 1

    out = {
        "method": "16×16 归一化灰度签名 + 相对置信度 + 5 帧中值平滑，1fps 采样",
        "segments": [{"name": s["node"][0], "key": s["node"][1], "from": s["from"], "to": s["to"]}
                     for s in segs],
        "coverage_sec": {f"{k[0]} · {k[1]}": round(v) for k, v in sorted(cov.items(), key=lambda kv: -kv[1])},
        "coverage_pct": {f"{k[0]} · {k[1]}": round(100 * v / total, 1)
                         for k, v in sorted(cov.items(), key=lambda kv: -kv[1])},
        "median_margin": round(float(np.median(margins)), 3),
    }

    if args.breakdown:
        b = json.loads(pathlib.Path(args.breakdown).read_text(encoding="utf-8"))
        shots = b.get("shots") or []
        for s in out["segments"]:
            s["shots"] = [sh.get("index") for sh in shots
                          if float(sh.get("start", 0)) <= s["from"] <= float(sh.get("end", 0))]
        out["shot_count"] = len(shots)

    (case / "_raw").mkdir(parents=True, exist_ok=True)
    (case / "_raw" / "match.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    print("段数", len(segs), "中位置信差", out["median_margin"])
    for k, v in out["coverage_pct"].items():
        print(f"  {v:5}%  {k}")
    print("写", case / "_raw" / "match.json")
    if out["median_margin"] < 0.02:
        print("⚠ 中位置信差很低，说明很多镜头在多个 V 节点之间模糊，只按 V 编号下结论，别写逐版本归属")


if __name__ == "__main__":
    main()
