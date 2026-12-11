"""把 process.json + files/ + brief.json 渲染成 index.html（分步详解页）和 process.md（文本版）。

分工：本脚本只管机械部分（排序、卡片、时间轴、统计）；文案、分组导读、对比表全部来自
<case>/brief.json，换一条片子只改 brief，不改这个脚本。

用法：
    python build_html.py --case out/libtv-xxx [--brief out/libtv-xxx/brief.json]

brief.json 字段（都可缺，缺了页面就没有那一段）：
    name / subtitle / note / group_intro{分组名:一句话} / findings[字符串]
    compare[[官方侧, 我方维度, 结论]] / confirmed[字符串] / todo[字符串] / pending(字符串)
"""
import argparse
import html
import json
import pathlib
import re

GROUP_ORDER = ["角色资产", "场景、道具资产", "生成视频", "背景音乐设计", "封面设计"]
FAM_COLOR = {"V1": "#5aa9e6", "V2": "#67c6a0", "V3": "#e6b95a", "V4": "#e68a5a",
             "V5": "#c07ce0", "V6": "#7bd0d8", "V7": "#e05a7c", "V8": "#8fa0ff"}

CSS = """
:root{--bg:#0f1115;--panel:#171a21;--line:#262b36;--fg:#e6e8ee;--dim:#9aa3b2;--acc:#7cc4ff;--warn:#ffcc7c}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);font:15px/1.7 -apple-system,"Segoe UI","Microsoft YaHei",sans-serif}
a{color:var(--acc)}
.wrap{display:flex;align-items:flex-start}
nav{position:sticky;top:0;height:100vh;width:250px;flex:0 0 250px;overflow:auto;padding:22px 14px;border-right:1px solid var(--line);background:#0c0e12}
nav h1{font-size:15px;margin:0 0 4px}
nav .sub{color:var(--dim);font-size:12px;margin-bottom:16px}
nav a{display:block;color:var(--dim);text-decoration:none;padding:5px 8px;border-radius:6px;font-size:13px}
nav a:hover{background:var(--panel);color:var(--fg)}
nav .sec{margin:14px 0 4px;color:#5d6675;font-size:11px;letter-spacing:.08em;text-transform:uppercase}
main{flex:1;min-width:0;padding:28px 34px 80px;max-width:1180px}
h2{font-size:22px;margin:44px 0 6px;padding-top:8px;border-top:1px solid var(--line)}
h2:first-of-type{border:0;margin-top:0}
h3{font-size:16px;margin:26px 0 8px}
p{margin:8px 0}
.dim{color:var(--dim)}
.kv{display:grid;grid-template-columns:96px 1fr;gap:4px 12px;font-size:14px}
.kv dt{color:var(--dim)}
.kv dd{margin:0}
.card{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:14px 16px;margin:12px 0}
.card h4{margin:0 0 8px;font-size:15px}
.tags{display:flex;flex-wrap:wrap;gap:6px;margin:6px 0}
.tag{font-size:11px;padding:2px 8px;border-radius:999px;background:#1e2430;color:#a9c4e6;border:1px solid #2b3444}
.tag.m{background:#22301f;color:#a8d99a;border-color:#2f4429}
.tag.u{background:#332a1c;color:#ffcc7c;border-color:#4a3c24}
pre{background:#0b0d11;border:1px solid var(--line);border-radius:8px;padding:10px 12px;font-size:13px;line-height:1.65;white-space:pre-wrap;word-break:break-word;margin:8px 0;max-height:230px;overflow:auto}
details summary{cursor:pointer;color:var(--acc);font-size:13px;margin:6px 0}
.thumbs{display:flex;flex-wrap:wrap;gap:6px}
.thumbs figure{margin:0;width:104px}
.thumbs img{width:104px;height:104px;object-fit:cover;border-radius:6px;border:1px solid var(--line);display:block;background:#000}
.thumbs figcaption{font-size:10px;color:var(--dim);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
video{width:100%;max-width:560px;border-radius:8px;border:1px solid var(--line);background:#000}
audio{width:100%;max-width:460px}
table{width:100%;border-collapse:collapse;font-size:13px;margin:10px 0}
th,td{text-align:left;padding:7px 9px;border-bottom:1px solid var(--line);vertical-align:top}
th{color:var(--dim);font-weight:500}
.stat{display:flex;flex-wrap:wrap;gap:10px}
.stat div{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:12px 16px;min-width:130px}
.stat .n{font-size:22px;font-weight:600}
.stat .l{font-size:12px;color:var(--dim)}
.note{border-left:3px solid var(--acc);padding:6px 12px;background:#131820;border-radius:0 8px 8px 0;font-size:14px}
.todo{border-left:3px solid var(--warn);background:#1d1a13;padding:8px 12px;border-radius:0 8px 8px 0}
.pill{display:inline-block;font-size:11px;padding:1px 7px;border-radius:999px;border:1px solid var(--line);color:var(--dim);margin-left:6px}
"""


