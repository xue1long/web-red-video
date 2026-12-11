"""把一个 LibTV「创作过程」画布的接口 JSON 整理成 process.json。

输入：detail-by-space.json（GET /api/canvas/project/detail-by-space 的响应，原样保存）
输出：<case>/process.json —— 79 个内容节点（名称/模型/提示词/参数/参考图/产出/上游连线）+ 分组 + 连线

用法：
    python extract.py --raw out/libtv-xxx/_raw/detail-by-space.json --out out/libtv-xxx
只做归一化，不改原始数据；不确定的字段留空，不猜。
"""
import argparse
import json
import pathlib
import re
from collections import Counter, defaultdict


def refs_of(raw):
    out = []
    for img in raw.get("params", {}).get("imageList") or []:
        out.append({
            "kind": "image",
            "label": img.get("label") or "",
            "nodeKey": img.get("nodeId") or "",
            "url": img.get("url") or "",
            "width": img.get("width"),
            "height": img.get("height"),
        })
    for k in ("videoList", "audioList"):
        for it in raw.get("params", {}).get(k) or []:
            if isinstance(it, dict):
                out.append({
                    "kind": k[:-4],
                    "label": it.get("label") or it.get("name") or "",
                    "nodeKey": it.get("nodeId") or "",
                    "url": it.get("url") or "",
                    "width": it.get("width"),
                    "height": it.get("height"),
                })
    return out


def outputs_of(raw):
    urls = raw.get("url") or []
    if isinstance(urls, str):
        urls = [urls]
    metas = (raw.get("_resourceMeta") or {}).get("items") or []
    out = []
    for i, u in enumerate(urls):
        m = metas[i] if i < len(metas) else {}
        out.append({
            "url": u,
            "kind": m.get("kind") or ("video" if u.endswith(".mp4")
                                      else "audio" if u.endswith((".wav", ".mp3")) else "image"),
            "width": m.get("width"),
            "height": m.get("height"),
            "bytes": m.get("byteSize"),
            "duration": m.get("durationSec"),
            "poster": raw.get("poster") or "",
        })
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--raw", required=True, help="detail-by-space.json 路径")
    ap.add_argument("--out", required=True, help="案例目录（process.json 写在这里）")
    ap.add_argument("--template-id", default=None, help="页面 URL 上的 id，用来对上发布元数据")
    ap.add_argument("--url", default=None, help="原始创作过程页 URL，记进 process.json 供溯源")
    args = ap.parse_args()

    raw_path, out_dir = pathlib.Path(args.raw), pathlib.Path(args.out)
    d = json.loads(raw_path.read_text(encoding="utf-8"))
    pd = d["data"]["projectDetail"]
    meta = pd["projectMeta"]

    nodes = {}
    for n in pd["nodeList"]:
        try:
            data = json.loads(n["data"] or "{}")
        except json.JSONDecodeError:
            data = {}
        nodes[n["nodeKey"]] = {
            "key": n["nodeKey"], "name": n["name"], "type": n["type"],
            "toolKey": n.get("toolKey") or "", "parent": n.get("parentKey") or "",
            "pos": (float(n["position"]["positionX"]), float(n["position"]["positionY"])),
            "raw": data,
        }

    # 连线：每个节点的上游
    ins = defaultdict(list)
    for c in pd["connectionList"]:
        src = c.get("sourceNodeKey") or c.get("source") or ""
        dst = c.get("targetNodeKey") or c.get("target") or ""
        if src in nodes and dst in nodes:
            ins[dst].append(src)

    items = []
    for key, n in nodes.items():
        if n["type"] == 5:          # 5 = 画布分组，不是内容节点
            continue
        raw, params = n["raw"], n["raw"].get("params") or {}
        audio_gen = raw.get("audioGeneration") or {}
        items.append({
            "key": key, "name": n["name"],
            "type": {2: "image", 3: "video", 4: "audio"}.get(n["type"], "other"),
            "action": raw.get("action") or "", "group": n["parent"], "pos": n["pos"],
            "model": params.get("model") or audio_gen.get("model") or "",
            "modeType": params.get("modeType") or "",
            "prompt": params.get("prompt") or "",
            "count": params.get("count"),
            "settings": params.get("settings") or {},
            "advancedSettings": params.get("advancedSettings") or {},
            "audioTool": params.get("audioTool") or audio_gen.get("tool") or "",
            "refs": refs_of(raw), "outputs": outputs_of(raw),
            "upstream": ins.get(key, []),
            "copyright_chain": raw.get("copyrightChain") or None,
            "has_audio_track": raw.get("videoHasAudioTrack"),
            "stale": raw.get("isStale"),
        })

    groups = sorted(
        ({"key": k, "name": v["name"], "pos": v["pos"],
          "count": len(v["raw"].get("childNodeIds") or [])}
         for k, v in nodes.items() if v["type"] == 5),
        key=lambda g: (round(g["pos"][1] / 200), g["pos"][0]),
    )

    result = {
        "source": {
            "template_uuid": args.template_id, "url": args.url, "name": meta.get("name"),
            "cover": meta.get("coverUrl"), "owner": {"id": meta.get("ownerId")},
        },
        "groups": groups,
        "nodes": items,
        "connections": [{"from": c.get("sourceNodeKey") or c.get("source"),
                         "to": c.get("targetNodeKey") or c.get("target")}
                        for c in pd["connectionList"]],
    }
    out = out_dir / "process.json"
    out.write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")

    models = Counter(i["model"] for i in items if i["model"])
    print(f"{len(items)} 个内容节点 / {len(groups)} 个分组 / {len(result['connections'])} 条连线")
    print("按类型:", dict(Counter(i["type"] for i in items)))
    print("分组:", [(g["name"], g["count"]) for g in groups])
    print("模型:", ", ".join(f"{m}×{c}" for m, c in models.most_common()))
    no_prompt = [i["name"] for i in items if not i["prompt"]]
    print(f"没有提示词的节点 {len(no_prompt)} 个（多为上传/抽轨/截取节点）:", no_prompt[:8])
    urls = {o["url"] for i in items for o in i["outputs"] if o["url"]}
    print(f"产出文件 {len(urls)} 个，已知大小合计 "
          f"{sum((o['bytes'] or 0) for i in items for o in i['outputs']) / 1e6:.0f} MB")
    print("写入", out)


if __name__ == "__main__":
    main()
