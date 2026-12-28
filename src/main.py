# -*- coding: utf-8 -*-
"""
Main Entry Point for QQ Bot + Antigravity Gemini Relay.
"""

from __future__ import annotations
import asyncio
import contextlib
import logging
import os
import sys

# 强制设置 Windows 终端标准流为 UTF-8，防止中文乱码
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

from config import AppConfig
from version import APP_VERSION
from antigravity_client import AntigravityClient
from model_backend import create_ai_client
from persona_manager import PersonaManager


def _close_log_handlers(log_dir):
    from logging.handlers import RotatingFileHandler
    from pathlib import Path
    target = (Path(log_dir) / "core_runtime.log").resolve()
    root_logger = logging.getLogger()
    for h in list(root_logger.handlers):
        if isinstance(h, RotatingFileHandler):
            with contextlib.suppress(OSError):
                if Path(getattr(h, "baseFilename", "")).resolve() == target:
                    root_logger.removeHandler(h)
                    h.close()
    try:
        from stability_guard import close_crash_diagnostics
        close_crash_diagnostics(log_dir)
    except Exception as exc:
        logging.getLogger("Main").debug("close_crash_diagnostics failed: %s", exc)


def setup_logging(*, log_dir="data/logs", install_files: bool = True, attach_runtime_log: bool = True):
    """统一配置全局及各子模块的控制台日志输出等级与崩溃诊断落盘"""
    from stability_guard import SafeStreamHandler, install_crash_diagnostics

    root_logger = logging.getLogger()
    root_logger.setLevel(logging.INFO)

    if not root_logger.handlers:
        handler = SafeStreamHandler(sys.stdout)
        handler.setLevel(logging.INFO)
        formatter = logging.Formatter("[%(levelname)s]\t(%(filename)s:%(lineno)d)%(funcName)s\t%(message)s")
        handler.setFormatter(formatter)
        root_logger.addHandler(handler)
    else:
        for h in root_logger.handlers:
            h.setLevel(logging.INFO)

    if install_files:
        install_crash_diagnostics(log_dir=log_dir, root_logger=root_logger, attach_runtime_log=attach_runtime_log)

    # 显式激活所有项目子模块日志输出
    for name in ("Main", "OneBotClient", "QQBot", "AntigravityClient", "GroupMemory", "ImageHandler", "NapCatManager"):
        sub_l = logging.getLogger(name)
        sub_l.setLevel(logging.INFO)


# Delay file/fault log creation until main() resolves --home / cwd so importing
# main never pollutes the caller's working directory.
setup_logging(install_files=False)
logger = logging.getLogger("Main")



def print_banner():
    banner = r"""
  ==============================================================
   ____    ____        ____          _   
  / __ \  / __ \      |  _ \        | |  
 | |  | || |  | |     | |_) |  ___  | |_ 
 | |  | || |  | |     |  _ <  / _ \ | __|
 | |__| || |__| |     | |_) || (_) || |_ 
  \___\_\ \___\_\     |____/  \___/  \__|
                                         
   Powered by Google Antigravity & Gemini 3.8
   Official QQ Bot SDK (qq-botpy)  |  v{version}
  ==============================================================
"""
    print(banner.format(version=APP_VERSION))


def check_configuration(config: AppConfig) -> bool:
    """检查配置完整性"""
    if not config.qq.appid or not config.qq.secret:
        logger.warning("=" * 60)
        logger.warning("⚠️  检测到尚未配置 QQ 机器人的 AppID 或 Secret！")
        logger.warning("请打开并编辑配置文件: config.yaml")
        logger.warning("1. 前往腾讯 QQ 开放平台: https://q.qq.com/#/apps/bot")
        logger.warning("2. 创建/选择机器人，在「开发设置」中获取 AppID 与 AppSecret")
        logger.warning("3. 填入 config.yaml 中的 qq.appid 与 qq.secret 字段")
        logger.warning("=" * 60)
        return False
    return True


async def diagnose_antigravity(ai_client: AntigravityClient) -> bool:
    """自检当前 AI 模型服务"""
    cls_name = type(ai_client).__name__
    backend = {
        "DeepSeekHarnessClient": "DeepSeek Harness",
        "OpenAICompatClient": "OpenAI-compatible",
        "GeminiWebWorkerClient": "Gemini Web Worker (gemini-web-mcp)",
        "AgyCliClient": "Antigravity CLI (agy)",
    }.get(cls_name, "Antigravity")
    logger.info("正在自检 %s 模型服务...", backend)
    ok, msg = await ai_client.probe(timeout=15.0)
    if not ok:
        logger.error("%s 服务自检失败: %s", backend, msg)
        return False

    logger.info("%s 服务自检成功: %s", backend, msg)
    return True


