# -*- coding: utf-8 -*-
"""Antigravity local Language Server discovery, HTTP/token probing, and process environment."""
from __future__ import annotations

import glob
import json
import logging
import os
from pathlib import Path
import re
import subprocess
import time
from typing import Any, Dict, List, Optional, Tuple
import urllib.parse
import urllib.request

logger = logging.getLogger("AntigravityClient")


def discover_project_id() -> str:
    """发现 Antigravity 当前绑定的 Project ID"""
    env_pid = os.environ.get("ANTIGRAVITY_PROJECT_ID")
    if env_pid:
        return env_pid

    try:
        cwd = os.path.abspath(".").lower().replace("\\", "/")
        projects_dir = os.path.expanduser("~/.gemini/config/projects")
        for fpath in glob.glob(os.path.join(projects_dir, "*.json")):
            with open(fpath, "r", encoding="utf-8") as fp:
                data = json.load(fp)
            resources = data.get("projectResources", {}).get("resources", [])
            for r in resources:
                furi = r.get("folderUri", "").lower()
                if "qqbot" in furi or cwd in furi:
                    pid = data.get("id")
                    if pid:
                        return pid
    except Exception as e:
        logger.debug("自动定位 project_id 异常: %s", e)

    return ""


def discover_executable(language_server_path: Optional[str] = None) -> Optional[str]:
    """按优先级定位 language_server.exe 或 agentapi.bat"""
    candidates = []
    if language_server_path and os.path.exists(language_server_path):
        candidates.append(language_server_path)

    env_exe = os.environ.get("ANTIGRAVITY_AGENTAPI_EXE")
    if env_exe and os.path.exists(env_exe):
        candidates.append(env_exe)

    user_profile = os.environ.get("USERPROFILE", "")
    local_app_data = os.environ.get("LOCALAPPDATA", "")
    candidates.extend([
        os.path.join(local_app_data, "Programs", "antigravity", "resources", "bin", "language_server.exe"),
        os.path.join(user_profile, ".gemini", "antigravity", "bin", "agentapi.bat"),
        os.path.join(user_profile, ".gemini", "antigravity", "bin", "agentapi"),
    ])

    for path in candidates:
        if os.path.isfile(path):
            return path
    return None


def is_pid_alive(pid: int) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes
            k32 = ctypes.windll.kernel32
            handle = k32.OpenProcess(0x1000, False, int(pid))
            if not handle:
                return False
            try:
                code = ctypes.c_ulong(0)
                if not k32.GetExitCodeProcess(handle, ctypes.byref(code)):
                    return False
                return code.value == 259
            finally:
                k32.CloseHandle(handle)
        except Exception as exc:
            logger.debug("Win32 OpenProcess check failed for pid=%s: %s", pid, exc)
            return True
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def discover_daemon_hub_records(daemon_dir_override: str = "") -> List[Dict[str, Any]]:
    """读取 Antigravity Daemon 写入的 hub_*.json 凭据发现文件（按修改时间降序）"""
    daemon_dir = Path(daemon_dir_override or os.path.expanduser("~/.gemini/antigravity/daemon"))
    if not daemon_dir.is_dir():
        return []
    try:
        candidates = sorted(
            daemon_dir.glob("hub_*.json"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
    except OSError:
        return []
    records: List[Dict[str, Any]] = []
    for path in candidates:
        try:
            raw = path.read_text(encoding="utf-8", errors="replace")
            data = json.loads(raw)
            if not isinstance(data, dict):
                continue
            port = data.get("httpPort")
            token = str(data.get("csrfToken") or "").strip()
            pid = data.get("pid")
            if not isinstance(port, int) or not (1 <= port <= 65535) or not token:
                continue
            records.append({
                "httpPort": port,
                "httpsPort": data.get("httpsPort"),
                "csrfToken": token,
                "pid": int(pid) if isinstance(pid, int) and pid > 0 else 0,
                "path": str(path),
            })
        except Exception as exc:
            logger.debug("Skipping unreadable daemon hub file %s: %s", path, exc)
            continue
    return records


def verify_ls_token(port: int | str, token: str, timeout: float = 1.0) -> bool:
    """通过本地只读 RPC 验证端口与 CSRF Token 是否匹配当前运行中的 Language Server"""
    if not token:
        return False
    try:
        url = f"http://127.0.0.1:{port}/exa.language_server_pb.LanguageServerService/GetCascadeModelConfigData"
        req = urllib.request.Request(
            url,
            data=b"{}",
            headers={"Content-Type": "application/json", "X-Codeium-Csrf-Token": token},
            method="POST",
        )
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=timeout) as resp:
            return resp.status == 200
    except Exception as exc:
        logger.debug("LS token verification failed on port %s: %s", port, exc)
        return False


def probe_antigravity_http(port: int | str, timeout: float = 1.0) -> Tuple[bool, Optional[str]]:
    """向候选端口发起轻量本地 HTTP 嗅探，验证是否为 Antigravity HTTP/h2c 端口并提取 CSRF Token"""
    try:
        url = f"http://127.0.0.1:{port}/"
        req = urllib.request.Request(url, headers={"User-Agent": "Antigravity-Probe/1.0"})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=timeout) as resp:
            if resp.status == 200:
                body = resp.read(4096).decode("utf-8", errors="replace")
                if "antigravity" in body.lower():
                    m = re.search(r'["\']csrfToken["\']\s*:\s*["\']([a-f0-9\-]+)["\']', body, re.IGNORECASE)
                    token = m.group(1) if m else None
                    return True, token
    except Exception as exc:
        logger.debug("HTTP probe failed on port %s: %s", port, exc)
    return False, None


