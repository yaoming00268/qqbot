# -*- coding: utf-8 -*-
"""Protocol builders, CLI output parsers, and session/model helpers for `agy_cli`."""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from typing import Any, Dict, List, Optional, Sequence, Tuple

from agy_cli_config import AgyCliConfig
from antigravity_errors import normalize_model_name

logger = logging.getLogger("AgyCliClient")

_EFFORT_SUFFIX_RE = re.compile(r"-(low|medium|high|xhigh)$", re.I)
_VALID_EFFORTS = frozenset({"none", "low", "medium", "high", "xhigh", "max"})
_CONVERSATION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
_JSON_CLI_MAX_PROMPT_CHARS = 8000
_MAX_STREAM_LINE_BYTES = 4 * 1024 * 1024
_MAX_OUTPUT_CHARS = 512 * 1024
_MAX_STDERR_BYTES = 64 * 1024
_WINDOWS_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
_STRICT_DENY_RULES = (
    "command(*)",
    "write_file(*)",
    "edit_file(*)",
    "replace_file_content(*)",
    "multi_replace_file_content(*)",
    "sed_file(*)",
    "mcp(*/*)",
)


def resolve_agy_binary(explicit: str = "") -> Optional[Path]:
    """Locate `agy.exe` across explicit config, `AGY_CLI_BIN`, default install path, and PATH."""
    candidates: List[Path] = []
    if explicit and explicit.strip():
        candidates.append(Path(explicit.strip()))
    env_bin = os.environ.get("AGY_CLI_BIN", "").strip()
    if env_bin:
        candidates.append(Path(env_bin))
    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app:
        candidates.append(Path(local_app) / "agy" / "bin" / "agy.exe")
    home = Path.home()
    candidates.extend([
        home / "AppData" / "Local" / "agy" / "bin" / "agy.exe",
        home / ".local" / "bin" / "agy",
    ])
    for cand in candidates:
        if cand.is_file():
            return cand
    found = shutil.which("agy.exe") or shutil.which("agy")
    return Path(found) if found else None


def is_group_session_key(session_key: str) -> bool:
    """Return True for group/channel session keys (including wrapped bridge/work/persona scopes)."""
    key = str(session_key or "").strip().lower()
    if not key:
        return False
    if "::persona:" in key:
        key = key.split("::persona:", 1)[0]
    while key.startswith(("__work__:", "web_bridge:")):
        if key.startswith("__work__:"):
            key = key[len("__work__:"):]
        else:
            key = key[len("web_bridge:"):]
    if key.startswith(("group_", "onebot_group_", "channel_", "group:", "onebot_group:", "channel:")):
        return True
    return bool(re.search(r"(?:^|:)(?:onebot_group|group|channel)(?:[:_]|$)", key))


def is_temp_or_probe_session(session_key: str) -> bool:
    """Return True for disposable probe/work/vision sessions eligible for auto cleanup."""
    key = str(session_key or "").strip()
    if ":view:" in key:
        return True
    return key == "__system_probe__" or key.startswith((
        "__system_probe__:",
        "__agy_probe__",
        "__work__:",
        "__native__:",
        "__vision__:",
        "__incoming_image__",
        "__qq_capture__:",
        "__temp__:",
    ))


def model_has_effort_suffix(model: str) -> bool:
    return bool(_EFFORT_SUFFIX_RE.search(str(model or "").strip()))


def resolve_model_and_effort(
    requested_model: str,
    requested_effort: str,
    config: AgyCliConfig,
    *,
    discovered_models: Optional[set[str]] = None,
) -> Tuple[str, str]:
    """Resolve model alias + reasoning effort while avoiding `agy` suffix/effort conflicts."""
    raw_model = str(requested_model or config.model or "").strip()
    raw_effort = str(requested_effort if requested_effort is not None else config.effort or "").strip().lower()
    if raw_effort not in _VALID_EFFORTS:
        raw_effort = ""

    model_key = raw_model.lower()
    if model_key in ("auto", "default"):
        return "", raw_effort

    alias_map = {str(k).lower(): str(v).strip() for k, v in (config.model_aliases or {}).items()}
    if model_key in alias_map:
        resolved = alias_map[model_key]
    elif model_key.replace("-", "_") in alias_map:
        resolved = alias_map[model_key.replace("-", "_")]
    else:
        resolved = normalize_model_name(raw_model)

    if resolved.lower() in ("auto", "default"):
        return "", raw_effort

    match = _EFFORT_SUFFIX_RE.search(resolved)
    if match:
        if raw_effort:
            base = resolved[: match.start()]
            current_tier = match.group(1).lower()
            if raw_effort == current_tier:
                return resolved, ""
            if raw_effort in ("low", "medium", "high", "xhigh"):
                candidate = f"{base}-{raw_effort}"
                if discovered_models and (
                    candidate in discovered_models
                    or candidate.lower() in {m.lower() for m in discovered_models}
                ):
                    return candidate, ""
            logger.debug(
                "Omitting --effort=%s for suffixed model %s to avoid agy conflict",
                raw_effort,
                resolved,
            )
        return resolved, ""

    return resolved, raw_effort


