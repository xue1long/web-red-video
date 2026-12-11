"""素材库：一个可以给多台机器共用的目录（放在 OneDrive 里），只放跑完的东西。

库里有两类条目，各有一个"落定标记"，规则一样（见 docs/adr/0006）：

- **项目**：一条视频的拆解结果，必须有 `project.json`。
- **流程档案**：某个作品官方创作过程的分步详解（`index.html` + `process.json`），必须有 `case.json`。

两个标记都没有的目录是入库中断留下的半截，扫描时跳过、`sweep` 时清掉。搬内容先、标记最后写，
标记出现就是"这一条完成了"。
"""
from __future__ import annotations

import os
import re
import secrets
import shutil
import time
from pathlib import Path

from .util import LOG

# 可重建的中间产物，不进库（逐帧采样点、VLM 调用缓存）
CACHE_DIRS = ("frames/points", "vlm_cache", "fframes", "vframes")
DRAFT_DIRNAME = "drafts"
_MARKER = "project.json"
CASE_MARKER = "case.json"
_MARKERS = (_MARKER, CASE_MARKER)
_BAD = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')
_RESERVED = {"con", "prn", "aux", "nul"} | {f"com{i}" for i in range(1, 10)} | {f"lpt{i}" for i in range(1, 10)}


def home() -> Path:
    return Path(os.getenv("REA_VIDEO_HOME", str(Path.home() / ".rea-video"))).expanduser()


def drafts_root() -> Path:
    """草稿目录：默认在本机 `$REA_VIDEO_HOME/drafts`，可以在设置里改（换盘、放到更大的盘）。"""
    from . import defaults

    pick = (defaults.load().get("drafts_root") or "").strip()
    return Path(pick).expanduser().resolve() if pick else home() / DRAFT_DIRNAME


def resolve_root(explicit: str | None = None) -> Path:
    """库位置：--out > $REA_LIBRARY > workbench.json 的 library_root > ./out。"""
    from . import defaults

    pick = explicit or os.getenv("REA_LIBRARY", "") or (defaults.load().get("library_root") or "")
    return Path(pick).expanduser().resolve() if pick else (Path.cwd() / "out").absolute()


def slug_base(name: str) -> str:
    """项目目录名：保留中文，只去掉文件系统不接受的字符；留点余量给随机后缀。"""
    base = _BAD.sub("-", str(name or "")).strip(" .-")
    base = re.sub(r"\s+", " ", base)[:60].strip(" .-")
    if not base:
        base = "clip"
    if base.lower() in _RESERVED:
        base = f"{base}-clip"
    return base


def free_slug(base: str, roots: list[Path]) -> str:
    """在两个根里都空着的目录名；名字被占就加 6 位随机后缀（不做自增计数器，多机才不撞）。"""
    base = slug_base(base)
    for _ in range(32):
        cand = base if not any((r / base).exists() for r in roots) else f"{base}-{secrets.token_hex(3)}"
        if not any((r / cand).exists() for r in roots):
            return cand
    return f"{base}-{int(time.time())}"


def is_complete(path: Path) -> bool:
    """库里的成品：项目（project.json）或流程档案（case.json），任一标记在就算完成。"""
    return any((path / m).is_file() for m in _MARKERS)


def is_case(path: Path) -> bool:
    return (path / CASE_MARKER).is_file()


def is_cache(rel: Path) -> bool:
    """缓存目录不进库。按"任意一层目录名"判定，这样 `_raw/fframes`、`vlm_cache` 都能认出来，
    同时也兼容 `frames/points` 这种带层级的写法。"""
    key = rel.as_posix()
    return key in CACHE_DIRS or key.startswith(tuple(c + "/" for c in CACHE_DIRS)) or any(
        part in CACHE_DIRS for part in rel.parts)


def promote(draft: Path, root: Path, extra: dict | None = None) -> Path:
    """草稿 → 库。内容先搬、缓存丢掉，最后原子写 `project.json` 落定；失败就把搬过去的搬回来。"""
    root.mkdir(parents=True, exist_ok=True)
    meta = _read_json(draft / _MARKER)
    meta.update(extra or {})
    target = root / meta.get("slug", draft.name)
    if target.exists():  # 另一台机器刚好建了同名项目
        target = root / free_slug(target.name, [root])
    target.mkdir(parents=True)
    try:
        _move_tree(target, draft, draft)  # 按相对路径剪掉缓存子目录（frames/points、vlm_cache）
        meta["slug"] = target.name
        _write_json_atomic(target / _MARKER, meta)  # 提交点
    except BaseException:
        _rollback(target, draft)
        raise
    shutil.rmtree(draft, ignore_errors=True)
    return target


