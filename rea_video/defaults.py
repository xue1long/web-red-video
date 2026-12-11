"""工作台的「拆解默认」：上传后直接入队用的那套参数（见 docs/adr/0005）。

命令行的默认仍看 `prefs`，这里只管工作台起的拆解，两边互不覆盖。
"""
from __future__ import annotations

import json
import os
from pathlib import Path

from .util import ASR_LANGS, OCR_LANGS

DEFAULTS = {"vlm": "auto", "ocr_lang": "zh", "asr_lang": "auto", "stems": True, "packaging": True,
            "max_edge": 1920,  # 上传/下载的视频长边超过它就先降一版再拆解；0 = 不降
            "library_root": "",  # 素材库位置（OneDrive 里的目录）；空 = ./out
            "drafts_root": ""}  # 本机草稿位置；空 = $REA_VIDEO_HOME/drafts


def path() -> Path:
    return Path(os.getenv("REA_VIDEO_HOME", str(Path.home() / ".rea-video"))).expanduser() / "workbench.json"


def load() -> dict:
    try:
        data = json.loads(path().read_text(encoding="utf-8")).get("defaults") or {}
    except (OSError, ValueError):
        data = {}
    return {**DEFAULTS, **{k: v for k, v in data.items() if k in DEFAULTS}}


def save(defaults: dict) -> dict:
    """只改传进来的键，没传的保留原值——否则从界面上只存「拆解默认」会把库位置清空。"""
    clean = _validate({**load(), **(defaults or {})})
    f = path()
    f.parent.mkdir(parents=True, exist_ok=True)
    tmp = f.with_suffix(".json.part")
    tmp.write_text(json.dumps({"defaults": clean}, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    tmp.replace(f)
    return clean


def resolved() -> dict:
    """给上传入口用的最终参数：vlm=auto 时，「配了提供商就开，没配就不开」。"""
    from . import vlmsettings

    d = load()
    vlm = d["vlm"]
    if vlm == "auto":
        vlm = "on" if vlmsettings.env_for() else "off"
    return {**d, "vlm": vlm}


def _validate(d: dict) -> dict:
    if not isinstance(d, dict):
        raise ValueError("defaults 必须是对象")
    out = dict(DEFAULTS)
    for key in ("vlm", "stems", "packaging"):
        if key in d:
            if key == "vlm":
                if d[key] not in ("auto", "on", "off"):
                    raise ValueError("vlm 只能是 auto / on / off")
                out[key] = d[key]
            else:
                if not isinstance(d[key], bool):
                    raise ValueError(f"{key} 只能是 true / false")
                out[key] = d[key]
    if "ocr_lang" in d:
        if d["ocr_lang"] not in OCR_LANGS:
            raise ValueError(f"ocr_lang 只能是 {' / '.join(OCR_LANGS)}")
        out["ocr_lang"] = d["ocr_lang"]
    if "asr_lang" in d:
        if d["asr_lang"] not in ASR_LANGS:
            raise ValueError(f"asr_lang 只能是 {' / '.join(ASR_LANGS)}")
        out["asr_lang"] = d["asr_lang"]
    if "max_edge" in d:
        try:
            edge = int(d["max_edge"])
        except (TypeError, ValueError):
            raise ValueError("max_edge 要是整数（0 表示不降分辨率）") from None
        if edge and (edge < 360 or edge > 4320):
            raise ValueError("max_edge 要么是 0，要么在 360–4320 之间")
        out["max_edge"] = edge
    if "library_root" in d:
        path = str(d["library_root"] or "").strip()
        if path and len(path) > 400:
            raise ValueError("library_root 太长了")
        out["library_root"] = path
    if "drafts_root" in d:
        path = str(d["drafts_root"] or "").strip()
        if path and len(path) > 400:
            raise ValueError("drafts_root 太长了")
        out["drafts_root"] = path
    return out
