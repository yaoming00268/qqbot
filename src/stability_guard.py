# -*- coding: utf-8 -*-
"""Long-running stability utilities: crash diagnostics, safe pipe logging, and bounded cache helpers."""
from __future__ import annotations

import asyncio
import contextlib
from datetime import datetime
import faulthandler
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
import sys
import threading
import traceback
from typing import Any, Dict, MutableMapping, MutableSet


_DIAGNOSTICS_INSTALLED = False
_FAULT_FILE_HANDLE = None
_CRASH_LOCK = threading.Lock()


class SafeStreamHandler(logging.StreamHandler):
    """StreamHandler that never crashes the core process if stdout/stderr pipe breaks."""

    def emit(self, record: logging.LogRecord) -> None:
        with contextlib.suppress(BrokenPipeError, OSError, ValueError):
            super().emit(record)


def _append_crash_record(crash_log: Path, header: str, body: str) -> None:
    try:
        crash_log.parent.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        entry = f"\n[{stamp}] {header}\n{body.rstrip()}\n"
        with _CRASH_LOCK:
            if crash_log.exists() and crash_log.stat().st_size > 2 * 1024 * 1024:
                prev = crash_log.read_text(encoding="utf-8", errors="replace")[-512_000:]
                crash_log.write_text(prev, encoding="utf-8")
            with open(crash_log, "a", encoding="utf-8", errors="replace") as f:
                f.write(entry)
    except OSError as exc:
        with contextlib.suppress(OSError, ValueError):
            sys.stderr.write(f"[CrashGuard] failed writing crash log: {exc}\n")


