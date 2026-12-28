# -*- coding: utf-8 -*-
"""Configuration schema for the independent Antigravity CLI (`agy_cli`) backend."""
from __future__ import annotations

import json
from typing import Dict, List, Literal

from pydantic import BaseModel, Field, model_validator

AgyEffortLiteral = Literal["", "none", "low", "medium", "high", "xhigh", "max"]
AgyExecutionModeLiteral = Literal["", "unrestricted", "plan", "accept-edits", "auto"]
AgyGroupModeLiteral = Literal["unrestricted", "plan", "accept-edits", "auto"]
AgyServerModeLiteral = Literal["auto", "shared", "embedded"]
AgyTransportLiteral = Literal["stream-json", "json"]


class AgyCliConfig(BaseModel):
    """Configuration for calling local `agy.exe` independently from the LS relay backend."""

    binary_path: str = Field(
        default="",
        description="agy.exe 路径；留空自动探测环境变量 AGY_CLI_BIN、%LOCALAPPDATA%\\agy\\bin\\agy.exe 与 PATH",
    )
    model: str = Field(
        default="gemini-4-hydrogen-medium",
        max_length=200,
        description="默认模型 ID 或别名（如 gemini-4-hydrogen-medium、gemini-4-neon-high、auto）",
    )
    effort: AgyEffortLiteral = Field(
        default="",
        description="默认思考/推理强度（none/low/medium/high/xhigh/max；留空按模型默认，避免与带后缀模型冲突）",
    )
    execution_mode: AgyExecutionModeLiteral = Field(
        default="unrestricted",
        description="私聊/受信任后台会话的 agy 执行模式（默认 unrestricted 无限制，自动使用 --dangerously-skip-permissions 放行全部工具与 MCP；可选 plan / accept-edits / auto）",
    )
    group_execution_mode: AgyGroupModeLiteral = Field(
        default="unrestricted",
        description="群聊会话的 agy 执行模式（默认 unrestricted 无限制；如需隔离可设为 plan 并关闭 allow_dangerous_skip_permissions、开启 group_sandbox）",
    )
    group_sandbox: bool = Field(
        default=False,
        description="群聊会话是否启用 --sandbox 终端沙箱隔离（默认 false，无限制模式；受限模式下建议开启）",
    )
    admin_sandbox: bool = Field(
        default=False,
        description="私聊/受信任后台会话是否启用 --sandbox",
    )
    allow_dangerous_skip_permissions: bool = Field(
        default=True,
        description="无限制模式开关（默认 true）：为非探针会话传递 --dangerously-skip-permissions，避免 headless 模式下新装 MCP 或工具被 auto 策略拦截；探针仍保持 plan + sandbox 隔离",
    )
    server_mode: AgyServerModeLiteral = Field(
        default="auto",
        description="CLI 语言服务连接模式：auto(默认自动)、shared(--server)、embedded(--no-server)",
    )
    transport: AgyTransportLiteral = Field(
        default="stream-json",
        description="非交互协议：stream-json(NDJSON 双向流，推荐且无 Windows 命令行长度限制) 或 json",
    )
    disable_slash_commands: bool = Field(
        default=False,
        description="是否禁用斜杠命令与 Skill 展开（默认 false，可在 print 模式下直接展开 /gemini-web-worker 等 Skill）",
    )
    workspace: str = Field(
        default="",
        description="agy.exe 工作目录；留空沿用当前进程目录",
    )
    extra_add_dirs: List[str] = Field(
        default_factory=list,
        description="额外通过 --add-dir 挂载的目录列表",
    )
    agent: str = Field(
        default="",
        max_length=120,
        description="可选：通过 --agent 指定的 CLI Agent 名称",
    )
    project: str = Field(
        default="",
        max_length=120,
        description="可选：通过 --project 指定的项目 ID 或名称",
    )
    timeout_seconds: float = Field(
        default=180.0,
        ge=5.0,
        le=1800.0,
        description="单次 agy 子进程执行总超时（秒）",
    )
    print_timeout_seconds: int = Field(
        default=180,
        ge=0,
        le=1800,
        description="传递给 --print-timeout 的 CLI 轮次限时（秒，0 表示不限）",
    )
    max_concurrent_processes: int = Field(
        default=3,
        ge=1,
        le=16,
        description="同时运行的 agy 子进程数量上限",
    )
    max_idle_sessions: int = Field(
        default=100,
        ge=10,
        le=2000,
        description="内存中保留的最大会话映射数（超出时淘汰最久未活跃的临时/非锁定会话）",
    )
    session_timeout_minutes: int = Field(
        default=30,
        ge=0,
        le=1440,
        description="临时会话空闲超时时间（分钟），0 表示不按时间清理",
    )
    auto_clean_temp_conversations: bool = Field(
        default=True,
        description="探针与临时工作会话结束后自动调用 agy conversations clean -y 清理磁盘记录",
    )
    persist_chat_conversations: bool = Field(
        default=True,
        description="普通群聊/私聊是否通过 --conversation 跨轮复用会话 ID",
    )
    enable_console_tools: bool = Field(
        default=False,
        description="是否通过 agy 的 qqbot MCP (qqbot_cli_call / qqbot_worker_delegate) 与已安装 MCP 接入 QQBot 主控制台工具协议与子代理调度；关闭时保持直出与群聊禁 MCP 隔离策略",
    )
    allow_all_mcps_for_trusted: bool = Field(
        default=True,
        description="对主人对话、私聊与受信任后台任务自动放行本机已安装的全部 MCP（如 gemini-web-mcp、bilibili-mcp、gflow、浏览器等）；普通群友仍严格按 group_allowed_mcps 受控",
    )
    group_allowed_mcps: List[str] = Field(
        default_factory=lambda: ["qqbot", "gemini-web-mcp"],
        description="普通群友触发的群聊会话允许调用的 MCP 服务白名单（仍禁止群聊执行本地命令与改写文件）",
    )
    persistent_stream_session: bool = Field(
        default=False,
        description="是否对持久聊天会话复用长驻 stream-json 子进程，消除每轮冷启动与 MCP 重复拉起开销",
    )
    direct_deterministic_commands: bool = Field(
        default=True,
        description="是否在 agy_cli 后端下对确定性只读系统命令（/help、/status、/skills、/boost、/memory、/tasks、/media 及命令报错）直接交付，跳过主代理 LLM 复核等待",
    )
    mcp_servers_hint: List[str] = Field(
        default_factory=lambda: ["qqbot", "gemini-web-mcp"],
        description="probe 自检时重点核验是否已启用的 MCP 服务名",
    )
    default_json_schema: str = Field(
        default="",
        description="可选：默认结构化输出 JSON Schema（内联 JSON 对象或文件路径）",
    )
    settings_json: str = Field(
        default="",
        description="可选：仅本次会话生效的 --settings（内联 JSON 对象或文件路径，绝不落盘修改全局配置）",
    )
    group_settings_json: str = Field(
        default="",
        description="可选：群聊专用 --settings 覆盖（将与内置 strict/deny 安全策略合并，无法在 plan/探针模式下放宽 toolPermission）",
    )
    model_aliases: Dict[str, str] = Field(
        default_factory=lambda: {
            "flash_lite": "gemini-4-hydrogen-low",
            "flash": "gemini-4-hydrogen-medium",
            "pro": "gemini-4-neon-high",
        },
        description="模型档位别名映射（供 model_routing 与 /model 切换使用）",
    )

    @model_validator(mode="after")
    def _validate_inline_json_fields(self) -> "AgyCliConfig":
        for field_name in ("default_json_schema", "settings_json", "group_settings_json"):
            raw = str(getattr(self, field_name) or "").strip()
            if raw.startswith(("{", "[")):
                try:
                    parsed = json.loads(raw)
                except ValueError as exc:
                    raise ValueError(f"agy_cli.{field_name} 不是合法 JSON 对象: {exc}") from exc
                if not isinstance(parsed, dict):
                    raise ValueError(f"agy_cli.{field_name} 内联 JSON 必须是对象 ({{...}})。")
        return self
