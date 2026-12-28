# -*- coding: utf-8 -*-
"""QQBot v6.0 Built-in Plugin: Gemini Web Worker (`gemini-web-mcp`).

Brings the full `gemini-web-worker` workflow directly into QQ group & private chats:
- `/worker status` — 检查守护、登录态、槽位与 gdrive 状态
- `/worker login` — 打开内置 WebView2 浏览器登录 / 处理验证码
- `/worker ask [--mode task|agent|...] [--keep] [--drive auto|force|off] <内容>` — 派发任务（默认落盘 SHA-256 后自动删远端防崩溃）
- `/worker send <conv_id> <追问>` — 在保留上下文的会话中多轮追问
- `/worker list` — 列出并发槽位与近期会话
- `/worker policy <conv_id> <keep|drop>` — 切换上下文保留/回收策略
- `/worker del <conv_id>` — 立即删除远端对话释放资源
- `/worker drive <GWM-标签|链接|file_id>` — 回收 Google Drive 大输出产物
"""
from __future__ import annotations

import asyncio
import shlex
from typing import Any, Dict, List, Optional

from gemini_web_worker_config import GeminiWebWorkerConfig
from plugin_system import BasePlugin, PluginContext, PluginEvent, PluginManifest, PluginResponse
from providers.gemini_web_worker import GeminiWebWorkerBridge, extract_worker_output


def _run_coro(coro):
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    import concurrent.futures

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(lambda: asyncio.run(coro)).result(timeout=240)


def _call_bridge(bridge: GeminiWebWorkerBridge, coro_fn):
    """Run a bridge coroutine on a fresh loop and close its aiohttp session before exit."""
    async def _wrapped():
        try:
            return await coro_fn()
        finally:
            await bridge.aclose()
    return _run_coro(_wrapped())


def _format_usage() -> str:
    return (
        "Gemini Web Worker 用法：\n"
        "• /worker status — 查看守护/登录/槽位/gdrive 状态\n"
        "• /worker login — 打开内置 WebView2 浏览器登录或过验证\n"
        "• /worker ask [--mode task|agent|pro|flash|thinking|deep_research|canvas] [--model auto|neon|helium] [--keep] [--drive auto|force|off] [--attach 文件] [--image 图片] <内容>\n"
        "• /worker send <conv_id> <追问内容>\n"
        "• /worker list — 查看并行会话列表\n"
        "• /worker policy <conv_id> <keep|drop> — 切换上下文保留/自动删除\n"
        "• /worker del <conv_id> — 删除远端对话防崩溃\n"
        "• /worker drive <GWM-标签|Drive链接|file_id> — 回收大输出产物"
    )


def _parse_ask_args(tokens: List[str]) -> tuple[Dict[str, Any], str]:
    opts: Dict[str, Any] = {"mode": None, "model": None, "keep": False, "drive": None, "attachments": [], "images": []}
    prompt_parts: List[str] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok == "--mode" and i + 1 < len(tokens):
            opts["mode"] = tokens[i + 1]
            i += 2
            continue
        if tok == "--model" and i + 1 < len(tokens):
            opts["model"] = tokens[i + 1]
            i += 2
            continue
        if tok == "--drive" and i + 1 < len(tokens):
            opts["drive"] = tokens[i + 1]
            i += 2
            continue
        if tok == "--attach" and i + 1 < len(tokens):
            opts["attachments"].append(tokens[i + 1])
            i += 2
            continue
        if tok == "--image" and i + 1 < len(tokens):
            opts["images"].append(tokens[i + 1])
            i += 2
            continue
        if tok == "--keep":
            opts["keep"] = True
            i += 1
            continue
        prompt_parts.extend(tokens[i:])
        break
    return opts, " ".join(prompt_parts).strip()


