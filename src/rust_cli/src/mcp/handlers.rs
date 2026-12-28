//! Native Rust MCP & CLI tool handlers (direct TCP/WS/HTTP fastpaths, zero Python cold start).

use crate::discover_active_webchat_accounts;
use crate::json_rpc::{json_get_i64, json_get_str, tcp_json_line, tcp_json_line_ex, RpcOutcome};
use crate::paths::{decode_text_auto_bom_lf, resolve_existing_path, resolve_runtime_db_path};
use qqbot_core::config::{self, read_text_utf8_strip_bom, ConfigSnapshot};
use qqbot_core::doctor;
use qqbot_core::hygiene;
use qqbot_core::lifecycle;
use qqbot_core::logging;
use qqbot_core::net;
use qqbot_core::personas;
use qqbot_core::web_worker::WebWorkerClient;
use qqbot_core::{
    canonicalize_clean, fallback_models_mcp_json, find_python_executable, version_info,
    FALLBACK_MODELS,
};
use serde_json::{json, Value};
use std::fs;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

pub fn resolve_cfg_path(home: &Path, cfg_override: Option<&str>) -> PathBuf {
    match cfg_override.map(str::trim).filter(|s| !s.is_empty()) {
        Some(raw) => {
            let p = PathBuf::from(raw);
            if p.is_absolute() {
                p
            } else {
                home.join(p)
            }
        }
        None => home.join("config.yaml"),
    }
}

/// Resolves active OneBot v11 WebSocket URL & optional access token from config.yaml.
pub fn resolve_onebot_endpoint(
    cfg_path: &Path,
    ws_override: Option<&str>,
    token_override: Option<&str>,
) -> (String, Option<String>) {
    let snap = config::load_cached(cfg_path)
        .map(|s| (*s).clone())
        .unwrap_or_default();
    let ws_url = ws_override
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(String::from)
        .or_else(|| {
            if !snap.onebot_ws_url.trim().is_empty() {
                Some(snap.onebot_ws_url.clone())
            } else {
                snap.onebot_accounts
                    .iter()
                    .find(|a| a.id == snap.onebot_active_account && !a.ws_url.trim().is_empty())
                    .or_else(|| snap.onebot_accounts.first())
                    .map(|a| a.ws_url.clone())
            }
        })
        .unwrap_or_else(|| "ws://127.0.0.1:3001".to_string());

    let token = token_override
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(String::from)
        .or_else(|| config::read_onebot_access_token(cfg_path));
    (ws_url, token)
}

