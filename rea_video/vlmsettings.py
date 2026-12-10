"""VLM 提供商设置：文件在 `$REA_VIDEO_HOME/vlm.json`（默认 `~/.rea-video/vlm.json`）。

只存三样东西：每个提供商一份 key 和选定模型、以及哪一个是「当前使用」。注入方式是
`env_for()` → `REA_VLM_*` → 子进程环境，因为 `VLMConfig.from_env()` 无条件优先这一组
（见 docs/adr/0004）。这个文件里没有明文之外的保护：Windows 没有 chmod，权限随用户目录。
"""
from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from pathlib import Path

PRESETS = [
    {"id": "minimax", "name": "MiniMax", "base_url": "https://api.minimax.io/v1"},
    # M Plan 是订阅套餐，用的是「订阅 Key」，和按量计费的 API Key 不通用；
    # 端点按官方「其他工具」文档给 OpenAI 兼容协议用的那个（国际版控制台若给的是别的域名，直接改这一栏）。
    {"id": "minimax-mplan", "name": "MiniMax M Plan（订阅 Key）", "base_url": "https://api.minimax.cn/v1"},
    {"id": "openai", "name": "OpenAI", "base_url": "https://api.openai.com/v1"},
    {"id": "deepseek", "name": "DeepSeek", "base_url": "https://api.deepseek.com/v1"},
    {"id": "dashscope", "name": "通义千问（DashScope 兼容模式）", "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1"},
    {"id": "ark", "name": "豆包（火山方舟）", "base_url": "https://ark.cn-beijing.volces.com/api/v3"},
    {"id": "gemini", "name": "Gemini（OpenAI 兼容端点）", "base_url": "https://generativelanguage.googleapis.com/v1beta/openai"},
    {"id": "custom", "name": "自定义", "base_url": ""},
]
ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,31}$")


def path() -> Path:
    return Path(os.getenv("REA_VIDEO_HOME", str(Path.home() / ".rea-video"))).expanduser() / "vlm.json"


def load() -> dict:
    try:
        data = json.loads(path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"providers": [], "active": None}
    if not isinstance(data, dict) or not isinstance(data.get("providers"), list):
        return {"providers": [], "active": None}
    return {"providers": [p for p in data["providers"] if isinstance(p, dict)], "active": data.get("active")}


