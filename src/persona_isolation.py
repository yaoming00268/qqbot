"""Account/persona identities shared by chat sessions and memory storage."""
from __future__ import annotations

import hashlib
import json
import logging
from pathlib import Path

from persona_context import (
    MARKER,
    _bound,
    base_session,
    context_persona,
    effective_persona,
    identity,
    namespace,
    persona_bound,
    persona_for,
    persona_scope,
    scoped_session,
    session_group,
    session_is_active,
)

logger = logging.getLogger("persona_isolation")


class PersonaMemory:
    """Route the existing memory API to separate account/persona directories.

    Legacy files stay in the original directory and are never auto-imported.
    """
    def __init__(self, client, original):
        self.client = client
        self.managers = {}
        while isinstance(original, PersonaMemory):
            if "managers" in original.__dict__:
                self.managers.update(original.managers)
            original = original.original
        self.original = original
        self.storage_dir = getattr(original, "storage_dir", "data/memories")
        self.max_entries = getattr(original, "max_entries", 2000)

    def manager(self, group="", *, persona=None):
        from group_memory import GroupMemoryManager
        preset = persona or persona_for(self.client, str(group))
        key = identity(self.client, preset)
        if key not in self.managers:
            root = Path(self.storage_dir) / "profiles" / key
            old_name_key = hashlib.sha256((namespace(self.client) + "\n" + preset.name).encode()).hexdigest()[:24]
            old_root = Path(self.storage_dir) / "profiles" / old_name_key
            if not root.exists() and old_root.exists() and old_name_key != key:
                try:
                    old_root.rename(root)
                    logger.info("Migrated persona profile directory from %s to %s", old_name_key, key)
                except Exception as e:
                    logger.warning("Failed to migrate persona profile directory: %s", e)
            manager = GroupMemoryManager(str(root), self.max_entries)
            manager.session_namespace = MARKER + key
            from bot_identity import archive_ready
            manager.archive_observer = lambda group, path, owner=key: archive_ready(self.client, owner, group, path)
            self.managers[key] = manager
            (root / "profile.json").write_text(json.dumps({"account": namespace(self.client),
                "persona": preset.name, "persona_id": getattr(preset, "id", ""), "identity": key}, ensure_ascii=False, indent=2), encoding="utf-8")
        return self.managers[key]

    @property
    def _session_messages(self):
        self._load_existing_managers()
        return {f"{key}:{group}": rows for key, manager in self.managers.items()
                for group, rows in manager._session_messages.items()}

    async def summarize_and_save_session(self, *args, **kwargs):
        self._load_existing_managers()
        saved = {}
        for key, manager in list(self.managers.items()):
            saved.update({f"{key}:{group}": path for group, path in
                          (await manager.summarize_and_save_session(*args, **kwargs)).items()})
        return saved

    def has_pending(self):
        self._load_existing_managers()
        return any(manager.has_pending() for manager in self.managers.values())

    def close_run(self):
        self._load_existing_managers()
        for manager in list(self.managers.values()):
            manager.close_run()

    def _load_existing_managers(self):
        # Startup and timers must see durable work before a preset receives its
        # first message. Derive paths from this account's configured identities;
        # never sweep unrelated profiles or import the mixed legacy root.
        profiles = Path(self.storage_dir) / "profiles"
        for preset in self.client.personas.presets.values():
            key = identity(self.client, preset)
            old_key = hashlib.sha256((namespace(self.client) + "\n" + preset.name).encode()).hexdigest()[:24]
            if key not in self.managers and ((profiles / key).is_dir() or (profiles / old_key).is_dir()):
                self.manager(persona=preset)

    def _all_managers(self):
        # Only this bot account's presets; do not clear another account's data.
        return [self.manager(persona=p) for p in self.client.personas.presets.values()]

    def clear_all_memories(self):
        count = sum(manager.clear_all_memories() for manager in self._all_managers())
        from bot_identity import store_for
        for preset in self.client.personas.presets.values():
            store_for(self.client).clear(identity(self.client, preset))
        return count

    def get_all_memories_stat(self):
        return [dict(row, persona=p.name) for p in self.client.personas.presets.values()
                for row in self.manager(persona=p).get_all_memories_stat()]

    def preload_recent_memories(self, *args, **kwargs):
        return sum(m.preload_recent_memories(*args, **kwargs) for m in self._all_managers())

    def __getattr__(self, name):
        if hasattr(self.original, name):
            attr = getattr(self.original, name)
            if not callable(attr):
                return attr
        def call(*args, **kwargs):
            group = args[0] if args else kwargs.get("group_openid", kwargs.get("group_id", ""))
            if name == "save_group_memory":
                group = group.group_openid
            result = getattr(self.manager(group), name)(*args, **kwargs)
            if name in ("set_participant_nickname", "record_session_message", "clear_group_memory", "clear_memory"):
                from bot_identity import store_for, scope_for
                store = store_for(self.client)
                owner, scope = identity(self.client, persona_for(self.client, str(group))), scope_for(self.client, group)
                if name in ("clear_group_memory", "clear_memory"):
                    store.clear(owner, scope)
                elif name == "set_participant_nickname":
                    user = str(args[1] if len(args) > 1 else kwargs["user_openid"])
                    label = args[2] if len(args) > 2 else kwargs["nickname"]
                    store.observe(owner, scope, user, label)
                elif not (args[4] if len(args) > 4 else kwargs.get("is_bot", False)):
                    user = args[1] if len(args) > 1 else kwargs.get("author_id", "")
                    label = args[2] if len(args) > 2 else kwargs.get("author_name", "")
                    store.observe(owner, scope, user, label)
            return result
        return call


class PersonaBuffer:
    def __init__(self, client, original):
        self.client = client
        self.buffers = {}
        while isinstance(original, PersonaBuffer):
            if "buffers" in original.__dict__:
                self.buffers.update(original.buffers)
            original = original.original
        self.original = original

    @property
    def max_buffer_size(self) -> int:
        orig = getattr(self, "original", None)
        size = getattr(orig, "max_buffer_size", 50)
        if callable(size):
            size = 50
        try:
            return int(size)
        except Exception:
            return 50

    @property
    def _buffers(self):
        merged = {}
        for buf in self.buffers.values():
            if hasattr(buf, "_buffers"):
                merged.update(buf._buffers)
        return merged

    def buffer(self, group=""):
        from group_memory import GroupContextBuffer
        key = identity(self.client, persona_for(self.client, str(group)))
        if key not in self.buffers:
            size = getattr(self.original, "max_buffer_size", 50)
            if callable(size):
                size = 50
            try:
                size = int(size)
            except Exception:
                size = 50
            self.buffers[key] = GroupContextBuffer(size)
        return self.buffers[key]

    def clear(self, group_openid=None):
        if group_openid is None:
            for buffer in self.buffers.values():
                buffer.clear()
        else:
            self.buffer(group_openid).clear(group_openid)

    def __getattr__(self, name):
        if hasattr(self.original, name):
            attr = getattr(self.original, name)
            if not callable(attr):
                return attr
        def call(*args, **kwargs):
            group = args[0] if args else kwargs.get("group_openid", kwargs.get("group_id", ""))
            return getattr(self.buffer(group), name)(*args, **kwargs)
        return call