pub fn handle_status(home: &Path, cfg_override: Option<&str>, probe_onebot: bool) -> (bool, Value) {
    let t0 = Instant::now();
    let cfg_path = resolve_cfg_path(home, cfg_override);
    let (snap, cfg_err) = match config::load_cached(&cfg_path) {
        Ok(s) => ((*s).clone(), None),
        Err(e) => (ConfigSnapshot::default(), Some(e.to_string())),
    };
    let core_pid = lifecycle::read_core_pid(home).map(|r| {
        json!({
            "pid": r.pid,
            "alive": lifecycle::is_pid_record_alive(&r),
            "mode": r.mode,
            "runtime": r.runtime,
        })
    });
    let active_persona = personas::load_personas(home)
        .map(|p| {
            json!({
                "active": p.active,
                "preset_count": p.presets.len(),
            })
        })
        .unwrap_or_else(|_| json!({"active": "", "preset_count": 0}));
    let onebot_status = if probe_onebot && snap.onebot_enabled {
        let (ws_url, token) = resolve_onebot_endpoint(&cfg_path, None, None);
        let p0 = Instant::now();
        match net::onebot_ws_call_blocking(
            &ws_url,
            token.as_deref(),
            "get_login_info",
            &json!({}),
            Duration::from_millis(1200),
        ) {
            Ok(resp) => json!({
                "connected": true,
                "ws_url": ws_url,
                "latency_ms": p0.elapsed().as_millis(),
                "login_info": resp.get("data").cloned().unwrap_or(Value::Null),
            }),
            Err(e) => json!({
                "connected": false,
                "ws_url": ws_url,
                "error": e.to_string(),
            }),
        }
    } else {
        json!({
            "enabled": snap.onebot_enabled,
            "ws_url": snap.onebot_ws_url,
            "probed": false,
        })
    };
    let db_path = resolve_runtime_db_path(home, cfg_override, home);
    let active_webchat = db_path
        .parent()
        .map(|d| {
            let prefix = format!(
                "{}.webchat-",
                db_path.file_name().unwrap_or_default().to_string_lossy()
            );
            discover_active_webchat_accounts(d, &prefix)
                .into_iter()
                .map(|(ns, _, _)| ns)
                .collect::<Vec<_>>()
        })
        .unwrap_or_default();
    let stale_locks = lifecycle::inspect_webchat_locks(&home.join("data"), false)
        .into_iter()
        .filter(|l| l.stale)
        .count();
    let worker = WebWorkerClient::discover(None, None).status_blocking();
    let ok = cfg_err.is_none();
    (
        ok,
        json!({
            "ok": ok,
            "elapsed_ms": t0.elapsed().as_millis(),
            "version": version_info(),
            "home": canonicalize_clean(home).display().to_string(),
            "bot_mode": snap.bot_mode,
            "model_backend": snap.model_backend,
            "agent_backend": snap.agent_backend,
            "persona": active_persona,
            "onebot": onebot_status,
            "config_error": cfg_err,
            "config_issues": snap.health_issues(home),
            "core_pid": core_pid,
            "active_webchat_accounts": active_webchat,
            "stale_locks": stale_locks,
            "web_worker": worker,
        }),
    )
}

pub fn handle_personas(home: &Path, action: &str, name: Option<&str>) -> (bool, Value) {
    match action.trim().to_ascii_lowercase().as_str() {
        "" | "list" => match personas::load_personas(home) {
            Ok(snap) => (true, json!({"ok": true, "active": snap.active, "presets": snap.presets})),
            Err(e) => (false, json!({"ok": false, "error": e})),
        },
        "active" => match personas::load_personas(home) {
            Ok(snap) => {
                let current = snap.presets.iter().find(|p| p.active).cloned();
                (true, json!({"ok": true, "active": snap.active, "persona": current}))
            }
            Err(e) => (false, json!({"ok": false, "error": e})),
        },
        "switch" => {
            let target = name.unwrap_or("").trim();
            if target.is_empty() {
                return (false, json!({"ok": false, "error": "name is required for action='switch'"}));
            }
            match personas::set_active_persona(home, target) {
                Ok(snap) => (
                    true,
                    json!({"ok": true, "active": snap.active, "preset_count": snap.presets.len()}),
                ),
                Err(e) => (false, json!({"ok": false, "error": e})),
            }
        }
        other => (false, json!({"ok": false, "error": format!("unknown personas action: {other}")})),
    }
}

pub fn handle_onebot(home: &Path, args: &Value) -> (bool, Value) {
    let action = args
        .get("action")
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .trim();
    if action.is_empty() {
        return (false, json!({"ok": false, "error": "action is required"}));
    }
    let cfg_override = args.get("config").and_then(|v| v.as_str());
    let cfg_path = resolve_cfg_path(home, cfg_override);
    let (ws_url, token) = resolve_onebot_endpoint(
        &cfg_path,
        args.get("ws_url").and_then(|v| v.as_str()),
        args.get("access_token").and_then(|v| v.as_str()),
    );
    let params = args.get("params").cloned().unwrap_or_else(|| json!({}));
    let timeout = Duration::from_secs(
        args.get("timeout_secs")
            .and_then(|v| v.as_u64())
            .unwrap_or(10)
            .clamp(1, 60),
    );
    let t0 = Instant::now();
    match net::onebot_ws_call_blocking(&ws_url, token.as_deref(), action, &params, timeout) {
        Ok(resp) => {
            let retcode = resp.get("retcode").and_then(|v| v.as_i64()).unwrap_or(0);
            let ok = retcode == 0 && resp.get("status").and_then(|v| v.as_str()) != Some("failed");
            (
                ok,
                json!({
                    "ok": ok,
                    "action": action,
                    "ws_url": ws_url,
                    "latency_ms": t0.elapsed().as_millis(),
                    "response": resp,
                }),
            )
        }
        Err(e) => (
            false,
            json!({
                "ok": false,
                "action": action,
                "ws_url": ws_url,
                "latency_ms": t0.elapsed().as_millis(),
                "error": e.to_string(),
            }),
        ),
    }
}

