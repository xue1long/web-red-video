"""给拆解子进程上保险：服务被杀掉时，它们跟着结束。

Windows 上 `Stop-Process` 掉 serve 不会带走它启动的 decompose——那些进程会继续跑满 CPU 到天亮
（实测留过两个）。这里把每个子进程放进一个开了 `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE` 的 Job：
服务进程一死，Job 句柄关闭，Job 里的进程由内核直接终止，不依赖我们的清理代码跑起来。

没有 Job 可用（权限/旧系统）时安静地降级：`attach()` 返回 False，行为回到从前。
"""
from __future__ import annotations

import ctypes
import os
import sys

_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
_JobObjectExtendedLimitInformation = 9


class _Guard:
    def __init__(self) -> None:
        self.handle = None
        self.ok = False
        if os.name != "nt":
            return
        try:
            self._setup()
        except Exception:  # noqa: BLE001 - 保险丝而已，装不上不能影响启动
            self.handle = None
            self.ok = False

    def _setup(self) -> None:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

        class _IO_COUNTERS(ctypes.Structure):
            _fields_ = [(name, ctypes.c_ulonglong) for name in
                        ("ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                         "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

        class _BASIC(ctypes.Structure):
            _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64),
                        ("PerJobUserTimeLimit", ctypes.c_int64),
                        ("LimitFlags", ctypes.c_uint32),
                        ("MinimumWorkingSetSize", ctypes.c_size_t),
                        ("MaximumWorkingSetSize", ctypes.c_size_t),
                        ("ActiveProcessLimit", ctypes.c_uint32),
                        ("Affinity", ctypes.c_size_t),
                        ("PriorityClass", ctypes.c_uint32),
                        ("SchedulingClass", ctypes.c_uint32)]

        class _EXTENDED(ctypes.Structure):
            _fields_ = [("BasicLimitInformation", _BASIC), ("IoInfo", _IO_COUNTERS),
                        ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                        ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]

        kernel32.CreateJobObjectW.restype = ctypes.c_void_p
        handle = kernel32.CreateJobObjectW(None, None)
        if not handle:
            return
        info = _EXTENDED()
        info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not kernel32.SetInformationJobObject(ctypes.c_void_p(handle), _JobObjectExtendedLimitInformation,
                                                ctypes.byref(info), ctypes.sizeof(info)):
            return
        self.handle, self.ok, self._kernel32 = handle, True, kernel32

    def attach(self, proc) -> bool:
        if not self.ok or proc is None:
            return False
        try:
            return bool(self._kernel32.AssignProcessToJobObject(
                ctypes.c_void_p(self.handle), ctypes.c_void_p(int(proc._handle))))  # noqa: SLF001
        except Exception:  # noqa: BLE001
            return False


GUARD = _Guard()
