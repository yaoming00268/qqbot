# -*- coding: utf-8 -*-
"""Typed chat transport protocol, capability flags, and structured feed sink."""
from __future__ import annotations

from dataclasses import dataclass, field
import json
from typing import Any, Callable, Dict, Literal, Optional, Protocol, runtime_checkable


FeedEventKind = Literal["message", "action"]


@dataclass(frozen=True, slots=True)
class TransportCapabilities:
    send_action: bool = False
    send_media: bool = True
    group_admin: bool = False
    forward_msg: bool = False
    emoji_like: bool = False
    recall: bool = False
    poke: bool = False
    full_group_messages: bool = False
    window_capture: bool = False


OFFICIAL_QQ_CAPABILITIES = TransportCapabilities(
    send_action=False,
    send_media=True,
    full_group_messages=False,
)

ONEBOT_CAPABILITIES = TransportCapabilities(
    send_action=True,
    send_media=True,
    group_admin=True,
    forward_msg=True,
    emoji_like=True,
    recall=True,
    poke=True,
    full_group_messages=True,
    window_capture=True,
)


@dataclass(frozen=True, slots=True)
class FeedEvent:
    kind: FeedEventKind
    time: str
    group_id: str
    action: str = ""
    reason: str = ""
    reply: str = ""
    sender: str = ""
    user_id: str = ""
    message_id: str = ""
    content: str = ""
    is_at_bot: bool = False
    target: str = ""
    extra: Dict[str, Any] = field(default_factory=dict)

    def to_legacy_dict(self) -> Dict[str, Any]:
        if self.kind == "action":
            payload: Dict[str, Any] = {
                "time": self.time,
                "group_id": self.group_id,
                "action": self.action,
                "reason": self.reason,
                "reply": self.reply,
            }
            if self.target:
                payload["target"] = self.target
            return {**payload, **self.extra}
        return {
            "time": self.time,
            "group_id": self.group_id,
            "sender": self.sender,
            "user_id": self.user_id,
            "message_id": self.message_id,
            "content": self.content,
            "is_at_bot": self.is_at_bot,
            **self.extra,
        }


FeedCallback = Callable[[FeedEvent], None]


def stdout_feed_sink(event: FeedEvent) -> None:
    """Default backward-compatible sink preserving Studio/CLI stdout parsing."""
    tag = "[FEED_ACTION]" if event.kind == "action" else "[FEED_MSG]"
    print(f"{tag} {json.dumps(event.to_legacy_dict(), ensure_ascii=False)}", flush=True)


def emit_feed_event(
    event: FeedEvent,
    callback: Optional[FeedCallback] = None,
) -> None:
    """Emit a structured FeedEvent through callback or default stdout_feed_sink."""
    sink = callback or stdout_feed_sink
    sink(event)


def supports_send_action(client: Any) -> bool:
    """Capability-aware replacement for `hasattr(client, 'send_action')`."""
    if client is None:
        return False
    caps = getattr(client, "capabilities", None)
    if caps is not None and hasattr(caps, "send_action"):
        return bool(caps.send_action)
    return hasattr(client, "send_action")


@runtime_checkable
class ChatTransport(Protocol):
    @property
    def capabilities(self) -> TransportCapabilities: ...

    async def send_text(
        self,
        target: str,
        message: Any,
        *,
        is_group: bool = True,
        reply_to: str = "",
        msg_seq: int = 1,
        **kwargs: Any,
    ) -> Dict[str, Any]: ...

    async def send_media(
        self,
        target: str,
        media: Any,
        *,
        is_group: bool = True,
        reply_to: str = "",
        **kwargs: Any,
    ) -> Dict[str, Any]: ...

    async def send_action(
        self,
        action: str,
        params: Dict[str, Any],
        timeout: Optional[float] = None,
        *,
        terminal_status: str = "",
    ) -> Dict[str, Any]: ...