pub fn handle_send(home: &Path, args: &Value) -> (bool, Value) {
    let text = args
        .get("text")
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .trim();
    if text.is_empty() {
        return (false, json!({"ok": false, "error": "text is required"}));
    }
    let group_id = args
        .get("group_id")
        .and_then(|v| v.as_str())
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .or_else(|| args.get("group_id").and_then(|v| v.as_i64()).map(|_| "__int__"));
    let user_id = args
        .get("user_id")
        .and_then(|v| v.as_str())
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .or_else(|| args.get("user_id").and_then(|v| v.as_i64()).map(|_| "__int__"));
    if group_id.is_some() && user_id.is_some() {
        return (
            false,
            json!({"ok": false, "error": "specify either group_id or user_id, not both"}),
        );
    }
    let reply_to = args
        .get("reply_to")
        .and_then(|v| v.as_str())
        .map(str::trim)
        .filter(|s| !s.is_empty());
    let mention = args
        .get("mention")
        .and_then(|v| v.as_str())
        .map(str::trim)
        .filter(|s| !s.is_empty());

    let mut segments: Vec<Value> = Vec::new();
    if let Some(rid) = reply_to {
        segments.push(json!({"type": "reply", "data": {"id": rid}}));
    }
    if group_id.is_some() {
        if let Some(m) = mention {
            segments.push(json!({"type": "at", "data": {"qq": m}}));
            segments.push(json!({"type": "text", "data": {"text": " "}}));
        }
    }
    segments.push(json!({"type": "text", "data": {"text": text}}));

    let (action, params) = if let Some(gid) = args
        .get("group_id")
        .and_then(|v| v.as_i64().or_else(|| v.as_str().and_then(|s| s.trim().parse::<i64>().ok())))
    {
        ("send_group_msg", json!({"group_id": gid, "message": segments}))
    } else if let Some(uid) = args
        .get("user_id")
        .and_then(|v| v.as_i64().or_else(|| v.as_str().and_then(|s| s.trim().parse::<i64>().ok())))
    {
        ("send_private_msg", json!({"user_id": uid, "message": segments}))
    } else {
        return (
            false,
            json!({"ok": false, "error": "valid numeric group_id or user_id is required"}),
        );
    };

    let mut req = json!({
        "action": action,
        "params": params,
        "timeout_secs": args.get("timeout_secs").and_then(|v| v.as_u64()).unwrap_or(15),
    });
    if let Some(ws) = args.get("ws_url").and_then(|v| v.as_str()) {
        req["ws_url"] = json!(ws);
    }
    if let Some(cfg) = args.get("config").and_then(|v| v.as_str()) {
        req["config"] = json!(cfg);
    }
    handle_onebot(home, &req)
}