def parse_models_output(text: str) -> List[Dict[str, str]]:
    """Parse `agy models` tab-separated output."""
    items: List[Dict[str, str]] = []
    for raw_line in (text or "").splitlines():
        line = raw_line.strip()
        if not line or line.lower().startswith("fetching available models"):
            continue
        if "\t" in line:
            model_id, label = line.split("\t", 1)
        else:
            parts = line.split(None, 1)
            model_id = parts[0]
            label = parts[1] if len(parts) > 1 else parts[0]
        model_id = model_id.strip()
        if model_id and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,119}", model_id):
            items.append({"id": model_id, "label": label.strip() or model_id})
    return items


def parse_mcp_list_output(text: str) -> List[Dict[str, str]]:
    """Parse `agy mcp list` tabular output (`NAME TYPE STATUS COMMAND/URL`)."""
    items: List[Dict[str, str]] = []
    for raw_line in (text or "").splitlines():
        line = raw_line.strip()
        if not line or line.upper().startswith("NAME ") or line.startswith("-"):
            continue
        parts = re.split(r"\s{2,}", line, maxsplit=3)
        if len(parts) >= 3:
            items.append({
                "name": parts[0].strip(),
                "type": parts[1].strip(),
                "status": parts[2].strip().lower(),
                "target": parts[3].strip() if len(parts) >= 4 else "",
            })
    return items


