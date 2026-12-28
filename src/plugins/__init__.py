# -*- coding: utf-8 -*-
"""Official built-in extension plugins for QQBot v2.2."""
from __future__ import annotations

from plugins.reminder_plugin import ReminderPlugin
from plugins.group_digest_plugin import GroupDigestPlugin
from plugins.fun_toolbox_plugin import FunToolboxPlugin
from plugins.interest_radar_plugin import InterestRadarPlugin
from plugins.group_ops_plugin import GroupOpsPlugin
from plugins.web_worker_plugin import WebWorkerPlugin
from plugins.diagnostics_plugin import DiagnosticsPlugin
from plugins.prompt_inspector_plugin import PromptInspectorPlugin

BUILTIN_PLUGIN_CLASSES = (
    ReminderPlugin,
    GroupDigestPlugin,
    FunToolboxPlugin,
    InterestRadarPlugin,
    GroupOpsPlugin,
    WebWorkerPlugin,
    DiagnosticsPlugin,
    PromptInspectorPlugin,
)

__all__ = [
    "ReminderPlugin",
    "GroupDigestPlugin",
    "FunToolboxPlugin",
    "InterestRadarPlugin",
    "GroupOpsPlugin",
    "WebWorkerPlugin",
    "DiagnosticsPlugin",
    "PromptInspectorPlugin",
    "BUILTIN_PLUGIN_CLASSES",
]
