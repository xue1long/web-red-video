---
name: libtv-process
description: 把一个 LibTV（libtv.com）作品的官方「创作过程」抓下来存成本地「流程档案」——节点、提示词、模型、参数、参考图、产出素材逐条落盘，再生成一份分步详解的 HTML + 纯文本；需要时还能把成片逐秒对回它来自哪个生成片段，和本项目的拆解结果并排对比。当用户给出 LibTV 创作过程链接、问「这条片子官方是怎么做的」「把制作流程保存/整理成网页」「官方流程和我们的拆解差在哪」时使用。Use when the user shares a LibTV creation-process link, wants the official production workflow archived as a local step-by-step page, or wants it compared against a rea-video breakdown; reply in the user's language.
---

# libtv-process：把官方创作过程做成可读的流程档案

你要交付的是**一份能发给别人看的分步详解页**，不是几句总结。核心原则：**所有节点、提示词、参数、素材原样落盘，一个都不许转述成"大约用了某某模型"；不确定的地方明确写"待确认"。**

**流程档案**（本 skill 的产出物）：某个作品的官方创作过程被完整抓取、素材落到本地、并渲染成分步详解页的那一份。它和本项目的**拆解**是两个视角：
- 流程档案 = 官方视角，正向记录「人做了什么」，带模型名和参数；
- 拆解 = 逆向视角，从像素判断「画面怎么来的」，带证据但拿不到参数。

## 0. 环境

需要 Python ≥ 3.10、`pillow`、`numpy`、`ffmpeg`。脚本在本 skill 的 `scripts/` 下：

| 脚本 | 作用 |
|---|---|
| `extract.py` | 接口 JSON → `process.json`（79 个内容节点归一化） |
| `download.py` | `process.json` 里所有素材 → `files/` + `manifest.json` |
| `build_html.py` | `process.json` + `brief.json` → `index.html` + `process.md` |
| `match_shots.py` | 成片逐秒对回生成片段 → `_raw/match.json` |

产出目录约定（`<case>`）：

```
out/libtv-<id8>/
├── index.html          ← 交付物
├── process.md          ← 文本版
├── process.json        ← 结构化数据
├── brief.json          ← 文案与对比表（改这里，不改脚本）
├── files/out|ref/      ← 素材 + manifest.json
└── _raw/               ← 接口原始 JSON、页面 HTML、match.json、抽帧缓存
```

## 1. 拿到画布数据（两条路）

`web_fetch` 只能拿到 Next.js 的空壳（"项目加载中..."），数据是带登录态从 `api.liblib.tv` 拉的（`/api/canvas/project/detail-by-space` 等）。先试第一条，不行再问用户。

### 路 A：浏览器读页面（默认）

用侧边栏浏览器打开创作过程页，**等画布渲染出节点**再动手。注意侧边栏浏览器要求「本对话在屏幕上且右栏打开」，否则会报 `no connected Harness page` —— 这不是页面坏了，让用户切回来。

### 路 B：接口直连（需要用户明确同意）

页面上的「复制项目」会把这份画布复制进用户自己的账号；复制之后这些项目就是他的，可以直连接口拿全量数据（84 节点 / 151 连线）。**这条路会改用户账号内容（多个副本），必须先问过再走。**

接口约定（实测，2026-12）：
- 鉴权头是 **`token: <usertoken>`**（不是 `Authorization: Bearer`，后者一律 `10001 用户未授权`）；`usertoken` 在页面 cookie 里。
- `POST /api/canvas/project/list {"page":1,"pageSize":20}` → 找副本的 `uuid` / `projectSpaceId`
- `GET /api/canvas/project/detail-by-space?spaceId=<id>&projectUuid=<uuid>` → **这一条就是全部画布**（`data.projectDetail.nodeList` / `connectionList`），存成 `_raw/detail-by-space.json`
- `POST /api/canvas/project/template/view-creation-process {"templateUuid":"<页面 id>"}` → 发布元数据（标题、作者、赞/分享、成片 URL），存成 `_raw/view-creation-process.json`
- 拿不到的：`project/detail`、`nodes/batch`、`version/snapshot` 对非本人项目一律 `private no permission`，别在它们上面耗时间。

**token 是密钥**：只从环境变量/当前会话读，写进任何文件或提交进仓库都是错的；脚本和这份文档里都不许留真实 token。

## 2. 解析成 process.json

```bash
python skills/libtv-process/scripts/extract.py \
  --raw out/libtv-xxx/_raw/detail-by-space.json --out out/libtv-xxx \
  --template-id <页面 URL 上的 id> --url <原始页 URL>
```

`--template-id` 不传，发布元数据（作者、发布日、赞/分享、成片分辨率）就对不上，页面会显示成 `—`；`--url` 只是溯源。

打印节点数、分组、模型用量、没有提示词的节点。**看一眼"没有提示词的节点"**：通常是 `action=*_resource`（上传的底图、从视频抽出来的音轨），这类要在页面里标成"上传/抽取的资源"，不能算成生成物。

## 3. 下素材

```bash
python skills/libtv-process/scripts/download.py --case out/libtv-xxx
```

