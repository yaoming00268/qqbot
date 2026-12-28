# -*- coding: utf-8 -*-
"""
Skill Registry and Execution Manager.
Provides skill registration, prompt injection formatting,
JSON decision parsing, and asynchronous execution.
"""

from __future__ import annotations
import json
import logging
import re
from typing import Any, Dict, List, Optional, Tuple

from skills.base import BaseSkill, SkillContext, SkillResult
from skills.media_skills import SendImageSkill, SendVideoSkill
from skills.file_skills import SendFileSkill
from skills.web_skills import WebSearchSkill
from skills.task_skills import RunTaskSkill
from skills.slang_skills import GroupSlangSkill
from skills.image_generation import GenerateImageSkill
from skills.video_generation import GenerateVideoSkill

logger = logging.getLogger("SkillManager")


class SkillManager:
    """技能与插件管理器"""

    def __init__(self):
        self._skills: Dict[str, BaseSkill] = {}
        self._register_default_skills()

    def _register_default_skills(self):
        """注册内置默认技能"""
        self.register(SendImageSkill())
        self.register(SendVideoSkill())
        self.register(SendFileSkill())
        self.register(WebSearchSkill())
        self.register(RunTaskSkill())
        self.register(GroupSlangSkill())
        self.register(GenerateImageSkill())
        self.register(GenerateVideoSkill())

    def register(self, skill: BaseSkill):
        """注册技能"""
        self._skills[skill.name] = skill
        logger.debug(f"已注册技能: {skill.name} ({skill.display_name})")

    def get_skill(self, name: str) -> Optional[BaseSkill]:
        """获取指定名称的技能"""
        return self._skills.get(name)

    def list_skills(self) -> List[BaseSkill]:
        """获取所有已注册的技能列表"""
        return list(self._skills.values())

    def format_prompt_skills(self) -> str:
        """生成供系统提示词与决策提示词注入的技能说明与调用规范"""
        lines = [
            "【可用工具与扩展技能 (Skill Tools)】",
            "你具备直接调用以下技能工具的能力，可以直接执行发图、发文件、网络搜索等操作："
        ]
        for s in self._skills.values():
            lines.append(s.to_prompt_doc())

        lines.extend([
            "",
            "【随手可用的本领与工具】：",
            "1. 你自己就能搜图、发图、传文件和查资料，想发图或对方想要图时直接用对应工具就行。",
            "2. 对方想要图片、立绘、壁纸、照片、文件或视频时，在 JSON 里顺手调用对应 skill，例如：",
            '   {"should_reply": true, "action": "skill", "skill": "send_image", "params": {"query": "初雪樱 玉树樱 立绘"}, "reply": ""}',
            "   或者边搭话边调用：",
            '   {"should_reply": true, "action": "quote", "reply": "", "skill": "send_image", "params": {"query": "初雪樱 玉树樱 立绘"}}',
            "3. 想查新鲜事或核实不确定的消息时用 web_search，拿到的真实结果才算数。",
            "   群里已经熟知的黑话直接顺着意思聊就行，没见过的再用 group_slang 查一下。",
            "4. 调用 skill 时把 reply 留空（如果确实想顺嘴说一句，就用平时的口吻自然带过），让工具把成品直接发出来，不用念叨检索、下载或核对的过程。",
            "5. 平时闲聊不用动工具，action 设成 'none' 或 'quote' 直接回话就好。",
            "6. 找图和下载会有专门的帮手按原话去搜，保留大家原本的要求，不用自己多加尺寸或时长限制。",
            "7. 复杂一点的活可以交给 run_task，做好看清楚再发出来；忙的时候其他聊天照常进行。",
            "8. 趣味箱 (/roll /choose /fortune /poll /vote)、金句小结 (/quote /digest)、兴趣雷达 (/radar) 和提醒 (/remind 等) 已经有现成功能接管，平时聊天记住的人和事也会自动整理进记忆与通讯录。",
        ])
        return "\n".join(lines)

    def parse_skill_invocation(self, data: Any) -> Optional[Tuple[str, Dict[str, Any]]]:
        """
        从大模型的回复结构或解析后的字典中提取技能调用指令。
        返回: (skill_name, params) 或 None
        """
        if isinstance(data, dict):
            # 1. 直接字段 skill / params
            skill_name = data.get("skill")
            params = data.get("params") or {}
            if skill_name and str(skill_name).strip() in self._skills:
                if not isinstance(params, dict):
                    params = {"query": str(params)}
                return str(skill_name).strip(), params

            # 2. action 为技能名称
            action = str(data.get("action") or "").strip()
            if action in self._skills:
                return action, params

            # 3. media 字段声明
            media_spec = data.get("media")
            if isinstance(media_spec, dict) and media_spec.get("query"):
                kind = str(media_spec.get("kind") or "image").lower()
                s_name = "send_video" if kind == "video" else "send_image"
                return s_name, {"query": media_spec["query"], "count": media_spec.get("count", 1)}

            # 4. reply 文本中嵌入了技能标记 [skill:name,query="..."]
            reply_text = str(data.get("reply") or "")
            match = re.search(r"\[skill:([a-zA-Z0-9_-]+)(?:,(.*?))?\]", reply_text)
            if match:
                s_name = match.group(1).strip()
                if s_name in self._skills:
                    raw_args = match.group(2) or ""
                    # 解析简单键值对 query="xxx"
                    kv_match = re.search(r'query=["\'](.*?)["\']', raw_args)
                    q_val = kv_match.group(1) if kv_match else raw_args.strip()
                    return s_name, {"query": q_val}

        elif isinstance(data, str):
            # 尝试从字符串中提取
            match = re.search(r"\[skill:([a-zA-Z0-9_-]+)(?:,(.*?))?\]", data)
            if match:
                s_name = match.group(1).strip()
                if s_name in self._skills:
                    raw_args = match.group(2) or ""
                    kv_match = re.search(r'query=["\'](.*?)["\']', raw_args)
                    q_val = kv_match.group(1) if kv_match else raw_args.strip()
                    return s_name, {"query": q_val}

        return None

    async def execute_skill(
        self,
        name: str,
        params: Dict[str, Any],
        context: SkillContext
    ) -> SkillResult:
        """执行指定技能"""
        skill = self.get_skill(name)
        if not skill:
            return SkillResult(
                success=False,
                message=f"未找到名为「{name}」的技能",
                action_type="error"
            )

        try:
            logger.info(f"⚡ [SkillManager] 正在执行技能: {name}, 参数: {params}")
            return await skill.execute(params, context)
        except Exception as e:
            logger.error(f"[SkillManager] 执行技能 {name} 失败: {e}", exc_info=True)
            return SkillResult(
                success=False,
                message=f"执行技能异常: {e}",
                action_type="error"
            )


default_skill_manager = SkillManager()
