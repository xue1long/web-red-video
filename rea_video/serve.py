"""本地工作台：标准库 HTTP 服务 + `web/` 里的静态前端。

项目状态以 `out/<slug>/` 目录为准（见 docs/adr/0002）：只有「正在跑」这件事活在内存里，
其余全部从磁盘读回来。这个模块只做四件事：收文件、起子进程、读 JSON、发文件。
"""
from __future__ import annotations

import hashlib
import ipaddress
import json
import mimetypes
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.parse
import urllib.request
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import defaults as workbench_defaults
from . import browse, browser, library, vlmsettings
from .i18n import U
from .util import LOG, read_json, write_json

WEB = Path(__file__).resolve().parent / "web"
MAX_UPLOAD = 2 * 1024 ** 3
HASH_BYTES = 64 << 20
KEEP_ORIGINAL = 800 << 20  # 降分辨率之后原片还留不留：超过这个大小就只留转好的那版
VIDEO_EXT = {".mp4", ".mov", ".mkv", ".webm", ".m4v", ".avi"}
# 项目目录名允许中文（库里叫「阿果的鞋」比叫 clip-2 好认），只挡住分隔符、通配符和控制字符；
# 再单独排除 . 和 ..，剩下的由 _static 的 relative_to 兜住路径穿越。
SLUG_RE = re.compile(r"^[^\\/:*?\"<>|\x00-\x1f]{1,64}$")


def _valid_slug(name: str) -> bool:
    return bool(name) and name not in (".", "..") and bool(SLUG_RE.match(name))
SHOT_RE = re.compile(r"shot_(\d{3})")
# "13:22:01 INFO packaging layer: ..." → 只留消息体
_LOG_LINE = re.compile(r"^(?:\d{2}:\d{2}:\d{2}\s+)?(DEBUG|INFO|WARNING|ERROR|CRITICAL)\s+(.*)$")

# stderr 里的阶段标记 -> 给人看的阶段名。命中一个就换，按出现顺序先猜具体再猜笼统。
PHASES = (
    ("separating stems", "分离人声与配乐"),
    ("packaging layer", "包装层分析"),
    ("separating speakers", "分辨说话人"),
    ("transcribing speech", "识别台词"),
    ("rendered shots", "渲染帧与图层"),
    ("detected", "切分镜头"),
    ("done in", "收尾"),
)


# ---------------------------------------------------------------- 任务
def _now() -> float:
    return time.time()


class Job:
    """一次正在进行的拆解。只活在内存里，服务重启就没了（按设计）。"""

    def __init__(self, slug: str):
        self.slug = slug
        self.state = "queued"
        self.phase = "排队中"
        self.log = ""
        self.done = 0
        self.total = 0
        self.started = 0.0
        self.ended = 0.0
        self.error = ""
        self.canceled = False
        self.proc: subprocess.Popen | None = None

    def elapsed(self) -> float:
        return (_now() - self.started) if self.started else 0.0