def loopback_port(address: Optional[str]) -> Optional[int]:
    try:
        parsed = urllib.parse.urlsplit(address if "://" in (address or "") else "//" + (address or ""))
        if parsed.hostname in ("127.0.0.1", "localhost", "::1"):
            return parsed.port
    except ValueError as exc:
        logger.debug("Invalid address %r for loopback port parsing: %s", address, exc)
    return None


def discover_ls_credentials(client: Any, *, refresh: bool = False, timeout: float = 12.0) -> Tuple[Optional[str], Optional[str]]:
    """发现 Language Server 的连接地址与 CSRF Token（优先可信 hub_*.json / RPC 验签）"""
    deadline = time.monotonic() + timeout
    checked_ports: Dict[int, Tuple[bool, Optional[str]]] = {}

    def probe(port, limit):
        remaining = deadline - time.monotonic()
        if port in checked_ports:
            return checked_ports[port]
        if remaining <= 0:
            return False, None
        checked_ports[port] = client._probe_antigravity_http(port, timeout=min(limit, remaining))
        return checked_ports[port]

    if not refresh:
        candidates = [(client.ls_address, client.csrf_token)] if client.ls_address else [
            (os.environ.get("ANTIGRAVITY_LS_ADDRESS"), os.environ.get("ANTIGRAVITY_CSRF_TOKEN"))
        ]
        for address, token in candidates:
            if not address:
                continue
            port = client._loopback_port(address)
            if port is None:
                if token:
                    return address, token
                continue
            ok, live_token = probe(port, 0.8)
            if ok and token:
                remaining = deadline - time.monotonic()
                if remaining > 0 and client._verify_ls_token(port, token, timeout=min(1.0, max(0.2, remaining))):
                    return address, token
            if ok and live_token:
                return address, live_token
            if ok and token:
                remaining = deadline - time.monotonic()
                if remaining > 0 and client._verify_ls_token(port, token, timeout=min(1.0, max(0.2, remaining))):
                    return address, token

    # 3. 快速主路径：Antigravity 2.34+ Daemon Hub 凭据发现（优先 hub_*.json csrfToken）
    hub_records = client._discover_daemon_hub_records()
    hub_by_pid = {rec["pid"]: rec["csrfToken"] for rec in hub_records if rec.get("pid")}
    live_hubs = [rec for rec in hub_records if not rec["pid"] or client._is_pid_alive(rec["pid"])]
    for rec in live_hubs:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None, None
        p = rec["httpPort"]
        ok, http_token = probe(p, 0.8)
        hub_token = rec["csrfToken"]
        if hub_token:
            rem = deadline - time.monotonic()
            if rem > 0 and client._verify_ls_token(p, hub_token, timeout=min(1.0, max(0.2, rem))):
                logger.info("通过 Daemon Hub 凭据匹配并验证成功: 127.0.0.1:%s", p)
                return f"127.0.0.1:{p}", hub_token
        if ok and http_token:
            logger.info("通过 Daemon Hub 端口 HTTP 嗅探验证成功: 127.0.0.1:%s", p)
            return f"127.0.0.1:{p}", http_token

    # 3.5 日志快速路径：从 language_server.log 提取最新去重 HTTP/h2c 端口并探针验证（最多探测最近 6 个端口）
    log_path = os.path.expandvars(r"%APPDATA%\Antigravity\logs\language_server.log")
    if os.path.isfile(log_path):
        try:
            with open(log_path, "r", encoding="utf-8", errors="replace") as f:
                log_content = f.read()
            matches = re.findall(r"listening on random port at (\d+) for HTTP\b", log_content)
            seen_log_ports = set()
            recent_ports = []
            for port_str in reversed(matches):
                p = int(port_str)
                if p not in seen_log_ports:
                    seen_log_ports.add(p)
                    recent_ports.append(p)
                    if len(recent_ports) >= 6:
                        break
            for p in recent_ports:
                if time.monotonic() >= deadline:
                    return None, None
                ok, token = probe(p, 0.8)
                if ok and token:
                    logger.info("通过 Language Server 日志嗅探并验证成功: 127.0.0.1:%s", p)
                    return f"127.0.0.1:{p}", token
        except Exception as e:
            logger.debug("日志快速嗅探跳过: %s", e)

    # 4. 稳健降级路径：跨进程分析 language_server*.exe 并对所有监听端口进行特征探针
    logger.info("尝试通过进程分析与端口特征探针自动连接...")
    try:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None, None
        ps_script = """
        $servers = Get-CimInstance Win32_Process -Filter "name like 'language_server%.exe'" | Select-Object ProcessId, CommandLine
        $result = @(foreach ($p in $servers) {
            $ports = (Get-NetTCPConnection -OwningProcess $p.ProcessId -State Listen).LocalPort
            [PSCustomObject]@{
                Pid = $p.ProcessId
                Cmd = $p.CommandLine
                Ports = @($ports)
            }
        })
        ConvertTo-Json -InputObject $result -Compress
        """
        res = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps_script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=min(8, remaining)
        )
        out = res.stdout.strip()
        if out:
            servers = json.loads(out)
            if isinstance(servers, dict):
                servers = [servers]
            for data in servers or []:
                cmdline = data.get("Cmd", "") or ""
                m = re.search(r"--csrf_token[\s=]([a-f0-9\-]+)", cmdline)
                cli_token = m.group(1) if m else None
                pid_val = data.get("Pid")
                hub_token = hub_by_pid.get(int(pid_val)) if isinstance(pid_val, int) else None
                ports = data.get("Ports", [])
                if isinstance(ports, int):
                    ports = [ports]
                for p in ports or []:
                    if time.monotonic() >= deadline:
                        return None, None
                    ok, http_token = probe(p, 0.5)
                    cand_token = cli_token or hub_token or http_token
                    if ok and cand_token:
                        if cli_token or http_token or client._verify_ls_token(p, cand_token, timeout=min(1.0, max(0.2, deadline - time.monotonic()))):
                            logger.info("通过进程探针匹配到可用 Antigravity 服务端口: 127.0.0.1:%s", p)
                            return f"127.0.0.1:{p}", cand_token
    except Exception as e:
        logger.warning("进程自动发现失败: %s", e)

    return None, None


def build_process_env(ls_address: Optional[str], csrf_token: Optional[str], project_id: Optional[str]) -> dict:
    """组装调用 AgentAPI 时的专属环境变量并进行回环代理净化"""
    env = os.environ.copy()
    if ls_address:
        addr = ls_address.replace("localhost", "127.0.0.1")
        env["ANTIGRAVITY_LS_ADDRESS"] = addr
    if csrf_token:
        env["ANTIGRAVITY_CSRF_TOKEN"] = csrf_token
    if project_id:
        env["ANTIGRAVITY_PROJECT_ID"] = project_id

    existing_no_proxy = env.get("no_proxy") or env.get("NO_PROXY") or ""
    loopback_hosts = ["127.0.0.1", "localhost", "::1"]
    existing_parts = [p.strip() for p in existing_no_proxy.split(",") if p.strip()]
    for h in loopback_hosts:
        if h not in existing_parts:
            existing_parts.append(h)
    sanitized_no_proxy = ",".join(existing_parts)
    env["no_proxy"] = sanitized_no_proxy
    env["NO_PROXY"] = sanitized_no_proxy

    for k in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        env.pop(k, None)

    return env
