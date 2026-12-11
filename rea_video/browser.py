"""用一次无头浏览器取抖音的视频地址和元数据。

yt-dlp 对抖音一律要 "fresh cookies"，而一个不登录的无头 Chrome 打开作品页就能播——
播放地址在 `<video>.currentSrc` 里，元数据在 `aweme/detail` 响应里。这个模块只负责这两件事，
下载仍由调用方做（签名地址用 UA + Referer 直接请求就是 206）。

Playwright 不在 serve 的解释器里时，就去别的 Python 里找一个（`REA_BROWSER_PYTHON` 可指定）。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

CHROME_HINTS = [
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"),
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
]

_SNIFF_SCRIPT = r"""
import json, sys, time
url = sys.argv[1]
out = {"ok": False, "candidates": [], "title": ""}
try:
    from playwright.sync_api import sync_playwright
except Exception as exc:
    print(json.dumps({"ok": False, "error": "no_playwright: %s" % exc}))
    raise SystemExit(0)

chrome = None
for cand in CHROME_HINTS_LITERAL:
    import os
    if cand and os.path.isfile(cand):
        chrome = cand
        break

hits = []
EXT = (".m3u8", ".mp4", ".webm", ".mkv", ".mov")

def keep(u):
    path = u.split("?")[0].lower()
    return path.endswith(EXT) and u not in hits

with sync_playwright() as p:
    kw = {"headless": True}
    if chrome:
        kw["executable_path"] = chrome
    b = p.chromium.launch(**kw)
    ctx = b.new_context(locale="zh-CN")
    pg = ctx.new_page()

    def on_response(r):
        try:
            ct = (r.headers or {}).get("content-type", "")
        except Exception:
            ct = ""
        if ct.startswith("video/") and "mp2t" not in ct:
            if r.url not in hits:
                hits.append(r.url)
        elif keep(r.url):
            hits.append(r.url)

    pg.on("response", on_response)
    pg.goto(url, wait_until="domcontentloaded", timeout=45000)
    deadline = time.time() + 12
    while time.time() < deadline and not hits:
        time.sleep(0.5)
    time.sleep(1.5)
    try:
        title = pg.eval_on_selector('meta[property="og:title"]', "e => e.content") or ""
    except Exception:
        title = ""
    if not title:
        try:
            title = pg.eval_on_selector("h1", "e => e.innerText") or ""
        except Exception:
            title = ""
    if not title:
        title = pg.title()
    try:
        src = pg.eval_on_selector("video", "v => v.currentSrc || v.src || ''")
        if src.startswith("http") and src not in hits:
            hits.append(src)
    except Exception:
        pass
    b.close()

out.update(ok=bool(hits), candidates=hits[:12], title=(title or "").strip()[:120])
print(json.dumps(out, ensure_ascii=False))
"""

_SCRIPT = r"""
import json, sys, time
url = sys.argv[1]
out = {"ok": False}
try:
    from playwright.sync_api import sync_playwright
except Exception as exc:
    print(json.dumps({"ok": False, "error": "no_playwright: %s" % exc}))
    raise SystemExit(0)

chrome = None
for cand in CHROME_HINTS_LITERAL:
    import os
    if cand and os.path.isfile(cand):
        chrome = cand
        break

def grab(obj):
    d = obj.get("aweme_detail") or {}
    if not d:
        return
    v = d.get("video") or {}
    out["meta"] = {
        "title": d.get("desc"),
        "author": (d.get("author") or {}).get("nickname"),
        "duration_ms": d.get("duration"),
        "stats": d.get("statistics") or {},
        "aweme_id": str(d.get("aweme_id") or ""),
    }
    cands = []
    # 码率高的优先：bit_rate 里 gear 名称带 1080 的那档通常就是正片，播放占位地址不含在内
    for br in sorted((v.get("bit_rate") or []), key=lambda x: -(x.get("bit_rate") or 0)):
        cands += [u for u in ((br.get("play_addr") or {}).get("url_list") or []) if u.startswith("http")]
    for key in ("play_addr", "download_addr"):
        cands += [u for u in ((v.get(key) or {}).get("url_list") or []) if u.startswith("http")]
    seen = []
    for u in cands:
        if u not in seen:
            seen.append(u)
    out["candidates"] = seen

