# -*- coding: utf-8 -*-
"""Process-tree tracking, Job Object binding, and coordinated shutdown helpers."""
from __future__ import annotations

import logging
from pathlib import Path

from process_tree import (
    CORE_PID_REL,
    OWNED_NAPCAT_REL,
    WindowsJobObject,
    _get_psutil,
    _matches_process,
    process_create_time,
    read_core_pid,
    read_live_pid_record,
    read_owned_napcat,
    remove_core_pid,
    remove_pid_record,
    terminate_pid_tree,
    terminate_process_tree,
    write_core_pid,
    write_owned_napcat,
    write_pid_record,
)

logger = logging.getLogger("ProcessLifecycle")

__all__ = [
    "CORE_PID_REL",
    "OWNED_NAPCAT_REL",
    "WindowsJobObject",
    "_get_psutil",
    "_matches_process",
    "process_create_time",
    "read_core_pid",
    "read_live_pid_record",
    "read_owned_napcat",
    "remove_core_pid",
    "remove_pid_record",
    "stop_auxiliary_services",
    "terminate_pid_tree",
    "terminate_process_tree",
    "write_core_pid",
    "write_owned_napcat",
    "write_pid_record",
]


def stop_auxiliary_services(home: Path, config, config_path: Path, *, include_voice: bool = True, include_napcat: bool = True) -> dict:
    """Stop in-process and QQBot-owned auxiliary services safely without touching unrelated user processes."""
    home_resolved = Path(home).resolve()
    results = {}

    try:
        from broadcast_host import stop_server as stop_broadcast
        results["broadcast"] = stop_broadcast(config_path)
    except Exception as exc:
        logger.warning("停止 Broadcast 服务异常: %s", exc)
        results["broadcast"] = {"stopped": False, "error": str(exc)}

    try:
        from vtuber_host import stop_server as stop_avatar
        results["vtuber"] = stop_avatar(getattr(config, "vtuber", None))
    except Exception as exc:
        logger.warning("停止 VTuber 服务异常: %s", exc)
        results["vtuber"] = {"stopped": False, "error": str(exc)}

    if include_voice:
        voice_stopped = {}
        try:
            from voice_engine import engine_status, stop_engine, stop_studio, studio_status
            seen_namespaces = set()
            for field_name in ("voice", "broadcast_voice", "video_voice"):
                vcfg = getattr(config, field_name, None)
                if vcfg is None:
                    continue
                ns = getattr(vcfg, "process_namespace", field_name)
                if ns in seen_namespaces:
                    continue
                seen_namespaces.add(ns)
                st = studio_status(vcfg, home=home_resolved)
                if st.get("running") and st.get("owned"):
                    voice_stopped[f"{ns}:studio"] = stop_studio(vcfg, home=home_resolved)
                eng = engine_status(vcfg, home=home_resolved)
                if eng.get("running") and eng.get("owned"):
                    voice_stopped[f"{ns}:engine"] = stop_engine(vcfg, home=home_resolved)
        except Exception as exc:
            logger.warning("停止自有语音引擎异常: %s", exc)
            voice_stopped["error"] = str(exc)
        results["voice"] = voice_stopped

    if include_napcat:
        try:
            from napcat_manager import NapCatManager
            mgr = NapCatManager()
            results["napcat"] = mgr.stop_owned(home=home_resolved)
        except Exception as exc:
            logger.warning("停止自有 NapCat 进程异常: %s", exc)
            results["napcat"] = {"stopped": False, "error": str(exc)}

    return results