def e(s):
    return html.escape(str(s or ""))


def hhmmss(sec):
    sec = float(sec or 0)
    return f"{int(sec // 60)}:{int(sec % 60):02d}"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--case", required=True)
    ap.add_argument("--brief", default=None, help="默认读 <case>/brief.json")
    args = ap.parse_args()

    case = pathlib.Path(args.case)
    proc = json.loads((case / "process.json").read_text(encoding="utf-8"))
    brief_path = pathlib.Path(args.brief) if args.brief else case / "brief.json"
    brief = json.loads(brief_path.read_text(encoding="utf-8")) if brief_path.exists() else {}

    man_path = case / "files" / "manifest.json"
    manifest = json.loads(man_path.read_text(encoding="utf-8")) if man_path.exists() else {}
    url2file = {u: v["file"] for u, v in manifest.items()}

    match = {}
    if (case / "_raw" / "match.json").exists():
        match = json.loads((case / "_raw" / "match.json").read_text(encoding="utf-8"))

    nodes = proc["nodes"]
    by_key = {n["key"]: n for n in nodes}
    videos = [n for n in nodes if n["type"] == "video"]
    audios = [n for n in nodes if n["type"] == "audio"]
    images = [n for n in nodes if n["type"] == "image"]
    models = {}
    for n in nodes:
        if n["model"]:
            models.setdefault(n["model"], []).append(n)
    video_sec = sum(sum(o["duration"] or 0 for o in n["outputs"]) for n in videos)
    uploaded = [n for n in nodes if n["action"].endswith("_resource") and not n["model"]]
    up_img = [n for n in uploaded if n["type"] == "image"]
    up_aud = [n for n in uploaded if n["type"] == "audio"]

    def f(url):
        rel = url2file.get(url)
        return f"files/{rel}" if rel else ""

    MISSING = "素材未随档案入库（打包时用 --slim 跳过），本机原目录里还有"

    def has(rel: str) -> bool:
        return bool(rel) and (case / rel).exists()

    def dur_of(n):
        return sum((o["duration"] or 0) for o in n["outputs"])

    def bytes_of(n):
        return sum((o["bytes"] or 0) for o in n["outputs"])

    def order_key(n):
        """V/MX 按编号排，其余按作者在画布上的摆放（上→下、左→右）。"""
        m = re.match(r"^(V|MX)\s*[-_ ]?(\d+)(.*)$", n["name"])
        if m:
            return (0, m.group(1), int(m.group(2)), m.group(3))
        m = re.match(r"^场景\s*(\d+)", n["name"])
        if m:
            return (1, "场景", int(m.group(1)), "")
        return (2, "", 0, f"{n['pos'][1]:012.1f}{n['pos'][0]:012.1f}")

    # ---------- 发布页元数据（有就用来覆盖画布副本的名字） ----------
    src = dict(proc["source"])
    vp_path = case / "_raw" / "view-creation-process.json"
    if vp_path.exists():
        vp = json.loads(vp_path.read_text(encoding="utf-8"))
        items = vp.get("data", {}).get("list", [])
        # 先按 templateUuid 对；对不上（extract 没传 --template-id）就退回第一条
        pub = next((x for x in items if src.get("template_uuid")
                    and x.get("templateUuid") == src["template_uuid"]), items[0] if items else {})
        if pub:
            src.update({"name": pub.get("name") or src.get("name"),
                        "nickname": pub.get("nickname") or "",
                        "like": pub.get("likeCount"), "share": pub.get("shareCount"),
                        "social": pub.get("socialMediaUrl") or "",
                        "mw": pub.get("mediaWidth"), "mh": pub.get("mediaHeight"),
                        "publish_at": pub.get("publishAt") or "", "update_at": pub.get("updateAt") or ""})

    def media_block(n):
        out = []
        if n["type"] == "video":
            for o in n["outputs"]:
                src = f(o["url"])
                if has(src):
                    out.append(f'<video controls preload="metadata" src="{src}"></video>')
                elif src:
                    out.append(f'<div class="dim" style="font-size:12px">{MISSING}</div>')
        elif n["type"] == "audio":
            for o in n["outputs"]:
                src = f(o["url"])
                if has(src):
                    lbl = hhmmss(o["duration"]) if o["duration"] else "音频"
                    out.append(f'<div><audio controls preload="none" src="{src}"></audio>'
                               f'<span class="pill">{lbl}</span></div>')
                elif src:
                    out.append(f'<div class="dim" style="font-size:12px">{MISSING}</div>')
        else:
            figs = [f'<figure><a href="{f(o["url"])}" target="_blank">'
                    f'<img loading="lazy" src="{f(o["url"])}" alt=""></a>'
                    f'<figcaption>{o["width"]}×{o["height"]}</figcaption></figure>'
                    for o in n["outputs"] if has(f(o["url"]))]
            if figs:
                out.append('<div class="thumbs">' + "".join(figs) + "</div>")
        return "".join(out)

    def ref_block(n):
        figs = [f'<figure title="{e(r["label"])}"><a href="{f(r["url"])}" target="_blank">'
                f'<img loading="lazy" src="{f(r["url"])}" alt=""></a>'
                f'<figcaption>{e(r["label"])}</figcaption></figure>'
                for r in n["refs"] if has(f(r["url"]))]
        if not figs:
            return ""
        return ('<div class="dim" style="font-size:12px;margin-top:8px">参考图（输入）</div>'
                '<div class="thumbs">' + "".join(figs) + "</div>")

    def node_card(n, idx):
        tags = []
        if n["model"]:
            tags.append(f'<span class="tag m">{e(n["model"])}</span>')
        if n["modeType"]:
            tags.append(f'<span class="tag">{e(n["modeType"])}</span>')
        s = n["settings"] or {}
        for k in ("ratio", "resolution", "quality", "duration", "count"):
            if s.get(k) not in (None, ""):
                tags.append(f'<span class="tag">{k}={e(s[k])}</span>')
        if n["type"] == "audio" and n["audioTool"]:
            tags.append(f'<span class="tag">{e(n["audioTool"])}</span>')
        if n["action"].endswith("_resource"):
            tags.append('<span class="tag u">上传/抽取的资源</span>')
        if n["type"] == "video":
            tags.append(f'<span class="tag">原生音频 {"开" if str(s.get("enableSound")) == "on" else "关/未知"}</span>')
        up = sorted({by_key[k]["name"] for k in n["upstream"] if k in by_key})
        meta = []
        if n["type"] in ("video", "audio") and dur_of(n):
            meta.append(f"时长 {dur_of(n):.1f}s")
        if bytes_of(n):
            meta.append(f"{bytes_of(n) / 1e6:.1f} MB")
        if up:
            meta.append("上游：" + "、".join(up))
        body = [f'<div class="card"><h4>{idx}. {e(n["name"])}</h4>',
                '<div class="tags">' + "".join(tags) + "</div>"]
        if meta:
            body.append(f'<div class="dim" style="font-size:12px">{" · ".join(meta)}</div>')
        if n["prompt"]:
            body.append(f'<details{" open" if len(n["prompt"]) < 260 else ""}>'
                        f'<summary>提示词（{len(n["prompt"])} 字）</summary><pre>{e(n["prompt"])}</pre></details>')
        else:
            body.append('<div class="dim" style="font-size:13px;margin:6px 0">'
                        '无提示词：这是把上游产物抽出来/截取出来的节点（音频抽轨、片段截取、上传的参考图）。</div>')
        body.append(ref_block(n))
        body.append(media_block(n))
        body.append("</div>")
        return "".join(body)

    # ---------- 分组渲染 ----------
    sections, nav, md_parts = [], [], []
    group_intro = brief.get("group_intro") or {}
    for gname in GROUP_ORDER:
        g = next((x for x in proc["groups"] if x["name"] == gname), None)
        if not g:
            continue
        items = sorted([n for n in nodes if n["group"] == g["key"]], key=order_key)
        gid = "g-" + re.sub(r"\W+", "", gname)
        nav.append((gname, gid, len(items)))
        parts = [f'<h2 id="{gid}">{e(gname)}<span class="pill">{len(items)} 个节点</span></h2>']
        if group_intro.get(gname):
            parts.append(f'<p class="note">{e(group_intro[gname])}</p>')
        vs = sum(dur_of(n) for n in items if n["type"] == "video")
        aus = sum(dur_of(n) for n in items if n["type"] == "audio")
        if vs or aus:
            bits = ([f"视频 {vs:.0f} 秒"] if vs else []) + ([f"音频 {aus:.0f} 秒"] if aus else [])
            parts.append(f'<p class="dim">这一组共产出 {" / ".join(bits)}。</p>')
        for i, n in enumerate(items, 1):
            parts.append(node_card(n, i))
        sections.append("".join(parts))
        md_parts.append((gname, items))

    model_rows = "".join(
        f"<tr><td><code>{e(m)}</code></td><td>{len(v)}</td>"
        f"<td>{e('、'.join(sorted({n['type'] for n in v})))}</td></tr>"
        for m, v in sorted(models.items(), key=lambda kv: -len(kv[1])))

    seg_rows = "".join(
        f"<tr><td>{i}</td><td>{e(n['name'])}</td><td>{e(n['model'])}</td><td>{dur_of(n):.1f}s</td>"
        f"<td>{e((n['settings'] or {}).get('resolution', ''))}</td><td>{len(n['refs'])}</td>"
        f"<td class='dim'>{e('、'.join(r['label'] for r in n['refs']))}</td></tr>"
        for i, n in enumerate(sorted(videos, key=order_key), 1))

    # ---------- 时间轴 ----------
    def timeline_html():
        if not match.get("segments"):
            return "<p class='dim'>（没有 match.json，跳过片段比对。见 SKILL.md 第 6 步）</p>"
        segs = match["segments"]
        total = max(s["to"] for s in segs) + 1
        bars, legend = [], []
        for s in segs:
            n = s["to"] - s["from"] + 1
            fam = re.match(r"(V\s*\d+)", s["name"])
            fam = fam.group(1).replace(" ", "") if fam else s["name"]
            col = FAM_COLOR.get(fam, "#555")
            pct = 100 * n / total
            bars.append(f'<div title="{e(s["name"])} {s["from"]}–{s["to"]}s" '
                        f'style="width:{pct:.3f}%;background:{col}">{fam if pct > 3 else ""}</div>')
            if fam not in legend:
                legend.append(fam)
        legend_html = " ".join(
            f'<span class="tag" style="border-color:{FAM_COLOR.get(x, "#555")};'
            f'color:{FAM_COLOR.get(x, "#555")}">{e(x)}</span>' for x in sorted(legend))
        rows = "".join(
            f"<tr><td>{hhmmss(s['from'])} – {hhmmss(s['to'] + 1)}</td><td>{s['to'] - s['from'] + 1}s</td>"
            f"<td>{e(s['name'])}</td></tr>"
            for s in sorted(segs, key=lambda x: x["from"]) if s["to"] - s["from"] + 1 >= 4)
        return ('<div style="display:flex;height:34px;border-radius:6px;overflow:hidden;'
                'border:1px solid var(--line)">' + "".join(bars) + "</div>"
                + '<div class="dim" style="font-size:11px;margin-top:4px">按秒采样，从左到右就是成片的播放顺序</div>'
                + f'<div class="tags" style="margin-top:8px">{legend_html}</div>'
                + f'<p class="dim" style="font-size:12px">{e(match.get("method", ""))}。'
                  '只按 V 编号合并：同名节点若有多版重生成，画面几乎一样，逐版本区分不可靠。</p>'
                + "<table><tr><th>成片时间</th><th>长度</th><th>来自哪个生成节点</th></tr>"
                + rows + "</table>"
                + f'<p class="dim" style="font-size:12px">共 {len(segs)} 段（含 1–2 秒短切），上表只列 ≥4 秒的长段。</p>')

    def compare_html():
        rows = brief.get("compare") or []
        if not rows:
            return "<p class='dim'>（brief.json 里没有 compare，跳过这一节）</p>"
        body = "".join(f"<tr><td>{e(a)}</td><td>{e(b)}</td><td>{c}</td></tr>" for a, b, c in rows)
        return ("<table><tr><th style='width:26%'>官方流程做了什么</th>"
                "<th style='width:26%'>本项目拆解对应的维度</th><th>差异 / 结论</th></tr>"
                + body + "</table>")

    def tables_html():
        """brief.tables：任意张附表，用来放逐镜对照这类证据。[{title, head, rows}]"""
        out = []
        for t in brief.get("tables") or []:
            head = "".join(f"<th>{e(h)}</th>" for h in t.get("head") or [])
            body = "".join("<tr>" + "".join(f"<td>{c}</td>" for c in r) + "</tr>" for r in t.get("rows") or [])
            note = f'<p class="dim" style="font-size:12px">{e(t["note"])}</p>' if t.get("note") else ""
            out.append(f"<h3>{e(t.get('title', ''))}</h3><table><tr>{head}</tr>{body}</table>{note}")
        return "".join(out)

    name = brief.get("name") or src.get("name") or "创作过程"
    subtitle = brief.get("subtitle") or "官方创作过程 · 分步详解"
    stats = f"""<div class="stat">
 <div><div class="n">{len(nodes) + len(proc['groups'])}</div><div class="l">节点（含 {len(proc['groups'])} 个分组）</div></div>
 <div><div class="n">{len(proc['connections'])}</div><div class="l">连线</div></div>
 <div><div class="n">{len(videos)}</div><div class="l">视频生成节点</div></div>
 <div><div class="n">{len(images)}</div><div class="l">图片节点</div></div>
 <div><div class="n">{len(audios)}</div><div class="l">音频节点</div></div>
 <div><div class="n">{video_sec:.0f}s</div><div class="l">生成视频总时长</div></div>
 <div><div class="n">{len(models)}</div><div class="l">用到的模型</div></div>
</div>"""

    findings = "".join(f"<li>{t}</li>" for t in brief.get("findings") or [])
    confirmed = "".join(f"<li>{t}</li>" for t in brief.get("confirmed") or [])
    todo = "".join(f"<li>{t}</li>" for t in brief.get("todo") or [])
    nav_html = "".join(f'<a href="#{gid}">{e(n)} · {c}</a>' for n, gid, c in nav)

    final_mp4 = case / "files" / "out" / "final_720p.mp4"
    hero = (f'<div class="card"><h4>成片</h4><video controls preload="none" '
            f'src="files/out/final_720p.mp4"></video>'
            f'<div class="dim" style="font-size:12px">轻量副本 files/out/final_720p.mp4'
            f'{"（原始大文件在同目录）" if final_mp4.exists() else ""}</div></div>'
            if final_mp4.exists() else "")

    page = f"""<!doctype html>
<html lang="zh"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{e(name)}制作流程分步详解</title>
<style>{CSS}</style></head><body><div class="wrap">
<nav>
 <h1>{e(name)}</h1>
 <div class="sub">{e(subtitle)}</div>
 <a href="#top">① 作品与成片</a>
 <a href="#overview">② 流程总览</a>
 <div class="sec">阶段</div>
 {nav_html}
 <div class="sec">对照</div>
 <a href="#segments">片段与配乐表</a>
 <a href="#compare">③ 与本项目拆解的对比</a>
 <a href="#files">④ 本地文件</a>
</nav>
<main>
<h2 id="top">① 作品与成片</h2>
<dl class="kv">
 <dt>作品</dt><dd><b>{e(name)}</b></dd>
 <dt>作者</dt><dd>{e(src.get('nickname') or '—')}</dd>
 <dt>发布</dt><dd>{e(src.get('publish_at') or '—')}{'，最后更新 ' + e(src['update_at']) if src.get('update_at') else ''}</dd>
 <dt>成片</dt><dd>{src.get('mw') or '?'}×{src.get('mh') or '?'}{' · ' + str(src['like']) + ' 赞 / ' + str(src['share']) + ' 分享' if src.get('like') is not None else ''}</dd>
 <dt>平台</dt><dd>LibTV 画布式创作，数据取自其「查看创作过程」只读画布</dd>
 {"<dt>原始页</dt><dd><a href='" + e(src['url']) + "' target='_blank'>" + e(src['url']) + "</a></dd>" if src.get("url") else ""}
</dl>
{'<p class="note">' + e(brief['note']) + '</p>' if brief.get('note') else ''}
{hero}
<p class="dim" style="font-size:12px">本页的节点、提示词、参数、素材都取自该画布的公开「创作过程」接口，原样落盘在 _raw/；推测的地方会明说。</p>

<h2 id="overview">② 流程总览</h2>
{stats}
<table><tr><th>阶段</th><th>节点</th><th>模型</th><th>干什么</th></tr>
{''.join(f"<tr><td>{e(g['name'])}</td><td>{g['count']}</td><td class='dim'>{e('、'.join(sorted({n['model'] for n in nodes if n['group'] == g['key'] and n['model']})))}</td><td>{e(group_intro.get(g['name'], ''))}</td></tr>" for g in proc['groups'])}
</table>
<h3>模型用量</h3>
<table><tr><th>模型</th><th>节点数</th><th>用途</th></tr>{model_rows}</table>
{('<div class="note"><b>只有流程记录才看得见的事实：</b><ol style="margin:6px 0 0 18px;padding:0">' + findings + '</ol></div>') if findings else ''}

{''.join(sections)}

<h2 id="segments">片段与配乐表</h2>
<h3>成片时间轴：画面来自哪个生成节点</h3>
{timeline_html()}
<h3>视频节点</h3>
<table><tr><th>#</th><th>节点</th><th>模型</th><th>时长</th><th>分辨率</th><th>参考图数</th><th>参考图</th></tr>{seg_rows}</table>

<h2 id="compare">③ 与本项目拆解的对比</h2>
{'<div class="todo">' + e(brief['pending']) + '</div>' if brief.get('pending') else ''}
{compare_html()}
{tables_html()}
{('<h3>已经能确定对上的</h3><ul>' + confirmed + '</ul>') if confirmed else ''}
{('<h3>拆解完成后要补的</h3><ol>' + todo + '</ol>') if todo else ''}

<h2 id="files">④ 本地文件</h2>
<table>
<tr><th>路径</th><th>内容</th></tr>
<tr><td><code>index.html</code></td><td>本页</td></tr>
<tr><td><code>process.json</code></td><td>{len(nodes)} 个内容节点（名称/模型/提示词/参数/参考图/产出/上游）、{len(proc['groups'])} 个分组、{len(proc['connections'])} 条连线</td></tr>
<tr><td><code>process.md</code></td><td>同一份内容的纯文本版</td></tr>
<tr><td><code>brief.json</code></td><td>本页的文案与对比表（改这里不用改脚本）</td></tr>
<tr><td><code>files/out/</code> <code>files/ref/</code></td><td>节点产出与引用图；<code>files/manifest.json</code> 记录 URL→文件</td></tr>
<tr><td><code>_raw/</code></td><td>接口原始 JSON、页面 HTML、match.json</td></tr>
</table>
<p class="dim" style="font-size:12px">素材版权归原作者，仅作流程研究留档。</p>
</main></div>
<script>
document.querySelectorAll('nav a').forEach(a=>a.addEventListener('click',ev=>{{
  const t=document.querySelector(a.getAttribute('href'));
  if(t){{ev.preventDefault();t.scrollIntoView({{behavior:'smooth',block:'start'}});}}
}}));
</script>
</body></html>
"""
    (case / "index.html").write_text(page, encoding="utf-8")

    # ---------- process.md ----------
    md = [f"# {name} 制作流程留档\n",
          f"- 画布：{len(nodes) + len(proc['groups'])} 节点 / {len(proc['connections'])} 连线",
          f"- 视频 {len(videos)} 个节点共 {video_sec:.0f} 秒",
          f"- 模型：{'、'.join(f'{m}×{len(v)}' for m, v in sorted(models.items(), key=lambda kv: -len(kv[1])))}"]
    if src.get("url"):
        md.insert(1, f"- 原始页：{src['url']}")
    for gname, items in md_parts:
        md.append(f"\n## {gname}（{len(items)} 节点）\n")
        if group_intro.get(gname):
            md.append(group_intro[gname] + "\n")
        for i, n in enumerate(items, 1):
            s = n["settings"] or {}
            params = ", ".join(f"{k}={s[k]}" for k in ("ratio", "resolution", "quality", "duration", "count")
                               if s.get(k) not in (None, ""))
            md.append(f"### {i}. {n['name']}")
            md.append(f"- 模型：{n['model'] or '—'}　模式：{n['modeType'] or '—'}　{params}")
            if n["action"].endswith("_resource"):
                md.append("- 类型：上传/抽取的资源（非本画布生成）")
            if n["refs"]:
                md.append("- 参考输入：" + "、".join(r["label"] for r in n["refs"]))
            if n["type"] in ("video", "audio"):
                md.append(f"- 时长：{dur_of(n):.1f}s" + (f"　大小：{bytes_of(n) / 1e6:.1f} MB" if bytes_of(n) else ""))
            if n["prompt"]:
                md.append(f"- 提示词：\n\n```\n{n['prompt']}\n```")
            else:
                md.append("- 提示词：无（引用/抽取节点）")
            for o in n["outputs"]:
                md.append(f"- 产出：`{f(o['url'])}`" if f(o["url"]) else f"- 产出：{o['url']}")
            md.append("")
    (case / "process.md").write_text("\n".join(md), encoding="utf-8")

    missing = sum(1 for n in nodes for o in n["outputs"] if not f(o["url"]))
    print(f"写好 {case / 'index.html'} 和 {case / 'process.md'}")
    print(f"节点 {len(nodes)}，分组 {len(proc['groups'])}，未下载的产出 {missing} 个")


if __name__ == "__main__":
    main()
