# -*- coding: utf-8 -*-
"""Process-tree tracking, Job Object binding, and PID record helpers."""
from __future__ import annotations

import contextlib
import json
import logging
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Optional

from infra_io import atomic_json

logger = logging.getLogger("ProcessLifecycle")

CORE_PID_REL = Path("data/core_runtime.json")
OWNED_NAPCAT_REL = Path("data/owned_napcat.json")


def _get_psutil():
    try:
        import psutil
        return psutil
    except ImportError:
        return None


def process_create_time(pid: int) -> Optional[float]:
    psutil = _get_psutil()
    if psutil is None or not isinstance(pid, int) or pid <= 0:
        return None
    try:
        return float(psutil.Process(pid).create_time())
    except psutil.Error:
        return None


def _matches_process(proc, expected_create_time: Optional[float]) -> bool:
    if expected_create_time is None:
        return False
    try:
        return abs(float(proc.create_time()) - float(expected_create_time)) <= 1.0
    except Exception:
        return False


def write_pid_record(path: Path, *, pid: int, home: Path, extra: Optional[dict] = None) -> dict:
    ct = process_create_time(pid)
    record = {
        "pid": int(pid),
        "create_time": ct,
        "home": str(Path(home).resolve()),
        "started_at": time.time(),
    }
    if extra:
        record.update(extra)
    atomic_json(Path(path), record)
    return record


def read_live_pid_record(path: Path, *, home: Optional[Path] = None) -> Optional[dict]:
    record_path = Path(path)
    if not record_path.is_file():
        return None
    try:
        data = json.loads(record_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    pid = data.get("pid")
    create_time = data.get("create_time")
    if not isinstance(pid, int) or pid <= 0 or create_time is None:
        return None
    if home is not None:
        recorded_home = str(data.get("home") or "")
        if not recorded_home or Path(recorded_home).resolve() != Path(home).resolve():
            return None
    psutil = _get_psutil()
    if psutil is None:
        return None
    try:
        proc = psutil.Process(pid)
        if not proc.is_running() or proc.status() == psutil.STATUS_ZOMBIE:
            return None
        if not _matches_process(proc, create_time):
            return None
    except psutil.Error:
        return None
    return data


def remove_pid_record(path: Path, *, expected_pid: Optional[int] = None) -> None:
    record_path = Path(path)
    try:
        if expected_pid is not None and record_path.is_file():
            data = json.loads(record_path.read_text(encoding="utf-8"))
            if data.get("pid") != expected_pid:
                return
        record_path.unlink(missing_ok=True)
    except (OSError, ValueError):
        logger.debug("Failed to remove pid record %s", record_path, exc_info=True)


def write_core_pid(home: Path, mode: str = "") -> dict:
    return write_pid_record(Path(home).resolve() / CORE_PID_REL, pid=os.getpid(), home=home, extra={"mode": mode})


def read_core_pid(home: Path) -> Optional[dict]:
    return read_live_pid_record(Path(home).resolve() / CORE_PID_REL, home=home)


def remove_core_pid(home: Path, *, expected_pid: Optional[int] = None) -> None:
    remove_pid_record(Path(home).resolve() / CORE_PID_REL, expected_pid=expected_pid)


def write_owned_napcat(home: Path, pid: int, executable: str = "") -> dict:
    return write_pid_record(
        Path(home).resolve() / OWNED_NAPCAT_REL,
        pid=pid,
        home=home,
        extra={"executable": executable},
    )


def read_owned_napcat(home: Path) -> Optional[dict]:
    return read_live_pid_record(Path(home).resolve() / OWNED_NAPCAT_REL, home=home)


def terminate_pid_tree(pid: int, *, expected_create_time: Optional[float], timeout: float = 5.0) -> bool:
    """Terminate a verified OS PID and all its descendant processes."""
    psutil = _get_psutil()
    if psutil is None or not isinstance(pid, int) or pid <= 0 or pid == os.getpid():
        return False
    if expected_create_time is None:
        return False
    try:
        root = psutil.Process(pid)
        if not _matches_process(root, expected_create_time):
            return False
        targets = [*reversed(root.children(recursive=True)), root]
    except psutil.NoSuchProcess:
        return True
    except psutil.Error as exc:
        logger.warning("Failed to inspect process tree for pid=%s: %s", pid, exc)
        return False

    for target in targets:
        with contextlib.suppress(psutil.NoSuchProcess, psutil.AccessDenied):
            target.terminate()
    _, alive = psutil.wait_procs(targets, timeout=max(0.5, float(timeout)))
    for target in alive:
        with contextlib.suppress(psutil.NoSuchProcess, psutil.AccessDenied):
            target.kill()
    if alive:
        _, alive = psutil.wait_procs(alive, timeout=3.0)
    if alive and sys.platform == "win32":
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                check=False,
            )
        _, alive = psutil.wait_procs(alive, timeout=2.0)
    return not alive


