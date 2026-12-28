# -*- coding: utf-8 -*-
"""QQBot v2.1 Unified Extensible Plugin Architecture (plugin_system.py).

Features:
- Declarative PluginManifest (id, name, version, commands, permissions, default_enabled).
- Full lifecycle & event hook pipeline:
    on_load / on_unload / on_message / on_command / on_before_reply / on_after_reply / on_idle_tick
- Automatic SkillManager bridging (plugins can expose BaseSkill tools directly to the LLM).
- Built-in plugin registry + external user plugin directory discovery (`plugins/*.py`).
- Fault isolation (plugin exceptions never crash core bot loops).
- Persistent enable/disable & per-plugin settings via atomic JSON (`infra_io.atomic_json`).
"""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeoutError
from dataclasses import dataclass, field
import importlib
import importlib.util
import inspect
import json
import logging
from pathlib import Path
import re
import sys
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple
import weakref

logger = logging.getLogger("PluginSystem")

_CMD_RE = re.compile(r"^\s*[/／!！]([A-Za-z0-9_\u4e00-\u9fff-]{1,32})(?:\s+([\s\S]*))?$")
ALLOWED_PERMISSIONS = frozenset({
    "memory", "memory_write", "graph", "inner_state", "inner_state_write",
    "skills", "tools", "fs", "net", "mod", "secrets", "group_ops",
    "storage", "idle_tick", "message_observe", "interactive", "task",
})
DEFAULT_HOOK_TIMEOUT = 5.0


@dataclass
class PluginManifest:
    plugin_id: str
    name: str
    version: str = "2.1.0"
    author: str = "QQBot Team"
    description: str = ""
    commands: List[str] = field(default_factory=list)
    permissions: List[str] = field(default_factory=list)
    default_enabled: bool = True
    builtin: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "plugin_id": self.plugin_id,
            "name": self.name,
            "version": self.version,
            "author": self.author,
            "description": self.description,
            "commands": list(self.commands),
            "permissions": list(self.permissions),
            "default_enabled": bool(self.default_enabled),
            "builtin": bool(self.builtin),
        }


@dataclass
class PluginEvent:
    scope: str
    user_id: str = ""
    sender_name: str = ""
    text: str = ""
    is_group: bool = True
    is_master: bool = False
    namespace: str = "default"
    message_id: str = ""
    sender_role: str = ""
    timestamp: float = field(default_factory=time.time)
    extra: Dict[str, Any] = field(default_factory=dict)


@dataclass
class PluginResponse:
    handled: bool = False
    reply_text: str = ""
    stop_propagation: bool = False
    metadata: Dict[str, Any] = field(default_factory=dict)


@dataclass
class PluginContext:
    data_dir: Path
    db_path: Path
    namespace: str = "default"
    inner_state: Any = None
    memory_v2: Any = None
    skill_manager: Any = None
    config: Dict[str, Any] = field(default_factory=dict)
    _lazy_owner: Any = field(default=None, repr=False, compare=False)
    _granted_permissions: Optional[frozenset[str]] = field(default=None, repr=False, compare=False)
    _enforce_permissions: bool = field(default=False, repr=False, compare=False)

    def _require_any_permission(self, *needed: str) -> None:
        if not object.__getattribute__(self, "_enforce_permissions"):
            return
        granted = object.__getattribute__(self, "_granted_permissions") or frozenset()
        if not any(perm in granted for perm in needed):
            raise PermissionError(f"插件缺少所需权限: {' / '.join(needed)}")

    def __getattribute__(self, name: str) -> Any:
        val = object.__getattribute__(self, name)
        if name == "memory_v2":
            object.__getattribute__(self, "_require_any_permission")("memory", "memory_write")
        elif name == "inner_state":
            object.__getattribute__(self, "_require_any_permission")("inner_state", "inner_state_write")
        elif name == "skill_manager":
            object.__getattribute__(self, "_require_any_permission")("skills")
        if name in ("inner_state", "memory_v2") and val is None:
            owner = object.__getattribute__(self, "_lazy_owner")
            if isinstance(owner, weakref.ReferenceType):
                owner = owner()
            if owner is not None:
                return getattr(owner, name)
        return val

    def plugin_data_dir(self, plugin_id: str) -> Path:
        self._require_any_permission("storage", "fs")
        d = self.data_dir / "plugins" / plugin_id
        d.mkdir(parents=True, exist_ok=True)
        return d