class Workbench:
    def __init__(self, root: Path, drafts: Path | None = None):
        self.root = root.resolve()  # 素材库：只放跑完的项目（ADR-0006）
        self.root.mkdir(parents=True, exist_ok=True)
        self.drafts = (drafts or library.drafts_root()).resolve()  # 本机草稿：拆解在这里跑
        self.drafts.mkdir(parents=True, exist_ok=True)
        self.jobs: dict[str, Job] = {}
        self.queue: list[str] = []
        self.downloads: dict[str, dict] = {}
        self._lock = threading.Lock()
        self._summary_cache: dict[str, tuple[float, dict]] = {}
        self._worker: threading.Thread | None = None
        self.picker = browse.Picker()  # 服务端弹的「选择文件夹」对话框（browse.py）

    # ------------------------------------------------------------ 磁盘
    def dir(self, slug: str) -> Path:
        draft = self.drafts / slug
        return draft if draft.is_dir() else self.root / slug

    def where(self, slug: str) -> str:
        return "draft" if (self.drafts / slug).is_dir() else "library"

    def _roots(self) -> list[Path]:
        return [self.drafts, self.root]

    def meta(self, slug: str) -> dict:
        try:
            return read_json(self.dir(slug) / "project.json")
        except (OSError, ValueError):
            return {}

    def find_by_hash(self, digest: str) -> str | None:
        for root in self._roots():
            for d in root.iterdir():
                if not d.is_dir() or d.name.startswith("."):
                    continue
                if (self.meta(d.name) or {}).get("sha256_head") == digest:
                    return d.name
        return None

    def slug_for(self, name: str) -> str:
        return library.free_slug(name, self._roots())

    # ------------------------------------------------------------ 上传
    def upload(self, name: str, rfile, length: int, params: dict) -> dict:
        ext = Path(name).suffix.lower()
        if ext not in VIDEO_EXT:
            raise ValueError(U(f"不支持的格式 {ext or '（无扩展名）'}；收 mp4 / mov / mkv / webm / m4v / avi",
                               f"unsupported format {ext or '(none)'}; use mp4 / mov / mkv / webm / m4v / avi"))
        if length > MAX_UPLOAD:
            raise ValueError(U("文件超过 2 GB", "file is over 2 GB"))
        tmp = self._incoming()
        digest = hashlib.sha256()
        hashed = 0
        got = 0
        try:
            with open(tmp, "wb") as f:
                while got < length:
                    chunk = rfile.read(min(1 << 20, length - got))
                    if not chunk:
                        break
                    f.write(chunk)
                    got += len(chunk)
                    if hashed < HASH_BYTES:
                        digest.update(chunk[: HASH_BYTES - hashed])
                        hashed += len(chunk)
            if got != length:
                raise ValueError(U("上传中断", "upload was cut off"))
            return self._adopt(name, tmp, digest.hexdigest(), params, ext=ext)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise

    def _incoming(self) -> Path:
        incoming = self.drafts / ".incoming"  # 上传/下载的临时文件留在本机，别进同步目录
        incoming.mkdir(exist_ok=True)
        return incoming / f"up-{os.getpid()}-{threading.get_ident()}-{int(_now() * 1000) % 100000}.part"

    def _adopt(self, name: str, tmp: Path, digest: str, params: dict,
               extra: dict | None = None, slug_hint: str | None = None, ext: str | None = None) -> dict:
        """临时文件 → 正式项目。去重、降分辨率、落 `source<ext>`、写 project.json，都在这里。"""
        dup = self.find_by_hash(digest)
        if dup:
            tmp.unlink(missing_ok=True)
            return {"dedupe": True, "slug": dup}

        slug = self.slug_for(slug_hint or Path(name).stem)
        shrunk = _shrink(tmp, workbench_defaults.load()["max_edge"])
        original = tmp if (shrunk != tmp and tmp.stat().st_size <= KEEP_ORIGINAL) else None
        # 上传的临时文件是 `.part`：降分辨率的结果带真后缀，没降就得靠调用方给的扩展名
        if shrunk != tmp:
            suffix = shrunk.suffix.lower()
        else:
            suffix = (ext or Path(name).suffix or tmp.suffix).lower()
        if suffix not in VIDEO_EXT:
            suffix = ".mp4"
        d = self.drafts / slug  # 新项目先落草稿；拆完再入库（ADR-0006）
        for _ in range(8):  # 两次上传抢同一个名字时，后者换个后缀重试，而不是 500
            try:
                d.mkdir(parents=True)
                break
            except FileExistsError:
                slug = library.free_slug(slug, self._roots())
                d = self.drafts / slug
        else:
            raise ValueError("建目录失败：草稿区里同名的太多")
        source = "source" + suffix
        shutil.move(str(shrunk), str(d / source))
        meta = {"slug": slug, "name": name, "source": source,
                "sha256_head": digest, "params": params, "created": _now()}
        if original is not None and original.is_file():
            keep = "source-original" + suffix
            shutil.move(str(original), str(d / keep))
            meta["original"] = keep  # 4K 原片留档，重跑时还能拿回来
        meta.update(extra or {})
        write_json(d / "project.json", meta)
        return {"dedupe": False, "slug": slug}

    # ------------------------------------------------------------ 链接下载
    def start_download(self, url: str) -> dict:
        url = _normalize_url((url or "").strip())
        _check_url(url)
        self._prune_downloads()
        dl_id = hashlib.sha1(f"{url}{_now()}".encode()).hexdigest()[:10]
        self.downloads[dl_id] = {"id": dl_id, "state": "downloading", "percent": None,
                                 "received": 0, "total": 0, "slug": None, "error": "",
                                 "note": "", "url": url, "started": _now()}
        threading.Thread(target=self._download, args=(dl_id, url), daemon=True, name=f"dl-{dl_id}").start()
        return {"id": dl_id}

    def _prune_downloads(self) -> None:
        alive = [d for d in self.downloads.values()
                 if d["state"] == "downloading" or _now() - d.get("started", 0) < 600]
        self.downloads = {d["id"]: d for d in alive}

    def _download(self, dl_id: str, url: str) -> None:
        info = self.downloads[dl_id]
        tmpdir = self.drafts / ".incoming" / dl_id
        tmpdir.mkdir(parents=True, exist_ok=True)
        try:
            extra: dict = {"from_url": url}
            if _looks_direct(url):
                name, path = _fetch_direct(url, tmpdir, info)
            elif browser.want_browser(url):
                name, path, meta = _fetch_with_browser(url, tmpdir, info)
                if meta:
                    extra["source_meta"] = meta
            else:
                try:
                    name, path = _fetch_ytdlp(url, tmpdir, info)
                except ValueError as exc:
                    if not _page_worth_trying(exc):
                        raise
                    LOG.info("yt-dlp 不认 %s，改用浏览器嗅页面", url)
                    name, path, page_meta = _fetch_from_page(url, tmpdir, info)
                    if page_meta:
                        extra["source_meta"] = page_meta
            from .media import MediaError, require_tools, video_info

            require_tools(("ffprobe",))
            try:
                video_info(path)  # 不是视频就在这里断，别把一个瓦片文件登记成项目
            except MediaError as exc:
                raise ValueError(f"下载到的不是能解析的视频：{exc}") from None
            digest = hashlib.sha256()
            with open(path, "rb") as f:
                digest.update(f.read(HASH_BYTES))
            res = self._adopt(name, path, digest.hexdigest(),
                              workbench_defaults.resolved(), extra, ext=path.suffix,
                              slug_hint=f"dy-{meta['aweme_id']}" if extra.get("source_meta", {}).get("aweme_id") else None)
            info.update(state="done", slug=res["slug"], dedupe=res.get("dedupe", False), percent=100, note="")
            if not res["dedupe"]:
                self.enqueue(res["slug"])
        except BaseException as exc:  # noqa: BLE001 - 失败也要落成一条人话状态
            info.update(state="failed", error=_explain(exc))
        finally:
            info["ended"] = _now()
            shutil.rmtree(tmpdir, ignore_errors=True)

    # ------------------------------------------------------------ 队列
    def enqueue(self, slug: str) -> dict:
        with self._lock:
            job = self.jobs.get(slug)
            if job and job.state in ("queued", "running"):
                return {"state": job.state, "already": True}
            if not self.media(slug):
                raise ValueError(U("项目里没有视频文件", "the project has no video file"))
            self.jobs[slug] = Job(slug)
            self.queue.append(slug)
        self._ensure_worker()
        return {"state": "queued"}

    def source(self, slug: str) -> Path | None:
        name = self.meta(slug).get("source")
        if name and (self.dir(slug) / name).is_file():
            return self.dir(slug) / name
        for p in self.dir(slug).glob("source.*"):
            return p
        return None

    def media(self, slug: str) -> Path | None:
        """能播的那条视频：项目里那份副本优先，没有就用 breakdown.json 记着的原路径
        （只认它自己还原出来的、确实存在的文件；命令行直接拆出来的项目没有副本）。"""
        own = self.source(slug)
        if own:
            return own
        remembered = self.summary(slug).get("source_path")
        if remembered and Path(remembered).is_file():
            return Path(remembered)
        return None

    def cancel(self, slug: str) -> dict:
        job = self.jobs.get(slug)
        if not job:
            return {"state": "idle"}
        job.canceled = True
        if job.state == "queued":
            with self._lock:
                if slug in self.queue:
                    self.queue.remove(slug)
            job.state = "canceled"
            job.ended = _now()
            return {"state": "canceled"}
        if job.proc and job.proc.poll() is None:
            job.proc.terminate()  # shortcut: 只杀 CLI 进程，它起的 ffmpeg 子进程可能存活到自然结束
        return {"state": "canceling"}

    def delete(self, slug: str) -> None:
        with self._lock:
            self.jobs.pop(slug, None)
            if slug in self.queue:
                self.queue.remove(slug)
        shutil.rmtree(self.dir(slug), ignore_errors=True)
        self._summary_cache.pop(slug, None)

    def _ensure_worker(self) -> None:
        with self._lock:
            if self._worker and self._worker.is_alive():
                return
            self._worker = threading.Thread(target=self._loop, daemon=True, name="rea-video-worker")
            self._worker.start()

    def _loop(self) -> None:
        while True:
            with self._lock:
                if not self.queue:
                    return
                slug = self.queue.pop(0)
                job = self.jobs[slug]
            if job.canceled:
                job.state, job.ended = "canceled", _now()
                continue
            try:
                self._run(slug, job)
            except Exception as exc:  # noqa: BLE001 - 一个任务崩了不能带走整个服务
                LOG.warning("job %s crashed: %s", slug, exc)
                job.state, job.error, job.ended = "failed", f"{type(exc).__name__}: {exc}", _now()
            finally:
                self._summary_cache.pop(slug, None)

    def _run(self, slug: str, job: Job) -> None:
        d = self.dir(slug)
        meta = self.meta(slug)
        params = meta.get("params") or {}
        src = self.media(slug)
        cmd = [sys.executable, "-m", "rea_video", "decompose", str(src), "-o", str(d)]
        if params.get("vlm"):
            cmd.append("--vlm")
        else:
            cmd.append("--no-vlm")
        if params.get("ocr"):
            cmd += ["--ocr-lang", str(params["ocr"])]
        if params.get("asr"):
            cmd += ["--asr-lang", str(params["asr"])]
        if params.get("stems") is False:
            cmd.append("--no-stems")
        if params.get("packaging") is False:
            cmd.append("--no-packaging")

        job.state, job.started, job.phase = "running", _now(), "启动"
        old = d / "breakdown.json"
        if old.is_file():  # 重跑前留一版，免得最后那 1 秒的非原子写把上一版截断
            shutil.copy2(old, d / "breakdown.prev.json")
        env = dict(os.environ, PYTHONIOENCODING="utf-8")
        env.update(vlmsettings.env_for())  # 设置页选的提供商压过 .env（ADR-0004）
        # 子进程的 cwd 是项目目录，所以把包的位置塞进 PYTHONPATH：服务可能是从仓库目录用
        # `python -m rea_video` 起的（那时包只靠 cwd 可导入），换目录后就找不到了
        pkg_root = str(Path(__file__).resolve().parent.parent)
        env["PYTHONPATH"] = os.pathsep.join([p for p in (pkg_root, env.get("PYTHONPATH", "")) if p])
        proc = subprocess.Popen(cmd, cwd=str(d), stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True, encoding="utf-8",
                                errors="replace", env=env)
        job.proc = proc
        from .procs import GUARD

        GUARD.attach(proc)  # 服务被杀时这个子进程会跟着死（Windows Job），否则它会跑到天亮
        tail: list[str] = []
        reader = threading.Thread(target=lambda: tail.append(proc.stdout.read() or ""), daemon=True)
        reader.start()
        for line in proc.stderr:  # 日志是一行一条，边跑边解析成阶段和进度
            line = line.rstrip()
            if not line:
                continue
            job.log = _LOG_LINE.sub(r"\2", line) if _LOG_LINE.match(line) else line
            self._track(job, job.log)
            LOG.debug("serve: %s", line)
        code = proc.wait()
        reader.join(timeout=5)
        job.proc = None
        job.ended = _now()
        if job.canceled:
            job.state, job.phase = "canceled", "已取消"
            return
        if code == 0 and (d / "breakdown.json").is_file():
            try:
                target = library.promote(d, self.root, extra={"updated_by": _hostname()})
                if target.name != slug:  # 库里刚好有同名项目，入库时改了名
                    with self._lock:
                        self.jobs[target.name] = self.jobs.pop(slug, job)
                    job.slug = target.name
                self._summary_cache.pop(target.name, None)
                job.state, job.phase = "done", "完成"
            except OSError as exc:  # 搬不动（同步盘被占用之类）：留在草稿，别把成品弄丢
                job.state, job.phase = "done", "完成（还在本机草稿，入库失败）"
                job.error = f"入库失败：{exc}"
                LOG.warning("promote %s failed: %s", slug, exc)
        else:
            job.state, job.phase = "failed", "失败"
            job.error = (tail[-1].strip() if tail and tail[-1].strip() else job.log) or f"退出码 {code}"

    def _track(self, job: Job, line: str) -> None:
        m = SHOT_RE.search(line)
        if m:
            job.done = max(job.done, int(m.group(1)))
            job.phase = "逐镜判断"
            return
        m = re.search(r"detected (\d+) shots", line)
        if m:
            job.total, job.phase = int(m.group(1)), "切分镜头"
            return
        for marker, phase in PHASES:
            if marker in line:
                job.phase = phase
                return

    # ------------------------------------------------------------ 读回来
    def summary(self, slug: str) -> dict:
        """卡片和详情页要的那一小撮字段。breakdown.json 有几百 KB，按 mtime 缓存。"""
        bd = self.dir(slug) / "breakdown.json"
        if not bd.is_file():
            return {}
        mtime = bd.stat().st_mtime
        cached = self._summary_cache.get(slug)
        if cached and cached[0] == mtime:
            return cached[1]
        try:
            b = read_json(bd)
        except (OSError, ValueError):
            return {}
        s = b.get("summary") or {}
        src = b.get("source") or {}
        vlm = (b.get("analysis") or {}).get("vlm") or {}
        used = b.get("analysis", {}).get("seconds")
        got = {
            "duration": src.get("duration"), "width": src.get("width"), "height": src.get("height"),
            "shots": s.get("shots"), "verdict": s.get("verdict"), "confidence": s.get("confidence"),
            "took": round(used) if isinstance(used, (int, float)) else None,
            # read_json 已经把路径还原成本机路径（util._local_breakdown），报告过的那条视频才拿得到
            "source_path": src.get("path"),
            "vlm_status": vlm.get("status"), "vlm_asked": vlm.get("asked_shots"), "vlm_total": vlm.get("total_shots"),
        }
        self._summary_cache[slug] = (mtime, got)
        return got

    def projects(self) -> list[dict]:
        rows = []
        for root, kind in ((self.drafts, "draft"), (self.root, "library")):
            for d in sorted(root.iterdir()):
                if not d.is_dir() or d.name.startswith("."):
                    continue
                if kind == "library" and not library.is_complete(d):  # 半截入库，不算条目
                    continue
                if not any((d / n).is_file() for n in ("project.json", "breakdown.json", library.CASE_MARKER)):
                    continue
                rows.append(self.one(d.name))
        rows.sort(key=lambda r: (r["state"] == "running", r.get("_when") or 0), reverse=True)
        for r in rows:
            r.pop("_when", None)
        return rows

    def one(self, slug: str) -> dict:
        if (self.dir(slug) / library.CASE_MARKER).is_file():
            return self._case_row(slug)
        meta = self.meta(slug)
        s = self.summary(slug)
        job = self.jobs.get(slug)
        bd = self.dir(slug) / "breakdown.json"
        if job:
            state = job.state
        elif bd.is_file():
            state = "done"
        else:
            state = "interrupted"

        params = meta.get("params") or {}
        tags = []
        tags.append("VLM" if params.get("vlm") else "无 VLM")
        if params.get("ocr"):
            tags.append(f"字幕:{params['ocr']}")
        if params.get("stems") is not False:
            tags.append("分轨")

        when = (job.ended if job and job.ended else (bd.stat().st_mtime if bd.is_file() else (meta.get("created") or 0)))
        row = {
            "slug": slug,
            "name": meta.get("name") or (s.get("filename") or f"{slug}.mp4"),
            "state": state,
            "duration": _clock(s.get("duration")),
            "res": f"{s['width']}×{s['height']}" if s.get("width") and s.get("height") else "—",
            "shots": s.get("shots"),
            "verdict": s.get("verdict"),
            "confidence": s.get("confidence"),
            "params": tags,
            "when": _stamp(when) if when else "",
            "took": _human(s.get("took")) if s.get("took") else "",
            "warn": _vlm_warn(s),
            "report": f"/p/{slug}/report.html" if bd.is_file() else None,
            "where": self.where(slug),
            "updated_by": meta.get("updated_by") or "",
            "_when": when,
        }
        if job:
            row.update({
                "phase": job.phase, "log": job.log, "elapsed": round(job.elapsed()),
                "done_shots": job.done, "total_shots": job.total, "error": job.error,
                "cancelling": job.canceled and job.state == "running",
            })
        row["video"] = _video_url(slug, self)
        row["thumb"] = next((f"/p/{slug}/{c}" for c in ("shots/shot_001_first.jpg", "storyboard.jpg")
                             if (self.dir(slug) / c).is_file()), None)
        row["opts"] = {"vlm": bool(params.get("vlm")), "ocr": params.get("ocr") or "zh",
                       "asr": params.get("asr") or "auto",
                       "stems": params.get("stems") is not False,
                       "packaging": params.get("packaging") is not False}
        return row

    def _case_row(self, slug: str) -> dict:
        """流程档案条目：没有视频、没有拆解，只有一份能分步读的 index.html。"""
        d = self.dir(slug)
        try:
            meta = read_json(d / library.CASE_MARKER)
        except (OSError, ValueError):
            meta = {}
        meta = meta if isinstance(meta, dict) else {}
        entry = meta.get("entry") or "index.html"
        page = d / entry
        stats = meta.get("stats") or {}
        when = page.stat().st_mtime if page.is_file() else (meta.get("created") or 0)
        thumb = next((f"/p/{slug}/{c}" for c in meta.get("thumb_candidates", ())
                      if (d / c).is_file()), None)
        clock = _clock(stats.get("final_seconds"))
        meta_line = " · ".join(x for x in (
            clock if clock and clock != "—" else "",
            f"{stats['nodes']} 节点" if stats.get("nodes") else "",
            f"{stats['models']} 个模型" if stats.get("models") else "",
        ) if x)
        return {
            "slug": slug, "kind": "case", "name": meta.get("name") or slug,
            "subtitle": meta.get("subtitle") or "",
            "state": "archive", "where": self.where(slug),
            "duration": clock, "res": "—", "shots": None,
            "meta": meta_line, "verdict": meta.get("note") or "",
            "params": [], "when": _stamp(when) if when else "",
            "took": "", "warn": "", "video": None, "thumb": thumb,
            "report": f"/p/{slug}/{entry}" if page.is_file() else None,
            "updated_by": meta.get("updated_by") or "",
            "meta_rows": [r for r in (
                ["作者", meta.get("author") or "—"],
                ["节点", f"{stats['nodes']} 个" if stats.get("nodes") else "—"],
                ["连线", f"{stats['connections']} 条" if stats.get("connections") else "—"],
                ["生成素材", f"{stats['generated_seconds']} 秒" if stats.get("generated_seconds") else "—"],
                ["成片", clock],
                ["占用", _size(stats.get("bytes"))],
                ["入库", _stamp(meta.get("created") or 0)],
                ["来源", meta.get("source_url") or "—"],
            ) if r[1] not in (None, "", "—")],
            "opts": {}, "_when": when,
        }

    # ------------------------------------------------------------ 导出
    def export_zip(self, slug: str) -> Path:
        d = self.dir(slug)
        tmp = Path(tempfile.mkstemp(suffix=".zip", prefix=f"rea-{slug}-")[1])
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
            for p in sorted(d.rglob("*")):
                if p.is_file():
                    z.write(p, p.relative_to(d.parent))
        return tmp