pub fn call_webchat_sidecar(
    home: &Path,
    cfg_override: Option<&str>,
    namespace: &str,
    operation: &str,
    params: &Value,
) -> (bool, Value) {
    let db_path = resolve_runtime_db_path(home, cfg_override, home);
    let Some(db_dir) = db_path.parent() else {
        return (false, json!({"ok": false, "error": "invalid runtime database path"}));
    };
    let db_name = db_path.file_name().unwrap_or_default().to_string_lossy();
    let prefix = format!("{db_name}.webchat-");
    let active = discover_active_webchat_accounts(db_dir, &prefix);
    if operation == "accounts" {
        let names: Vec<String> = active.into_iter().map(|(ns, _, _)| ns).collect();
        return (true, json!({"ok": true, "accounts": names}));
    }
    let picked = if !namespace.is_empty() {
        active.into_iter().find(|(ns, _, _)| ns == namespace)
    } else if active.len() == 1 {
        active.into_iter().next()
    } else if active.is_empty() {
        return (false, json!({"ok": false, "error": "runtime_unavailable"}));
    } else {
        let names: Vec<String> = active.into_iter().map(|(ns, _, _)| ns).collect();
        return (
            false,
            json!({"ok": false, "error": "multiple active accounts; specify namespace", "accounts": names}),
        );
    };
    let Some((_ns, token, port)) = picked else {
        return (
            false,
            json!({"ok": false, "error": format!("namespace not active: {namespace}")}),
        );
    };
    let req = json!({
        "token": token,
        "operation": operation,
        "params": params,
    });
    match tcp_json_line(port, &req.to_string()) {
        Some(resp_raw) => {
            let parsed = serde_json::from_str::<Value>(&resp_raw)
                .unwrap_or_else(|_| json!({"ok": false, "raw": resp_raw}));
            let ok = parsed.get("ok").and_then(|v| v.as_bool()).unwrap_or(false);
            (ok, parsed)
        }
        None => (false, json!({"ok": false, "error": "runtime_unavailable"})),
    }
}

pub fn handle_cli_call(home: &Path, args: &Value) -> (bool, Value) {
    let mut argv: Vec<String> = args
        .get("argv")
        .and_then(|v| v.as_array())
        .map(|arr| {
            arr.iter()
                .filter_map(|v| v.as_str().map(String::from))
                .collect()
        })
        .unwrap_or_default();
    let top_ctx_file = args
        .get("context_file")
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .trim()
        .to_string();
    let argv_ctx_file = argv
        .windows(2)
        .find(|w| w[0] == "--context-file")
        .map(|w| w[1].trim().to_string())
        .or_else(|| {
            argv.iter()
                .find_map(|a| a.strip_prefix("--context-file="))
                .map(|s| s.trim().to_string())
        })
        .unwrap_or_default();
    let ctx_file = if !top_ctx_file.is_empty() {
        top_ctx_file
    } else {
        argv_ctx_file
    };
    if ctx_file.is_empty() || argv.is_empty() {
        return (
            false,
            json!({"ok": false, "error": "context_file and non-empty argv are required"}),
        );
    }
    if args.get("finish").and_then(|v| v.as_bool()) == Some(true) {
        let first = argv.first().map(|s| s.as_str()).unwrap_or("");
        if matches!(first, "reply" | "commit" | "deliver")
            && !argv.iter().any(|a| a == "--finish" || a == "--no-finish")
        {
            argv.push("--finish".to_string());
        }
    }
    let (mut ctx_path, eff_cwd) = resolve_existing_path(&ctx_file, home, Some(home));
    if !ctx_path.is_file() {
        let main_chat_root = home.join("data").join("main_chat");
        let candidate: PathBuf = main_chat_root.join(&ctx_file).components().collect();
        if candidate.is_file() {
            ctx_path = candidate;
        }
    }
    let Ok(ctx_json) = read_text_utf8_strip_bom(&ctx_path) else {
        return (false, json!({"ok": false, "error": "cannot read context_file"}));
    };
    let Some(db_str) = json_get_str(&ctx_json, "database") else {
        return (false, json!({"ok": false, "error": "context_file missing database"}));
    };
    let db_raw = PathBuf::from(&db_str);
    let db_path = if db_raw.is_absolute() {
        db_raw
    } else {
        resolve_existing_path(&db_str, &eff_cwd, Some(home)).0
    };
    let sidecar_path = db_path.with_file_name(format!(
        "{}.rpc.json",
        db_path.file_name().unwrap_or_default().to_string_lossy()
    ));
    let Ok(sidecar_json) = read_text_utf8_strip_bom(&sidecar_path) else {
        return (false, json!({"ok": false, "error": "broker RPC sidecar unavailable"}));
    };
    let Some(token) = json_get_str(&sidecar_json, "token") else {
        return (false, json!({"ok": false, "error": "broker RPC token missing"}));
    };
    let Some(port) = json_get_i64(&sidecar_json, "port")
        .filter(|&p| p > 0 && p <= 65535)
        .map(|p| p as u16)
    else {
        return (false, json!({"ok": false, "error": "broker RPC port invalid"}));
    };
    let mut full_argv = argv;
    let resolved_ctx_str = ctx_path.display().to_string();
    let mut replaced_ctx = false;
    let mut idx = 0;
    while idx < full_argv.len() {
        if full_argv[idx] == "--context-file" && idx + 1 < full_argv.len() {
            full_argv[idx + 1] = resolved_ctx_str.clone();
            replaced_ctx = true;
            idx += 2;
            continue;
        }
        if full_argv[idx].starts_with("--context-file=") {
            full_argv[idx] = format!("--context-file={resolved_ctx_str}");
            replaced_ctx = true;
        }
        idx += 1;
    }
    if !replaced_ctx {
        full_argv.push("--context-file".to_string());
        full_argv.push(resolved_ctx_str);
    }
    let req = json!({
        "token": token,
        "argv": full_argv,
        "cwd": eff_cwd.display().to_string(),
    });
    let timeout = args
        .get("timeout_secs")
        .and_then(|v| v.as_u64())
        .unwrap_or(120)
        .clamp(5, 240);
    match tcp_json_line_ex(port, &req.to_string(), timeout) {
        RpcOutcome::Ok(resp) => {
            let parsed = serde_json::from_str::<Value>(&resp)
                .unwrap_or_else(|_| json!({"ok": false, "raw": resp}));
            let ok = parsed.get("exit_code").and_then(|v| v.as_i64()) == Some(0);
            (ok, parsed)
        }
        RpcOutcome::ConnectFailed => (
            false,
            json!({"ok": false, "error": "broker RPC connect failed"}),
        ),
        RpcOutcome::InterruptedAfterSend => (
            false,
            json!({"ok": false, "code": "CONSOLE_RPC_INTERRUPTED", "error": "RPC interrupted after send; check status before retrying"}),
        ),
    }
}