class BasePlugin:
    """Base class for all QQBot v2.1 built-in and third-party plugins."""

    manifest: PluginManifest = PluginManifest(plugin_id="base", name="Base Plugin")

    def __init__(self) -> None:
        self.ctx: Optional[PluginContext] = None
        self.settings: Dict[str, Any] = {}

    def on_load(self, ctx: PluginContext, settings: Optional[Dict[str, Any]] = None) -> None:
        self.ctx = ctx
        self.settings = dict(settings or {})

    def on_unload(self) -> None:
        pass

    def get_skills(self) -> List[Any]:
        """Optionally return BaseSkill instances to expose to SkillManager."""
        return []

    def get_tools(self) -> Dict[str, Dict[str, Any]]:
        """Optionally return structured tool specs `{name: {'description', 'schema', 'handler'}}`."""
        return {}

    def get_prompt_hint(self, event: Optional[PluginEvent] = None) -> str:
        """Optional concise capability hint injected into system prompt when enabled."""
        return ""

    def on_message(self, event: PluginEvent) -> Optional[PluginResponse]:
        return None

    def on_command(self, cmd: str, args: str, event: PluginEvent) -> Optional[PluginResponse]:
        return None

    def on_before_reply(self, draft_text: str, event: PluginEvent) -> str:
        return draft_text

    def on_after_reply(self, sent_text: str, event: PluginEvent) -> None:
        pass

    def on_idle_tick(self, now: float) -> List[Dict[str, Any]]:
        """Periodic background hook; may return notification dicts `{'scope', 'text', ...}`."""
        return []

    def on_group_join(self, event: PluginEvent) -> Optional[PluginResponse]:
        """Hook invoked when a new member joins a group."""
        return None


def _shutdown_plugin_resources(
    executor: ThreadPoolExecutor,
    plugins: Dict[str, "BasePlugin"],
    lazy_stores: Optional[Dict[str, Any]] = None,
) -> None:
    for plugin in list(plugins.values()):
        try:
            plugin.on_unload()
        except Exception:
            logger.debug("Finalizer plugin.on_unload failed", exc_info=True)
    if lazy_stores:
        for store_name in list(lazy_stores):
            store = lazy_stores.pop(store_name, None)
            closer = getattr(store, "close", None)
            if callable(closer):
                try:
                    closer()
                except Exception:
                    logger.debug("Finalizer store %s close failed", store_name, exc_info=True)
    try:
        executor.shutdown(wait=False, cancel_futures=True)
    except Exception:
        logger.debug("Finalizer executor shutdown failed", exc_info=True)