def promote_case(case: Path, root: Path, *, meta: dict | None = None, name: str | None = None,
                 slim: bool = False) -> Path:
    """流程档案 → 库。和 `promote` 同一套：内容先搬、缓存丢掉，最后原子写 `case.json` 落定。

    档案没有"草稿跑完"这一步，所以目录名由调用方给的 name（通常是作品名）决定，重名就加后缀。
    slim=True 时只搬"读页面要用的东西"：视频只留 `final_720p.mp4`，超过 200 MB 的单个文件不搬
    （8K 母版那种 1.8 GB 的东西不该进同步盘）。
    """
    root.mkdir(parents=True, exist_ok=True)
    target = root / free_slug(name or case.name, [root])
    target.mkdir(parents=True)
    skip = slim_rule if slim else None
    try:
        _move_tree(target, case, case, skip=skip)
        data: dict = {"kind": "case", "created": time.time()}
        data.update(meta or {})
        data["slug"] = target.name
        # 实际占用按搬完之后的目录算（slim 会少掉几个 G，搬家前算的那个数会骗人）
        stats = dict(data.get("stats") or {})
        stats["bytes"] = sum(p.stat().st_size for p in target.rglob("*") if p.is_file())
        data["stats"] = stats
        _write_json_atomic(target / CASE_MARKER, data)  # 提交点
    except BaseException:
        _rollback(target, case)
        raise
    # slim 会故意留下大文件；源目录里只剩缓存就整个删掉，还有没搬走的真文件就留着别处
    keep = [p for p in case.rglob("*") if p.is_file() and not is_cache(p.relative_to(case))]
    if not keep:
        shutil.rmtree(case, ignore_errors=True)
    return target


def _rollback(target: Path, src: Path) -> None:
    """入库失败时把已经搬进库里的文件搬回源目录。

    不能直接 `rmtree(target)`：`_move_tree` 是搬而不是拷，已经过去的文件在源里已经不存在了，
    删掉库里的目录等于把用户的素材删了（命中过：slim 入库撞上 Windows 文件占用，丢了源数据）。
    搬不回去就留着半截目录——半截还能救，删了就没了。
    """
    try:
        _move_back(target, src)
        if not any(target.iterdir()):
            target.rmdir()
    except OSError:
        LOG.warning("rollback %s → %s failed; leaving the half-imported copy in place", target, src)


def _move_back(src: Path, dst: Path) -> None:
    for item in sorted(src.iterdir()):
        if item.name in _MARKERS:  # 标记文件由提交点写，不往回搬
            continue
        there = dst / item.name
        if item.is_dir():
            there.mkdir(exist_ok=True)
            _move_back(item, there)
            if not any(item.iterdir()):
                item.rmdir()
        elif not there.exists():
            shutil.move(str(item), str(there))


def slim_rule(rel: Path, path: Path) -> bool:
    """--slim 的取舍：视频只留 720p 成片，任何超过 200 MB 的单个文件都不搬。"""
    if not path.is_file():
        return False
    if path.stat().st_size > 200 << 20:
        return True
    return rel.suffix.lower() in (".mp4", ".mov") and rel.name != "final_720p.mp4"


def import_tree(src: Path, root: Path) -> list[str]:
    """把旧的 `out/` 里跑完的项目搬进库。没有 breakdown.json 的不算成品；重名拒绝而不是覆盖。"""
    root.mkdir(parents=True, exist_ok=True)
    moved: list[str] = []
    for d in sorted(src.iterdir()):
        if not d.is_dir() or d.name.startswith("."):
            continue
        if not (d / "breakdown.json").is_file():
            continue
        if (root / d.name).exists():
            raise ValueError(f"库里已经有 {d.name}，不覆盖；先手动处理再导入")
        shutil.move(str(d), str(root / d.name))
        if not is_complete(root / d.name):  # 旧项目可能没有 project.json，补一个
            _write_json_atomic(root / d.name / _MARKER, marker_for(root / d.name))
        moved.append(d.name)
    return moved


