# -*- coding: utf-8 -*-
"""QQBot v2.2 Built-in Plugin: Group Operations & Community Automation (group_ops_plugin.py).

Commands:
- /checkin | /打卡
- /rank | /活跃榜
- /opsreport | /运营日报
- /welcome [on|off|模板内容] | /欢迎语 [开启|关闭|模板内容]
"""
from __future__ import annotations

import logging
from typing import Any, Dict, Optional

from plugin_system import BasePlugin, PluginContext, PluginEvent, PluginManifest, PluginResponse

logger = logging.getLogger("GroupOpsPlugin")


class GroupOpsPlugin(BasePlugin):
    manifest = PluginManifest(
        plugin_id="group_ops",
        name="群运营与社区自动化",
        version="2.2.0",
        description="群聊活跃统计、每日打卡连胜、活跃榜、新人欢迎、复读跟风与群运营日报",
        commands=("checkin", "打卡", "rank", "活跃榜", "opsreport", "运营日报", "welcome", "欢迎语"),
        permissions=["group_ops", "storage", "graph", "message_observe"],
        default_enabled=True,
        builtin=True,
    )

    def on_load(self, ctx: PluginContext, settings: Optional[Dict[str, Any]] = None) -> None:
        old_store = getattr(self, "_store", None)
        if old_store is not None:
            try:
                old_store.close()
            except Exception:
                logger.debug("GroupOpsPlugin old store close failed", exc_info=True)
        super().on_load(ctx, settings)
        self._store = None

    def on_unload(self) -> None:
        if self._store is not None:
            try:
                self._store.close()
            finally:
                self._store = None

    def _ops(self):
        if self._store is None:
            from group_ops import GroupOpsStore
            self._store = GroupOpsStore(self.ctx.db_path)
        return self._store

    def get_prompt_hint(self, event: Optional[PluginEvent] = None) -> str:
        return "群运营命令：/打卡 /活跃榜 /运营日报 /欢迎语"

    def on_message(self, event: PluginEvent) -> Optional[PluginResponse]:
        if not event.is_group or not str(event.user_id or "").strip():
            return None
        store = self._ops()
        store.record_message(event.namespace, event.scope, event.user_id, event.sender_name)
        gcfg = store.get_group_settings(event.namespace, event.scope)
        if gcfg.get("repeat_chain_enabled"):
            echo = store.check_repeat_chain(
                event.scope,
                event.text,
                event.user_id,
                threshold=int(gcfg.get("repeat_threshold") or 3),
            )
            if echo:
                return PluginResponse(handled=True, reply_text=echo, stop_propagation=True)
        return None

    def on_group_join(self, event: PluginEvent) -> Optional[PluginResponse]:
        if not event.is_group or not str(event.user_id or "").strip():
            return None
        store = self._ops()
        gcfg = store.get_group_settings(event.namespace, event.scope)
        if not gcfg.get("welcome_enabled", True):
            return None
        tpl = str(
            gcfg.get("welcome_template")
            or self.settings.get("welcome_template")
            or "欢迎 {user_name} 加入本群！发 /help 可以看我都会些什么~"
        )
        uname = str(event.sender_name or event.user_id).strip()
        msg = tpl.replace("{user_name}", uname).replace("{user_id}", str(event.user_id)).replace("{scope}", str(event.scope))
        store.record_welcome(event.namespace, event.scope, event.user_id, uname, msg)
        try:
            from memory_graph import MemoryGraph
            mg = MemoryGraph(self.ctx.db_path)
            mg.upsert_node(event.namespace, event.scope, f"person:{event.user_id}", kind="person", label=uname, summary="新入群成员")
        except Exception as exc:
            logger.warning("入群成员写入 MemoryGraph 失败 (scope=%s, user=%s): %s", event.scope, event.user_id, exc)
        return PluginResponse(handled=True, reply_text=msg, stop_propagation=True)

    def on_command(self, cmd: str, args: str, event: PluginEvent) -> Optional[PluginResponse]:
        store = self._ops()
        c = cmd.lower()
        arg = str(args or "").strip()

        if c in ("checkin", "打卡"):
            res = store.checkin(event.namespace, event.scope, event.user_id or "guest", event.sender_name)
            who = res.get("sender_name") or event.user_id
            if res["already_checked"]:
                return PluginResponse(
                    handled=True,
                    reply_text=f"{who} 今天已经打过卡啦~ 当前连续打卡 {res['streak_days']} 天（累计 {res['total_checkins']} 次）。",
                    stop_propagation=True,
                )
            return PluginResponse(
                handled=True,
                reply_text=f"{who} 打卡成功！连续打卡 {res['streak_days']} 天（累计 {res['total_checkins']} 次）。",
                stop_propagation=True,
            )

        if c in ("rank", "活跃榜"):
            lb = store.leaderboard(event.namespace, event.scope, limit=8)
            msgs = lb.get("by_messages") or []
            streaks = lb.get("by_streak") or []
            if not msgs and not streaks:
                return PluginResponse(handled=True, reply_text="当前群聊暂无活跃统计数据，大家多聊几句或试试 /打卡 吧~", stop_propagation=True)
            lines = ["【本群活跃与打卡榜】"]
            for idx, m in enumerate(msgs[:5], 1):
                name = m.get("sender_name") or m.get("user_id")
                lines.append(f"{idx}. {name} · 发言 {m.get('msg_count', 0)} 条 · 活跃 {m.get('active_days', 0)} 天")
            if streaks:
                top_s = streaks[0]
                lines.append(f"连续打卡王：{top_s.get('sender_name') or top_s.get('user_id')}（{top_s.get('streak_days', 0)} 天）")
            return PluginResponse(handled=True, reply_text="\n".join(lines), stop_propagation=True)

        if c in ("opsreport", "运营日报"):
            rep = store.generate_daily_report(event.namespace, event.scope, data_dir=self.ctx.data_dir)
            return PluginResponse(handled=True, reply_text=rep["report_text"], stop_propagation=True)

        if c in ("welcome", "欢迎语"):
            if not arg:
                gcfg = store.get_group_settings(event.namespace, event.scope)
                state = "开启" if gcfg.get("welcome_enabled", True) else "关闭"
                tpl = gcfg.get("welcome_template") or "(使用全局默认模板)"
                return PluginResponse(handled=True, reply_text=f"新人欢迎当前：{state}\n模板：{tpl}", stop_propagation=True)
            if not event.is_group:
                return PluginResponse(handled=True, reply_text="仅群聊支持修改入群欢迎语设置。", stop_propagation=True)
            role = str(getattr(event, "sender_role", "") or "").lower()
            if not (event.is_master or role in ("owner", "admin")):
                return PluginResponse(handled=True, reply_text="仅主人、群主或管理员可修改本群欢迎语设置。", stop_propagation=True)
            low = arg.lower()
            if low in ("on", "开启", "enable"):
                store.update_group_settings(event.namespace, event.scope, welcome_enabled=True)
                return PluginResponse(handled=True, reply_text="已开启本群新人入群欢迎。", stop_propagation=True)
            if low in ("off", "关闭", "disable"):
                store.update_group_settings(event.namespace, event.scope, welcome_enabled=False)
                return PluginResponse(handled=True, reply_text="已关闭本群新人入群欢迎。", stop_propagation=True)
            store.update_group_settings(event.namespace, event.scope, welcome_enabled=True, welcome_template=arg)
            return PluginResponse(handled=True, reply_text=f"已更新本群新人欢迎模板：{arg}", stop_propagation=True)

        return None