pub fn handle_reply(home: &Path, args: &Value) -> (bool, Value) {
    let text = if let Some(tf) = args.get("text_file").and_then(|v| v.as_str()) {
        let (resolved, _) = resolve_existing_path(tf, home, Some(home));
        match fs::read(&resolved) {
            Ok(raw) => decode_text_auto_bom_lf(&raw),
            Err(e) => {
                return (
                    false,
                    json!({"ok": false, "error": format!("failed to read text_file: {e}")}),
                )
            }
        }
    } else {
        args.get("text")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .to_string()
    };

    // Preferred modern fastpath: warm ConsoleBroker RPC when context_file is supplied
    if let Some(ctx_file) = args
        .get("context_file")
        .and_then(|v| v.as_str())
        .map(str::trim)
        .filter(|s| !s.is_empty())
    {
        if text.trim().is_empty() {
            return (false, json!({"ok": false, "error": "text or text_file is required"}));
        }
        let mut argv = vec!["reply".to_string(), "--text".to_string(), text];
        if let Some(rt) = args
            .get("reply_to")
            .and_then(|v| v.as_str())
            .map(str::trim)
            .filter(|s| !s.is_empty())
        {
            argv.push("--reply-to".to_string());
            argv.push(rt.to_string());
        }
        if let Some(m) = args
            .get("mention")
            .and_then(|v| v.as_str())
            .map(str::trim)
            .filter(|s| !s.is_empty())
        {
            argv.push("--mention".to_string());
            argv.push(m.to_string());
        }
        let finish = args.get("finish").and_then(|v| v.as_bool()).unwrap_or(true);
        return handle_cli_call(
            home,
            &json!({
                "context_file": ctx_file,
                "argv": argv,
                "finish": finish,
            }),
        );
    }

    // Legacy webchat sidecar fallback when turn_id is provided
    let turn_id = args
        .get("turn_id")
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .trim();
    if turn_id.is_empty() {
        return (
            false,
            json!({"ok": false, "error": "either context_file or turn_id is required"}),
        );
    }
    let ns = args.get("namespace").and_then(|v| v.as_str()).unwrap_or("");
    let cfg_override = args.get("config").and_then(|v| v.as_str());
    call_webchat_sidecar(
        home,
        cfg_override,
        ns,
        "submit-reply",
        &json!({"turn_id": turn_id, "text": text}),
    )
}