class PluginManager:
    """Discovers, manages, isolates, and dispatches QQBot v2.1 plugins."""

    def __init__(
        self,
        data_dir: str | Path,
        *,
        db_path: Optional[str | Path] = None,
        external_plugins_dir: Optional[str | Path] = None,
        skill_manager: Any = None,
        namespace: str = "default",
        hook_timeout: float = DEFAULT_HOOK_TIMEOUT,
    ) -> None:
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = Path(db_path) if db_path else (self.data_dir / "identity.sqlite3")
        self.external_plugins_dir = Path(external_plugins_dir) if external_plugins_dir else None
        self.state_path = self.data_dir / "plugin_state.json"
        self.namespace = str(namespace or "default")
        self.hook_timeout = max(0.0, float(hook_timeout))
        self._executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="qqbot-plugin")
        self._shutdown_done = False

        # Lazy DB initialization prevents read-only operations (e.g. Studio plugin listing)
        # from creating an empty identity.sqlite3 on disk before any state/memory write.
        self._inner_state: Any = None
        self._memory_v2: Any = None
        self._lazy_stores: Dict[str, Any] = {}
        self.skill_manager = skill_manager

        self.ctx = PluginContext(
            data_dir=self.data_dir,
            db_path=self.db_path,
            namespace=self.namespace,
            skill_manager=self.skill_manager,
            _lazy_owner=weakref.ref(self),
        )
        self._plugins: Dict[str, BasePlugin] = {}
        self._finalizer = weakref.finalize(self, _shutdown_plugin_resources, self._executor, self._plugins, self._lazy_stores)
        self._plugin_sources: Dict[str, Path] = {}
        self._enabled: Dict[str, bool] = {}
        self._settings: Dict[str, Dict[str, Any]] = {}
        self._command_map: Dict[str, str] = {}  # lower(cmd) -> plugin_id
        self._tools: Dict[str, Dict[str, Any]] = {}  # tool_name -> {plugin_id, description, schema, handler}
        self._errors: Dict[str, str] = {}
        self._timeouts: Dict[str, int] = {}
        self._load_state()

    @property
    def inner_state(self) -> Any:
        if self._inner_state is None:
            from inner_state import InnerStateStore
            self._inner_state = InnerStateStore(self.db_path)
            self._lazy_stores["inner_state"] = self._inner_state
        return self._inner_state

    @inner_state.setter
    def inner_state(self, value: Any) -> None:
        self._inner_state = value
        if value is None:
            self._lazy_stores.pop("inner_state", None)
        else:
            self._lazy_stores["inner_state"] = value

    @property
    def memory_v2(self) -> Any:
        if self._memory_v2 is None:
            from memory_v2 import UnifiedMemoryEngine
            self._memory_v2 = UnifiedMemoryEngine(self.db_path)
            self._lazy_stores["memory_v2"] = self._memory_v2
        return self._memory_v2

    @memory_v2.setter
    def memory_v2(self, value: Any) -> None:
        self._memory_v2 = value
        if value is None:
            self._lazy_stores.pop("memory_v2", None)
        else:
            self._lazy_stores["memory_v2"] = value

    def _load_state(self) -> None:
        if not self.state_path.is_file():
            return
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                self._enabled = {str(k): bool(v) for k, v in (raw.get("enabled") or {}).items()}
                self._settings = {
                    str(k): dict(v)
                    for k, v in (raw.get("settings") or {}).items()
                    if isinstance(v, dict)
                }
        except Exception:
            logger.debug("Failed to load plugin_state.json", exc_info=True)

    def _save_state(self) -> None:
        payload = {
            "enabled": self._enabled,
            "settings": self._settings,
            "updated_at": time.time(),
        }
        try:
            from infra_io import atomic_json
            atomic_json(self.state_path, payload)
        except Exception:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            self.state_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    def register(self, plugin: BasePlugin) -> bool:
        """Register and optionally load a plugin instance."""
        manifest = getattr(plugin, "manifest", None)
        if not isinstance(manifest, PluginManifest) or not manifest.plugin_id:
            raise ValueError("Plugin must define a valid PluginManifest with plugin_id")
        pid = manifest.plugin_id
        self._plugins[pid] = plugin
        if pid not in self._enabled:
            self._enabled[pid] = bool(manifest.default_enabled)
        if self._enabled[pid]:
            self._activate(pid)
        return True

    def _invoke_hook(self, plugin_id: str, fn: Callable[..., Any], *args: Any, timeout: Optional[float] = None) -> Any:
        """Run a sync or async plugin hook with bounded timeout isolation."""
        limit = self.hook_timeout if timeout is None else max(0.0, float(timeout))
        if inspect.iscoroutinefunction(fn):
            async def _coro():
                if limit > 0:
                    return await asyncio.wait_for(fn(*args), timeout=limit)
                return await fn(*args)
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                return asyncio.run(_coro())
            fut = self._executor.submit(lambda: asyncio.run(_coro()))
            try:
                return fut.result(timeout=(limit + 0.5) if limit > 0 else None)
            except FutureTimeoutError as exc:
                self._timeouts[plugin_id] = self._timeouts.get(plugin_id, 0) + 1
                raise TimeoutError(f"插件 {plugin_id} 执行超时 (>{limit:g}s)") from exc
        if limit <= 0:
            return fn(*args)
        fut = self._executor.submit(fn, *args)
        try:
            return fut.result(timeout=limit)
        except FutureTimeoutError as exc:
            self._timeouts[plugin_id] = self._timeouts.get(plugin_id, 0) + 1
            raise TimeoutError(f"插件 {plugin_id} 执行超时 (>{limit:g}s)") from exc

    def register_tool(
        self,
        plugin_id: str,
        name: str,
        handler: Callable[..., Any],
        *,
        description: str = "",
        schema: Optional[Dict[str, Any]] = None,
    ) -> None:
        clean = str(name or "").strip()
        if not clean or not callable(handler):
            raise ValueError("Tool name must be non-empty and handler must be callable")
        if clean in self._tools and self._tools[clean]["plugin_id"] != plugin_id:
            raise ValueError(f"工具名冲突: {clean} 已被插件 {self._tools[clean]['plugin_id']} 注册")
        self._tools[clean] = {
            "name": clean,
            "plugin_id": plugin_id,
            "description": str(description or ""),
            "schema": dict(schema or {}),
            "handler": handler,
        }

    def list_tools(self) -> List[Dict[str, Any]]:
        out = []
        for entry in self._tools.values():
            if not self._enabled.get(entry["plugin_id"], False):
                continue
            out.append({
                "name": entry["name"],
                "plugin_id": entry["plugin_id"],
                "description": entry["description"],
                "schema": dict(entry["schema"]),
            })
        return out

    def invoke_tool(self, name: str, arguments: Optional[Dict[str, Any]] = None, *, timeout: Optional[float] = None) -> Any:
        entry = self._tools.get(str(name or "").strip())
        if not entry or not self._enabled.get(entry["plugin_id"], False):
            raise KeyError(f"未找到已启用工具: {name}")
        call_args = dict(arguments or {})
        return self._invoke_hook(entry["plugin_id"], lambda: entry["handler"](**call_args), timeout=timeout)

    def has_command(self, cmd: str) -> bool:
        clean = str(cmd or "").strip().lower().lstrip("/／!！")
        if not clean:
            return False
        if clean in ("plugins", "plugin"):
            return True
        owner = self._command_map.get(clean)
        return bool(owner and self._enabled.get(owner, False))

    def __enter__(self) -> "PluginManager":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.shutdown()

    def shutdown(self) -> None:
        if getattr(self, "_shutdown_done", False):
            return
        self._shutdown_done = True
        finalizer = getattr(self, "_finalizer", None)
        if finalizer is not None:
            finalizer.detach()
            self._finalizer = None
        for pid in list(self._plugins):
            if self._enabled.get(pid, False):
                self._deactivate(pid)
        stores = getattr(self, "_lazy_stores", None)
        if isinstance(stores, dict):
            for store_name in list(stores):
                store = stores.pop(store_name, None)
                closer = getattr(store, "close", None)
                if callable(closer):
                    try:
                        closer()
                    except Exception:
                        logger.debug("PluginManager store %s close failed", store_name, exc_info=True)
        for attr in ("_inner_state", "_memory_v2"):
            store = getattr(self, attr, None)
            closer = getattr(store, "close", None)
            if callable(closer):
                try:
                    closer()
                except Exception:
                    logger.debug("PluginManager %s close failed", attr, exc_info=True)
            setattr(self, attr, None)
        self._executor.shutdown(wait=False, cancel_futures=True)

    def _activate(self, plugin_id: str) -> None:
        plugin = self._plugins[plugin_id]
        try:
            declared = list(plugin.manifest.permissions or [])
            unknown_perms = [p for p in declared if p not in ALLOWED_PERMISSIONS]
            if unknown_perms:
                msg = f"Plugin {plugin_id} declared unrecognized permissions: {unknown_perms}"
                if not plugin.manifest.builtin:
                    raise PermissionError(msg)
                logger.warning(msg)
            granted = frozenset(declared)
            plugin_ctx = PluginContext(
                data_dir=self.ctx.data_dir,
                db_path=self.ctx.db_path,
                namespace=self.ctx.namespace,
                inner_state=self.ctx.__dict__.get("inner_state"),
                memory_v2=self.ctx.__dict__.get("memory_v2"),
                skill_manager=self.ctx.__dict__.get("skill_manager"),
                config=dict(self.ctx.config),
                _lazy_owner=self.ctx.__dict__.get("_lazy_owner"),
                _granted_permissions=granted,
                _enforce_permissions=not bool(plugin.manifest.builtin),
            )
            plugin.on_load(plugin_ctx, self._settings.get(plugin_id))
            for cmd in plugin.manifest.commands:
                key = cmd.lower().lstrip("/／!！")
                prev = self._command_map.get(key)
                if prev and prev != plugin_id:
                    logger.warning("Plugin command collision: /%s overridden by %s (was %s)", key, plugin_id, prev)
                self._command_map[key] = plugin_id
            tools = plugin.get_tools() or {}
            if tools and not plugin.manifest.builtin and "tools" not in granted:
                raise PermissionError(f"Plugin {plugin_id} must declare 'tools' permission to register tools")
            for tname, tspec in tools.items():
                if isinstance(tspec, dict) and callable(tspec.get("handler")):
                    self.register_tool(
                        plugin_id,
                        tname,
                        tspec["handler"],
                        description=str(tspec.get("description") or ""),
                        schema=tspec.get("schema") if isinstance(tspec.get("schema"), dict) else None,
                    )
            skills = list(plugin.get_skills() or ())
            if skills and not plugin.manifest.builtin and "skills" not in granted:
                raise PermissionError(f"Plugin {plugin_id} must declare 'skills' permission to register skills")
            if self.skill_manager is not None:
                for sk in skills:
                    self.skill_manager.register(sk)
            self._errors.pop(plugin_id, None)
        except Exception as exc:
            self._errors[plugin_id] = str(exc)
            logger.exception("Plugin %s failed to load", plugin_id)

    def _deactivate(self, plugin_id: str) -> None:
        plugin = self._plugins.get(plugin_id)
        if not plugin:
            return
        try:
            plugin.on_unload()
        except Exception as exc:
            self._errors[plugin_id] = str(exc)
        for cmd, owner in list(self._command_map.items()):
            if owner == plugin_id:
                self._command_map.pop(cmd, None)
        for tname, tspec in list(self._tools.items()):
            if tspec.get("plugin_id") == plugin_id:
                self._tools.pop(tname, None)

    def reload_plugin(self, plugin_id: str) -> Dict[str, Any]:
        """Hot-reload a plugin atomically (re-importing external .py source before deactivating old instance)."""
        if plugin_id not in self._plugins:
            raise KeyError(f"未找到插件: {plugin_id}")
        was_enabled = self._enabled.get(plugin_id, False)
        prev_plugin = self._plugins[plugin_id]
        reloaded = None
        src_path = self._plugin_sources.get(plugin_id)
        if src_path and src_path.is_file():
            importlib.invalidate_caches()
            self._reload_seq = getattr(self, "_reload_seq", 0) + 1
            mod_name = f"qqbot_ext_plugin_{src_path.stem}_r{self._reload_seq}"
            code_src = src_path.read_text(encoding="utf-8")
            import types
            module = types.ModuleType(mod_name)
            module.__file__ = str(src_path)
            sys.modules[mod_name] = module
            try:
                exec(compile(code_src, str(src_path), "exec"), module.__dict__)
                for _, obj in inspect.getmembers(module, inspect.isclass):
                    if issubclass(obj, BasePlugin) and obj is not BasePlugin:
                        cand = obj()
                        if getattr(cand.manifest, "plugin_id", "") == plugin_id:
                            reloaded = cand
                            break
                if reloaded is None:
                    raise RuntimeError(f"插件 {plugin_id} 重载后未找到匹配插件类。")
            except Exception:
                sys.modules.pop(mod_name, None)
                raise
        if was_enabled:
            self._deactivate(plugin_id)
        if reloaded is not None:
            self._plugins[plugin_id] = reloaded
        if was_enabled:
            self._activate(plugin_id)
            if plugin_id in self._errors and reloaded is not None:
                self._deactivate(plugin_id)
                self._plugins[plugin_id] = prev_plugin
                load_err = self._errors[plugin_id]
                self._activate(plugin_id)
                self._errors[plugin_id] = load_err
        return self.get_plugin_info(plugin_id)

    def reload_external_plugins(self, directory: Optional[str | Path] = None) -> List[str]:
        return self.discover_external_plugins(directory)

    def load_builtin_plugins(self) -> List[str]:
        """Load the official QQBot built-in extension plugins."""
        loaded: List[str] = []
        from plugins import BUILTIN_PLUGIN_CLASSES
        for cls in BUILTIN_PLUGIN_CLASSES:
            try:
                inst = cls()
                self.register(inst)
                loaded.append(inst.manifest.plugin_id)
            except Exception as exc:
                logger.exception("Failed loading builtin plugin %s: %s", cls, exc)
        return loaded

    def discover_external_plugins(self, directory: Optional[str | Path] = None) -> List[str]:
        """Discover and load user-provided third-party `*.py` plugins safely."""
        target = Path(directory) if directory else self.external_plugins_dir
        if not target or not target.is_dir():
            return []
        discovered: List[str] = []
        for py_file in sorted(target.glob("*.py")):
            if py_file.name.startswith("_"):
                continue
            mod_name = f"qqbot_ext_plugin_{py_file.stem}"
            try:
                spec = importlib.util.spec_from_file_location(mod_name, str(py_file))
                if not spec or not spec.loader:
                    continue
                module = importlib.util.module_from_spec(spec)
                sys.modules[mod_name] = module
                spec.loader.exec_module(module)
                for _, obj in inspect.getmembers(module, inspect.isclass):
                    if issubclass(obj, BasePlugin) and obj is not BasePlugin:
                        inst = obj()
                        self._plugin_sources[inst.manifest.plugin_id] = py_file
                        self.register(inst)
                        discovered.append(inst.manifest.plugin_id)
            except Exception as exc:
                self._errors[py_file.stem] = str(exc)
                logger.exception("Failed loading external plugin %s", py_file)
        return discovered

    def set_enabled(self, plugin_id: str, enabled: bool) -> Dict[str, Any]:
        if plugin_id not in self._plugins:
            raise KeyError(f"未找到插件: {plugin_id}")
        target = bool(enabled)
        prev = self._enabled.get(plugin_id, False)
        self._enabled[plugin_id] = target
        if target and not prev:
            self._activate(plugin_id)
        elif not target and prev:
            self._deactivate(plugin_id)
        self._save_state()
        return self.get_plugin_info(plugin_id)

    def update_settings(self, plugin_id: str, settings: Dict[str, Any]) -> Dict[str, Any]:
        if plugin_id not in self._plugins:
            raise KeyError(f"未找到插件: {plugin_id}")
        self._settings[plugin_id] = dict(settings or {})
        if self._enabled.get(plugin_id, False):
            self._deactivate(plugin_id)
            self._activate(plugin_id)
        self._save_state()
        return self.get_plugin_info(plugin_id)

    def get_plugin(self, plugin_id: str) -> Optional[BasePlugin]:
        return self._plugins.get(plugin_id)

    def get_plugin_info(self, plugin_id: str) -> Dict[str, Any]:
        plugin = self._plugins[plugin_id]
        info = plugin.manifest.to_dict()
        info["enabled"] = bool(self._enabled.get(plugin_id, False))
        info["settings"] = dict(self._settings.get(plugin_id) or {})
        info["last_error"] = self._errors.get(plugin_id, "")
        info["timeout_count"] = int(self._timeouts.get(plugin_id, 0))
        info["tools"] = [t["name"] for t in self._tools.values() if t["plugin_id"] == plugin_id]
        return info

    def list_plugins(self) -> List[Dict[str, Any]]:
        return [self.get_plugin_info(pid) for pid in self._plugins]

    def format_prompt_docs(self, event: Optional[PluginEvent] = None) -> str:
        """Build concise prompt documentation for all enabled plugins & slash commands."""
        lines: List[str] = []
        for pid, plugin in self._plugins.items():
            if not self._enabled.get(pid, False):
                continue
            cmds = ", ".join(f"/{c}" for c in plugin.manifest.commands)
            hint = ""
            try:
                hint = plugin.get_prompt_hint(event)
            except Exception:
                hint = ""
            summary = hint or plugin.manifest.description
            lines.append(f"- {plugin.manifest.name} ({cmds or '被动扩展'}): {summary}")
        if not lines:
            return ""
        return "【已启用扩展插件 (QQBot v2.2)】\n" + "\n".join(lines)

    def dispatch_group_join(self, event: PluginEvent) -> Optional[PluginResponse]:
        """Dispatch group-join notice event to enabled plugins with fault isolation."""
        for pid, plugin in self._plugins.items():
            if not self._enabled.get(pid, False):
                continue
            try:
                resp = self._invoke_hook(pid, plugin.on_group_join, event)
                if resp and resp.handled:
                    return resp
            except Exception as exc:
                self._errors[pid] = str(exc)
                logger.exception("Plugin %s on_group_join failed", pid)
        return None

    # ------------------------------------------------------------------
    # Event & Command Dispatch (with fault isolation)
    # ------------------------------------------------------------------
    def dispatch_message(self, event: PluginEvent) -> Optional[PluginResponse]:
        """Dispatch incoming message: slash command routing first, then passive message observers."""
        text = str(event.text or "").strip()
        m = _CMD_RE.match(text)
        if m:
            cmd = m.group(1).lower()
            args = (m.group(2) or "").strip()
            if cmd in ("plugins", "plugin"):
                return self._handle_builtin_plugins_cmd(args, event)
            owner_pid = self._command_map.get(cmd)
            if owner_pid and self._enabled.get(owner_pid, False):
                plugin = self._plugins[owner_pid]
                try:
                    resp = self._invoke_hook(owner_pid, plugin.on_command, cmd, args, event)
                    if resp and resp.handled:
                        return resp
                except Exception as exc:
                    self._errors[owner_pid] = str(exc)
                    logger.exception("Plugin %s command /%s failed", owner_pid, cmd)
                    return PluginResponse(handled=True, reply_text=f"插件「{plugin.manifest.name}」执行失败：{exc}", stop_propagation=True)

        for pid, plugin in self._plugins.items():
            if not self._enabled.get(pid, False):
                continue
            try:
                resp = self._invoke_hook(pid, plugin.on_message, event)
                if resp and resp.handled:
                    return resp
            except Exception as exc:
                self._errors[pid] = str(exc)
                logger.exception("Plugin %s on_message failed", pid)
        return None

    def run_before_reply(self, draft_text: str, event: PluginEvent) -> str:
        cur = str(draft_text or "")
        for pid, plugin in self._plugins.items():
            if not self._enabled.get(pid, False):
                continue
            try:
                updated = self._invoke_hook(pid, plugin.on_before_reply, cur, event)
                if isinstance(updated, str):
                    cur = updated
            except Exception as exc:
                self._errors[pid] = str(exc)
        return cur

    def run_after_reply(self, sent_text: str, event: PluginEvent) -> None:
        for pid, plugin in self._plugins.items():
            if not self._enabled.get(pid, False):
                continue
            try:
                self._invoke_hook(pid, plugin.on_after_reply, sent_text, event)
            except Exception as exc:
                self._errors[pid] = str(exc)

    def tick_idle(self, now: Optional[float] = None) -> List[Dict[str, Any]]:
        ts = time.time() if now is None else float(now)
        notifications: List[Dict[str, Any]] = []
        for pid, plugin in self._plugins.items():
            if not self._enabled.get(pid, False):
                continue
            try:
                items = self._invoke_hook(pid, plugin.on_idle_tick, ts) or []
                for it in items:
                    if isinstance(it, dict):
                        notifications.append({**it, "plugin_id": pid})
            except Exception as exc:
                self._errors[pid] = str(exc)
        return notifications

    def _handle_builtin_plugins_cmd(self, args: str, event: Optional[PluginEvent] = None) -> PluginResponse:
        tokens = args.split()
        if not tokens or tokens[0] == "list":
            lines = ["【QQBot v2.2 已安装插件】"]
            for info in self.list_plugins():
                status = "已启用" if info["enabled"] else "已停用"
                cmds = " ".join(f"/{c}" for c in info["commands"])
                lines.append(f"- {info['name']} (`{info['plugin_id']}`) [{status}] {cmds}")
            return PluginResponse(handled=True, reply_text="\n".join(lines), stop_propagation=True)
        if len(tokens) >= 2 and tokens[0] in ("enable", "disable", "reload"):
            if event is not None and not event.is_master:
                return PluginResponse(handled=True, reply_text="仅主人可启用、停用或重载插件。", stop_propagation=True)
            pid = tokens[1]
            try:
                if tokens[0] == "reload":
                    info = self.reload_plugin(pid)
                    return PluginResponse(handled=True, reply_text=f"已重载插件「{info['name']}」。", stop_propagation=True)
                info = self.set_enabled(pid, tokens[0] == "enable")
                state = "启用" if info["enabled"] else "停用"
                return PluginResponse(handled=True, reply_text=f"已{state}插件「{info['name']}」。", stop_propagation=True)
            except (KeyError, RuntimeError) as exc:
                return PluginResponse(handled=True, reply_text=str(exc), stop_propagation=True)
        return PluginResponse(handled=True, reply_text="用法：/plugins [list | enable <id> | disable <id> | reload <id>]", stop_propagation=True)