def _video_url(slug: str, wb: "Workbench") -> str | None:
    own = wb.source(slug)
    if own:
        return f"/p/{slug}/{own.name}"
    return f"/m/{slug}" if wb.media(slug) else None


def _check_url(url: str) -> None:
    """只放 http(s)、只要公网地址。这个服务没有登录，别让它变成一台给本机当跳板的抓取器。"""
    u = urllib.parse.urlparse(url)
    if u.scheme not in ("http", "https"):
        raise ValueError("只支持 http / https 链接")
    host = u.hostname or ""
    if not host:
        raise ValueError("链接里没有域名")
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        raise ValueError(f"解析不了域名 {host}") from None
    for got in infos:
        ip = ipaddress.ip_address(got[4][0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            raise ValueError("这个地址指向本机或内网，不下载")


class _SafeRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: N802
        _check_url(newurl)  # 每一跳都查，别让 302 把请求带到 127.0.0.1
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _looks_direct(url: str) -> bool:
    return Path(urllib.parse.urlparse(url).path).suffix.lower() in VIDEO_EXT


def _normalize_url(url: str) -> str:
    """地址栏里复制来的抖音页面链接带 modal_id，作品 id 就在里面；yt-dlp 只认 /video/<id>。"""
    u = urllib.parse.urlparse(url)
    if "douyin.com" in (u.hostname or "").lower():
        q = urllib.parse.parse_qs(u.query)
        if q.get("modal_id"):
            return f"https://www.douyin.com/video/{q['modal_id'][0]}"
    return url


def _ytdlp_cmd() -> list[str]:
    """优先用 PATH 里的 yt-dlp 可执行文件：serve 跑在自己的 venv 里，那里通常没装 yt_dlp 模块。"""
    exe = shutil.which("yt-dlp") or shutil.which("yt-dlp.exe")
    return [exe] if exe else [sys.executable, "-m", "yt_dlp"]


def _cookies_args() -> list[str]:
    home = Path(os.getenv("REA_VIDEO_HOME", str(Path.home() / ".rea-video"))).expanduser()
    f = home / "cookies.txt"
    if f.is_file():
        return ["--cookies", str(f)]
    browser = os.getenv("REA_YTDLP_COOKIES_FROM_BROWSER", "").strip()
    return ["--cookies-from-browser", browser] if browser else []


def _explain_ytdlp(text: str) -> str:
    """把 yt-dlp 的英文原话翻成能照着做的一句话，原话留着。"""
    low = text.lower()
    if "no module named yt_dlp" in low or ("yt_dlp" in low and "not found" in low):
        return "没有 yt-dlp（它在 PATH 里，或者装进 serve 用的那个 Python）"
    if "unsupported url" in low:
        return text + "\n这个链接形态 yt-dlp 不认：换成作品页地址（如 douyin.com/video/<id>）或分享短链"
    if "cookie" in low:
        return text + "\n这个站要 cookie：把导出的 cookies.txt 放到 ~/.rea-video/cookies.txt，或设 REA_YTDLP_COOKIES_FROM_BROWSER=chrome"
    if "login" in low or "sign in" in low:
        return text + "\n这个站要登录：同上，给 yt-dlp 一份 cookie"
    return text


def _clean_name(name: str) -> str:
    return re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "-", name).strip(" .-")[:120]


def _fetch_direct(url: str, tmpdir: Path, info: dict) -> tuple[str, Path]:
    from . import __version__
    from .util import _proxy_map

    ext = Path(urllib.parse.urlparse(url).path).suffix.lower()
    dest = tmpdir / ("video" + ext)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler(_proxy_map()), _SafeRedirect())
    req = urllib.request.Request(url, headers={"User-Agent": f"rea-video/{__version__}"})
    with opener.open(req, timeout=30) as resp:
        total = int(resp.headers.get("Content-Length") or 0)
        info["total"] = total
        with open(dest, "wb") as f:
            while True:
                chunk = resp.read(1 << 20)
                if not chunk:
                    break
                f.write(chunk)
                info["received"] += len(chunk)
                if info["received"] > MAX_UPLOAD:
                    raise ValueError("视频超过 2 GB")
                info["percent"] = round(info["received"] * 100 / total) if total else None
    if not info["received"]:
        raise ValueError("这个链接什么都没下到")
    name = _clean_name(Path(urllib.parse.unquote(urllib.parse.urlparse(url).path)).name)
    return (name or ("video" + ext)), dest