- 同名节点很多（一个角色 5 张脸、同名的场景多张），文件名带 `nodeKey`；引用图带 URL 指纹——**不带指纹会互相覆盖，静默丢图**。
- 一条 4 分钟片子的素材在 1–3 GB 量级（8K 成片单文件就可能 1.8 GB）。落盘目录必须在 `.gitignore` 里（`out/` 就是）。
- 页面上播放建议另存一份 720p 副本当 `files/out/final_720p.mp4`，大文件只作母版留档。

## 4. 写 brief.json（唯一需要动笔的地方）

文案、分组导读、对比表全部在这里，脚本不写死任何一条片子的说法：

```json
{"name":"…","subtitle":"…","note":"…",
 "group_intro":{"角色资产":"…"},
 "findings":["<b>…</b> 只有流程记录看得见的事实"],
 "pending":"对比节的状态说明（拆解没跑完就写清楚）",
 "compare":[["官方这一步","我方对应维度","差异/结论"]],
 "confirmed":["已经能确定对上的"],"todo":["拆解完成后要补的"]}
```

`findings` 里的数字要现算（节点数、总时长、倍数），不要手抄——换条片子就对不上了。

## 5. 出页面

```bash
python skills/libtv-process/scripts/build_html.py --case out/libtv-xxx
```

产出 `index.html`（左侧导航 + 五阶段 + 每个节点的提示词/参数/参考图/产出 + 时间轴）和 `process.md`。**页面必须能在本地双击打开**：素材全用相对路径，不引用任何外部 CDN（LibTV 的素材链带时效，绝对链接过几天就死）。

自查：引用的本地文件 0 缺失、图片/视频/音频标签数量对得上节点数。（本 skill 开发时用一段 10 行的 glob 检查，见 `references/check.md`。）

## 5.5 入库，让工作台能看（可选但推荐）

```bash
rea-video library add <case 目录> --slim --project <关联的项目 slug>
```

- 搬进素材库（`library_root`，通常在 OneDrive），写 `case.json` 当落定标记；工作台的「素材库」里会多一张带「流程档案」徽章的卡，点开右栏 iframe 直接看流程页。
- **`--slim`**：视频只留 `final_720p.mp4`，跳过 200 MB 以上的单个文件（8K 母版不该塞进同步盘）。跳过的文件**留在源目录不删**，命令会打印还剩多少。
- 入库是**搬**不是拷；中途失败会把已搬的文件搬回源目录（这条有回归测试，别再改回 `rmtree`——那会把源数据删掉）。
- 工作台看：`rea-video serve` 后浏览器开 `http://127.0.0.1:8765`。

## 6. 出对比（需要本项目的拆解）

```bash
python skills/libtv-process/scripts/match_shots.py --case out/libtv-xxx \
  --breakdown ~/.rea-video/drafts/<草稿名>/breakdown.json
```

思路：V 节点抽 1fps 帧、成片抽 1fps 帧、16×16 归一化灰度签名比对 + 5 帧中值平滑。
- 结构哈希（dHash）在成片做过调色后会掉到 60%，别用。
- 中位置信差 < 0.02 时只能说「这段来自 V7」，**不能**说「来自 V7 的第 2 版」——同名多版画面几乎一样。
- 成片里同一段画面可能被用两次（开头预告、结尾回扣），比对结果里看到同一节点出现在两个时间段是正常的。

补 `compare` 时按这个顺序，不要空谈：
1. 粒度差：拆解的镜头数 vs 官方的生成单元数（必须换算才能对齐）；
2. 信息差：官方有模型/参数，拆解有后期包装层与真实素材判定；
3. 复用差：哪段素材被用了两次、哪些重生成版本最后没用上。

逐镜对照是这一节最硬的证据，放在 `brief.tables`（任意张附表，脚本只负责渲染）：

```json
"tables": [{"title": "① 官方生成单元 → 拆出多少镜头", "head": ["节点","时长","镜头","判定分布"],
            "rows": [["V1","28s","23","ai_video 17 / live_action 1"]], "note": "V7 超量说明被硬塞了画面"}]
```

写的时候守住两条：
- 拆解判成「非 AI」而官方记录是 AI 的镜头，**必须逐一看 `shots/shot_XXX.jpg` 再写结论**——实测这批里既有误判（画面带 AI 水印）也有真的插入素材；
- 自动匹配没有拒识阈值，真实素材插入处会被硬塞给最像的生成片段（某节点覆盖时长超过它自己时长的 2 倍就是信号），单镜归属只能当线索写。

## 7. 不要做的事

- 不要只抓页面文字就写总结——节点里的参数和参考图是在 `data` JSON 里，不解析等于没抓到。
- 不要把"上传的资源"写成"AI 生成"；不要把没下载到素材的节点写成有图。
- 不要把 token、cookie、发布者的私有字段写进任何落盘文件。
- 不要在用户没同意时走「复制项目」那条路（会改他的画布列表）。
- 不要拿比对结果当逐帧真值：1fps 采样有 ±1 秒误差，短切（1–2 秒）归段不可靠。

## 参考

| 文件 | 什么时候看 |
|---|---|
| `references/case-aguo.md` | 想看一遍完整实例（《阿果的球鞋》84 节点、412s→245.8s、V7 复用）的结论与踩坑 |
| `references/check.md` | 交付前的自检片段 |