pub fn handle_logs(home: &Path, args: &Value) -> (bool, Value) {
    let kind = args.get("kind").and_then(|v| v.as_str()).unwrap_or("runtime");
    let level = args
        .get("level")
        .and_then(|v| v.as_str())
        .unwrap_or("ALL")
        .to_ascii_uppercase();
    let search = args
        .get("search")
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .trim()
        .to_ascii_lowercase();
    let max_bytes = args
        .get("max_bytes")
        .and_then(|v| v.as_u64())
        .unwrap_or(12_288)
        .clamp(512, 65_536) as usize;
    let filename = match kind {
        "crash" => "core_crash.log",
        "fault" => "core_fault.log",
        _ => "core_runtime.log",
    };
    let path = home.join("data/logs").join(filename);
    let raw_tail = logging::read_tail_utf8(&path, max_bytes).unwrap_or_default();
    let tail = if level == "ALL" && search.is_empty() {
        raw_tail
    } else {
        raw_tail
            .lines()
            .filter(|line| {
                let up = line.to_ascii_uppercase();
                let lvl_ok = match level.as_str() {
                    "ERROR" => up.contains("ERROR") || up.contains("CRITICAL") || up.contains("TRACEBACK"),
                    "WARN" => up.contains("WARN"),
                    "INFO" => up.contains("INFO"),
                    _ => true,
                };
                lvl_ok && (search.is_empty() || line.to_ascii_lowercase().contains(&search))
            })
            .collect::<Vec<_>>()
            .join("\n")
    };
    (
        true,
        json!({
            "ok": true,
            "kind": kind,
            "level": level,
            "path": path.display().to_string(),
            "bytes": tail.len(),
            "tail": tail,
        }),
    )
}

pub fn handle_hygiene(home: &Path, args: &Value) -> (bool, Value) {
    let clean_locks = args
        .get("clean_stale_locks")
        .and_then(|v| v.as_bool())
        .unwrap_or(false);
    let apply_prune = args
        .get("apply_prune")
        .and_then(|v| v.as_bool())
        .unwrap_or(false);
    let confirm_yes = args
        .get("confirm_yes")
        .and_then(|v| v.as_bool())
        .unwrap_or(false);
    let locks = lifecycle::inspect_webchat_locks(&home.join("data"), clean_locks);
    let prune = if apply_prune && confirm_yes {
        Some(hygiene::prune_old_releases(home, true))
    } else {
        None
    };
    (
        true,
        json!({
            "ok": true,
            "locks": locks,
            "hygiene": hygiene::inspect_hygiene(home),
            "prune": prune,
        }),
    )
}

pub fn handle_worker_delegate(args: &Value) -> (bool, Value) {
    let action = args
        .get("action")
        .and_then(|v| v.as_str())
        .unwrap_or("status");
    let params = args.get("params").cloned().unwrap_or_else(|| json!({}));
    let client = WebWorkerClient::discover(
        args.get("binary_path").and_then(|v| v.as_str()),
        args.get("data_dir").and_then(|v| v.as_str()),
    );
    let timeout = Duration::from_secs(
        args.get("timeout_secs")
            .and_then(|v| v.as_u64())
            .unwrap_or(180)
            .clamp(5, 1800),
    );
    match client.dispatch_action(action, &params, timeout) {
        Ok(v) => {
            if action == "preview" {
                (
                    true,
                    json!({
                        "ok": true,
                        "humanized": v.get("humanized").cloned().unwrap_or(Value::Null),
                        "typing_telemetry": v.get("typing_telemetry").cloned().unwrap_or(Value::Null),
                    }),
                )
            } else {
                let ok = v.get("ok").and_then(|x| x.as_bool()).unwrap_or(true);
                (ok, v)
            }
        }
        Err((Some(code), err)) => (false, json!({"ok": false, "code": code, "error": err})),
        Err((None, err)) => (false, json!({"ok": false, "error": err})),
    }
}

