"""Local operator entry points for manual Gemini chat."""
import os
from pathlib import Path
import re
import shutil
import subprocess

from config import AppConfig

PUBLIC_WEBCHAT_OPS = (
    "accounts", "list", "prepare", "confirm", "submit-reply", "status", "cancel", "reset",
    "pause", "resume", "rebind", "bind-url", "list-urls", "bind-channel-url",
    "reinject-preset", "unbind-scope", "switch-account", "reset-skill-reminders", "ping", "health",
)
INTERNAL_WEBCHAT_OPS = (
    "auto-next", "auto-prepare", "auto-claim", "auto-release", "auto-resume", "auto-verify",
)
OPERATIONS = set(PUBLIC_WEBCHAT_OPS) | set(INTERNAL_WEBCHAT_OPS)
PARAMETERS = {"turn_id", "conversation_url", "account_alias", "text", "reason", "attempt_id", "scope", "channel",
              "title", "media", "mode", "profile_alias", "prev_profile", "google_account", "clear_urls",
              "clear_all_channels", "fallback_app"}


def command(home, operation, namespace="", **params):
    if operation not in OPERATIONS or set(params) - PARAMETERS:
        raise ValueError("未知网页对话操作或参数。")
    home = Path(home).resolve()
    config = AppConfig.load(str(home / "config.yaml"), create=False)
    from web_gemini_agent.manual import webchat_command
    path = Path(config.bot.runtime_database_path).expanduser()
    path = path if path.is_absolute() else home / path
    if operation != "accounts":
        accounts = webchat_command(path.resolve(), "accounts")
        if not accounts.get("ok"):
            return accounts
        allowed = accounts.get("accounts", [])
        names = [item.get("namespace", "") if isinstance(item, dict) else str(item) for item in allowed]
        if not names:
            return {"ok": False, "error": "runtime_unavailable"}
        if not namespace and len(names) == 1:
            namespace = names[0]
        if namespace not in names:
            raise ValueError("请选择已启用的 QQ 账号命名空间。")
    return webchat_command(path.resolve(), operation, namespace=namespace, **params)


def _find_chromium_executable() -> Path:
    """Locate an installed Chromium-based browser for manual webchat navigation."""
    candidates: list[Path] = []
    for name in ("chrome", "msedge", "brave", "chromium", "google-chrome"):
        found = shutil.which(name)
        if found:
            candidates.append(Path(found))
    if os.name == "nt":
        for root_env in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
            base = os.environ.get(root_env, "").strip()
            if not base:
                continue
            root = Path(base)
            candidates.extend((
                root / "Google" / "Chrome" / "Application" / "chrome.exe",
                root / "Microsoft" / "Edge" / "Application" / "msedge.exe",
                root / "BraveSoftware" / "Brave-Browser" / "Application" / "brave.exe",
            ))
    for path in candidates:
        if path.is_file():
            return path
    raise FileNotFoundError("未找到可用的 Chrome/Edge/Brave 浏览器，请先安装或使用 gemini-web-mcp。")


def launch(home, profile_alias, conversation_url=""):
    """Open a separate visible browser profile for manual navigation only."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", profile_alias or ""):
        raise ValueError("浏览器资料别名仅支持字母、数字、下划线和连字符。")
    from web_gemini_agent.urls import GEMINI_APP_URL, is_gemini_page_url
    url = conversation_url or GEMINI_APP_URL
    if not is_gemini_page_url(url):
        raise ValueError("请输入 Gemini 的 HTTPS 对话或 Gem 地址。")
    executable = _find_chromium_executable()
    profile = Path(home).resolve() / "data" / "webchat_profiles" / profile_alias
    profile.mkdir(parents=True, exist_ok=True)
    subprocess.Popen([str(executable), f"--user-data-dir={profile}", "--new-window", url])
    return {"profile_alias": profile_alias, "url": url}
