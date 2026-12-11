# 交付前自检

页面生成完跑一遍，10 行，防止"看起来有图其实链接全断"。

```python
import re, pathlib
case = pathlib.Path("<case>")
h = (case / "index.html").read_text(encoding="utf-8")
refs = set(re.findall(r'(?:src|href)="([^"#][^"]*)"', h))
bad = [r for r in refs if not r.startswith("http") and not (case / r).exists()]
print("引用文件", len(refs), "缺失", len(bad))
for b in bad[:10]:
    print("  MISSING", b)
print("图片", h.count("<img"), "视频", h.count("<video"), "音频", h.count("<audio"), "卡片", h.count('class="card"'))
```

要看的四件事：

1. **缺失 = 0**。有缺失就是下载没跑完，或 `manifest.json` 里没有这条 URL。
2. **卡片数 ≈ 内容节点数 + 1**（多出来的是成片卡）。差得多说明分组 `parentKey` 没对上。
3. **图片数 ≥ 图片节点数**：每个图片节点至少一张产出，参考图另算。
4. **`.gitignore` 里有 `out/`**：这条片子的素材 1–3 GB，别让它进仓库。
