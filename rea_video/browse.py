"""在服务端弹一个系统「选择文件夹」对话框，把绝对路径回给网页。

网页的 `<input type="file" webkitdirectory>` 只给相对路径、也不给真实磁盘路径，所以"选服务器上
哪个目录"这件事只能由服务端在自己的桌面会话里做。Windows 上借 PowerShell + WinForms
（`-Sta`，WinForms 的对话框必须是单线程公寓）。

对话框是异步的：`start()` 立刻返回 id，网页轮询 `status()`。用户不点就一直 waiting（有超时兜底），
点取消返回 canceled；两样都不改变任何设置——网页只在 picked 时把路径填进输入框。
"""
from __future__ import annotations

import os
import re
import secrets
import shutil
import subprocess
import threading
import time

TIMEOUT = float(os.getenv("REA_FOLDER_DIALOG_TIMEOUT", "180"))
_KEEP_SECONDS = 300


def available() -> str:
    """找一个能开 WinForms 对话框的 PowerShell；找不到就返回空串（网页会提示手填）。"""
    if os.name != "nt":
        return ""
    for name in ("pwsh", "powershell"):
        found = shutil.which(name)
        if found:
            return found
    return ""


def _command(exe: str, title: str, initial: str) -> list[str]:
    def q(text: str) -> str:  # PowerShell 单引号字符串：引号本身写成两个
        return "'" + str(text).replace("'", "''") + "'"

    script = (
        "Add-Type -AssemblyName System.Windows.Forms | Out-Null; "
        "$d = New-Object System.Windows.Forms.FolderBrowserDialog; "
        f"$d.Description = {q(title)}; "
        f"$d.SelectedPath = {q(initial)}; "
        "$d.ShowNewFolderButton = $true; "
        "if ($d.ShowDialog() -eq [System.Windows.Forms.DialogResult]::OK) "
        "{ Write-Output $d.SelectedPath; exit 0 } else { exit 1 }"
    )
    return [exe, "-NoLogo", "-NoProfile", "-Sta", "-Command", script]


class Picker:
    """一次选择 = 一个进程。只活在内存里，服务重启即失效。"""

    def __init__(self) -> None:
        self._items: dict[str, dict] = {}
        self._lock = threading.Lock()

    def start(self, title: str, initial: str = "") -> dict:
        exe = available()
        if not exe:
            return {"error": "这台机器上没有可用的 PowerShell，手填路径吧"}
        pid = secrets.token_hex(4)
        item = {"id": pid, "state": "waiting", "path": "", "error": "", "started": time.time()}
        with self._lock:
            self._prune()
            self._items[pid] = item
        try:
            proc = subprocess.Popen(_command(exe, title, initial), stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace")
        except OSError as exc:
            item.update(state="error", error=str(exc))
            return {"id": pid, **item}
        threading.Thread(target=self._watch, args=(pid, item, proc), daemon=True).start()
        return {"id": pid}

    def status(self, pid: str) -> dict | None:
        with self._lock:
            item = self._items.get(pid)
            return dict(item) if item else None

    def cancel(self, pid: str) -> None:
        item = self._items.get(pid)
        if item:
            item["state"] = "canceled"

    def _watch(self, pid: str, item: dict, proc: subprocess.Popen) -> None:
        try:
            out, _ = proc.communicate(timeout=TIMEOUT)
        except subprocess.TimeoutExpired:
            proc.kill()
            out, _ = "", ""
            item.update(state="canceled", error="对话框超时自己关掉了")
        if item["state"] != "waiting":  # 被 cancel() 了，不用再改
            return
        path = (out or "").strip().splitlines()[-1].strip() if (out or "").strip() else ""
        if proc.returncode == 0 and path and os.path.isdir(path):
            item.update(state="picked", path=path)
        else:
            item.update(state="canceled")

    def _prune(self) -> None:
        old = [k for k, v in self._items.items() if time.time() - v["started"] > _KEEP_SECONDS]
        for k in old:
            self._items.pop(k, None)


def looks_like_path(text: str) -> bool:
    return bool(re.match(r"^([A-Za-z]:[\\/]|\\\\)", str(text or "")))
