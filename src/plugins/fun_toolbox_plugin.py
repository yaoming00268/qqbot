# -*- coding: utf-8 -*-
"""QQBot v2.1 Built-in Plugin: Fun Interactive Toolbox (fun_toolbox_plugin.py).

Commands:
- /roll [NdM+K] (e.g., /roll 2d6+3, /roll d100)
- /choose <选项1> <选项2> ...
- /fortune (deterministic daily fortune per user)
- /poll <标题> | <选项1> | <选项2> ...
- /vote <选项编号>
"""
from __future__ import annotations

from datetime import datetime
import hashlib
import random
import re
import time
from typing import Any, Dict, List, Optional

from plugin_system import BasePlugin, PluginContext, PluginEvent, PluginManifest, PluginResponse


_DICE_RE = re.compile(r"^\s*(\d{0,2})d(\d{1,4})([+-]\d{1,4})?\s*$", re.I)

_FORTUNE_LEVELS = (
    ("大吉", "诸事顺手，适合开新坑或解决卡了很久的难题。"),
    ("中吉", "节奏平稳，下午灵感比上午更稳。"),
    ("小吉", "小确幸居多，别给自己塞太满的待办。"),
    ("吉", "按部就班就很稳，适合整理资料和摸鱼充电。"),
    ("末吉", "别急着做大决定，先吃顿好的再说。"),
)
_LUCKY_ITEMS = ("冰美式", "降噪耳机", "机械键盘", "薄荷糖", "热乌龙茶", "便签本", "晴天窗边位")


class FunToolboxPlugin(BasePlugin):
    manifest = PluginManifest(
        plugin_id="fun_toolbox",
        name="群聊互动娱乐工具箱",
        version="2.1.0",
        description="提供 TRPG 掷骰（/roll）、帮选（/choose）、今日运势（/fortune）与群内实时投票（/poll /vote）。",
        commands=["roll", "choose", "fortune", "poll", "vote"],
        permissions=["interactive"],
        default_enabled=True,
        builtin=True,
    )

    def on_load(self, ctx: PluginContext, settings: Optional[Dict[str, Any]] = None) -> None:
        super().on_load(ctx, settings)
        self._polls: Dict[str, Dict[str, Any]] = {}

    def on_command(self, cmd: str, args: str, event: PluginEvent) -> Optional[PluginResponse]:
        if cmd == "roll":
            expr = args.strip() or "1d100"
            m = _DICE_RE.match(expr)
            if not m:
                return PluginResponse(True, "骰子格式：`/roll 1d100` 或 `/roll 2d6+3`。", True)
            count = max(1, min(20, int(m.group(1) or "1")))
            sides = max(2, min(1000, int(m.group(2))))
            mod = int(m.group(3) or "0")
            rolls = [random.randint(1, sides) for _ in range(count)]
            total = sum(rolls) + mod
            detail = " + ".join(str(x) for x in rolls)
            mod_str = f" {mod:+d}" if mod else ""
            who = event.sender_name or event.user_id or "你"
            return PluginResponse(True, f"🎲 {who} 掷出了 {count}d{sides}{mod_str} = [{detail}]{mod_str} → **{total}**", True)

        if cmd == "choose":
            options = [x.strip() for x in re.split(r"[\s|｜,，、]+", args.strip()) if x.strip()]
            if len(options) < 2:
                return PluginResponse(True, "至少给两个选项吧，比如 `/choose 拉面 烤肉 披萨`。", True)
            pick = random.choice(options)
            return PluginResponse(True, f"我选「{pick}」，不许反悔。", True)

        if cmd == "fortune":
            day_key = datetime.fromtimestamp(event.timestamp or time.time()).strftime("%Y-%m-%d")
            seed = f"{event.user_id or event.sender_name or 'guest'}|{day_key}"
            digest = int(hashlib.sha256(seed.encode("utf-8")).hexdigest()[:8], 16)
            level, desc = _FORTUNE_LEVELS[digest % len(_FORTUNE_LEVELS)]
            lucky = _LUCKY_ITEMS[(digest >> 4) % len(_LUCKY_ITEMS)]
            score = 62 + (digest % 38)
            who = event.sender_name or "你"
            return PluginResponse(
                True,
                f"🏮 {who} 今日运势（{day_key}）：【{level} · {score}分】\n{desc} 今日幸运物：{lucky}。",
                True,
            )

        if cmd == "poll":
            parts = [p.strip() for p in re.split(r"[|｜]", args) if p.strip()]
            if len(parts) < 3:
                return PluginResponse(True, "用法：/poll <标题> | <选项1> | <选项2> [| 选项3...]", True)
            title, options = parts[0][:80], parts[1:9]
            self._polls[event.scope] = {
                "title": title,
                "options": options,
                "votes": {},  # user_id -> idx
                "created_at": event.timestamp or time.time(),
            }
            lines = [f"📊 发起投票：{title}"]
            for idx, opt in enumerate(options, 1):
                lines.append(f"  {idx}. {opt}")
            lines.append("发送 `/vote 编号` 参与投票。")
            return PluginResponse(True, "\n".join(lines), True)

        if cmd == "vote":
            poll = self._polls.get(event.scope)
            if not poll:
                return PluginResponse(True, "当前没有进行中的投票，先用 `/poll 标题 | 选项1 | 选项2` 发起一个吧。", True)
            if not args.strip().isdigit():
                return PluginResponse(True, "请输入选项编号，例如 `/vote 1`。", True)
            choice = int(args.strip()) - 1
            if choice < 0 or choice >= len(poll["options"]):
                return PluginResponse(True, f"编号超出范围，请选择 1~{len(poll['options'])}。", True)
            voter = event.user_id or event.sender_name or "anon"
            poll["votes"][voter] = choice
            counts = [0] * len(poll["options"])
            for v in poll["votes"].values():
                counts[v] += 1
            lines = [f"📊 投票更新：{poll['title']}（共 {len(poll['votes'])} 票）"]
            for idx, opt in enumerate(poll["options"], 1):
                lines.append(f"  {idx}. {opt} — {counts[idx - 1]} 票")
            return PluginResponse(True, "\n".join(lines), True)

        return None