def _fetch_ytdlp(url: str, tmpdir: Path, info: dict) -> tuple[str, Path]:
    """平台页面（B站 / YouTube / 抖音…）走这条。用 PATH 里的 yt-dlp；没有才退回当前解释器的模块。"""
    from .util import _proxy_map

    base = _ytdlp_cmd()
    cmd = base + ["--no-playlist", "--newline", "--no-warnings",
                  "-o", str(tmpdir / "%(title).80B.%(ext)s")] + _cookies_args() + [url]
    proxy = _proxy_map().get("https") or _proxy_map().get("http")
    if proxy:  # yt-dlp 不读 Windows 注册表代理，必须显式传
        cmd[len(base):len(base)] = ["--proxy", proxy]
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, encoding="utf-8", errors="replace",
                                env=dict(os.environ, PYTHONIOENCODING="utf-8"))
    except (FileNotFoundError, ModuleNotFoundError):
        raise ValueError("没装 yt-dlp（PATH 里没有、当前解释器也没有）：这条只能下直链") from None
    tail: list[str] = []
    for line in proc.stdout or []:
        tail.append(line.rstrip())
        m = re.search(r"\[download\]\s+([\d.]+)%", line)
        if m:
            info["percent"] = round(float(m.group(1)))
    code = proc.wait()
    if code != 0:
        raw = " / ".join(t for t in tail[-2:] if t) or f"退出码 {code}"
        raise ValueError(_explain_ytdlp(f"yt-dlp 下载失败：{raw}"))
    got = [p for p in tmpdir.iterdir() if p.is_file() and p.suffix.lower() in VIDEO_EXT]
    if not got:
        raise ValueError("yt-dlp 没产出视频文件（这个链接可能要登录）")
    final = max(got, key=lambda p: p.stat().st_size)
    return (_clean_name(final.stem) or "video"), final