def _parse_cli_args(argv=None):
    import argparse
    parser = argparse.ArgumentParser(prog="qqbot", description="QQBot Core Entry Point")
    parser.add_argument("--home", default="", help="工作目录（默认当前目录）")
    parser.add_argument("--config", default="config.yaml", help="配置文件路径（默认 config.yaml）")
    parser.add_argument("--version", "-V", action="store_true", help="显示版本号并退出")
    parser.add_argument("--check", action="store_true", help="仅检查配置加载与环境后退出")
    return parser.parse_args(argv)


def main(argv=None):
    import signal
    import threading
    import time
    from pathlib import Path
    from process_lifecycle import remove_core_pid, write_core_pid
    core_started_at = time.time()
    args = _parse_cli_args(argv)
    if args.version:
        print(APP_VERSION)
        return 0
    if args.home:
        from runtime_paths import configure_runtime
        core_home = str(configure_runtime(args.home))
    elif os.environ.get("QQBOT_HOME", "").strip():
        from runtime_paths import configure_runtime
        core_home = str(configure_runtime(os.environ["QQBOT_HOME"].strip()))
    else:
        core_home = os.getcwd()
    log_dir = Path(core_home) / "data/logs"
    supervised_by_rust = os.environ.get("QQBOT_SUPERVISED_BY_RUST") == "1"
    setup_logging(log_dir=log_dir, install_files=True, attach_runtime_log=not supervised_by_rust)
    print_banner()
    sys.stdout.flush()

    # 1. 加载配置
    config_file = args.config or "config.yaml"
    try:
        config = AppConfig.load(config_file)
        logger.info(f"配置文件已加载: {os.path.abspath(config_file)}")
        if args.check:
            logger.info("配置检查通过 (backend=%s, mode=%s, version=%s)", config.model_backend.backend, config.bot.mode, APP_VERSION)
            return 0

        run_mode = (config.bot.mode or "official").lower()
        # Rust supervisor owns data/core_runtime.json so restarts never leave gaps or clobber supervisor PID.
        if not supervised_by_rust:
            write_core_pid(core_home, mode=run_mode)
        stop_signal_event = threading.Event()
        stop_wake_event = threading.Event()
        stop_watcher_done = threading.Event()
        stop_reason = {"value": None}
        active_stoppers = []

        def _dispatch_stop_callbacks():
            logger.info("收到系统终止信号 (%s)，正在协调退出全部通道...", stop_reason["value"])
            for cb in list(active_stoppers):
                try:
                    cb()
                except Exception as exc:
                    logger.warning("终止回调执行异常: %s", exc)

        def _handle_termination_signal(signum, _frame):
            # Signal handlers must remain lock-free; never log or run callbacks directly here.
            if stop_signal_event.is_set():
                return
            stop_reason["value"] = signum
            stop_signal_event.set()
            stop_wake_event.set()

        for sig_name in ("SIGTERM", "SIGBREAK"):
            sig = getattr(signal, sig_name, None)
            if sig is not None:
                with contextlib.suppress(OSError, ValueError):
                    signal.signal(sig, _handle_termination_signal)

        stop_file = os.environ.get("QQBOT_STOP_FILE", "").strip()

        def _watch_stop_events():
            poll_interval = 0.25 if (supervised_by_rust and stop_file) else None
            while not stop_watcher_done.is_set():
                stop_wake_event.wait(poll_interval)
                if stop_watcher_done.is_set():
                    break
                if stop_signal_event.is_set():
                    _dispatch_stop_callbacks()
                    break
                if supervised_by_rust and stop_file and os.path.exists(stop_file):
                    stop_reason["value"] = "QQBOT_STOP_FILE"
                    stop_signal_event.set()
                    _dispatch_stop_callbacks()
                    break

        stop_watcher = threading.Thread(target=_watch_stop_events, name="stop-signal-watch", daemon=True)
        stop_watcher.start()

        try:
            return _run_core_main(
                config=config,
                config_file=config_file,
                run_mode=run_mode,
                core_home=core_home,
                core_started_at=core_started_at,
                stop_signal_event=stop_signal_event,
                active_stoppers=active_stoppers,
            )
        finally:
            stop_watcher_done.set()
            stop_wake_event.set()
            stop_watcher.join(timeout=1.0)
            if not supervised_by_rust:
                remove_core_pid(core_home, expected_pid=os.getpid())
    finally:
        _close_log_handlers(log_dir)


