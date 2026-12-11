"""素材库：一个可以给多台机器共用的目录（放在 OneDrive 里），只放跑完的项目。

两条规则撑起整个设计（见 docs/adr/0006）：

- 库里的项目目录**必须有 `project.json`**。没有它的目录是入库中断留下的半截，扫描时跳过。
- 拆解在**本机草稿区**跑，跑完把内容搬进库，`project.json` **最后**写——它出现就是"这个项目完成了"。
"""
from __future__ import annotations

import os
import re
import secrets
import shutil
import time
from pathlib import Path

# 可重建的中间产物，不进库（逐帧采样点、VLM 调用缓存）
CACHE_DIRS = ("frames/points", "vlm_cache")
DRAFT_DIRNAME = "drafts"
_MARKER = "project.json"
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
    return (path / _MARKER).is_file()


def is_cache(rel: Path) -> bool:
    key = rel.as_posix()
    return any(key == c or key.startswith(c + "/") for c in CACHE_DIRS)


def promote(draft: Path, root: Path, extra: dict | None = None) -> Path:
    """草稿 → 库。内容先搬、缓存丢掉，最后原子写 `project.json` 落定；失败就把库里的半截删掉。"""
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
        shutil.rmtree(target, ignore_errors=True)
        raise
    shutil.rmtree(draft, ignore_errors=True)
    return target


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


def sweep(root: Path, apply: bool = False) -> list[str]:
    """库里没有 `project.json` 的半截目录（入库中断留下的）。默认只列，apply=True 才删。"""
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


def _move_tree(dst: Path, src: Path, base: Path) -> None:
    """把 src 下的内容搬进 dst，跳过 base 相对路径上属于缓存的那些（proj.json 另行最后写）。"""
    for item in sorted(src.iterdir()):
        rel = item.relative_to(base)
        if item.name == _MARKER or is_cache(rel):
            continue
        if item.is_dir():
            child = dst / item.name
            child.mkdir(exist_ok=True)
            _move_tree(child, item, base)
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