def save(data: dict) -> dict:
    clean = _validate(data)
    f = path()
    f.parent.mkdir(parents=True, exist_ok=True)
    tmp = f.with_suffix(".json.part")
    tmp.write_text(json.dumps(clean, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)  # POSIX 上有用，Windows 忽略
    except OSError:
        pass
    tmp.replace(f)
    return clean


def public(data: dict | None = None) -> dict:
    """给前端看的：永远不含 key 原文，只给后四位和有没有配。"""
    data = data if data is not None else load()
    rows = []
    for p in data["providers"]:
        key = p.get("api_key") or ""
        rows.append({
            "id": p.get("id"), "name": p.get("name") or p.get("id"),
            "base_url": p.get("base_url", ""), "model": p.get("model") or "",
            "has_key": bool(key), "key_hint": (f"…{key[-4:]}" if len(key) > 8 else ("已填写" if key else "")),
            "models": p.get("models") or [],
        })
    return {"providers": rows, "active": data.get("active"), "presets": PRESETS,
            "file": str(path()), "effective": effective()}


def effective() -> dict:
    """当前生效的来源：界面存的（vlm.json）压过 .env 与环境变量（ADR-0004）。"""
    p = _active(load())
    if p and p.get("api_key") and p.get("model") and p.get("base_url"):
        return {"source": "vlm.json", "provider": p.get("name") or p.get("id"),
                "model": p.get("model"), "base_url": p.get("base_url")}
    if os.getenv("REA_VLM_MODEL") and os.getenv("REA_VLM_BASE_URL"):
        return {"source": ".env / 环境变量 (REA_VLM_*)", "provider": _host(os.getenv("REA_VLM_BASE_URL", "")),
                "model": os.getenv("REA_VLM_MODEL", ""), "base_url": os.getenv("REA_VLM_BASE_URL", "")}
    if os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY"):
        return {"source": ".env / 环境变量 (GEMINI_API_KEY)",
                "provider": "Gemini", "model": os.getenv("REA_GEMINI_MODEL", ""), "base_url": ""}
    return {"source": None}


def env_for(data: dict | None = None) -> dict:
    """当前使用的提供商 → 子进程的 REA_VLM_*。没有可用配置时返回空 dict，不覆盖任何东西。"""
    p = _active(data if data is not None else load())
    if not p or not p.get("api_key") or not p.get("model") or not p.get("base_url"):
        return {}
    return {"REA_VLM_BASE_URL": p["base_url"].rstrip("/"), "REA_VLM_API_KEY": p["api_key"],
            "REA_VLM_MODEL": p["model"]}


def list_models(base_url: str, api_key: str, timeout: float = 20.0) -> list[str]:
    """GET {base_url}/models。只认 OpenAI 兼容的形状：{"data":[{"id":...}]} 或者一个裸数组。
    和 vlm.py 的请求一样走 urllib 的默认代理设置，所以系统代理挂了会一起失败。"""
    from . import __version__

    base = (base_url or "").rstrip("/")
    if not base:
        raise ValueError("base_url 不能为空")
    req = urllib.request.Request(base + "/models", headers={
        "Authorization": f"Bearer {api_key}", "Accept": "application/json",
        "User-Agent": f"rea-video/{__version__}",  # 有些网关会 403 掉 Python-urllib
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        body = exc.read()[:200].decode("utf-8", "replace")
        raise ValueError(f"{exc.code} {exc.reason}：{body}".strip()) from None
    except urllib.error.URLError as exc:
        raise ValueError(f"连不上 {base}：{exc.reason}") from None
    except ValueError:
        raise ValueError("返回的不是 JSON") from None
    items = data.get("data") if isinstance(data, dict) else data
    ids = [str(i["id"]) for i in (items or []) if isinstance(i, dict) and i.get("id")]
    if not ids:
        raise ValueError("这个端点没返回任何模型（形状不是 OpenAI 的 /models）")
    return sorted(set(ids))


def _active(data: dict) -> dict | None:
    active = data.get("active")
    return next((p for p in data.get("providers", []) if p.get("id") == active), None)


def _host(url: str) -> str:
    return re.sub(r"^https?://", "", url or "").split("/")[0] or "?"


def _validate(data: dict) -> dict:
    if not isinstance(data, dict) or not isinstance(data.get("providers"), list):
        raise ValueError("providers 必须是数组")
    old = {p.get("id"): p.get("api_key") for p in load()["providers"]}
    rows = []
    for p in data["providers"]:
        pid = str(p.get("id") or "").strip().lower()
        if not ID_RE.match(pid):
            raise ValueError("提供商标识只能用字母、数字和 . _ -")
        base = str(p.get("base_url") or "").strip().rstrip("/")
        if base and not re.match(r"^https?://", base):
            raise ValueError(f"{pid} 的 base_url 要以 http:// 或 https:// 开头")
        key = p.get("api_key")
        if key is None or key == "":  # 前端没改这一栏 → 保留已存的那把
            key = old.get(pid, "")
        rows.append({"id": pid, "name": str(p.get("name") or pid).strip()[:64], "base_url": base,
                     "api_key": str(key), "model": str(p.get("model") or "").strip(),
                     "models": [str(m) for m in (p.get("models") or [])][:500]})
    active = data.get("active") or None
    if active and active not in {r["id"] for r in rows}:
        active = None
    whole = next((r for r in rows if r["id"] == active), None)
    if whole and not (whole["api_key"] and whole["model"] and whole["base_url"]):
        active = None  # 缺 key / 模型 / 地址的提供商不能是「当前使用」
    return {"providers": rows, "active": active}