def _shrink(path: Path, max_edge: int, info: dict | None = None) -> Path:
    """长边超过 max_edge 就先转一版 H.264 再拆解。

    4K 拆解只是更慢：喂给 VLM 的帧本来就会缩到约 1568px，像素统计也在缩过的帧上做。
    转不动就原样返回，不让这一步把下载搞失败。
    """
    if not max_edge:
        return path
    from .media import MediaError, require_tools, video_info

    try:
        require_tools(("ffmpeg", "ffprobe"))
        got = video_info(path)
    except (MediaError, FileNotFoundError):
        return path
    if max(got.width or 0, got.height or 0) <= max_edge:
        return path
    out = path.with_name(path.stem + "-shrink.mp4")
    scale = f"scale='if(gt(iw,ih),{max_edge},-2)':'if(gt(iw,ih),-2,{max_edge})'"
    cmd = ["ffmpeg", "-y", "-v", "error", "-i", str(path), "-vf", scale,
           "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
           "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", str(out)]
    if info is not None:
        info["note"] = f"正在降到 {max_edge}p"
    try:
        done = subprocess.run(cmd, capture_output=True, timeout=1800)
    except (OSError, subprocess.SubprocessError):
        return path
    if done.returncode != 0 or not out.is_file() or not out.stat().st_size:
        out.unlink(missing_ok=True)
        return path
    LOG.info("shrunk %s to %dp", path.name, max_edge)
    return out


def _explain_browser(got: dict) -> str:
    err = got.get("error") or ""
    if got.get("hint"):
        return f"{err}｜{got['hint']}"
    if err.startswith("no_playwright"):
        return "没有能跑浏览器的 Python（pip install playwright，或设 REA_BROWSER_PYTHON）"
    return f"浏览器取不到这条视频的播放地址：{err}"[:400]


def _fetch_with_browser(url: str, tmpdir: Path, info: dict) -> tuple[str, Path, dict]:
    """抖音这类 yt-dlp 要 cookie 的站：让无头浏览器开一次页面，拿签名播放地址 + 元数据。

    页面上的 `<video>.currentSrc` 是预告片，真正在 `play_addr` / `bit_rate` 里；所以按候选列表
    逐个下，并且用时长核对——拿到 2.6 秒的预告就换下一个，别把半条片子当素材。
    """
    from . import browser
    from .media import MediaError, video_info

    got = browser.harvest(url)
    cands = [u for u in (got.get("candidates") or []) if u]
    if not got.get("ok") or not cands:
        raise ValueError(_explain_browser(got))
    meta = _compact_meta(got.get("meta") or {})
    expect = (meta.get("duration_ms") or 0) / 1000.0
    last: Exception | None = None
    for cand in cands[:4]:
        dest = tmpdir / "video.mp4"
        info["received"] = 0
        try:
            _fetch_signed(cand, dest, info, referer=browser.referer_for(url))
            if expect > 3:
                try:
                    real = video_info(dest).duration or 0
                except MediaError:
                    real = 0
                if real and real < expect * 0.8:  # 预告片/切片，换下一个候选
                    last = ValueError(f"只拿到 {real:.1f} 秒（正片 {expect:.1f} 秒）")
                    dest.unlink(missing_ok=True)
                    continue
        except (ValueError, OSError) as exc:
            last = exc
            dest.unlink(missing_ok=True)
            continue
        name = _clean_name(browser.meta_name(got.get("meta") or {}) or "douyin")
        return name, dest, meta
    raise ValueError(f"播放地址都不对：{last}")