def install_crash_diagnostics(
    log_dir: Path | str = "data/logs",
    *,
    root_logger: logging.Logger | None = None,
    attach_runtime_log: bool = True,
) -> Path:
    """Install RotatingFileHandler, faulthandler, and uncaught exception hooks."""
    global _DIAGNOSTICS_INSTALLED, _FAULT_FILE_HANDLE
    target_dir = Path(log_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    crash_log = target_dir / "core_crash.log"
    runtime_log = target_dir / "core_runtime.log"
    fault_log = target_dir / "core_fault.log"

    if root_logger is None:
        root_logger = logging.getLogger()

    has_rotating = any(
        isinstance(h, RotatingFileHandler) and Path(getattr(h, "baseFilename", "")) == runtime_log.resolve()
        for h in root_logger.handlers
    )
    if attach_runtime_log and not has_rotating:
        try:
            rfh = RotatingFileHandler(
                str(runtime_log),
                maxBytes=5 * 1024 * 1024,
                backupCount=3,
                encoding="utf-8",
            )
            rfh.setLevel(logging.WARNING)
            rfh.setFormatter(
                logging.Formatter("%(asctime)s [%(levelname)s] (%(filename)s:%(lineno)d) %(funcName)s: %(message)s")
            )
            root_logger.addHandler(rfh)
        except OSError as exc:
            with contextlib.suppress(OSError, ValueError):
                sys.stderr.write(f"[CrashGuard] failed attaching runtime log: {exc}\n")

    if _FAULT_FILE_HANDLE is None or _FAULT_FILE_HANDLE.closed:
        try:
            _FAULT_FILE_HANDLE = open(fault_log, "a", encoding="utf-8", errors="replace")
            faulthandler.enable(file=_FAULT_FILE_HANDLE, all_threads=True)
        except OSError as exc:
            with contextlib.suppress(OSError, ValueError):
                sys.stderr.write(f"[CrashGuard] failed enabling faulthandler: {exc}\n")

    if not _DIAGNOSTICS_INSTALLED:
        _DIAGNOSTICS_INSTALLED = True

        orig_sys_hook = sys.excepthook

        def _sys_excepthook(exc_type, exc_value, exc_tb):
            tb_text = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
            _append_crash_record(crash_log, f"UNCAUGHT sys.excepthook ({exc_type.__name__})", tb_text)
            with contextlib.suppress(Exception):
                logging.getLogger("CrashGuard").critical("Uncaught exception: %s", exc_value, exc_info=(exc_type, exc_value, exc_tb))
            if orig_sys_hook and orig_sys_hook is not _sys_excepthook:
                with contextlib.suppress(Exception):
                    orig_sys_hook(exc_type, exc_value, exc_tb)

        sys.excepthook = _sys_excepthook

        if hasattr(threading, "excepthook"):
            orig_thr_hook = threading.excepthook

            def _thr_excepthook(args):
                tb_text = "".join(traceback.format_exception(args.exc_type, args.exc_value, args.exc_traceback))
                tname = getattr(args.thread, "name", "unknown")
                _append_crash_record(crash_log, f"UNCAUGHT thread={tname} ({args.exc_type.__name__})", tb_text)
                with contextlib.suppress(Exception):
                    logging.getLogger("CrashGuard").error(
                        "Uncaught thread exception in %s: %s",
                        tname,
                        args.exc_value,
                        exc_info=(args.exc_type, args.exc_value, args.exc_traceback),
                    )
                if orig_thr_hook and orig_thr_hook is not _thr_excepthook:
                    with contextlib.suppress(Exception):
                        orig_thr_hook(args)

            threading.excepthook = _thr_excepthook

    return crash_log


def close_crash_diagnostics(log_dir: Path | str | None = None) -> None:
    """Disable faulthandler and close core_fault.log if it matches log_dir (or unconditionally when None)."""
    global _FAULT_FILE_HANDLE
    handle = _FAULT_FILE_HANDLE
    if handle is None:
        return
    if log_dir is not None:
        try:
            if Path(handle.name).resolve() != (Path(log_dir) / "core_fault.log").resolve():
                return
        except OSError:
            return
    with contextlib.suppress(Exception):
        faulthandler.disable()
    with contextlib.suppress(OSError):
        handle.close()
    _FAULT_FILE_HANDLE = None


def attach_asyncio_exception_handler(
    loop: asyncio.AbstractEventLoop,
    *,
    log_dir: Path | str = "data/logs",
    label: str = "main",
) -> None:
    """Attach an exception handler to an asyncio event loop so background errors are logged safely."""
    crash_log = Path(log_dir) / "core_crash.log"

    def _handler(_loop: asyncio.AbstractEventLoop, context: Dict[str, Any]) -> None:
        msg = str(context.get("message") or "Asyncio loop exception")
        exc = context.get("exception")
        if exc is not None:
            tb_text = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
            _append_crash_record(crash_log, f"ASYNCIO[{label}] {msg}", tb_text)
            with contextlib.suppress(Exception):
                logging.getLogger("CrashGuard").error("Asyncio[%s] %s: %s", label, msg, exc, exc_info=exc)
        else:
            _append_crash_record(crash_log, f"ASYNCIO[{label}] {msg}", repr(context))
            with contextlib.suppress(Exception):
                logging.getLogger("CrashGuard").error("Asyncio[%s] %s", label, msg)

    loop.set_exception_handler(_handler)


def prune_dict_fifo(mapping: MutableMapping[Any, Any], max_size: int) -> int:
    """Evict oldest keys from a dict until len(mapping) <= max_size."""
    cap = max(1, int(max_size))
    removed = 0
    while len(mapping) > cap:
        try:
            mapping.pop(next(iter(mapping)))
            removed += 1
        except (StopIteration, KeyError, RuntimeError):
            break
    return removed


def prune_set_cap(target_set: MutableSet[Any], max_size: int) -> int:
    """Trim a set down to `max_size // 2` when it exceeds `max_size`."""
    cap = max(2, int(max_size))
    if len(target_set) <= cap:
        return 0
    keep = max(1, cap // 2)
    removed = 0
    while len(target_set) > keep:
        try:
            target_set.pop()
            removed += 1
        except KeyError:
            break
    return removed
