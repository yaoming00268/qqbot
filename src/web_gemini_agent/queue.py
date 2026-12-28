"""Fair, coalescing, lease-guarded message queue tailored for Gemini WebChat.

Solves single-scope monopolization ("消息被单个对象绑定而无法传至网页端"):
- Per-scope FIFO with cross-scope round-robin fairness
- Priority lane for @mentions / master / control turns
- Adaptive same-scope coalescing window preserving every sender & @mention
- Automatic lease expiration so a stalled browser turn never starves other scopes
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
import threading
import time
from typing import Any, Dict, List, Optional


@dataclass
class QueuedWebTurn:
    turn_id: str
    scope: str
    sender_id: str
    sender_name: str
    text: str
    priority: bool = False
    created_at: float = field(default_factory=time.monotonic)
    ready_at: float = 0.0
    payload: Dict[str, Any] = field(default_factory=dict)
    merged_count: int = 1
    fragments: List[Dict[str, str]] = field(default_factory=list)


class WebChatQueue:
    """Thread-safe fair round-robin + coalescing scheduler for WebChat turns."""

    def __init__(
        self,
        *,
        coalesce_seconds: float = 1.2,
        max_per_scope: int = 12,
        lease_seconds: float = 90.0,
    ):
        self.coalesce_seconds = max(0.0, float(coalesce_seconds))
        self.max_per_scope = max(1, int(max_per_scope))
        self.lease_seconds = max(5.0, float(lease_seconds))
        self._lock = threading.RLock()
        self._scopes: Dict[str, deque[QueuedWebTurn]] = {}
        self._rr_order: deque[str] = deque()
        self._in_flight: Dict[str, Dict[str, Any]] = {}  # scope -> {turn, leased_at}
        self._completed = 0
        self._coalesced = 0
        self._expired_leases = 0

    def enqueue(
        self,
        turn_id: str,
        scope: str,
        *,
        sender_id: str = "",
        sender_name: str = "",
        text: str = "",
        priority: bool = False,
        coalesce: bool = True,
        payload: Optional[Dict[str, Any]] = None,
        now: Optional[float] = None,
    ) -> QueuedWebTurn:
        ts = time.monotonic() if now is None else float(now)
        with self._lock:
            q = self._scopes.setdefault(scope, deque())
            if scope not in self._rr_order:
                self._rr_order.append(scope)

            # Adaptive coalescing: merge consecutive non-priority (or same-priority) waiting turns in same scope
            if coalesce and q:
                tail = q[-1]
                if tail.priority == priority and (ts - tail.created_at) <= max(self.coalesce_seconds * 2.5, 3.0):
                    tail.fragments.append({"sender_id": sender_id, "sender_name": sender_name, "text": text})
                    prefix = f"[{sender_name or sender_id}] " if (sender_name or sender_id) else ""
                    tail.text = f"{tail.text}\n{prefix}{text}".strip()
                    tail.merged_count += 1
                    tail.ready_at = ts + (0.0 if priority else self.coalesce_seconds)
                    self._coalesced += 1
                    return tail

            # Bounded per-scope backlog: drop oldest low-priority item if saturated
            while len(q) >= self.max_per_scope:
                q.popleft()

            item = QueuedWebTurn(
                turn_id=turn_id,
                scope=scope,
                sender_id=sender_id,
                sender_name=sender_name,
                text=text,
                priority=priority,
                created_at=ts,
                ready_at=ts if (priority or not coalesce) else ts + self.coalesce_seconds,
                payload=dict(payload or {}),
                fragments=[{"sender_id": sender_id, "sender_name": sender_name, "text": text}],
            )
            if priority:
                # Insert ahead of non-priority items in this scope
                inserted = False
                new_q: deque[QueuedWebTurn] = deque()
                for existing in q:
                    if not inserted and not existing.priority:
                        new_q.append(item)
                        inserted = True
                    new_q.append(existing)
                if not inserted:
                    new_q.append(item)
                self._scopes[scope] = new_q
            else:
                q.append(item)
            return item

    def release_expired_leases(self, now: Optional[float] = None) -> List[str]:
        ts = time.monotonic() if now is None else float(now)
        released = []
        with self._lock:
            for scope in list(self._in_flight.keys()):
                rec = self._in_flight[scope]
                if ts - rec["leased_at"] >= self.lease_seconds:
                    del self._in_flight[scope]
                    self._expired_leases += 1
                    released.append(scope)
        return released

    def pop_next(self, *, now: Optional[float] = None) -> Optional[QueuedWebTurn]:
        """Select the next eligible turn using priority-first + cross-scope round-robin fairness."""
        ts = time.monotonic() if now is None else float(now)
        with self._lock:
            self.release_expired_leases(ts)
            # Pass 1: priority items from scopes not currently in-flight
            for want_priority in (True, False):
                n = len(self._rr_order)
                for _ in range(n):
                    scope = self._rr_order[0]
                    self._rr_order.rotate(-1)
                    if scope in self._in_flight:
                        continue
                    q = self._scopes.get(scope)
                    if not q:
                        continue
                    head = q[0]
                    if head.priority != want_priority:
                        continue
                    if head.ready_at > ts:
                        continue
                    q.popleft()
                    self._in_flight[scope] = {"turn": head, "leased_at": ts}
                    return head
            return None

    def ack(self, scope: str, turn_id: str = "") -> bool:
        with self._lock:
            rec = self._in_flight.get(scope)
            if rec is None:
                return False
            if turn_id and rec["turn"].turn_id != turn_id:
                return False
            del self._in_flight[scope]
            self._completed += 1
            return True

    def stats(self) -> Dict[str, Any]:
        with self._lock:
            queued_by_scope = {k: len(v) for k, v in self._scopes.items() if v}
            return {
                "total_queued": sum(queued_by_scope.values()),
                "queued_by_scope": queued_by_scope,
                "in_flight_scopes": sorted(self._in_flight.keys()),
                "completed": self._completed,
                "coalesced": self._coalesced,
                "expired_leases": self._expired_leases,
            }