def _compact_meta(meta: dict) -> dict:
    stats = meta.get("stats") or {}
    keep = {"title": meta.get("title"), "author": meta.get("author"),
            "duration_ms": meta.get("duration_ms"), "aweme_id": meta.get("aweme_id")}
    for key in ("digg_count", "collect_count", "comment_count", "share_count"):
        if stats.get(key) is not None:
            keep[key] = stats[key]
    return {k: v for k, v in keep.items() if v not in (None, "")}


def _fetch_signed(url: str, dest: Path, info: dict, referer: str = "") -> None:
    """签名 CDN 地址：带 UA + Referer 就能取，但不带 Referer 会 403。"""
    from . import __version__
    from .util import _proxy_map

    headers = {"User-Agent": f"Mozilla/5.0 (Windows NT 10.0; Win64; x64) rea-video/{__version__}"}
    if referer:
        headers["Referer"] = referer
    opener = urllib.request.build_opener(urllib.request.ProxyHandler(_proxy_map()), _SafeRedirect())
    req = urllib.request.Request(url, headers=headers)
    with opener.open(req, timeout=30) as resp:
        info["total"] = int(resp.headers.get("Content-Length") or 0)
        with open(dest, "wb") as f:
            while True:
                chunk = resp.read(1 << 20)
                if not chunk:
                    break
                f.write(chunk)
                info["received"] += len(chunk)
                if info["received"] > MAX_UPLOAD:
                    raise ValueError("视频超过 2 GB")
    if not info["received"]:
        raise ValueError("签名地址什么都没下到（可能已过期，重试一次）")


def _page_worth_trying(exc: BaseException) -> bool:
    """yt-dlp 认不了这个链接（或要登录/风控）：值得让浏览器去嗅一下页面自己拉什么流。"""
    why = str(exc).lower()
    return any(k in why for k in ("unsupported url", "cookie", "login", "sign in",
                                  "no module named yt_dlp", "没有 yt-dlp"))


def _best_variant(url: str, max_edge: int) -> str:
    """m3u8 是 master 的话，挑一档不超过清晰度上限里最高的；不是 master 就原样返回。"""
    from . import __version__
    from .util import _proxy_map

    if ".m3u8" not in url.lower():
        return url
    opener = urllib.request.build_opener(urllib.request.ProxyHandler(_proxy_map()), _SafeRedirect())
    try:
        with opener.open(urllib.request.Request(url, headers={"User-Agent": f"rea-video/{__version__}"}),
                         timeout=20) as resp:
            text = resp.read(1 << 20).decode("utf-8", "replace")
    except (OSError, ValueError):
        return url  # 拿不到 playlist 就交给 ffmpeg 自己挑
    lines = text.splitlines()
    return _pick_from_master(lines, url, max_edge)


def _pick_from_master(lines: list[str], base: str, max_edge: int) -> str:
    """从 master playlist 里挑一档：不超过 max_edge 里最高的；挑不出来就把 base 原样返回。"""
    best: tuple[int, int, str] | None = None
    for i, line in enumerate(lines):
        if not line.startswith("#EXT-X-STREAM-INF"):
            continue
        uri = next((l.strip() for l in lines[i + 1:] if l.strip() and not l.startswith("#")), "")
        if not uri:
            continue
        res = re.search(r"RESOLUTION=(\d+)x(\d+)", line)
        band = re.search(r"BANDWIDTH=(\d+)", line)
        width = int(res.group(1)) if res else 0
        if max_edge and width > max_edge:
            continue
        cand = (width, int(band.group(1)) if band else 0, urllib.parse.urljoin(base, uri))
        if best is None or cand[:2] > best[:2]:
            best = cand
    return best[2] if best else base


def _ffmpeg_pull(url: str, dest: Path) -> None:
    """ffmpeg 直接拉 HLS / 直链（-c copy 不转码），走和别处一样的代理设置。"""
    from .util import _proxy_map

    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    proxy = _proxy_map().get("https") or _proxy_map().get("http")
    if proxy:
        env["http_proxy"] = env["https_proxy"] = proxy
    cmd = ["ffmpeg", "-y", "-v", "error", "-i", url, "-c", "copy",
           "-movflags", "+faststart", str(dest)]
    done = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", env=env, timeout=1800)
    if done.returncode != 0 or not dest.is_file() or not dest.stat().st_size:
        raise ValueError(f"ffmpeg 拉流失败：{(done.stderr or '').strip()[-200:]}")


def _fetch_from_page(url: str, tmpdir: Path, info: dict) -> tuple[str, Path, dict]:
    """yt-dlp 不认的页面（HLS 站居多）：用浏览器看它自己请求了哪些 m3u8/mp4，再交给 ffmpeg 拉。"""
    from . import browser

    got = browser.sniff(url)
    cands = [u for u in (got.get("candidates") or []) if u.startswith("http")]
    if not got.get("ok") or not cands:
        raise ValueError(f"这个页面没有能下载的视频地址：{_explain_browser(got)}")
    max_edge = int(workbench_defaults.load()["max_edge"] or 0)
    dest = tmpdir / "video.mp4"
    last: Exception | None = None
    for cand in cands[:4]:
        try:
            target = _best_variant(cand, max_edge)
            info["note"] = f"正在从 {urllib.parse.urlparse(target).netloc} 拉流"
            _ffmpeg_pull(target, dest)
            meta = {"title": got.get("title") or "", "source_page": url}
            return _clean_name(got.get("title") or "video"), dest, {k: v for k, v in meta.items() if v}
        except (ValueError, OSError) as exc:
            last = exc
            dest.unlink(missing_ok=True)
    raise ValueError(f"播放地址都拉不动：{last}")


def _explain(exc: BaseException) -> str:
    if isinstance(exc, ValueError):
        return str(exc)
    if isinstance(exc, (ModuleNotFoundError, FileNotFoundError)):
        return "找不到下载工具（yt-dlp / ffprobe），先装一下"
    return f"{type(exc).__name__}: {exc}"[:300]


def _hostname() -> str:
    """入库时记一笔是谁搬的：多机共享后，看出"这条是另一台机器跑的"就靠它。"""
    import socket

    return socket.gethostname()[:40]


def _vlm_warn(s: dict) -> str:
    status, asked, total = s.get("vlm_status"), s.get("vlm_asked"), s.get("vlm_total")
    if status in ("failed", "not_configured"):
        return "VLM 请求了但没生效，实拍 / AI / 3D 的判断只有确定性证据" if status == "failed" else "VLM 没配置，实拍 / AI / 3D 的判断只有确定性证据"
    if status == "partial" or (isinstance(asked, int) and isinstance(total, int) and 0 < asked < total):
        return f"VLM 只送了 {asked or '?'}/{total or '?'} 个镜头，其余只靠确定性取证"
    return ""


