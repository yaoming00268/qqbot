# -*- coding: utf-8 -*-
"""Built-in Plugin: Unified Prompt & Persona State Inspector (`/promptinfo`)."""
from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any, Dict, Optional

from plugin_system import BasePlugin, PluginEvent, PluginManifest, PluginResponse


class PromptInspectorPlugin(BasePlugin):
    manifest = PluginManifest(
        plugin_id="prompt_inspector",
        name="统一提示词与人设检查器",
        version="1.0.0",
        author="QQBot Team",
        description="提供 /promptinfo 查看当前生效人设、统一提示词摘要与一致性哈希。",
        commands=["promptinfo"],
        permissions=[],
        default_enabled=True,
        builtin=True,
    )

    def _resolve_home(self) -> Path:
        if self.ctx is not None and getattr(self.ctx, "data_dir", None):
            candidate = Path(self.ctx.data_dir).parent
            if (candidate / "personas.yaml").is_file() or (candidate / "config.yaml").is_file():
                return candidate
        return Path.cwd()

    def _inspect(self) -> Dict[str, Any]:
        from config import AppConfig
        from persona_manager import PersonaManager
        from prompt_builder import compose_system_prompt

        home = self._resolve_home()
        personas_path = home / "personas.yaml"
        mgr = PersonaManager(str(personas_path)) if personas_path.is_file() else PersonaManager()
        active = mgr.get_active_persona()

        cfg_path = home / "config.yaml"
        bot_cfg = None
        if cfg_path.is_file():
            try:
                bot_cfg = AppConfig.load(str(cfg_path), create=False).bot
            except Exception:
                bot_cfg = None

        composed = compose_system_prompt(
            base_prompt=active.prompt,
            max_reply_length=getattr(bot_cfg, "max_reply_length", 1200),
            enable_action_descriptions=getattr(bot_cfg, "enable_action_descriptions", True),
            bot_names=[active.name],
            bot_name=str(getattr(bot_cfg, "bot_name", "") or ""),
            reply_char_limit=int(getattr(bot_cfg, "reply_char_limit", 0) or 0),
            protocol_mode="console",
            compact=True,
        )
        return {
            "active_persona": active.name,
            "persona_id": active.id,
            "base_chars": len(active.prompt),
            "composed_chars": len(composed),
            "composed_sha256": hashlib.sha256(composed.encode("utf-8")).hexdigest()[:12],
            "total_presets": len(mgr.presets),
            "action_descriptions": getattr(bot_cfg, "enable_action_descriptions", True),
        }

    def get_tools(self) -> Dict[str, Dict[str, Any]]:
        return {
            "inspect_prompt_state": {
                "description": "返回当前激活人设与统一合成提示词的元信息与哈希",
                "handler": lambda **_: self._inspect(),
            }
        }

    def on_command(self, cmd: str, args: str, event: PluginEvent) -> Optional[PluginResponse]:
        if cmd != "promptinfo":
            return None
        try:
            info = self._inspect()
            return PluginResponse(
                True,
                (
                    f"当前人设：【{info['active_persona']}】 (共 {info['total_presets']} 套预设)\n"
                    f"基础设定 {info['base_chars']} 字 | 统一合成 {info['composed_chars']} 字 | 校验 #{info['composed_sha256']}"
                ),
                True,
            )
        except Exception as exc:
            return PluginResponse(True, f"读取提示词状态失败：{exc}", True)