pub fn fetch_live_models(home: &Path, cfg_override: Option<&str>) -> Value {
    let cfg_path = resolve_cfg_path(home, cfg_override);
    let src_dir = home.join("src");
    let py = find_python_executable(home);
    let script = format!(
        "import sys, json; sys.path.insert(0, {src:?}); \
         from config import AppConfig; from antigravity_client import AntigravityClient; \
         c = AppConfig.load({cfg:?}, create=False); \
         kw = {{k:v for k,v in c.antigravity.model_dump().items() if k in ('default_model','subagent_model','tier_overrides','ls_address','csrf_token','project_id','language_server_path','timeout_seconds','session_timeout_minutes')}}; \
         ac = AntigravityClient(**kw); \
         print(json.dumps(ac.list_live_models(timeout=3.0), ensure_ascii=False))",
        src = src_dir.display().to_string(),
        cfg = cfg_path.display().to_string(),
    );
    let mut cmd = Command::new(&py);
    cmd.args(["-X", "utf8", "-B", "-c", &script])
        .current_dir(home)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::null());
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        cmd.creation_flags(0x0800_0000);
    }
    if let Ok(out) = cmd.output() {
        if out.status.success() {
            let text = String::from_utf8_lossy(&out.stdout);
            if let Ok(models) = serde_json::from_str::<Value>(text.trim()) {
                if models.as_array().map(|a| !a.is_empty()).unwrap_or(false) {
                    return json!({
                        "ok": true,
                        "source": "live_language_server",
                        "count": models.as_array().map(|a| a.len()).unwrap_or(0),
                        "models": models,
                    });
                }
            }
        }
    }
    json!({
        "ok": true,
        "source": "updated_static_fallback",
        "count": FALLBACK_MODELS.len(),
        "models": fallback_models_mcp_json(),
    })
}

pub fn dispatch_tool(home: &Path, name: &str, args: &Value) -> (bool, Value) {
    let cfg_override = args.get("config").and_then(|v| v.as_str());
    let cfg_path = resolve_cfg_path(home, cfg_override);
    match name {
        "qqbot_status" => {
            let probe = args
                .get("probe_onebot")
                .and_then(|v| v.as_bool())
                .unwrap_or(true);
            handle_status(home, cfg_override, probe)
        }
        "qqbot_doctor" => (
            true,
            doctor::collect_doctor_report(home, &cfg_path).to_cli_json(),
        ),
        "qqbot_personas" => {
            let action = args
                .get("action")
                .and_then(|v| v.as_str())
                .unwrap_or("list");
            let name = args.get("name").and_then(|v| v.as_str());
            handle_personas(home, action, name)
        }
        "qqbot_onebot" => handle_onebot(home, args),
        "qqbot_send" => handle_send(home, args),
        "qqbot_models" => (true, fetch_live_models(home, cfg_override)),
        "qqbot_reply" => handle_reply(home, args),
        "qqbot_cli_call" => handle_cli_call(home, args),
        "qqbot_logs" => handle_logs(home, args),
        "qqbot_hygiene" => handle_hygiene(home, args),
        "qqbot_worker_delegate" => handle_worker_delegate(args),
        // Deprecated compatibility alias kept solely for legacy scripts
        "qqbot_webchat_cmd" => {
            let op = args
                .get("operation")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .trim();
            if op.is_empty() {
                return (false, json!({"ok": false, "error": "operation is required"}));
            }
            let ns = args.get("namespace").and_then(|v| v.as_str()).unwrap_or("");
            let params = args.get("params").cloned().unwrap_or_else(|| json!({}));
            call_webchat_sidecar(home, cfg_override, ns, op, &params)
        }
        other => (false, json!({"ok": false, "error": format!("unknown tool: {other}")})),
    }
}