def _run_core_main(*, config: AppConfig, config_file: str, run_mode: str, core_home: str, core_started_at: float, stop_signal_event, active_stoppers):
    from pathlib import Path
    home_path = Path(core_home).resolve()
    if run_mode == "agent":
        if config.model_backend.backend == "web_gemini_manual":
            raise RuntimeError("Gemini 网页自动对话需要从 Studio 连接 QQ 核心。")
        from agent_core.cli import serve
        try:
            asyncio.run(serve(config, config_file=config_file, stop_event=stop_signal_event, created_at=core_started_at))
        except KeyboardInterrupt:
            logger.info("角色服务已停止。")
        return 0

    # 2. 初始化 Antigravity 客户端并进行配额自检
    ai_client = create_ai_client(config, sessions_file=str(home_path / "data/sessions.json"))

    try:
        prev_loop = asyncio.get_running_loop()
    except RuntimeError:
        prev_loop = None
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    ai_closed = False

    def _close_ai_client():
        nonlocal ai_closed
        if ai_closed or not hasattr(ai_client, "aclose") or loop.is_closed():
            return
        ai_closed = True
        with contextlib.suppress(Exception):
            loop.run_until_complete(ai_client.aclose())

    try:
        from stability_guard import attach_asyncio_exception_handler
        attach_asyncio_exception_handler(loop, log_dir=home_path / "data/logs", label="main")
        if config.model_backend.backend == "web_gemini_manual":
            probe_ok = True
        elif stop_signal_event.is_set():
            return 0
        else:
            probe_task = loop.create_task(diagnose_antigravity(ai_client))

            def _cancel_probe():
                if not probe_task.done():
                    with contextlib.suppress(RuntimeError):
                        loop.call_soon_threadsafe(probe_task.cancel)

            active_stoppers.append(_cancel_probe)
            try:
                probe_ok = loop.run_until_complete(probe_task)
            except asyncio.CancelledError:
                logger.info("启动自检已响应终止信号取消。")
                _close_ai_client()
                return 0
            finally:
                with contextlib.suppress(ValueError):
                    active_stoppers.remove(_cancel_probe)
        if stop_signal_event.is_set():
            _close_ai_client()
            return 0

        persona_mgr = PersonaManager()
        active_p = persona_mgr.get_active_persona()
        logger.info(f"🎭 当前激活人设预设: 【{active_p.name}】")

        from prompt_builder import compose_system_prompt
        protocol_mode = "console" if getattr(ai_client, "supports_console_tools", True) else "json_decision"
        ai_client.system_prompt = compose_system_prompt(
            base_prompt=active_p.prompt,
            max_reply_length=config.bot.max_reply_length,
            enable_action_descriptions=config.bot.enable_action_descriptions,
            bot_names=[active_p.name],
            master_name=config.bot.get_master_name(""),
            bot_name=config.bot.bot_name,
            reply_char_limit=config.bot.reply_char_limit,
            protocol_mode=protocol_mode,
            include_skills=not getattr(ai_client, "supports_console_tools", True),
        )

        logger.info(f"🌐 当前激活运行通道: 【{run_mode.upper()}】")

        # 3. 如果是纯 OneBot 本地小号模式
        if run_mode == "onebot":
            from onebot_client import OneBotClient
            from napcat_manager import NapCatManager
            import urllib.parse

            active_acc = config.onebot.get_active_account()
            ws_url = active_acc.ws_url or config.onebot.ws_url or "ws://127.0.0.1:3001"
            logger.info(f"🚀 准备启动本地 QQNT (NapCat / OneBot v11) 个人小号服务...")
            logger.info(f"📌 目标账号: 【{active_acc.name}】 (WS 节点: {ws_url})")

            # 预检 NapCat 运行状态
            parsed = urllib.parse.urlparse(ws_url)
            target_port = parsed.port or 3001
            target_host = parsed.hostname or "127.0.0.1"

            mgr = NapCatManager()
            if stop_signal_event.is_set():
                return 0
            if not mgr.is_port_open(target_host, target_port):
                logger.warning(f"⚠️ 未检测到 NapCat 核心服务 (端口 {target_port} 未开放)！")
                if mgr.is_installed():
                    logger.info(f"🚀 检测到本地 NapCat 已安装，正在自动拉起 NapCatQQ (账号: {active_acc.account_id or '默认'})...")
                    ok, msg = mgr.ensure_running(account_qq=active_acc.account_id, host=target_host, port=target_port, max_wait=12.0)
                    if not ok:
                        logger.warning(f"⚠️ 自动拉起 NapCat 未在预期时间内就绪: {msg}")
                        logger.info("💡 提示: 您可以手动运行 napcat\\napcat.bat，或在 GUI 中启动 NapCat。")
                else:
                    logger.info("💡 提示: 本地尚未安装 napcat，请在 GUI 中点击「一键下载并配置 NapCat」或手动部署。")
            else:
                logger.info(f"✅ 检测到 NapCat 核心服务正在运行中 (端口 {target_port} 处于监听状态)")

            if stop_signal_event.is_set():
                return 0

            from runtime_control import control_defaults
            with control_defaults(created_at=core_started_at, unlink_stale=True):
                ob = OneBotClient(
                    config=config,
                    antigravity_client=ai_client,
                    persona_manager=persona_mgr
                )
            if hasattr(ob, "_control"):
                ob._control.created_at = core_started_at
            active_stoppers.append(ob.stop)
            if stop_signal_event.is_set():
                ob.stop()
            logger.info("💬 正在建立 WebSocket 长连接，即将进入消息监听循环...")
            try:
                loop.run_until_complete(ob.start())
            except KeyboardInterrupt:
                logger.info("OneBot 机器人已被用户手动停止。")
            except asyncio.CancelledError:
                logger.info("OneBot 机器人已平滑停止。")
            except Exception as e:
                logger.critical(f"OneBot 运行异常崩溃: {e}", exc_info=True)
            finally:
                try:
                    loop.run_until_complete(ob.graceful_stop())
                except Exception as ge:
                    logger.warning(f"OneBot 关闭清理异常: {ge}")
                _close_ai_client()
            return 0

        # 4. 检查 QQ 官方开放平台凭据 (官方或双通道模式需要)
        has_qq_credentials = check_configuration(config)
        if not probe_ok and has_qq_credentials:
            logger.warning("⚠️ Antigravity 配额自检未通过，机器人仍将继续连接 QQ 网关，但 AI 对话可能暂时无法响应。")
        if not has_qq_credentials:
            print("\n" + "=" * 60)
            if config.model_backend.backend == "web_gemini_manual":
                print("已选择 Gemini 网页自动对话，请连接现有的 QQ 通道。")
            elif probe_ok:
                print("🎉 模型服务自检通过，本地中继已就绪。")
            print("👉 请在 config.yaml 中填入您的 QQ 机器人 AppID 和 Secret，保存后即可启动！")
            print("👉 或者在 GUI 中切换运行模式为「本地 QQNT 个人小号 (OneBot)」直接免 AppID 运行！")
            print("=" * 60 + "\n")
            return

        # 若为双通道模式，在后台线程中同步拉起 OneBot
        ob_client_box = [None]
        ob_thread_box = [None]
        official_stop_requested = {"flag": False}

        def _request_official_stop():
            official_stop_requested["flag"] = True
            bot_obj = bot_box[0]
            if bot_obj is None:
                return
            bot_loop = getattr(bot_obj, "loop", None)
            if bot_loop and bot_loop.is_running():
                with contextlib.suppress(RuntimeError):
                    bot_loop.call_soon_threadsafe(lambda: asyncio.create_task(bot_obj.graceful_stop()))

        bot_box = [None]

        if run_mode == "dual":
            import threading
            from onebot_client import OneBotClient
            from runtime_control import control_defaults

            def _run_ob_background():
                ob_loop = asyncio.new_event_loop()
                asyncio.set_event_loop(ob_loop)
                attach_asyncio_exception_handler(ob_loop, log_dir=home_path / "data/logs", label="onebot_dual")
                # Each event loop owns its AI locks, session file, and persona state.
                ob_config = config.model_copy(deep=True)
                ob_ai = create_ai_client(
                    ob_config,
                    system_prompt=ai_client.system_prompt,
                    sessions_file=str(home_path / "data/onebot_sessions.json"),
                    account_key=ob_config.onebot.active_account,
                )
                if ob_config.model_backend.backend != "web_gemini_manual" and hasattr(ob_ai, "probe"):
                    try:
                        ob_loop.run_until_complete(ob_ai.probe(timeout=15.0))
                    except Exception as probe_err:
                        logger.warning("[OneBot] 双通道 AI 探针初始化异常: %s", probe_err)
                with control_defaults(created_at=core_started_at, unlink_stale=False):
                    ob_client = OneBotClient(
                        config=ob_config,
                        antigravity_client=ob_ai,
                        persona_manager=PersonaManager()
                    )
                if hasattr(ob_client, "_control"):
                    ob_client._control.created_at = core_started_at
                    ob_client._control.unlink_stale = False
                    ob_client._control.on_stop = lambda: _request_official_stop()
                ob_client_box[0] = ob_client
                active_stoppers.append(ob_client.stop)
                if stop_signal_event.is_set() or official_stop_requested["flag"]:
                    ob_client.stop()
                try:
                    ob_loop.run_until_complete(ob_client.start())
                except (asyncio.CancelledError, KeyboardInterrupt):
                    pass
                except Exception as e:
                    logger.error(f"[OneBot] 后台协程异常: {e}")
                finally:
                    try:
                        ob_loop.run_until_complete(ob_client.graceful_stop())
                    except Exception as ge:
                        logger.warning(f"[OneBot] 退出整理群记忆异常: {ge}")
                    if hasattr(ob_ai, "aclose"):
                        ob_loop.run_until_complete(ob_ai.aclose())
                    with contextlib.suppress(Exception):
                        ob_loop.close()
                    asyncio.set_event_loop(None)

            ob_thread = threading.Thread(target=_run_ob_background, daemon=False, name="OneBotDualThread")
            ob_thread_box[0] = ob_thread
            ob_thread.start()
            logger.info("🎉 [Dual-Mode] 本地 QQNT 个人小号后台监听已启动！")

        # Only the official channel needs the QQ SDK; OneBot avoids importing its
        # client and registering its logging handlers during startup.
        import botpy
        from bot_client import GeminiQQBot
        from runtime_control import control_defaults

        # 5. 设置 QQ 机器人意图并启动官方机器人
        intents = botpy.Intents.default()
        intents.public_messages = True
        intents.direct_message = True

        with control_defaults(created_at=core_started_at, unlink_stale=(run_mode != "dual")):
            bot = GeminiQQBot(
                config=config,
                antigravity_client=ai_client,
                persona_manager=persona_mgr,
                intents=intents
            )
        bot_box[0] = bot

        if hasattr(bot, "_control"):
            bot._control.created_at = core_started_at
            if run_mode == "dual":
                bot._control.unlink_stale = False
                bot._control.on_stop = lambda: ob_client_box[0].stop() if ob_client_box[0] else None
        active_stoppers.append(_request_official_stop)

        logger.info("🚀 正在连接腾讯 QQ 开放平台网关...")
        try:
            if stop_signal_event.is_set() or official_stop_requested["flag"]:
                logger.info("启动官方通道前已收到停止信号，跳过连接。")
                return 0
            bot.run(
                appid=config.qq.appid,
                secret=config.qq.secret
            )
        except KeyboardInterrupt:
            logger.info("机器人已被用户手动停止。")
        except Exception as e:
            logger.critical(f"机器人运行异常崩溃: {e}", exc_info=True)
        finally:
            # 统一停机协调：通知 OneBot 后台通道退出
            if ob_client_box[0]:
                try:
                    ob_client_box[0].stop()
                except Exception as se:
                    logger.warning(f"通知 OneBot 停止异常: {se}")

            if config.bot.memory_enabled and hasattr(bot, "memory_mgr") and not getattr(bot, "_graceful_stopped", False):
                try:
                    can_archive = (
                        bot._can_archive_memory_on_shutdown()
                        if callable(getattr(bot, "_can_archive_memory_on_shutdown", None))
                        else not (config.model_backend.backend == "web_gemini_manual" or getattr(ai_client, "local_only", False) is True)
                    )
                    if not can_archive:
                        bot.memory_mgr.close_run()
                    else:
                        logger.info("🛑 官方通道正在关闭，大模型开始整理本次会话群记忆与群人物刻写...")
                        if not loop.is_closed():
                            loop.run_until_complete(bot.memory_mgr.summarize_and_save_session(ai_client))
                        bot.memory_mgr.close_run()
                except Exception as me:
                    logger.warning(f"官方通道关闭整理群记忆异常: {me}")

            if ob_thread_box[0] and ob_thread_box[0].is_alive():
                join_timeout = 90.0 if config.model_backend.backend == "web_gemini_manual" else 15.0
                logger.info("⏳ 正在等待 OneBot 后台线程完成优雅停机与群记忆归档...")
                ob_thread_box[0].join(timeout=join_timeout)
                if ob_thread_box[0].is_alive():
                    logger.warning(f"⚠️ OneBot 后台线程停机超时 ({int(join_timeout)}s)，进程继续退出。")
            _close_ai_client()
    finally:
        _close_ai_client()
        with contextlib.suppress(Exception):
            if not loop.is_closed():
                loop.close()
        asyncio.set_event_loop(prev_loop)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
