# -*- coding: utf-8 -*-
"""Configuration schema for the ported Gemini Web Worker (`gemini-web-mcp`) integration."""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


TaskModeLiteral = Literal[
    "default",
    "fast",
    "flash",
    "thinking",
    "pro",
    "task",
    "agent",
    "deep_research",
    "canvas",
]


class GeminiWebWorkerConfig(BaseModel):
    """Controls how QQBot dispatches tasks and chat sessions to `gemini-web-mcp`."""

    enabled: bool = Field(
        default=True,
        description="是否启用内置 /worker 指令与 Gemini Web Worker 桥接能力",
    )
    binary_path: str = Field(
        default="",
        description="gemini-web-mcp.exe 路径；留空则自动探测环境变量、skill 记录、%LOCALAPPDATA% 与 PATH",
    )
    data_dir: str = Field(
        default="",
        description="gemini-web-mcp 数据目录（daemon.json 位置）；留空跟随 GWM_DATA_DIR 或系统默认目录",
    )
    auto_start_daemon: bool = Field(
        default=True,
        description="派发任务时若后台守护未启动，是否自动无窗口拉起 daemon",
    )
    default_model: Literal["auto", "neon", "helium"] = Field(
        default="auto",
        description="默认模型服务路由（neon 偏向前端/视觉/创意，helium 偏向后端/推理/代码，auto 自动选择）",
    )
    default_task_mode: TaskModeLiteral = Field(
        default="task",
        description="默认网页端模式（task=输入框对话|任务切换，agent=侧栏 /agent）",
    )
    default_humanize_mode: Literal["none", "light", "natural"] = Field(
        default="light",
        description="提示词拟人改写档位（保留代码块、行内代码与 URL）",
    )
    default_typing_preset: Literal["paste", "natural", "careful", "brisk", "stealth"] = Field(
        default="paste",
        description="键入节奏预设（默认 paste 极速粘贴提交，也支持 natural/careful/brisk/stealth）",
    )
    default_keep_context: bool = Field(
        default=False,
        description="单次子任务默认是否保留远端上下文；false 表示落盘 SHA-256 后自动删除远端对话防崩溃",
    )
    default_auto_delete_on_collect: bool = Field(
        default=True,
        description="keep_context=false 时，成果落盘校验后是否自动删除远端对话",
    )
    default_drive_output: Literal["off", "auto", "force"] = Field(
        default="auto",
        description="长输出 Google Drive 回收策略（自动注入 [GWM-<subtask_id>] 标记）",
    )
    drive_export_format: str = Field(
        default="md",
        min_length=1,
        max_length=16,
        description="Google Drive 默认导出格式（md/txt/csv/pdf）",
    )
    max_concurrency: int = Field(
        default=3,
        ge=1,
        le=8,
        description="并发对话槽位上限（与 gemini-web-mcp 对齐）",
    )
    request_timeout_seconds: float = Field(
        default=180.0,
        ge=10.0,
        le=1800.0,
        description="单次子任务等待与桥接请求超时（秒）",
    )
    admin_only_in_group: bool = Field(
        default=True,
        description="群聊中使用 /worker 派发或删除操作时是否仅限管理员/主人",
    )