def _clock(seconds) -> str:
    if not isinstance(seconds, (int, float)):
        return "—"
    s = int(round(seconds))
    return f"{s // 60}:{s % 60:02d}"


def _size(n) -> str:
    if not isinstance(n, (int, float)) or n <= 0:
        return "—"
    return f"{n / (1 << 30):.2f} GB" if n >= 1 << 30 else f"{n / (1 << 20):.0f} MB"


def _human(seconds) -> str:
    if not isinstance(seconds, (int, float)):
        return ""
    s = int(round(seconds))
    return f"{s // 60} 分 {s % 60} 秒" if s >= 60 else f"{s} 秒"


def _stamp(ts: float) -> str:
    t = time.localtime(ts)
    today = time.localtime()
    hm = time.strftime("%H:%M", t)
    if (t.tm_year, t.tm_yday) == (today.tm_year, today.tm_yday):
        return f"今天 {hm}"
    return time.strftime("%m-%d %H:%M", t)


# ---------------------------------------------------------------- HTTP
class Handler(BaseHTTPRequestHandler):
    server_version = "rea-video"
    wb: Workbench = None  # set by serve()

    def log_message(self, fmt, *args):  # 只把错误打到日志里，正常请求不吵
        if args and str(args[1] if len(args) > 1 else "").startswith(("4", "5")):
            LOG.debug("http: " + fmt, *args)

    # ---------------------------------------------------------- 工具
    def _json(self, obj, code: int = 200) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _error(self, code: int, msg: str) -> None:
        self._json({"error": msg}, code)

    def _file(self, path: Path) -> None:
        if not path.is_file():
            return self._error(404, "not found")
        size = path.stat().st_size
        ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        if path.suffix == ".m4v":
            ctype = "video/mp4"
        start, end, status = 0, size - 1, 200
        rng = (self.headers.get("Range") or "").strip()
        if rng.startswith("bytes=") and size:
            a, _, b = rng[6:].split(",")[0].partition("-")
            try:
                if a:
                    start, end = int(a), (int(b) if b else size - 1)
                elif b:
                    start, end = max(0, size - int(b)), size - 1
            except ValueError:
                start, end, status = 0, size - 1, 200
            if start >= size:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.end_headers()
                return
            end = min(end, size - 1)
            status = 206
        length = end - start + 1 if size else 0
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.send_header("Cache-Control", "no-cache" if path.suffix in (".html", ".js", ".css") else "max-age=300")
        self.end_headers()
        if status == 416 or not length:
            return
        try:
            with open(path, "rb") as f:
                f.seek(start)
                left = length
                while left > 0:
                    chunk = f.read(min(1 << 16, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):  # 播放器拖进度条就会这样，不是错误
            pass

    def _static(self, root: Path, rest: str) -> None:
        rel = urllib.parse.unquote(rest).lstrip("/")
        target = (root / rel).resolve()
        try:
            target.relative_to(root.resolve())
        except ValueError:
            return self._error(403, "outside the project")
        if target.is_dir():
            target = target / "index.html"
        self._file(target)

    # ---------------------------------------------------------- GET
    def do_GET(self) -> None:  # noqa: N802
        u = urllib.parse.urlparse(self.path)
        path = urllib.parse.unquote(u.path)
        try:
            if path in ("/", "/index.html"):
                return self._file(WEB / "index.html")
            if path == "/api/settings":
                view = vlmsettings.public()
                view["defaults"] = workbench_defaults.load()
                view["library"] = {"root": str(self.wb.root), "drafts": str(self.wb.drafts),
                                   "dialogs": bool(browse.available())}
                return self._json(view)
            if path.startswith("/api/browse/"):
                got = self.wb.picker.status(path.rsplit("/", 1)[-1])
                return self._json(got) if got else self._error(404, "没有这个选择任务")
            if path.startswith("/api/downloads/"):
                dl = self.wb.downloads.get(path.rsplit("/", 1)[-1])
                return self._json(dl) if dl else self._error(404, "没有这个下载任务")
            if path.startswith("/api/projects"):
                return self._api_projects(path)
            if path.startswith("/p/"):
                parts = path.split("/", 3)
                if len(parts) < 4 or not _valid_slug(parts[2]):
                    return self._error(400, "bad project")
                return self._static(self.wb.dir(parts[2]), parts[3])
            if path.startswith("/m/"):
                slug = path[3:]
                if not _valid_slug(slug):
                    return self._error(400, "bad project")
                media = self.wb.media(slug)
                return self._file(media) if media else self._error(404, "no video")
            if path.startswith("/static/"):
                return self._static(WEB, path[len("/static/"):])
            return self._file(WEB / path.lstrip("/"))  # app.js / app.css
        except Exception:  # noqa: BLE001
            LOG.warning("serve GET %s failed\n%s", path, traceback.format_exc())
            return self._error(500, "internal error")

    def _api_projects(self, path: str) -> None:
        parts = [p for p in path.split("/") if p]
        # /api/projects | /api/projects/<slug> | /api/projects/<slug>/export.zip
        if len(parts) == 2:
            return self._json(self.wb.projects())
        slug = parts[2]
        if not _valid_slug(slug) or not self.wb.dir(slug).is_dir():
            return self._error(404, "no such project")
        if len(parts) == 3:
            row = self.wb.one(slug)
            row.pop("_when", None)
            return self._json(row)
        if parts[3] == "export.zip":
            tmp = self.wb.export_zip(slug)
            try:
                return self._file_with_name(tmp, f"{slug}.zip")
            finally:
                tmp.unlink(missing_ok=True)
        return self._error(404, "unknown action")

    def _file_with_name(self, path: Path, name: str) -> None:
        size = path.stat().st_size
        self.send_response(200)
        self.send_header("Content-Type", "application/zip")
        self.send_header("Content-Length", str(size))
        self.send_header("Content-Disposition", f'attachment; filename="{name}"')
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        with open(path, "rb") as f:
            shutil.copyfileobj(f, self.wfile, 1 << 16)

    # ---------------------------------------------------------- POST / DELETE
    def _same_origin(self) -> bool:
        """挡掉同机其它网页发来的跨源写请求（本机无登录，浏览器不带 Origin 的才放行）。"""
        origin = self.headers.get("Origin")
        if not origin:
            return True
        return urllib.parse.urlparse(origin).netloc == (self.headers.get("Host") or "")

    def _body_json(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        if n > (1 << 20):
            raise ValueError("请求体太大")
        raw = self.rfile.read(n) if n else b"{}"
        data = json.loads(raw.decode("utf-8") or "{}")
        if not isinstance(data, dict):
            raise ValueError("需要 JSON 对象")
        return data

    def do_POST(self) -> None:  # noqa: N802
        u = urllib.parse.urlparse(self.path)
        path, q = urllib.parse.unquote(u.path), urllib.parse.parse_qs(u.query)
        if not self._same_origin():
            return self._error(403, "拒绝跨源请求")
        try:
            if path == "/api/browse":
                body = self._body_json()
                title = "选择素材库" if body.get("kind") == "library" else "选择本机草稿目录"
                return self._json(self.wb.picker.start(title, str(body.get("initial") or "")))
            if path == "/api/settings":
                body = self._body_json()
                if isinstance(body.get("defaults"), dict):
                    saved = workbench_defaults.save(body["defaults"])
                    if "library_root" in body["defaults"]:  # 界面上换库：立刻切过去，不用重启
                        pick = str(saved.get("library_root") or "").strip()
                        target = Path(pick).expanduser().resolve() if pick else (Path.cwd() / "out").absolute()
                        target.mkdir(parents=True, exist_ok=True)
                        with self.wb._lock:  # noqa: SLF001
                            self.wb.root = target
                            self.wb._summary_cache.clear()  # noqa: SLF001
                        LOG.info("library switched to %s", target)
                    if "drafts_root" in body["defaults"]:  # 草稿换盘：新草稿落到新目录
                        pick = str(saved.get("drafts_root") or "").strip()
                        target = Path(pick).expanduser().resolve() if pick else library.drafts_root()
                        target.mkdir(parents=True, exist_ok=True)
                        with self.wb._lock:  # noqa: SLF001
                            self.wb.drafts = target
                            self.wb._summary_cache.clear()  # noqa: SLF001
                        LOG.info("drafts switched to %s", target)
                view = vlmsettings.public(vlmsettings.save(body) if "providers" in body else None)
                view["defaults"] = workbench_defaults.load()
                view["library"] = {"root": str(self.wb.root), "drafts": str(self.wb.drafts),
                                   "dialogs": bool(browse.available())}
                return self._json(view)
            if path == "/api/settings/models":
                body = self._body_json()
                base = str(body.get("base_url") or "")
                key = str(body.get("api_key") or "")
                if not key:  # 页面重开后 key 只剩掩码，用已存的那把
                    stored = {p["id"]: p for p in vlmsettings.load()["providers"]}
                    key = (stored.get(str(body.get("id") or "")) or {}).get("api_key", "")
                if not key:
                    return self._error(400, "先填 API key")
                return self._json({"models": vlmsettings.list_models(base, key)})
            if path == "/api/upload-url":
                body = self._body_json()
                return self._json(self.wb.start_download(str(body.get("url") or "")))
            if path == "/api/upload":
                name = (q.get("name") or [""])[0]
                length = int(self.headers.get("Content-Length") or 0)
                if not name or length <= 0:
                    return self._error(400, "name 和请求体都要有")
                d = workbench_defaults.resolved()
                params = {
                    "vlm": (q["vlm"][0] == "1") if "vlm" in q else d["vlm"] == "on",
                    "ocr": (q.get("ocr") or [d["ocr_lang"]])[0],
                    "asr": (q.get("asr") or [d["asr_lang"]])[0],
                    "stems": (q["stems"][0] == "1") if "stems" in q else d["stems"],
                    "packaging": (q["packaging"][0] == "1") if "packaging" in q else d["packaging"],
                }
                res = self.wb.upload(name, self.rfile, length, params)
                if not res["dedupe"]:
                    self.wb.enqueue(res["slug"])
                return self._json(res)

            parts = [p for p in path.split("/") if p]
            if len(parts) == 4 and parts[0] == "api" and parts[1] == "projects":
                slug, action = parts[2], parts[3]
                if not _valid_slug(slug) or not self.wb.dir(slug).is_dir():
                    return self._error(404, "no such project")
                if action == "run":
                    if self.headers.get("Content-Length"):  # 详情页的「重跑」可以顺手改这套参数
                        change = self._body_json().get("params")
                        if isinstance(change, dict):
                            meta = self.wb.meta(slug)
                            meta["params"] = {**(meta.get("params") or {}), **change}
                            write_json(self.wb.dir(slug) / "project.json", meta)
                    return self._json(self.wb.enqueue(slug))
                if action == "cancel":
                    return self._json(self.wb.cancel(slug))
            return self._error(404, "unknown action")
        except ValueError as exc:
            return self._error(400, str(exc))
        except Exception:  # noqa: BLE001
            LOG.warning("serve POST %s failed\n%s", path, traceback.format_exc())
            return self._error(500, "internal error")

    def do_DELETE(self) -> None:  # noqa: N802
        if not self._same_origin():
            return self._error(403, "拒绝跨源请求")
        parts = [p for p in urllib.parse.unquote(urllib.parse.urlparse(self.path).path).split("/") if p]
        if len(parts) == 3 and parts[0] == "api" and parts[1] == "projects":
            slug = parts[2]
            if not _valid_slug(slug):
                return self._error(400, "bad project")
            if not self.wb.dir(slug).is_dir():
                return self._error(404, "no such project")
            self.wb.cancel(slug)
            self.wb.delete(slug)
            return self._json({"deleted": slug})
        self._error(404, "unknown action")


def serve(root: Path, host: str = "127.0.0.1", port: int = 8765, open_browser: bool = False) -> int:
    if not WEB.is_dir():  # 打包漏了静态文件时别起一个只有接口没界面的服务
        raise SystemExit(f"rea-video: missing {WEB}")
    wb = Workbench(root)
    Handler.wb = wb
    try:
        httpd = ThreadingHTTPServer((host, port), Handler)
    except OSError as exc:
        raise SystemExit(U(f"rea-video: 起不来 {host}:{port}（{exc}）；换个端口：rea-video serve --port 8766",
                           f"rea-video: cannot bind {host}:{port} ({exc}); try rea-video serve --port 8766"))
    httpd.daemon_threads = True
    url = f"http://{host}:{port}/"
    print(U(f"工作台已在 {url} 运行。Ctrl-C 停止。", f"Workbench on {url}. Ctrl-C to stop."))
    print(U(f"素材库 {wb.root}（跑完的项目放这里，可以放 OneDrive）", f"library {wb.root} (finished projects; safe on OneDrive)"))
    print(U(f"本机草稿 {wb.drafts}（拆解在这里跑）", f"drafts {wb.drafts} (decompose runs here)"))
    print(U("已中断的项目可以点重跑；队列和正在跑的任务只活在内存里。",
            "Interrupted projects can be rerun; the queue and running jobs live in memory only."))
    if open_browser:
        import webbrowser

        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print(U("\n停止。", "\nstopped."))
    finally:
        for job in list(wb.jobs.values()):  # Ctrl-C 不留孤儿进程（它们会继续吃满 CPU）
            if job.proc and job.proc.poll() is None:
                job.proc.terminate()
        httpd.server_close()
    return 0