with sync_playwright() as p:
    kw = {"headless": True}
    if chrome:
        kw["executable_path"] = chrome
    b = p.chromium.launch(**kw)
    ctx = b.new_context(locale="zh-CN")
    pg = ctx.new_page()

    def on_response(r):
        if "aweme/detail" in r.url and r.status == 200:
            try:
                grab(r.json())
            except Exception:
                pass

    pg.on("response", on_response)
    pg.goto(url, wait_until="domcontentloaded", timeout=45000)
    for _ in range(16):                      # 详情 JSON 和播放地址都是异步到的，最多等 8 秒
        time.sleep(0.5)
        if out.get("candidates"):
            break
    # currentSrc 是页面上的预告/占位片，只当兜底，永远排在真正的 play_addr 之后
    try:
        cur = pg.eval_on_selector("video", "v => v.currentSrc || v.src || ''")
    except Exception:
        cur = ""
    cands = list(out.get("candidates") or [])
    if cur.startswith("http") and cur not in cands:
        cands.append(cur)
    out.update(ok=bool(cands), video_url=(cands[0] if cands else ""), candidates=cands)
    b.close()

print(json.dumps(out, ensure_ascii=False))
"""


def _has_playwright(python: str) -> bool:
    try:
        got = subprocess.run([python, "-c", "import playwright"], capture_output=True, timeout=25)
        return got.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def interpreter() -> str | None:
    """找一个装了 playwright 的 Python。serve 自己的 venv 里通常没有。"""
    forced = os.getenv("REA_BROWSER_PYTHON", "").strip()
    if forced:
        return forced if _has_playwright(forced) else None
    seen: list[str] = []
    for cand in (sys.executable, shutil.which("python"), shutil.which("python3"), shutil.which("py")):
        if cand and cand not in seen:
            seen.append(cand)
            if _has_playwright(cand):
                return cand
    return None


def harvest(url: str, timeout: float = 90.0) -> dict:
    """打开作品页，返回 {ok, video_url, meta}，或者 {ok: False, error}。"""
    return _run(_SCRIPT, url, timeout, "浏览器 90 秒没打开这个页面")


def sniff(url: str, timeout: float = 90.0) -> dict:
    """通用嗅探：打开任意页面，收集它真正去拉的 m3u8 / mp4 地址（HLS 站点都靠这个）。

    返回 {ok, candidates: [...], title}；拿不到就 ok=False，调用方报"这个页面没有能下的视频"。
    """
    return _run(_SNIFF_SCRIPT, url, timeout, "浏览器 90 秒没打开这个页面")


def _run(script: str, url: str, timeout: float, timeout_msg: str) -> dict:
    py = interpreter()
    if not py:
        return {"ok": False, "error": "no_playwright",
                "hint": "装个 playwright（pip install playwright），或用 REA_BROWSER_PYTHON 指向装了的解释器"}
    try:
        got = subprocess.run([py, "-c", script.replace("CHROME_HINTS_LITERAL", repr(CHROME_HINTS)), url],
                             capture_output=True, text=True, encoding="utf-8", errors="replace",
                             timeout=timeout, env=dict(os.environ, PYTHONIOENCODING="utf-8"))
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": timeout_msg}
    for line in reversed((got.stdout or "").strip().splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                return json.loads(line)
            except ValueError:
                continue
    return {"ok": False, "error": (got.stderr or got.stdout or "浏览器没输出").strip()[-300:]}


def referer_for(url: str) -> str:
    host = (url or "").split("/")[2] if "//" in url else ""
    return "https://www.douyin.com/" if "douyin" in host else ""


def want_browser(url: str) -> bool:
    """抖音（以及将来别的、yt-dlp 要登录的站）先走浏览器。"""
    return "douyin.com" in (url or "").lower()


def meta_name(meta: dict) -> str:
    title = (meta.get("title") or "").splitlines()[0] if meta.get("title") else ""
    return title.strip()[:80] or (meta.get("aweme_id") or "")