def marker_for(project: Path) -> dict:
    """给没有 project.json 的旧项目补一份：能从 breakdown.json 里抄的就抄（名字、内容指纹）。"""
    meta: dict = {"slug": project.name, "imported_at": time.time()}
    broken = _read_json(project / "breakdown.json")
    src = broken.get("source") or {}
    if src.get("filename"):
        meta["name"] = src["filename"]
    if src.get("sha256_head"):
        meta["sha256_head"] = src["sha256_head"]
    return meta


def case_meta(case: Path, *, name: str | None = None, related_project: str | None = None) -> dict:
    """从流程档案目录里读出 case.json 要写的那份元数据（缺什么就留空，不猜）。

    约定（见 skills/libtv-process）：`process.json` + 可选 `brief.json` + 可选 `_raw/view-creation-process.json`。
    """
    proc = _read_json(case / "process.json")
    brief = _read_json(case / "brief.json")
    pub: dict = {}
    vp = _read_json(case / "_raw" / "view-creation-process.json")
    items = (vp.get("data") or {}).get("list") or []
    src = proc.get("source") or {}
    for it in items:
        if it.get("templateUuid") and it.get("templateUuid") == src.get("template_uuid"):
            pub = it
            break
    pub = pub or (items[0] if items else {})

    nodes = proc.get("nodes") or []
    by_type: dict[str, int] = {}
    for n in nodes:
        by_type[n.get("type") or "other"] = by_type.get(n.get("type") or "other", 0) + 1
    # 只算视频节点的时长：音频节点（配乐、抽轨）不算"生成素材秒数"，混进去会把 412 报成 886
    generated = sum(o.get("duration") or 0 for n in nodes if n.get("type") == "video"
                    for o in (n.get("outputs") or []))
    models = {n.get("model") for n in nodes if n.get("model")}

    return {
        "name": name or brief.get("name") or pub.get("name") or src.get("name") or case.name,
        "subtitle": brief.get("subtitle") or "",
        "note": brief.get("note") or "",
        "author": pub.get("nickname") or "",
        "source_url": src.get("url") or "",
        "entry": "index.html",
        "related_project": related_project or "",
        "thumb_candidates": ["assets/cover.png", "files/out/cover.png", "files/out/app-cover.png"],
        "stats": {
            "nodes": len(nodes) + len(proc.get("groups") or []),
            "connections": len(proc.get("connections") or []),
            "videos": by_type.get("video", 0), "images": by_type.get("image", 0),
            "audios": by_type.get("audio", 0), "models": len(models),
            "generated_seconds": round(generated),
            "final_seconds": round((pub.get("durationMs") or 0) / 1000) or None,
        },
    }


def sweep(root: Path, apply: bool = False) -> list[str]:
    """库里两个标记都没有的半截目录（入库中断留下的）。默认只列，apply=True 才删。"""
    found: list[str] = []
    if not root.is_dir():
        return found
    for d in sorted(root.iterdir()):
        if not d.is_dir() or d.name.startswith(".") or is_complete(d):
            continue
        found.append(d.name)
        if apply:
            shutil.rmtree(d, ignore_errors=True)
    return found


def _move_tree(dst: Path, src: Path, base: Path, skip=None) -> None:
    """把 src 下的内容搬进 dst，跳过 base 相对路径上属于缓存的那些（落定标记另行最后写）。"""
    for item in sorted(src.iterdir()):
        rel = item.relative_to(base)
        if item.name in _MARKERS or is_cache(rel) or (skip and skip(rel, item)):
            continue
        if item.is_dir():
            child = dst / item.name
            child.mkdir(exist_ok=True)
            _move_tree(child, item, base, skip=skip)
            if not any(child.iterdir()):  # 全是缓存，整个空目录也别留
                child.rmdir()
        else:
            shutil.move(str(item), str(dst / item.name))


def _read_json(path: Path) -> dict:
    import json

    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_json_atomic(path: Path, data: dict) -> None:
    import json

    tmp = path.with_name(f"{path.name}.{os.getpid()}.part")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)
