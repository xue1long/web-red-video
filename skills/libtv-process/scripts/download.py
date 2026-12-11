"""把 process.json 里出现的所有素材下载到 <case>/files/。

- 节点产出 -> files/out/<节点名>__<nodeKey>__<序号>.<ext>
- 引用图   -> files/ref/<标签>__<url 指纹>.<ext>（同名标签指向不同 URL 很常见，必须带指纹）
- 每个 URL 只下一次，结果写 files/manifest.json；已存在且非空就跳过（断点续传）

用法：python download.py --case out/libtv-xxx
"""
import argparse
import hashlib
import json
import pathlib
import re
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed

UA = {"User-Agent": "Mozilla/5.0", "Referer": "https://www.libtv.com/"}


def safe(s, n=40):
    s = re.sub(r"[\\/:*?\"<>|\s]+", "_", s).strip("_")
    return s[:n] or "unnamed"


def ext_of(url):
    m = re.search(r"\.(png|jpe?g|webp|mp4|mov|wav|mp3|m4a)(?:\?|$)", url, re.I)
    return ("." + m.group(1).lower()) if m else ".bin"


def fetch(dst, url):
    if dst.exists() and dst.stat().st_size > 0:
        return dst.stat().st_size, "skip"
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        req = urllib.request.Request(url, headers=UA)
        with urllib.request.urlopen(req, timeout=180) as r, open(dst, "wb") as f:
            while chunk := r.read(1 << 16):
                f.write(chunk)
        return dst.stat().st_size, "ok"
    except Exception as e:  # noqa: BLE001  —— 单个文件失败不该中止整批
        return 0, f"fail:{e}"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--case", required=True)
    ap.add_argument("--workers", type=int, default=6)
    args = ap.parse_args()

    case = pathlib.Path(args.case)
    proc = json.loads((case / "process.json").read_text(encoding="utf-8"))
    files = case / "files"
    (files / "out").mkdir(parents=True, exist_ok=True)
    (files / "ref").mkdir(parents=True, exist_ok=True)

    jobs = {}
    for node in proc["nodes"]:
        for i, o in enumerate(node["outputs"], 1):
            if o["url"]:
                jobs.setdefault(o["url"], f"out/{safe(node['name'])}__{node['key']}__{i}{ext_of(o['url'])}")
        for r in node["refs"]:
            if r["url"]:
                digest = hashlib.sha1(r["url"].encode()).hexdigest()[:8]
                jobs.setdefault(r["url"], f"ref/{safe(r['label'] or 'ref')}__{digest}{ext_of(r['url'])}")

    print(f"待下载 {len(jobs)} 个文件")
    manifest, total, fails = {}, 0, []
    with ThreadPoolExecutor(max_workers=args.workers) as ex:
        futs = {ex.submit(fetch, files / rel, url): (url, rel) for url, rel in jobs.items()}
        for k, fut in enumerate(as_completed(futs), 1):
            url, rel = futs[fut]
            size, st = fut.result()
            manifest[url] = {"file": rel, "bytes": size, "status": st}
            if st.startswith("fail"):
                fails.append((rel, st))
            else:
                total += size
            if k % 20 == 0:
                print(f"  {k}/{len(jobs)}  {total / 1e6:.0f} MB", flush=True)

    (files / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"完成：{len(manifest)} 个，{total / 1e6:.1f} MB，失败 {len(fails)}")
    for rel, st in fails[:10]:
        print("  !", rel, st)


if __name__ == "__main__":
    main()
