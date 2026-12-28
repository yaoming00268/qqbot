//! Unified, typed MCP tool schemas for QQBot (`qqbot_cli mcp`).

use serde_json::{json, Value};

pub fn tools_schema() -> Value {
    json!([
        {
            "name": "qqbot_status",
            "description": "Fast direct status check of QQBot core PID, active persona, OneBot v11 WebSocket reachability, config health summary, stale locks, and shared gemini-web-mcp daemon (< 20ms, zero GUI).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "config": { "type": "string", "description": "Optional config.yaml path" },
                    "probe_onebot": { "type": "boolean", "default": true, "description": "Probe live OneBot v11 WS login status (short timeout)" }
                }
            }
        },
        {
            "name": "qqbot_doctor",
            "description": "Full native Rust diagnostics: config issues, SQLite WAL integrity, fault/crash log analysis, stale locks, and release hygiene.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "config": { "type": "string" }
                }
            }
        },
        {
            "name": "qqbot_personas",
            "description": "List, inspect, or atomically switch the active persona preset in personas.yaml (with .bak backup).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "action": { "type": "string", "enum": ["list", "active", "switch"], "default": "list" },
                    "name": { "type": "string", "description": "Target persona name or ID when action='switch'" }
                }
            }
        },
        {
            "name": "qqbot_onebot",
            "description": "Ultra-low-latency direct OneBot v11 WebSocket RPC call (get_login_info, get_group_list, get_friend_list, get_group_msg_history, send_group_msg, send_private_msg, delete_msg, etc.) — zero Python cold start.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "action": { "type": "string", "description": "OneBot v11 action name, e.g. get_login_info, get_group_list, send_group_msg" },
                    "params": { "type": "object", "description": "OneBot action params JSON object" },
                    "ws_url": { "type": "string", "description": "Optional OneBot WS URL override (defaults to active account in config.yaml)" },
                    "access_token": { "type": "string", "description": "Optional access token override" },
                    "timeout_secs": { "type": "integer", "minimum": 1, "maximum": 60, "default": 10 },
                    "config": { "type": "string" }
                },
                "required": ["action"]
            }
        },
        {
            "name": "qqbot_send",
            "description": "Direct low-latency QQ message delivery via OneBot v11 WebSocket (group or private), supporting optional reply quote and @mention.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "group_id": { "type": "string", "description": "Target QQ group ID (mutually exclusive with user_id)" },
                    "user_id": { "type": "string", "description": "Target QQ user ID for private message (mutually exclusive with group_id)" },
                    "text": { "type": "string", "description": "Message text to send" },
                    "reply_to": { "type": "string", "description": "Optional message_id to quote" },
                    "mention": { "type": "string", "description": "Optional QQ user_id to @mention (group only)" },
                    "ws_url": { "type": "string" },
                    "timeout_secs": { "type": "integer", "minimum": 1, "maximum": 60, "default": 15 },
                    "config": { "type": "string" }
                },
                "required": ["text"]
            }
        },
        {
            "name": "qqbot_reply",
            "description": "Low-latency turn reply submission. Prefers warm ConsoleBroker RPC when context_file is provided; supports legacy webchat sidecar fallback when turn_id is provided.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "context_file": { "type": "string", "description": "Current turn ConsoleBroker context_file (preferred modern fastpath)" },
                    "turn_id": { "type": "string", "description": "Legacy webchat turn ID fallback" },
                    "text": { "type": "string", "description": "Reply text to deliver" },
                    "text_file": { "type": "string", "description": "Optional UTF-8 file containing reply text" },
                    "reply_to": { "type": "string", "description": "Optional message_id to quote (ConsoleBroker mode)" },
                    "mention": { "type": "string", "description": "Optional QQ user_id to @mention (ConsoleBroker mode)" },
                    "finish": { "type": "boolean", "default": true, "description": "Append --finish on ConsoleBroker reply (default true)" },
                    "namespace": { "type": "string", "description": "Optional legacy webchat namespace" },
                    "config": { "type": "string" }
                }
            }
        },
        {
            "name": "qqbot_cli_call",
            "description": "Direct warm ConsoleBroker RPC invocation using context_file + argv (bypasses GUI and Python cold start). Optional finish=true appends --finish for reply/commit/deliver.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "context_file": { "type": "string", "description": "Current turn console_context_file (may also be passed via --context-file in argv)" },
                    "argv": { "type": "array", "items": { "type": "string" } },
                    "finish": { "type": "boolean", "description": "When true, appends --finish for reply/commit/deliver if absent" },
                    "timeout_secs": { "type": "integer", "minimum": 5, "maximum": 240 }
                },
                "required": ["argv"]
            }
        },
        {
            "name": "qqbot_models",
            "description": "Fetch live Antigravity model IDs, labels, and remaining quota (falls back to the built-in 23-model catalog when offline).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "config": { "type": "string" }
                }
            }
        },
        {
            "name": "qqbot_logs",
            "description": "Read a bounded UTF-8 tail of core_runtime.log, core_crash.log, or core_fault.log with optional severity level and keyword filters.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "kind": { "type": "string", "enum": ["runtime", "crash", "fault"], "default": "runtime" },
                    "level": { "type": "string", "enum": ["ALL", "ERROR", "WARN", "INFO"], "default": "ALL" },
                    "search": { "type": "string", "description": "Optional case-insensitive substring filter" },
                    "max_bytes": { "type": "integer", "minimum": 512, "maximum": 65536, "default": 12288 }
                }
            }
        },
        {
            "name": "qqbot_hygiene",
            "description": "Inspect or clean stale lockfiles and inspect/prune old PyInstaller releases (pruning requires both apply_prune=true and confirm_yes=true).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "clean_stale_locks": { "type": "boolean", "default": false },
                    "apply_prune": { "type": "boolean", "default": false },
                    "confirm_yes": { "type": "boolean", "default": false }
                }
            }
        },
        {
            "name": "qqbot_worker_delegate",
            "description": "Direct loopback HTTP bridge to the installed gemini-web-mcp (gemini-web-worker) daemon for research, drafting, DAG batches, media/web tasks, and Drive artifact collection.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["status", "preview", "submit", "batch", "list", "get", "wait", "send", "policy", "collect", "delete", "focus", "probe", "drive_list", "drive_collect", "show", "hide"]
                    },
                    "params": { "type": "object" },
                    "binary_path": { "type": "string" },
                    "data_dir": { "type": "string" },
                    "timeout_secs": { "type": "integer", "minimum": 5, "maximum": 1800 }
                },
                "required": ["action"]
            }
        }
    ])
}