def terminate_process_tree(process, *, expected_create_time: Optional[float] = None, timeout: float = 5.0) -> bool:
    """Terminate a subprocess.Popen handle (or mock) and any verified descendants."""
    if process is None:
        return True
    if hasattr(process, "poll") and process.poll() is not None:
        return True
    pid = getattr(process, "pid", None)
    ct = expected_create_time
    tree_stopped = False
    if isinstance(pid, int) and ct is not None:
        tree_stopped = terminate_pid_tree(pid, expected_create_time=ct, timeout=timeout)
    if hasattr(process, "poll") and process.poll() is None:
        with contextlib.suppress(OSError):
            if hasattr(process, "kill"):
                process.kill()
        if hasattr(process, "wait"):
            with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                process.wait(timeout=3)
    return tree_stopped or (hasattr(process, "poll") and process.poll() is not None)


class WindowsJobObject:
    """Best-effort Windows Job Object that kills attached child trees if the host exits."""

    def __init__(self):
        self._handle = None
        if os.name != "nt":
            return
        try:
            import ctypes
            from ctypes import wintypes

            class IO_COUNTERS(ctypes.Structure):
                _fields_ = [
                    ("ReadOperationCount", ctypes.c_uint64),
                    ("WriteOperationCount", ctypes.c_uint64),
                    ("OtherOperationCount", ctypes.c_uint64),
                    ("ReadTransferCount", ctypes.c_uint64),
                    ("WriteTransferCount", ctypes.c_uint64),
                    ("OtherTransferCount", ctypes.c_uint64),
                ]

            class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
                _fields_ = [
                    ("PerProcessUserTimeLimit", ctypes.c_int64),
                    ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wintypes.DWORD),
                    ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t),
                    ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t),
                    ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD),
                ]

            class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
                _fields_ = [
                    ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
                    ("IoInfo", IO_COUNTERS),
                    ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t),
                ]

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.CreateJobObjectW.restype = wintypes.HANDLE
            kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
            kernel32.SetInformationJobObject.restype = wintypes.BOOL
            kernel32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
            kernel32.OpenProcess.restype = wintypes.HANDLE
            kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
            kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
            kernel32.CloseHandle.restype = wintypes.BOOL
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

            handle = kernel32.CreateJobObjectW(None, None)
            if not handle:
                return
            info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
            JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
            JOB_OBJECT_EXTENDED_LIMIT_INFO_CLASS = 9
            info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            ok = kernel32.SetInformationJobObject(
                handle,
                JOB_OBJECT_EXTENDED_LIMIT_INFO_CLASS,
                ctypes.byref(info),
                ctypes.sizeof(info),
            )
            if not ok:
                kernel32.CloseHandle(handle)
                return
            self._kernel32 = kernel32
            self._handle = handle
        except Exception as exc:
            logger.debug("WindowsJobObject unavailable: %s", exc)
            self._handle = None

    def assign(self, pid: int) -> bool:
        if not self._handle or not isinstance(pid, int) or pid <= 0:
            return False
        PROCESS_SET_QUOTA = 0x0100
        PROCESS_TERMINATE = 0x0001
        proc_handle = self._kernel32.OpenProcess(PROCESS_SET_QUOTA | PROCESS_TERMINATE, False, pid)
        if not proc_handle:
            return False
        try:
            ok = bool(self._kernel32.AssignProcessToJobObject(self._handle, proc_handle))
            if not ok:
                logger.debug("AssignProcessToJobObject failed for pid=%s (winerr=%s)", pid, __import__("ctypes").get_last_error())
            return ok
        finally:
            self._kernel32.CloseHandle(proc_handle)

    def close(self) -> None:
        handle, self._handle = self._handle, None
        if handle:
            with contextlib.suppress(Exception):
                self._kernel32.CloseHandle(handle)
