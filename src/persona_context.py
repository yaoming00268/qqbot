"""Pure account/persona identity & scoping helpers (cycle-free base for bot_identity & persona_isolation)."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
import hashlib

from chat_transport import supports_send_action

_bound = ContextVar("qqbot_persona", default=None)
MARKER = "::persona:"


def base_session(key):
    return str(key).split(MARKER, 1)[0]


def context_persona(context):
    return str(context.get("session_key", "")).partition(MARKER)[2]


def session_group(key):
    key = base_session(key).removeprefix("__work__:")
    return key.split("group_", 1)[1] if key.startswith(("group_", "onebot_group_")) else ""


def namespace(client):
    return (
        f"onebot:{getattr(client, 'account_key', getattr(client, 'self_id', 'default'))}"
        if supports_send_action(client)
        else f"official:{getattr(getattr(client, 'app_config', None), 'qq', None) and client.app_config.qq.appid or 'default'}"
    )


def identity(client, persona):
    pid = getattr(persona, "id", "") or getattr(persona, "name", "")
    return hashlib.sha256((namespace(client) + "\n" + pid).encode()).hexdigest()[:24]


def effective_persona(client, group="", *, key=""):
    from conversation_routing import routed_persona, source_base
    if key or group:
        return routed_persona(client, key or source_base(client, group, True))
    return client.personas.get_active_persona()


def persona_for(client, group="", key=""):
    bound = _bound.get()
    if bound and bound[0] is client:
        if (
            MARKER in key
            and scoped_session(client, base_session(key), bound[2]) == key
            or MARKER not in key
            and (not key or len(bound) < 4 or base_session(key) == bound[3])
            and str(session_group(key) if key else group) == bound[1]
        ):
            return bound[2]
    if MARKER in key:
        wanted = key.split(MARKER, 1)[1]
        for preset in client.personas.presets.values():
            if identity(client, preset) == wanted:
                return preset
            legacy_identity = hashlib.sha256((namespace(client) + "\n" + preset.name).encode()).hexdigest()[:24]
            if legacy_identity == wanted:
                return preset
        raise ValueError("该会话所属人设已不存在，不能载入其他人设。")
    return effective_persona(client, group, key=key)


def scoped_session(client, key, persona=None):
    if MARKER in key:
        return key
    from conversation_routing import canonical_base
    return canonical_base(client, key) + MARKER + identity(client, persona or persona_for(client, session_group(key), key))


def session_is_active(client, key):
    return (
        MARKER in key
        and key
        == scoped_session(
            client,
            base_session(key),
            effective_persona(client, session_group(key), key=base_session(key)),
        )
    )


@contextmanager
def persona_scope(client, group="", *, key="", persona=None):
    selected = persona or persona_for(client, group, key)
    token = _bound.set((client, str(group), selected.model_copy(deep=True), base_session(key)))
    try:
        yield selected
    finally:
        _bound.reset(token)


def persona_bound(kind):
    """Capture one preset for the entire async handler, including to_thread."""
    def decorate(function):
        @wraps(function)
        async def wrapped(self, *args, **kwargs):
            item = (
                args[0]
                if args
                else kwargs.get(
                    "session_key" if kind == "core" else "group" if kind == "proactive" else "data",
                    kwargs.get("message"),
                )
            )
            client = self.client if kind == "proactive" else self
            client.sync_system_prompt()
            key = item if kind == "core" else ""
            group = (
                str(item)
                if kind == "proactive"
                else session_group(key)
                if key
                else str(item.get("group_id", ""))
                if isinstance(item, dict)
                else str(getattr(item, "group_openid", ""))
            )
            if kind != "core":
                from conversation_routing import source_base
                if kind == "private":
                    peer = (
                        item.get("user_id", "")
                        if isinstance(item, dict)
                        else getattr(getattr(item, "author", None), "user_openid", "")
                    )
                    key = source_base(client, peer, False) if peer else ""
                elif group:
                    key = source_base(client, group, True)
            from conversation_runtime import current_event
            event = current_event.get()
            preset = getattr(event, "persona", None) if event else None
            with persona_scope(client, group, key=key, persona=preset):
                return await function(self, *args, **kwargs)
        return wrapped
    return decorate