class WebWorkerPlugin(BasePlugin):
    manifest = PluginManifest(
        plugin_id="gemini_web_worker",
        name="Gemini Web Worker 并发任务桥接",
        version="6.0.0",
        author="QQBot Team",
        description="集成 gemini-web-mcp：支持类人类键入、任务模式切换、并发槽位调度、防崩溃远端删除与 Google Drive 大输出回收。",
        commands=["worker"],
        permissions=["task"],
        default_enabled=True,
        builtin=True,
    )

    def on_load(self, ctx: PluginContext, settings: Optional[Dict[str, Any]] = None) -> None:
        super().on_load(ctx, settings)
        cfg_raw = settings if isinstance(settings, dict) else {}
        try:
            self._cfg = GeminiWebWorkerConfig.model_validate(cfg_raw)
        except Exception:
            self._cfg = GeminiWebWorkerConfig()
        self._bridge = GeminiWebWorkerBridge(self._cfg)

    def _allowed(self, event: PluginEvent) -> bool:
        if not event.is_group or not self._cfg.admin_only_in_group:
            return True
        if event.is_master:
            return True
        return str(event.sender_role or "").lower() in ("owner", "admin")

    def on_command(self, cmd: str, args: str, event: PluginEvent) -> Optional[PluginResponse]:
        if cmd != "worker":
            return None
        if not self._cfg.enabled:
            return PluginResponse(True, "Gemini Web Worker 插件当前已停用。", True)

        raw = args.strip()
        if not raw or raw in ("help", "-h", "--help"):
            return PluginResponse(True, _format_usage(), True)

        parts = raw.split(None, 1)
        sub = parts[0].lower()
        rest = parts[1].strip() if len(parts) > 1 else ""

        if sub == "status":
            try:
                data = _call_bridge(self._bridge, lambda: self._bridge.health(auto_start=False))
                if not data.get("daemon_running", data.get("ok") and "data" in data):
                    msg = (
                        f"Web Worker 守护：未启动（二进制：{'已找到' if data.get('binary') else '缺失'}）\n"
                        f"数据目录：{data.get('data_dir')}\n"
                        "派发任务时会自动无窗口拉起；首次使用请先执行 /worker login。"
                    )
                    return PluginResponse(True, msg, True)
                snap = data.get("data") or {}
                login_txt = "已登录" if snap.get("logged_in") else "未登录（请 /worker login）"
                msg = (
                    f"Web Worker 守护：在线 ({snap.get('bridge_url')})\n"
                    f"登录态：{login_txt}\n"
                    f"槽位：{snap.get('live_slots_used', 0)}/{snap.get('max_concurrency', 3)} | "
                    f"保留：{snap.get('kept_conversations', 0)} | 已删：{snap.get('deleted_conversations', 0)}\n"
                    f"Google Drive：{'可用' if snap.get('drive_available') else '不可用'}"
                )
                return PluginResponse(True, msg, True)
            except Exception as exc:
                return PluginResponse(True, f"查询 Web Worker 状态失败：{exc}", True)

        if not self._allowed(event):
            return PluginResponse(True, "群聊中执行 /worker 变更/派发指令需要管理员或主人权限。", True)

        try:
            if sub == "login":
                _call_bridge(self._bridge, lambda: self._bridge.focus_conversation("__login__"))
                return PluginResponse(True, "已在宿主机弹出 Gemini Web 内置浏览器登录窗口，请手动完成登录或验证。", True)

            if sub == "list":
                res = _call_bridge(self._bridge, lambda: self._bridge.list_conversations())
                items = res.get("data") or []
                if not items:
                    return PluginResponse(True, "当前没有记录的 Gemini Web Worker 会话。", True)
                lines = [f"Gemini Web Worker 会话（共 {len(items)} 条，展示前 10 条）："]
                for r in items[:10]:
                    flag = "保留" if r.get("keep_context") else "单次自动删"
                    lines.append(f"• {r.get('conv_id')} [{r.get('state')}] ({flag}) {str(r.get('title') or '')[:24]}")
                return PluginResponse(True, "\n".join(lines), True)

            if sub == "ask":
                try:
                    tokens = shlex.split(rest)
                except ValueError:
                    tokens = rest.split()
                opts, prompt = _parse_ask_args(tokens)
                if not prompt:
                    return PluginResponse(True, "用法：/worker ask [--mode task|agent] [--keep] [--drive auto|force|off] <内容>", True)
                res = _call_bridge(
                    self._bridge,
                    lambda: self._bridge.submit_subtask(
                        prompt,
                        title=f"qq:{event.scope[:24]}",
                        task_mode=opts["mode"],
                        model=opts["model"],
                        attachments=opts["attachments"] or None,
                        images=opts["images"] or None,
                        keep_context=bool(opts["keep"]),
                        drive_output=opts["drive"],
                        wait=True,
                    ),
                )
                rec = res.get("data") or {}
                reply = extract_worker_output(rec)
                cid = rec.get("conv_id") or ""
                tail = f"\n\n[conv_id={cid} | state={rec.get('state')} | {'已保留上下文' if rec.get('keep_context') else '已回收/自动清理'}]"
                if len(reply) > 1600:
                    reply = reply[:1600] + "\n…（长内容已完整落盘或导出 Drive）"
                return PluginResponse(True, (reply or "任务已提交但未返回文本。") + tail, True)

            if sub == "send":
                sp = rest.split(None, 1)
                if len(sp) < 2:
                    return PluginResponse(True, "用法：/worker send <conv_id> <追问内容>", True)
                res = _call_bridge(self._bridge, lambda: self._bridge.send_followup(sp[0], sp[1], wait=True))
                rec = res.get("data") or {}
                reply = str(rec.get("latest_response") or "").strip()
                if len(reply) > 1600:
                    reply = reply[:1600] + "\n…（已截断）"
                return PluginResponse(True, reply or f"已追问 {sp[0]}（state={rec.get('state')}）。", True)

            if sub == "policy":
                sp = rest.split(None, 1)
                if len(sp) < 2 or sp[1].lower() not in ("keep", "drop", "true", "false"):
                    return PluginResponse(True, "用法：/worker policy <conv_id> <keep|drop>", True)
                keep = sp[1].lower() in ("keep", "true")
                _call_bridge(self._bridge, lambda: self._bridge.set_context_policy(sp[0], keep, auto_delete_on_collect=not keep))
                return PluginResponse(True, f"已将 {sp[0]} 设为：{'保留上下文' if keep else '落盘后自动删除远端'}。", True)

            if sub in ("del", "delete"):
                if not rest:
                    return PluginResponse(True, "用法：/worker del <conv_id>", True)
                _call_bridge(self._bridge, lambda: self._bridge.delete_conversation(rest))
                return PluginResponse(True, f"已请求删除远端对话：{rest}", True)

            if sub == "drive":
                if not rest:
                    return PluginResponse(True, "用法：/worker drive <GWM-标签|Drive链接|file_id>", True)
                if rest.startswith("http"):
                    res = _call_bridge(self._bridge, lambda: self._bridge.drive_collect(drive_url=rest))
                elif rest.startswith("GWM-"):
                    res = _call_bridge(self._bridge, lambda: self._bridge.drive_collect(artifact_tag=rest))
                else:
                    res = _call_bridge(self._bridge, lambda: self._bridge.drive_collect(file_id=rest))
                dref = res.get("data") or {}
                preview = str(res.get("preview") or "").strip()[:600]
                return PluginResponse(
                    True,
                    f"已回收 Drive 文件：{dref.get('name')} ({dref.get('size_bytes', 0)} B)\n路径：{dref.get('local_path')}\n{preview}",
                    True,
                )

            return PluginResponse(True, _format_usage(), True)
        except Exception as exc:
            return PluginResponse(True, f"Web Worker 操作失败：{exc}", True)