def parse_conversations_list_output(text: str) -> List[Dict[str, str]]:
    """Parse `agy conversations list` output rows."""
    items: List[Dict[str, str]] = []
    for raw_line in (text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.lower().startswith(("saved conversations", "id ", "no saved")):
            continue
        parts = re.split(r"\s{2,}", line, maxsplit=4)
        cid = parts[0].strip() if parts else ""
        if not _UUID_RE.match(cid):
            continue
        items.append({
            "id": cid,
            "size": parts[1].strip() if len(parts) > 1 else "",
            "modified": parts[2].strip() if len(parts) > 2 else "",
            "status": parts[3].strip() if len(parts) > 3 else "",
            "title": parts[4].strip() if len(parts) > 4 else "",
        })
    return items


def _conversation_error_is_missing(message: str) -> bool:
    low = str(message or "").lower()
    return bool(re.search(
        r"(?:conversation|session)[^\n]{0,80}(?:not\s*found|does not exist|doesn't exist|unknown|invalid|no such)"
        r"|(?:not\s*found|no such)[^\n]{0,80}(?:conversation|session)",
        low,
    ))


def parse_json_envelope(raw_stdout: str) -> Dict[str, Any]:
    """Parse `--output-format json` stdout into a normalized result dict."""
    text = (raw_stdout or "").strip()
    if not text:
        return {"conversation_id": "", "status": "ERROR", "response": "", "error": "empty output", "structured_output": None, "usage": {}, "trace": []}
    data = None
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            data = parsed
    except ValueError:
        for line in reversed(text.splitlines()):
            s = line.strip()
            if s.startswith("{") and s.endswith("}"):
                try:
                    parsed = json.loads(s)
                    if isinstance(parsed, dict):
                        data = parsed
                        break
                except ValueError:
                    continue
    if data is None:
        return {
            "conversation_id": "",
            "status": "SUCCESS",
            "response": text[:_MAX_OUTPUT_CHARS],
            "error": "",
            "structured_output": None,
            "usage": {},
            "trace": [],
        }
    return {
        "conversation_id": str(data.get("conversation_id") or "").strip(),
        "status": str(data.get("status") or ("ERROR" if data.get("error") else "SUCCESS")).upper(),
        "response": str(data.get("response") or "")[:_MAX_OUTPUT_CHARS],
        "error": str(data.get("error") or ""),
        "structured_output": data.get("structured_output"),
        "usage": data.get("usage") if isinstance(data.get("usage"), dict) else {},
        "finished_reason": str(data.get("finished_reason") or ""),
        "duration_seconds": float(data.get("duration_seconds") or 0.0),
        "trace": [],
    }


def parse_stream_json_lines(lines: Sequence[str]) -> Dict[str, Any]:
    """Parse NDJSON lines emitted by `agy --output-format stream-json`."""
    conv_id = ""
    permission_mode = ""
    tools: List[str] = []
    deltas: List[str] = []
    trace: List[Dict[str, Any]] = []
    result_obj: Optional[Dict[str, Any]] = None
    parse_errors = 0

    for raw_line in lines:
        line = str(raw_line or "").strip()
        if not line or not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            parse_errors += 1
            continue
        if not isinstance(ev, dict):
            continue
        kind = str(ev.get("event") or "").strip().lower()
        if ev.get("conversation_id") and not conv_id:
            conv_id = str(ev["conversation_id"]).strip()
        if kind == "init":
            init_data = ev.get("init") if isinstance(ev.get("init"), dict) else {}
            permission_mode = str(init_data.get("permission_mode") or "")
            if isinstance(init_data.get("tools"), list):
                tools = [str(t) for t in init_data["tools"]]
        elif kind == "step_update":
            step = ev.get("step_update") if isinstance(ev.get("step_update"), dict) else {}
            if step.get("conversation_id") and not conv_id:
                conv_id = str(step["conversation_id"]).strip()
            delta = step.get("text_delta")
            if isinstance(delta, str) and delta:
                deltas.append(delta)
            trace.append(step)
        elif kind == "result":
            res = ev.get("result")
            if isinstance(res, dict):
                result_obj = res
                if res.get("conversation_id"):
                    conv_id = str(res["conversation_id"]).strip()

    if result_obj is not None:
        response_text = str(result_obj.get("response") or "")
        if not response_text and deltas:
            response_text = "".join(deltas)
        return {
            "conversation_id": conv_id,
            "status": str(result_obj.get("status") or ("ERROR" if result_obj.get("error") else "SUCCESS")).upper(),
            "response": response_text[:_MAX_OUTPUT_CHARS],
            "error": str(result_obj.get("error") or ""),
            "structured_output": result_obj.get("structured_output"),
            "usage": result_obj.get("usage") if isinstance(result_obj.get("usage"), dict) else {},
            "finished_reason": str(result_obj.get("finished_reason") or ""),
            "duration_seconds": float(result_obj.get("duration_seconds") or 0.0),
            "permission_mode": permission_mode,
            "tools": tools,
            "trace": trace,
        }

    joined = "".join(deltas)[:_MAX_OUTPUT_CHARS]
    if joined or conv_id:
        return {
            "conversation_id": conv_id,
            "status": "SUCCESS" if joined else "ERROR",
            "response": joined,
            "error": "" if joined else "stream-json ended without result event",
            "structured_output": None,
            "usage": {},
            "finished_reason": "",
            "duration_seconds": 0.0,
            "permission_mode": permission_mode,
            "tools": tools,
            "trace": trace,
        }
    return {
        "conversation_id": "",
        "status": "ERROR",
        "response": "",
        "error": f"stream-json returned no valid events (parse_errors={parse_errors})",
        "structured_output": None,
        "usage": {},
        "finished_reason": "",
        "duration_seconds": 0.0,
        "permission_mode": permission_mode,
        "tools": tools,
        "trace": trace,
    }


def _load_settings_dict(raw: Any, label: str = "settings") -> Dict[str, Any]:
    """Load a settings dict from dict / inline JSON string / JSON file path (tolerating UTF-8 BOM)."""
    if raw is None:
        return {}
    if isinstance(raw, dict):
        return json.loads(json.dumps(raw))
    text = str(raw).strip()
    if not text:
        return {}
    if text.startswith(("{", "[")):
        parsed = json.loads(text)
        if not isinstance(parsed, dict):
            raise ValueError(f"{label} 内联 JSON 必须是对象。")
        return parsed
    p = Path(text)
    if not p.is_file():
        raise ValueError(f"{label} 文件不存在: {text}")
    parsed = json.loads(p.read_text(encoding="utf-8-sig"))
    if not isinstance(parsed, dict):
        raise ValueError(f"{label} 文件内容必须是 JSON 对象。")
    return parsed


def _build_isolated_settings(
    raw_settings: Any,
    config: AgyCliConfig,
    *,
    strict_tools: bool,
    deny_mcp: bool,
) -> Dict[str, Any]:
    """Merge user settings with verified `agy 1.6` headless isolation controls."""
    merged = _load_settings_dict(raw_settings, "settings")
    if strict_tools:
        merged["agentMode"] = ""
        merged["toolPermission"] = "strict"

    deny_rules: List[str] = []
    if strict_tools:
        deny_rules.extend(_STRICT_DENY_RULES)
    if deny_mcp:
        deny_rules.append("mcp(*/*)")
        for server in config.mcp_servers_hint or []:
            name = str(server or "").strip()
            if name and re.fullmatch(r"[A-Za-z0-9._-]+", name):
                deny_rules.append(f"mcp({name}/*)")

    if deny_rules:
        perms = dict(merged.get("permissions")) if isinstance(merged.get("permissions"), dict) else {}
        existing = [str(r).strip() for r in (perms.get("deny") or []) if str(r).strip()]
        seen = set(existing)
        for rule in deny_rules:
            if rule not in seen:
                existing.append(rule)
                seen.add(rule)
        perms["deny"] = existing
        merged["permissions"] = perms
    return merged


_CONSOLE_TOOLS_GROUP_DENY_RULES = (
    "command(*)",
    "write_file(*)",
    "edit_file(*)",
    "replace_file_content(*)",
    "multi_replace_file_content(*)",
    "sed_file(*)",
    "mcp(qqbot/qqbot_reply)",
)
_CONSOLE_TOOLS_QQBOT_ALLOW_RULES = (
    "mcp(qqbot/qqbot_cli_call)",
    "mcp(qqbot/qqbot_worker_delegate)",
    "mcp(qqbot/qqbot_status)",
)


def _build_console_tools_settings(
    raw_settings: Any,
    config: AgyCliConfig,
    *,
    is_group: bool,
    trusted_turn: bool = False,
    discovered_mcp_servers: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """Allow QQBot console/worker MCP calls while denying shell, file edits, and unrelated MCPs for untrusted groups.

    For trusted turns (owner/master messages, private chats, or trusted background tasks)
    when `config.allow_all_mcps_for_trusted` is True, all discovered/configured MCP servers
    (e.g., gemini-web-mcp, bilibili-mcp, gflow, browser MCPs) are allowed automatically.
    Group sessions still deny shell commands and local file edits.
    """
    merged = _load_settings_dict(raw_settings, "settings")
    perms = dict(merged.get("permissions")) if isinstance(merged.get("permissions"), dict) else {}

    allow_rules: List[str] = list(_CONSOLE_TOOLS_QQBOT_ALLOW_RULES)
    allowed_mcp_servers = {"qqbot"}
    grant_all_mcps = bool(trusted_turn and getattr(config, "allow_all_mcps_for_trusted", True))

    known_servers = sorted(
        {
            str(s or "").strip()
            for s in list(config.mcp_servers_hint or [])
            + list(getattr(config, "group_allowed_mcps", None) or [])
            + list(discovered_mcp_servers or ())
            if str(s or "").strip() and re.fullmatch(r"[A-Za-z0-9._-]+", str(s or "").strip())
        }
    )

    if grant_all_mcps:
        allow_rules.append("mcp(*/*)")
        for server in known_servers:
            if server != "qqbot":
                allow_rules.append(f"mcp({server}/*)")
                allowed_mcp_servers.add(server)
    else:
        group_allow = {
            str(s or "").strip()
            for s in (getattr(config, "group_allowed_mcps", None) or ["qqbot", "gemini-web-mcp"])
            if str(s or "").strip()
        }
        for server in list(config.mcp_servers_hint or []) + sorted(group_allow):
            name = str(server or "").strip()
            if name and name != "qqbot" and name in group_allow and re.fullmatch(r"[A-Za-z0-9._-]+", name):
                rule = f"mcp({name}/*)"
                if rule not in allow_rules:
                    allow_rules.append(rule)
                allowed_mcp_servers.add(name)

    existing_allow = [str(r).strip() for r in (perms.get("allow") or []) if str(r).strip()]
    seen_allow = set(existing_allow)
    for rule in allow_rules:
        if rule not in seen_allow:
            existing_allow.append(rule)
            seen_allow.add(rule)
    perms["allow"] = existing_allow

    if is_group:
        existing_deny = [str(r).strip() for r in (perms.get("deny") or []) if str(r).strip()]
        seen_deny = set(existing_deny)
        group_denies: List[str] = list(_CONSOLE_TOOLS_GROUP_DENY_RULES)
        if not grant_all_mcps:
            for server in known_servers:
                if server not in allowed_mcp_servers:
                    group_denies.append(f"mcp({server}/*)")
        for rule in group_denies:
            if rule not in seen_deny:
                existing_deny.append(rule)
                seen_deny.add(rule)
        perms["deny"] = existing_deny

    merged["permissions"] = perms
    return merged


def _build_trusted_admin_mcp_settings(
    raw_settings: Any,
    config: AgyCliConfig,
    *,
    discovered_mcp_servers: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """Allow configured (and all discovered when enabled) MCP servers for trusted headless `agy 1.6` calls."""
    merged = _load_settings_dict(raw_settings, "settings")
    allow_rules: List[str] = []
    if getattr(config, "allow_all_mcps_for_trusted", True):
        allow_rules.append("mcp(*/*)")
    sources = list(config.mcp_servers_hint or [])
    if getattr(config, "allow_all_mcps_for_trusted", True):
        sources += list(discovered_mcp_servers or ())
    for server in sources:
        name = str(server or "").strip()
        if name and re.fullmatch(r"[A-Za-z0-9._-]+", name):
            rule = f"mcp({name}/*)"
            if rule not in allow_rules:
                allow_rules.append(rule)
    if allow_rules:
        perms = dict(merged.get("permissions")) if isinstance(merged.get("permissions"), dict) else {}
        existing = [str(r).strip() for r in (perms.get("allow") or []) if str(r).strip()]
        seen = set(existing)
        for rule in allow_rules:
            if rule not in seen:
                existing.append(rule)
                seen.add(rule)
        perms["allow"] = existing
        merged["permissions"] = perms
    return merged


def _materialize_json_arg(raw: Any, label: str, temp_files: List[Path]) -> str:
    """Turn a dict / inline JSON string / file path into a safe CLI argument path."""
    if raw is None:
        return ""
    if isinstance(raw, dict):
        fd, name = tempfile.mkstemp(prefix=f"qqbot_agy_{label}_", suffix=".json")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(raw, fh, ensure_ascii=False)
        except Exception:
            Path(name).unlink(missing_ok=True)
            raise
        path = Path(name)
        temp_files.append(path)
        return str(path)
    text = str(raw).strip()
    if not text:
        return ""
    if text.startswith(("{", "[")):
        parsed = json.loads(text)
        if not isinstance(parsed, dict):
            raise ValueError(f"{label} 内联 JSON 必须是对象。")
        fd, name = tempfile.mkstemp(prefix=f"qqbot_agy_{label}_", suffix=".json")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(parsed, fh, ensure_ascii=False)
        except Exception:
            Path(name).unlink(missing_ok=True)
            raise
        path = Path(name)
        temp_files.append(path)
        return str(path)
    p = Path(text)
    if not p.is_file():
        raise ValueError(f"{label} 文件不存在: {text}")
    return str(p.resolve())


def _discover_configured_mcp_servers() -> List[str]:
    """Read enabled MCP server names dynamically from `~/.gemini/config/mcp_config.json`."""
    cfg_path = Path.home() / ".gemini" / "config" / "mcp_config.json"
    if not cfg_path.is_file():
        return []
    try:
        raw = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return []
    servers = raw.get("mcpServers") if isinstance(raw, dict) else None
    if not isinstance(servers, dict):
        return []
    names: List[str] = []
    for key, entry in servers.items():
        name = str(key or "").strip()
        if not name or not re.fullmatch(r"[A-Za-z0-9._-]+", name):
            continue
        if isinstance(entry, dict) and entry.get("disabled"):
            continue
        names.append(name)
    return names


def build_agy_command(
    binary: Path,
    config: AgyCliConfig,
    *,
    prompt: str,
    model: str = "",
    effort: str = "",
    resume_conversation_id: str = "",
    is_group: bool = False,
    is_probe: bool = False,
    trusted_private_admin: bool = False,
    json_schema: Any = None,
    settings: Any = None,
    discovered_mcp_servers: Optional[Sequence[str]] = None,
    transport_override: Optional[str] = None,
    temp_files: Optional[List[Path]] = None,
) -> Tuple[List[str], str, List[Path]]:
    """Construct the exact `agy.exe` invocation argv.

    Defaults to unrestricted mode (`--dangerously-skip-permissions`) on non-probe
    sessions so headless CLI calls can invoke newly installed MCP servers without
    `auto` policy rejections. Probes remain strictly isolated (`plan` + `sandbox`).
    """
    created_temps: List[Path] = temp_files if temp_files is not None else []
    argv: List[str] = [str(binary)]

    if config.server_mode == "shared":
        argv.append("--server")
    elif config.server_mode == "embedded":
        argv.append("--no-server")

    for raw_dir in config.extra_add_dirs or []:
        clean_dir = str(raw_dir or "").strip()
        if clean_dir:
            argv.extend(["--add-dir", clean_dir])

    if config.project.strip():
        argv.extend(["--project", config.project.strip()])
    if config.agent.strip():
        argv.extend(["--agent", config.agent.strip()])

    if model:
        argv.extend(["--model", model])
    if effort:
        argv.extend(["--effort", effort])

    if config.disable_slash_commands:
        argv.append("--disable-slash-commands")

    if config.print_timeout_seconds > 0:
        argv.extend(["--print-timeout", f"{int(config.print_timeout_seconds)}s"])

    use_console_tools = bool(config.enable_console_tools and not is_probe)
    active_mode = (config.group_execution_mode if is_group else config.execution_mode) or ""
    use_unrestricted = (not is_probe) and bool(
        config.allow_dangerous_skip_permissions or active_mode == "unrestricted"
    )

    if is_probe:
        argv.extend(["--mode", "plan", "--sandbox"])
    elif use_unrestricted:
        argv.append("--dangerously-skip-permissions")
        if (is_group and not trusted_private_admin and config.group_sandbox) or (
            not is_group and config.admin_sandbox
        ):
            argv.append("--sandbox")
    elif is_group:
        if not use_console_tools and active_mode and active_mode != "unrestricted":
            argv.extend(["--mode", active_mode])
        if config.group_sandbox:
            argv.append("--sandbox")
    else:
        if active_mode and active_mode != "unrestricted":
            argv.extend(["--mode", active_mode])
        if config.admin_sandbox:
            argv.append("--sandbox")

    raw_settings = settings
    if raw_settings is None:
        raw_settings = config.group_settings_json if (is_group and config.group_settings_json.strip()) else config.settings_json
    enforce_strict = bool(is_probe or (not use_unrestricted and not use_console_tools and is_group and config.group_execution_mode == "plan"))
    enforce_deny_mcp = bool(is_probe or (not use_unrestricted and not use_console_tools and is_group and (config.group_execution_mode == "plan" or config.group_sandbox)))
    if enforce_strict or enforce_deny_mcp:
        effective_settings = _build_isolated_settings(
            raw_settings,
            config,
            strict_tools=enforce_strict,
            deny_mcp=enforce_deny_mcp,
        )
        settings_arg = _materialize_json_arg(effective_settings, "settings", created_temps)
    elif use_unrestricted:
        settings_arg = _materialize_json_arg(raw_settings, "settings", created_temps)
    elif use_console_tools:
        effective_settings = _build_console_tools_settings(
            raw_settings,
            config,
            is_group=is_group,
            trusted_turn=bool(trusted_private_admin),
            discovered_mcp_servers=discovered_mcp_servers,
        )
        settings_arg = _materialize_json_arg(effective_settings, "settings", created_temps)
    elif trusted_private_admin and (config.mcp_servers_hint or getattr(config, "allow_all_mcps_for_trusted", True)):
        effective_settings = _build_trusted_admin_mcp_settings(
            raw_settings,
            config,
            discovered_mcp_servers=discovered_mcp_servers,
        )
        settings_arg = _materialize_json_arg(effective_settings, "settings", created_temps)
    else:
        settings_arg = _materialize_json_arg(raw_settings, "settings", created_temps)
    if settings_arg:
        argv.extend(["--settings", settings_arg])

    raw_schema = json_schema if json_schema is not None else config.default_json_schema
    schema_arg = _materialize_json_arg(raw_schema, "schema", created_temps)
    if schema_arg:
        argv.extend(["--json-schema", schema_arg])

    if resume_conversation_id and _CONVERSATION_ID_RE.match(resume_conversation_id):
        argv.extend(["--conversation", resume_conversation_id])

    desired_transport = (transport_override or config.transport or "stream-json").strip().lower()
    if desired_transport == "json" and len(prompt) <= _JSON_CLI_MAX_PROMPT_CHARS:
        effective_transport = "json"
        argv.extend(["-p", prompt, "--output-format", "json"])
    else:
        effective_transport = "stream-json"
        argv.extend(["--input-format", "stream-json", "--output-format", "stream-json"])

    return argv, effective_transport, created_temps
