"""Single backend factory for QQ, dual-account loops and standalone actors."""
import inspect
import logging
from pathlib import Path

_LOGGER = logging.getLogger("ModelBackend")


def create_ai_client(config, *, system_prompt=None, sessions_file="data/sessions.json", account_key=""):
    prompt = config.bot.system_prompt if system_prompt is None else system_prompt
    if config.model_backend.backend == "deepseek_harness":
        from dsh_client import DeepSeekHarnessClient
        path = Path(sessions_file)
        # Backend ids are never interpreted as Antigravity conversation ids.
        return DeepSeekHarnessClient(config.deepseek_harness, system_prompt=prompt,
            sessions_file=str(path.with_name(path.stem + "_dsh" + path.suffix)), account_key=account_key)
    if config.model_backend.backend == "openai_compatible":
        from providers.openai_compat import OpenAICompatClient
        path = Path(sessions_file)
        return OpenAICompatClient(config.openai_compatible, system_prompt=prompt,
            sessions_file=str(path.with_name(path.stem + "_openai" + path.suffix)), account_key=account_key)
    if config.model_backend.backend in ("gemini_web_worker", "web_gemini_dom"):
        if config.model_backend.backend == "web_gemini_dom":
            _LOGGER.warning("旧版 web_gemini_dom 后端已废弃，自动路由至 gemini_web_worker (gemini-web-mcp)。")
        from providers.gemini_web_worker import GeminiWebWorkerClient
        path = Path(sessions_file)
        return GeminiWebWorkerClient(config.gemini_web_worker, system_prompt=prompt,
            sessions_file=str(path.with_name(path.stem + "_webworker" + path.suffix)), account_key=account_key)
    if config.model_backend.backend == "agy_cli":
        from providers.agy_cli import AgyCliClient
        path = Path(sessions_file)
        return AgyCliClient(config.agy_cli, system_prompt=prompt,
            sessions_file=str(path.with_name(path.stem + "_agy_cli" + path.suffix)), account_key=account_key)
    if config.model_backend.backend == "web_gemini_manual":
        from webchat_integration import LocalSessionClient
        return LocalSessionClient(prompt, sessions_file)
    from antigravity_client import AntigravityClient
    raw_kwargs = config.antigravity.model_dump()
    params = inspect.signature(AntigravityClient.__init__).parameters
    if any(param.kind is inspect.Parameter.VAR_KEYWORD for param in params.values()):
        ag_kwargs = {
            key: value
            for key, value in raw_kwargs.items()
            if key not in ("system_prompt", "sessions_file", "account_key")
        }
    else:
        accepted = {
            name
            for name, param in params.items()
            if name not in ("self", "system_prompt", "sessions_file", "account_key")
            and param.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
        }
        ag_kwargs = {key: value for key, value in raw_kwargs.items() if key in accepted}
    return AntigravityClient(**ag_kwargs, system_prompt=prompt,
        sessions_file=sessions_file, account_key=account_key)
